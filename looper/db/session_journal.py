"""Hot/cold PostgreSQL SessionJournal storage with content-addressed blob deduplication.

``session_journal_items`` stores bounded, query-friendly hot records keyed by
``(session_scope, epoch, seq)``, while oversized tool results, long messages, and
pre-cleanup worktree Git diffs spill into ``session_journal_blobs`` keyed by ``sha256``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Mapping, Sequence
from typing import Any

import asyncpg

from .connection import _connection, get_pool

logger = logging.getLogger(__name__)

HOT_PREVIEW_MAX_CHARS = 2_000
HOT_MESSAGE_MAX_CHARS = 8_000
HOT_PAYLOAD_MAX_BYTES = 4_096
COLD_BLOB_MAX_BYTES = 256 * 1024
JOURNAL_WRITE_TIMEOUT_SEC = 1.5
_MIDDLE_CLIP = "\n[Looper: middle clipped]\n"


def manager_scope(manager_id: str, session_key: str) -> str:
    """Canonical journal scope key for a Manager / Bot session."""
    return f"manager:{manager_id}:{session_key}"


def worker_scope(dispatch_id: str) -> str:
    """Canonical journal scope key for a Live Worker dispatch."""
    return f"worker:{dispatch_id}"


def _clip_chars(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= len(_MIDDLE_CLIP) + 32:
        return text[: max(0, limit)]
    keep = limit - len(_MIDDLE_CLIP)
    head = keep // 2
    tail = keep - head
    return f"{text[:head]}{_MIDDLE_CLIP}{text[-tail:]}"


def _clip_utf8_bytes(text: str, max_bytes: int) -> tuple[str, int]:
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= max_bytes:
        return text, len(raw)
    marker = _MIDDLE_CLIP.encode("utf-8")
    keep = max(64, max_bytes - len(marker))
    head_len = keep // 2
    tail_len = keep - head_len
    clipped = (
        raw[:head_len].decode("utf-8", errors="ignore")
        + _MIDDLE_CLIP
        + raw[-tail_len:].decode("utf-8", errors="ignore")
    )
    clipped_bytes = len(clipped.encode("utf-8", errors="replace"))
    return clipped, clipped_bytes


def _bound_payload_json(payload: Mapping[str, Any] | None) -> str:
    if not payload:
        return "{}"
    encoded = json.dumps(dict(payload), ensure_ascii=False, default=str)
    if len(encoded.encode("utf-8", errors="replace")) <= HOT_PAYLOAD_MAX_BYTES:
        return encoded
    # Shrink string values proportionally while keeping structured keys.
    compact: dict[str, Any] = {}
    budget = HOT_PAYLOAD_MAX_BYTES - 128
    for key, value in payload.items():
        if isinstance(value, str) and len(value) > 512:
            value = _clip_chars(value, 512)
        elif isinstance(value, list) and len(value) > 40:
            value = value[:40]
        candidate = {**compact, str(key): value}
        if len(json.dumps(candidate, ensure_ascii=False, default=str).encode("utf-8")) > budget:
            compact["_truncated"] = True
            break
        compact[str(key)] = value
    return json.dumps(compact, ensure_ascii=False, default=str)


def _row_to_dict(record: asyncpg.Record) -> dict[str, Any]:
    row = dict(record)
    raw_payload = row.get("payload_json")
    if isinstance(raw_payload, str):
        try:
            row["payload_json"] = json.loads(raw_payload)
        except ValueError:
            row["payload_json"] = {}
    elif isinstance(raw_payload, Mapping):
        row["payload_json"] = dict(raw_payload)
    else:
        row["payload_json"] = {}
    created = row.get("created_at")
    if created is not None and hasattr(created, "isoformat"):
        row["created_at"] = created.isoformat()
    return row


async def put_blob(
    content: str,
    *,
    kind: str = "tool_output",
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> tuple[str, int]:
    """Store bounded UTF-8 text in ``session_journal_blobs`` keyed by SHA-256 (idempotent)."""
    bounded_text, byte_len = _clip_utf8_bytes(content, COLD_BLOB_MAX_BYTES)
    digest = hashlib.sha256(bounded_text.encode("utf-8")).hexdigest()
    conn = pool or get_pool()
    await conn.execute(
        """
        INSERT INTO session_journal_blobs (sha256, byte_length, kind, content)
        VALUES ($1, $2, $3, $4)
        ON CONFLICT (sha256) DO NOTHING
        """,
        digest,
        byte_len,
        kind,
        bounded_text,
    )
    return digest, byte_len


async def get_blob(
    sha256: str,
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any] | None:
    """Fetch a cold blob by its SHA-256 digest."""
    conn = pool or get_pool()
    row = await conn.fetchrow(
        "SELECT sha256, byte_length, kind, content, created_at FROM session_journal_blobs WHERE sha256 = $1",
        sha256,
    )
    if row is None:
        return None
    out = dict(row)
    if out.get("created_at") is not None and hasattr(out["created_at"], "isoformat"):
        out["created_at"] = out["created_at"].isoformat()
    return out


async def append_items(
    session_scope: str,
    items: Sequence[Mapping[str, Any]],
    *,
    epoch: int = 0,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> list[dict[str, Any]]:
    """Atomically append one or more journal items for ``(session_scope, epoch)``.

    Uses a transaction-scoped advisory lock on ``session_scope`` so concurrent writers
    receive strictly monotonic sequence numbers without primary-key collisions.
    """
    if not session_scope or not items:
        return []
    target = pool or get_pool()
    inserted: list[dict[str, Any]] = []
    async with _connection(target) as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", session_scope)
        base_seq = int(
            await conn.fetchval(
                "SELECT COALESCE(MAX(seq), 0) FROM session_journal_items WHERE session_scope = $1 AND epoch = $2",
                session_scope,
                epoch,
            )
            or 0
        )
        seq = base_seq
        for raw_item in items:
            seq += 1
            item_kind = str(raw_item.get("item_kind") or "message")
            role = str(raw_item["role"]) if raw_item.get("role") is not None else None
            tool_name = str(raw_item["tool_name"]) if raw_item.get("tool_name") is not None else None
            tool_call_id = str(raw_item["tool_call_id"]) if raw_item.get("tool_call_id") is not None else None
            is_error = bool(raw_item.get("is_error", False))
            record_id = int(raw_item["record_id"]) if raw_item.get("record_id") is not None else None
            payload_map = dict(raw_item.get("payload_json") or {}) if isinstance(raw_item.get("payload_json"), Mapping) else {}
            full_text = str(raw_item.get("full_text") if raw_item.get("full_text") is not None else raw_item.get("preview_text") or "")
            blob_sha256: str | None = str(raw_item["blob_sha256"]) if raw_item.get("blob_sha256") else None

            if item_kind == "message":
                if len(full_text) > HOT_MESSAGE_MAX_CHARS:
                    blob_sha256, byte_len = await put_blob(full_text, kind="message", pool=conn)
                    preview_text = (
                        _clip_chars(full_text, HOT_MESSAGE_MAX_CHARS)
                        + f"\n[cold_blob sha256={blob_sha256[:12]} bytes={byte_len}]"
                    )
                    payload_map.setdefault("blob_bytes", byte_len)
                else:
                    preview_text = full_text
            elif item_kind == "git_diff":
                if full_text.strip() and blob_sha256 is None:
                    blob_sha256, byte_len = await put_blob(full_text, kind="git_diff", pool=conn)
                    payload_map.setdefault("blob_bytes", byte_len)
                else:
                    byte_len = len(full_text.encode("utf-8", errors="replace"))
                preview_base = str(raw_item.get("preview_text") or full_text)
                preview_text = _clip_chars(preview_base, HOT_PREVIEW_MAX_CHARS)
                if blob_sha256:
                    preview_text += f"\n[cold_blob sha256={blob_sha256[:12]} bytes={byte_len}]"
            else:
                if len(full_text) > HOT_PREVIEW_MAX_CHARS:
                    blob_kind = "tool_output" if "tool" in item_kind else item_kind
                    blob_sha256, byte_len = await put_blob(full_text, kind=blob_kind, pool=conn)
                    preview_text = (
                        _clip_chars(full_text, HOT_PREVIEW_MAX_CHARS)
                        + f"\n[cold_blob sha256={blob_sha256[:12]} bytes={byte_len}]"
                    )
                    payload_map.setdefault("blob_bytes", byte_len)
                else:
                    preview_text = full_text

            payload_str = _bound_payload_json(payload_map)
            rec = await conn.fetchrow(
                """
                INSERT INTO session_journal_items (
                    session_scope, epoch, seq, item_kind, role, tool_name, tool_call_id,
                    is_error, preview_text, payload_json, blob_sha256, record_id
                )
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10::jsonb, $11, $12)
                RETURNING session_scope, epoch, seq, item_kind, role, tool_name, tool_call_id,
                          is_error, preview_text, payload_json, blob_sha256, record_id, created_at
                """,
                session_scope,
                epoch,
                seq,
                item_kind,
                role,
                tool_name,
                tool_call_id,
                is_error,
                preview_text,
                payload_str,
                blob_sha256,
                record_id,
            )
            if rec is not None:
                inserted.append(_row_to_dict(rec))
    return inserted


async def list_recent_items(
    session_scope: str,
    *,
    epoch: int = 0,
    after_seq: int = 0,
    limit: int = 160,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> list[dict[str, Any]]:
    """Return the latest ``limit`` journal items for ``(session_scope, epoch)`` in chronological order."""
    conn = pool or get_pool()
    rows = await conn.fetch(
        """
        SELECT session_scope, epoch, seq, item_kind, role, tool_name, tool_call_id,
               is_error, preview_text, payload_json, blob_sha256, record_id, created_at
        FROM (
            SELECT session_scope, epoch, seq, item_kind, role, tool_name, tool_call_id,
                   is_error, preview_text, payload_json, blob_sha256, record_id, created_at
            FROM session_journal_items
            WHERE session_scope = $1 AND epoch = $2 AND seq > $3
            ORDER BY seq DESC
            LIMIT $4
        ) sub
        ORDER BY seq ASC
        """,
        session_scope,
        epoch,
        after_seq,
        max(1, min(limit, 500)),
    )
    return [_row_to_dict(r) for r in rows]


def extract_turn_journal_items(
    *,
    user_text: str | None,
    assistant_text: str | None,
    raw_events: Sequence[Mapping[str, Any]] = (),
    record_id: int | None = None,
) -> list[dict[str, Any]]:
    """Convert one completed turn (user ask, paired tool events, assistant answer) into journal items."""
    items: list[dict[str, Any]] = []
    if user_text and user_text.strip():
        items.append({
            "item_kind": "message",
            "role": "user",
            "full_text": user_text.strip(),
            "record_id": record_id,
        })

    pending: dict[str, tuple[str, str]] = {}
    for raw in raw_events:
        if not isinstance(raw, Mapping):
            continue
        etype = raw.get("type")
        msg = raw.get("message")
        content = msg.get("content") if isinstance(msg, Mapping) else None
        if not isinstance(content, list):
            continue
        if etype == "assistant":
            for block in content:
                if not isinstance(block, Mapping) or block.get("type") != "tool_use":
                    continue
                tid = str(block.get("id") or "")
                tname = str(block.get("name") or "tool")
                tinput = block.get("input")
                in_preview = (
                    json.dumps(tinput, ensure_ascii=False, default=str)
                    if isinstance(tinput, (dict, list))
                    else str(tinput or "")
                )
                if tid:
                    pending[tid] = (tname, _clip_chars(in_preview, 1_000))
                else:
                    items.append({
                        "item_kind": "tool_pair",
                        "tool_name": tname,
                        "full_text": "",
                        "payload_json": {"input_preview": _clip_chars(in_preview, 1_000)},
                        "record_id": record_id,
                    })
        elif etype == "user":
            for block in content:
                if not isinstance(block, Mapping) or block.get("type") != "tool_result":
                    continue
                tid = str(block.get("tool_use_id") or "")
                out_raw = block.get("content")
                if isinstance(out_raw, list):
                    out_text = "\n".join(
                        str(part.get("text") or "")
                        for part in out_raw
                        if isinstance(part, Mapping) and part.get("text")
                    )
                else:
                    out_text = str(out_raw or "")
                is_err = bool(block.get("is_error", False))
                call = pending.pop(tid, None)
                if call is not None:
                    tname, in_preview = call
                    items.append({
                        "item_kind": "tool_pair",
                        "tool_name": tname,
                        "tool_call_id": tid or None,
                        "is_error": is_err,
                        "full_text": out_text,
                        "payload_json": {"input_preview": in_preview},
                        "record_id": record_id,
                    })
                elif out_text.strip():
                    items.append({
                        "item_kind": "tool_result",
                        "tool_name": "tool_result",
                        "tool_call_id": tid or None,
                        "is_error": is_err,
                        "full_text": out_text,
                        "record_id": record_id,
                    })

    for tid, (tname, in_preview) in pending.items():
        items.append({
            "item_kind": "tool_pair",
            "tool_name": tname,
            "tool_call_id": tid or None,
            "full_text": "",
            "payload_json": {"input_preview": in_preview},
            "record_id": record_id,
        })

    if assistant_text and assistant_text.strip():
        items.append({
            "item_kind": "message",
            "role": "assistant",
            "full_text": assistant_text.strip(),
            "record_id": record_id,
        })
    return items


async def record_turn_to_journal(
    session_scope: str,
    *,
    user_text: str | None,
    assistant_text: str | None,
    raw_events: Sequence[Mapping[str, Any]] = (),
    record_id: int | None = None,
    epoch: int = 0,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> int:
    """Fail-open bounded persistence of a completed turn into ``session_journal_items``."""
    items = extract_turn_journal_items(
        user_text=user_text,
        assistant_text=assistant_text,
        raw_events=raw_events,
        record_id=record_id,
    )
    if not items:
        return 0
    try:
        async with asyncio.timeout(JOURNAL_WRITE_TIMEOUT_SEC):
            inserted = await append_items(session_scope, items, epoch=epoch, pool=pool)
            return len(inserted)
    except Exception:
        logger.debug("could not persist turn to session_journal (%s)", session_scope, exc_info=True)
        return 0
