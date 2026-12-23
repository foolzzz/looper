"""Transactional PostgreSQL storage for per-Bot 4-tier operational memory & undo history."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from .connection import get_pool

TOMBSTONE_LRU_CAP = 256


class BotMemoryConflict(RuntimeError):
    """Raised on CAS mismatch (expected_version / expected_sha256) or concurrent burst barrier."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "cas_conflict",
        current_version: int | None = None,
        current_sha256: str | None = None,
        last_writer: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.current_version = current_version
        self.current_sha256 = current_sha256
        self.last_writer = last_writer


class BotMemoryNotFound(LookupError):
    """Raised when a requested Bot memory document or revision does not exist."""


@dataclass(frozen=True)
class DocWriteSpec:
    doc_key: str
    content: str
    expected_version: int | None = None
    expected_sha256: str | None = None
    tombstones: Sequence[Mapping[str, Any]] | None = None
    writers: Mapping[str, Any] | None = None
    guardrail_events: Sequence[Mapping[str, Any]] = ()
    source_session: str | None = None
    reason: str = ""


def sha256_text(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _parse_json_obj(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            return dict(parsed) if isinstance(parsed, dict) else {}
        except ValueError:
            return {}
    return {}


def _parse_json_list(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return list(raw)
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            return list(parsed) if isinstance(parsed, list) else []
        except ValueError:
            return []
    return []


def _format_ts(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    return str(value)


def _row_to_doc(row: Mapping[str, Any]) -> dict[str, Any]:
    content = str(row.get("content") or "")
    return {
        "bot_id": str(row["bot_id"]),
        "doc_key": str(row["doc_key"]),
        "content": content,
        "sha256": str(row["sha256"]),
        "version": int(row["version"]),
        "writers": _parse_json_obj(row.get("writers")),
        "tombstones": _parse_json_list(row.get("tombstones")),
        "last_write_at": _format_ts(row.get("last_write_at")),
        "updated_at": _format_ts(row.get("updated_at")),
        "chars": len(content),
        "line_count": len(content.splitlines()),
    }


def _row_to_history(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "bot_id": str(row["bot_id"]),
        "doc_key": str(row["doc_key"]),
        "version": int(row["version"]),
        "batch_id": str(row["batch_id"]) if row.get("batch_id") is not None else None,
        "prev_content": str(row.get("prev_content") or ""),
        "new_content": str(row.get("new_content") or ""),
        "prev_sha256": str(row.get("prev_sha256") or ""),
        "new_sha256": str(row["new_sha256"]),
        "actor": str(row.get("actor") or "system"),
        "source_session": str(row["source_session"]) if row.get("source_session") is not None else None,
        "reason": str(row.get("reason") or ""),
        "guardrail_events": _parse_json_list(row.get("guardrail_events")),
        "undone_at": _format_ts(row.get("undone_at")),
        "created_at": _format_ts(row.get("created_at")),
    }


async def _lock_doc(conn: Any, bot_id: str, doc_key: str) -> None:
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended('bot_memory:' || $1::text || ':' || $2::text, 0))",
        bot_id,
        doc_key,
    )


async def get_memory(bot_id: str, doc_key: str, *, pool: Any = None) -> dict[str, Any] | None:
    db = pool or get_pool()
    row = await db.fetchrow(
        "SELECT * FROM bot_memories WHERE bot_id = $1 AND doc_key = $2",
        bot_id,
        doc_key,
    )
    return _row_to_doc(row) if row is not None else None


async def list_memories(bot_id: str, *, pool: Any = None) -> list[dict[str, Any]]:
    db = pool or get_pool()
    rows = await db.fetch(
        "SELECT * FROM bot_memories WHERE bot_id = $1 ORDER BY doc_key ASC",
        bot_id,
    )
    return [_row_to_doc(r) for r in rows]


async def list_bot_ids(*, pool: Any = None) -> list[str]:
    db = pool or get_pool()
    rows = await db.fetch("SELECT DISTINCT bot_id FROM bot_memories ORDER BY bot_id ASC")
    return [str(r["bot_id"]) for r in rows]


async def list_history(
    bot_id: str,
    doc_key: str | None = None,
    *,
    limit: int = 50,
    pool: Any = None,
) -> list[dict[str, Any]]:
    db = pool or get_pool()
    clamped = max(1, min(int(limit), 200))
    if doc_key is not None:
        rows = await db.fetch(
            "SELECT * FROM bot_memory_history WHERE bot_id = $1 AND doc_key = $2 "
            "ORDER BY version DESC LIMIT $3",
            bot_id,
            doc_key,
            clamped,
        )
    else:
        rows = await db.fetch(
            "SELECT * FROM bot_memory_history WHERE bot_id = $1 "
            "ORDER BY created_at DESC, version DESC LIMIT $2",
            bot_id,
            clamped,
        )
    return [_row_to_history(r) for r in rows]


async def _write_locked(
    conn: Any,
    bot_id: str,
    spec: DocWriteSpec,
    *,
    actor: str,
    batch_id: str | None,
    now: datetime,
) -> dict[str, Any]:
    existing = await conn.fetchrow(
        "SELECT * FROM bot_memories WHERE bot_id = $1 AND doc_key = $2",
        bot_id,
        spec.doc_key,
    )
    current_version = int(existing["version"]) if existing is not None else 0
    current_sha = str(existing["sha256"]) if existing is not None else ""
    prev_content = str(existing["content"]) if existing is not None else ""
    existing_writers = _parse_json_obj(existing["writers"]) if existing is not None else {}
    existing_tombstones = _parse_json_list(existing["tombstones"]) if existing is not None else []

    if spec.expected_version is not None and spec.expected_version != current_version:
        raise BotMemoryConflict(
            f"{bot_id}/{spec.doc_key} version mismatch: expected v{spec.expected_version}, "
            f"current is v{current_version}",
            code="version_conflict",
            current_version=current_version,
            current_sha256=current_sha,
            last_writer=str(existing_writers.get("_last_session") or existing_writers.get("_last_actor") or ""),
        )
    if spec.expected_sha256 is not None and spec.expected_sha256 != current_sha:
        raise BotMemoryConflict(
            f"{bot_id}/{spec.doc_key} sha256 mismatch: expected {spec.expected_sha256[:12]}, "
            f"current is {current_sha[:12] or 'none'}",
            code="sha256_conflict",
            current_version=current_version,
            current_sha256=current_sha,
            last_writer=str(existing_writers.get("_last_session") or existing_writers.get("_last_actor") or ""),
        )

    max_hist = await conn.fetchval(
        "SELECT COALESCE(MAX(version), 0) FROM bot_memory_history WHERE bot_id = $1 AND doc_key = $2",
        bot_id,
        spec.doc_key,
    )
    next_version = max(current_version, int(max_hist or 0)) + 1
    new_sha = sha256_text(spec.content)

    writers = dict(spec.writers) if spec.writers is not None else dict(existing_writers)
    writers["_last_actor"] = actor
    if spec.source_session:
        writers["_last_session"] = spec.source_session
        writers[spec.source_session] = {
            "version": next_version,
            "updated_at": now.isoformat(),
            "actor": actor,
        }
    elif actor in {"operator", "mirror_sync", "tidy_up", "undo"}:
        writers["_last_session"] = f"actor:{actor}"

    tombstones = (
        list(spec.tombstones)[-TOMBSTONE_LRU_CAP:]
        if spec.tombstones is not None
        else existing_tombstones[-TOMBSTONE_LRU_CAP:]
    )

    row = await conn.fetchrow(
        """
        INSERT INTO bot_memories (
            bot_id, doc_key, content, sha256, version, writers, tombstones, last_write_at, updated_at
        )
        VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7::jsonb, $8, $8)
        ON CONFLICT (bot_id, doc_key) DO UPDATE SET
            content = EXCLUDED.content,
            sha256 = EXCLUDED.sha256,
            version = EXCLUDED.version,
            writers = EXCLUDED.writers,
            tombstones = EXCLUDED.tombstones,
            last_write_at = EXCLUDED.last_write_at,
            updated_at = EXCLUDED.updated_at
        RETURNING *
        """,
        bot_id,
        spec.doc_key,
        spec.content,
        new_sha,
        next_version,
        json.dumps(writers, ensure_ascii=False),
        json.dumps(tombstones, ensure_ascii=False),
        now,
    )
    await conn.execute(
        """
        INSERT INTO bot_memory_history (
            bot_id, doc_key, version, batch_id, prev_content, new_content,
            prev_sha256, new_sha256, actor, source_session, reason, guardrail_events, created_at
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12::jsonb, $13)
        """,
        bot_id,
        spec.doc_key,
        next_version,
        batch_id,
        prev_content,
        spec.content,
        current_sha,
        new_sha,
        actor,
        spec.source_session,
        (spec.reason or "")[:300],
        json.dumps(list(spec.guardrail_events), ensure_ascii=False),
        now,
    )
    return _row_to_doc(row)


async def put_memory_cas(
    bot_id: str,
    doc_key: str,
    content: str,
    *,
    actor: str = "operator",
    source_session: str | None = None,
    reason: str = "",
    expected_version: int | None = None,
    expected_sha256: str | None = None,
    tombstones: Sequence[Mapping[str, Any]] | None = None,
    writers: Mapping[str, Any] | None = None,
    guardrail_events: Sequence[Mapping[str, Any]] = (),
    batch_id: str | None = None,
    now: datetime | None = None,
    pool: Any = None,
) -> dict[str, Any]:
    db = pool or get_pool()
    ts = now or datetime.now(timezone.utc)
    spec = DocWriteSpec(
        doc_key=doc_key,
        content=content,
        expected_version=expected_version,
        expected_sha256=expected_sha256,
        tombstones=tombstones,
        writers=writers,
        guardrail_events=guardrail_events,
        source_session=source_session,
        reason=reason,
    )
    async with db.acquire() as conn, conn.transaction():
        await _lock_doc(conn, bot_id, doc_key)
        return await _write_locked(conn, bot_id, spec, actor=actor, batch_id=batch_id, now=ts)


async def apply_multi_doc_batch(
    bot_id: str,
    writes: Sequence[DocWriteSpec],
    *,
    batch_id: str,
    actor: str = "tidy_up",
    reason: str = "",
    now: datetime | None = None,
    pool: Any = None,
) -> list[dict[str, Any]]:
    """Atomically write multiple Bot memory docs in one transaction (archive/topics before MEMORY.md)."""
    if not writes:
        return []
    db = pool or get_pool()
    ts = now or datetime.now(timezone.utc)
    # Lock in deterministic doc_key order to eliminate deadlocks, then apply in caller order.
    lock_keys = sorted({spec.doc_key for spec in writes})
    async with db.acquire() as conn, conn.transaction():
        for key in lock_keys:
            await _lock_doc(conn, bot_id, key)
        results: list[dict[str, Any]] = []
        for spec in writes:
            merged_spec = DocWriteSpec(
                doc_key=spec.doc_key,
                content=spec.content,
                expected_version=spec.expected_version,
                expected_sha256=spec.expected_sha256,
                tombstones=spec.tombstones,
                writers=spec.writers,
                guardrail_events=spec.guardrail_events,
                source_session=spec.source_session,
                reason=spec.reason or reason,
            )
            results.append(await _write_locked(conn, bot_id, merged_spec, actor=actor, batch_id=batch_id, now=ts))
        return results


async def undo_memory(
    bot_id: str,
    *,
    doc_key: str | None = None,
    target_version: int | None = None,
    batch_id: str | None = None,
    actor: str = "operator",
    reason: str = "undo",
    now: datetime | None = None,
    pool: Any = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """Undo either a multi-doc batch_id (e.g. Tidy-up pass) or a single doc_key version."""
    if not batch_id and not doc_key:
        raise ValueError("specify batch_id or doc_key to undo")
    db = pool or get_pool()
    ts = now or datetime.now(timezone.utc)
    async with db.acquire() as conn, conn.transaction():
        if batch_id:
            hist_rows = await conn.fetch(
                "SELECT * FROM bot_memory_history WHERE bot_id = $1 AND batch_id = $2 "
                "AND undone_at IS NULL ORDER BY doc_key ASC, version DESC",
                bot_id,
                batch_id,
            )
            if not hist_rows:
                raise BotMemoryNotFound(f"no active history batch {batch_id!r} for bot {bot_id!r}")
            # Keep the earliest version per doc_key in the batch so prev_content restores pre-batch state.
            by_doc: dict[str, Mapping[str, Any]] = {}
            for r in hist_rows:
                key = str(r["doc_key"])
                if key not in by_doc or int(r["version"]) < int(by_doc[key]["version"]):
                    by_doc[key] = r
            for key in sorted(by_doc):
                await _lock_doc(conn, bot_id, key)
            restored: list[dict[str, Any]] = []
            for key in sorted(by_doc):
                h = by_doc[key]
                restored_doc = await _write_locked(
                    conn,
                    bot_id,
                    DocWriteSpec(
                        doc_key=key,
                        content=str(h["prev_content"] or ""),
                        reason=f"{reason} (batch {batch_id})"[:300],
                    ),
                    actor=actor,
                    batch_id=None,
                    now=ts,
                )
                restored.append(restored_doc)
            await conn.execute(
                "UPDATE bot_memory_history SET undone_at = $3 WHERE bot_id = $1 AND batch_id = $2 AND undone_at IS NULL",
                bot_id,
                batch_id,
                ts,
            )
            return restored, batch_id

        assert doc_key is not None
        await _lock_doc(conn, bot_id, doc_key)
        if target_version is not None:
            h = await conn.fetchrow(
                "SELECT * FROM bot_memory_history WHERE bot_id = $1 AND doc_key = $2 AND version = $3",
                bot_id,
                doc_key,
                int(target_version),
            )
            if h is None:
                raise BotMemoryNotFound(f"no revision v{target_version} for {bot_id}/{doc_key}")
            restore_content = str(h["new_content"] or "")
            undo_reason = f"{reason} (restore v{target_version})"
        else:
            h = await conn.fetchrow(
                "SELECT * FROM bot_memory_history WHERE bot_id = $1 AND doc_key = $2 "
                "AND undone_at IS NULL ORDER BY version DESC LIMIT 1",
                bot_id,
                doc_key,
            )
            if h is None:
                raise BotMemoryNotFound(f"no history entry to undo for {bot_id}/{doc_key}")
            restore_content = str(h["prev_content"] or "")
            undo_reason = f"{reason} (revert v{h['version']})"
            await conn.execute(
                "UPDATE bot_memory_history SET undone_at = $4 WHERE bot_id = $1 AND doc_key = $2 AND version = $3",
                bot_id,
                doc_key,
                int(h["version"]),
                ts,
            )
        restored_doc = await _write_locked(
            conn,
            bot_id,
            DocWriteSpec(
                doc_key=doc_key,
                content=restore_content,
                reason=undo_reason[:300],
            ),
            actor=actor,
            batch_id=None,
            now=ts,
        )
        return [restored_doc], None
