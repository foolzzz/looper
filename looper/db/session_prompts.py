"""Persistence for per-session system prompt and Turn-1 user prompt snapshots."""

from __future__ import annotations

import hashlib
import json
import uuid
import zlib
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

import asyncpg

from looper.agents.llmrec.capture import canonical, redact_secret_text

from .connection import get_pool

VALID_SESSION_KINDS = frozenset({"bot", "coordinator", "worker"})


def estimate_tokens(text: str) -> int:
    """Lightweight bilingual (CJK + Latin) token estimator with zero external dependencies."""
    if not text:
        return 0
    cjk = 0
    for ch in text:
        code = ord(ch)
        if (
            0x4E00 <= code <= 0x9FFF
            or 0x3400 <= code <= 0x4DBF
            or 0x3000 <= code <= 0x303F
            or 0xFF00 <= code <= 0xFFEF
        ):
            cjk += 1
    other = len(text) - cjk
    return max(1, int(round(cjk / 1.5 + other / 4.0)))


def sanitize_and_hash_text(raw_text: str) -> tuple[str, str, bytes]:
    """Scrub secrets before hashing and returning ``(sanitized_text, sha256_hex, canonical_utf8)``."""
    sanitized, _ = redact_secret_text(raw_text)
    encoded = canonical(sanitized)
    digest = hashlib.sha256(encoded).hexdigest()
    return sanitized, digest, encoded


def _decode_blob_text(codec: str, body_compressed: bytes) -> str:
    raw = zlib.decompress(body_compressed) if codec == "zlib" else bytes(body_compressed)
    decoded_utf8 = raw.decode("utf-8", errors="replace")
    try:
        parsed = json.loads(decoded_utf8)
    except ValueError:
        return decoded_utf8
    if isinstance(parsed, str):
        return parsed
    return json.dumps(parsed, ensure_ascii=False, indent=2)


def _iso(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value) if value is not None else None


def _parse_sections(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return []
    if not isinstance(raw, list):
        return []
    return [dict(item) for item in raw if isinstance(item, Mapping)]


def _row_to_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "snapshot_id": str(row["snapshot_id"]),
        "session_key": str(row["session_key"]),
        "session_kind": str(row["session_kind"]),
        "task_id": row["task_id"],
        "bot_id": row["bot_id"],
        "agent_id": row["agent_id"],
        "runtime_type": row["runtime_type"],
        "model": row["model"],
        "delivery_mode": str(row.get("delivery_mode") or "unknown"),
        "revision": int(row["revision"]),
        "system_prompt_blob_hash": row["system_prompt_blob_hash"],
        "system_prompt_char_count": int(row["system_prompt_char_count"] or 0),
        "system_prompt_est_tokens": int(row["system_prompt_est_tokens"] or 0),
        "system_prompt_sections": _parse_sections(row["system_prompt_sections_json"]),
        "first_user_prompt_blob_hash": row["first_user_prompt_blob_hash"],
        "first_user_prompt_char_count": int(row["first_user_prompt_char_count"] or 0),
        "first_user_prompt_est_tokens": int(row["first_user_prompt_est_tokens"] or 0),
        "created_at": _iso(row["created_at"]),
    }


async def _upsert_blobs(
    conn: asyncpg.Connection,
    blobs: dict[str, tuple[str, bytes]],
) -> None:
    if not blobs:
        return
    rows = []
    for content_hash, (kind, encoded_utf8) in blobs.items():
        compressed = zlib.compress(encoded_utf8, level=6)
        safe_kind = kind if kind in ("system", "tools", "message", "block") else "block"
        rows.append((
            content_hash,
            safe_kind,
            "zlib",
            compressed,
            len(encoded_utf8),
            len(compressed),
        ))
    await conn.executemany(
        """
        INSERT INTO llmrec_blobs
            (content_hash, kind, codec, body_compressed, raw_bytes, compressed_bytes, sanitized, ref_count)
        VALUES ($1, $2, $3, $4, $5, $6, TRUE, 1)
        ON CONFLICT (content_hash) DO UPDATE
            SET ref_count = llmrec_blobs.ref_count + 1,
                last_seen_at = now()
        """,
        rows,
    )


async def fetch_blob_texts(
    hashes: Sequence[str],
    *,
    conn: asyncpg.Connection | None = None,
    pool: asyncpg.Pool | None = None,
) -> dict[str, str]:
    unique = sorted({h for h in hashes if isinstance(h, str) and len(h) == 64})
    if not unique:
        return {}

    async def _run(c: asyncpg.Connection) -> dict[str, str]:
        rows = await c.fetch(
            "SELECT content_hash, codec, body_compressed FROM llmrec_blobs WHERE content_hash = ANY($1::text[])",
            unique,
        )
        return {
            str(r["content_hash"]): _decode_blob_text(str(r["codec"]), r["body_compressed"])
            for r in rows
        }

    if conn is not None:
        return await _run(conn)
    pool = pool or get_pool()
    async with pool.acquire() as acquired:
        return await _run(acquired)


async def fetch_blob_texts_with_missing(
    hashes: Sequence[str],
    *,
    conn: asyncpg.Connection | None = None,
    pool: asyncpg.Pool | None = None,
) -> tuple[dict[str, str], list[str]]:
    unique = sorted({h for h in hashes if isinstance(h, str) and len(h) == 64})
    if not unique:
        return {}, []
    found = await fetch_blob_texts(unique, conn=conn, pool=pool)
    missing = [h for h in unique if h not in found]
    return found, missing


async def record_snapshot(
    *,
    session_key: str,
    session_kind: str,
    task_id: str | None = None,
    bot_id: str | None = None,
    agent_id: str | None = None,
    runtime_type: str | None = None,
    model: str | None = None,
    delivery_mode: str = "unknown",
    system_prompt: str | None = None,
    system_prompt_sections: Sequence[Mapping[str, Any]] | None = None,
    first_user_prompt: str | None = None,
    turn_index: int | None = None,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any] | None:
    """Persist a deduplicated, secret-scrubbed prompt snapshot for ``session_key``.

    - Unchanged system prompts (when ``first_user_prompt`` is already stored or omitted) are a no-op.
    - If ``first_user_prompt`` arrives on Turn 1 after an initial system-prompt-only record, the latest
      revision is updated atomically in place.
    - Subsequent system-prompt revisions carry forward the session's ``first_user_prompt_*`` fields.
    """
    clean_key = (session_key or "").strip()
    if not clean_key:
        raise ValueError("session_key is required")
    kind = session_kind if session_kind in VALID_SESSION_KINDS else "bot"
    mode = (delivery_mode or "unknown").strip() or "unknown"

    sys_hash: str | None = None
    sys_chars = 0
    sys_tokens = 0
    sys_blobs: dict[str, tuple[str, bytes]] = {}
    section_entries: list[dict[str, Any]] = []

    if system_prompt is not None:
        sanitized_sys, sys_hash, sys_encoded = sanitize_and_hash_text(system_prompt)
        sys_chars = len(sanitized_sys)
        sys_tokens = estimate_tokens(sanitized_sys)
        sys_blobs[sys_hash] = ("system", sys_encoded)

    if system_prompt_sections:
        for item in system_prompt_sections:
            raw_sec = str(item.get("text") or "")
            if not raw_sec.strip():
                continue
            sec_sanitized, sec_hash, sec_encoded = sanitize_and_hash_text(raw_sec)
            sec_key = str(item.get("key") or "section").strip() or "section"
            sec_label = str(item.get("label") or sec_key).strip() or sec_key
            sys_blobs.setdefault(sec_hash, ("block", sec_encoded))
            section_entries.append({
                "key": sec_key,
                "label": sec_label,
                "char_count": len(sec_sanitized),
                "est_tokens": estimate_tokens(sec_sanitized),
                "blob_hash": sec_hash,
            })

    fup_hash: str | None = None
    fup_chars = 0
    fup_tokens = 0
    fup_blobs: dict[str, tuple[str, bytes]] = {}
    allow_fup = turn_index is None or int(turn_index) <= 1
    if allow_fup and first_user_prompt is not None and first_user_prompt.strip():
        sanitized_fup, fup_hash, fup_encoded = sanitize_and_hash_text(first_user_prompt)
        fup_chars = len(sanitized_fup)
        fup_tokens = estimate_tokens(sanitized_fup)
        fup_blobs[fup_hash] = ("message", fup_encoded)

    if sys_hash is None and fup_hash is None:
        return None

    pool = pool or get_pool()
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", clean_key)
        latest = await conn.fetchrow(
            """
            SELECT * FROM session_prompt_snapshots
            WHERE session_key = $1
            ORDER BY revision DESC
            LIMIT 1
            """,
            clean_key,
        )

        if latest is not None:
            latest_sys_hash = latest["system_prompt_blob_hash"]
            latest_fup_hash = latest["first_user_prompt_blob_hash"]
            latest_delivery = str(latest["delivery_mode"] or "unknown")
            latest_runtime = latest["runtime_type"]
            latest_model = latest["model"]
            runtime_changed = runtime_type is not None and runtime_type != latest_runtime
            model_changed = model is not None and model != latest_model
            delivery_upgraded = latest_delivery == "unknown" and mode != "unknown"
            sys_content_same = (
                sys_hash is None
                or (
                    sys_hash == latest_sys_hash
                    and (mode == "unknown" or mode == latest_delivery or delivery_upgraded)
                )
            )
            sys_unchanged = sys_content_same and not runtime_changed and not model_changed

            # Case 1: system prompt, runtime, model, and delivery unchanged and first_user_prompt already recorded
            if sys_unchanged and not delivery_upgraded and (latest_fup_hash is not None or fup_hash is None):
                return _row_to_dict(latest)

            # Case 2: system prompt/runtime/model unchanged and either first_user_prompt arrived or delivery_mode
            # resolved from unknown -> atomic in-place fill
            if sys_unchanged and (delivery_upgraded or (latest_fup_hash is None and fup_hash is not None)):
                if latest_fup_hash is None and fup_hash is not None:
                    await _upsert_blobs(conn, fup_blobs)
                    updated = await conn.fetchrow(
                        """
                        UPDATE session_prompt_snapshots
                        SET first_user_prompt_blob_hash = $2,
                            first_user_prompt_char_count = $3,
                            first_user_prompt_est_tokens = $4,
                            runtime_type = COALESCE($5, runtime_type),
                            model = COALESCE($6, model),
                            delivery_mode = CASE WHEN $7 <> 'unknown' THEN $7 ELSE delivery_mode END
                        WHERE snapshot_id = $1
                        RETURNING *
                        """,
                        latest["snapshot_id"],
                        fup_hash,
                        fup_chars,
                        fup_tokens,
                        runtime_type,
                        model,
                        mode,
                    )
                else:
                    updated = await conn.fetchrow(
                        """
                        UPDATE session_prompt_snapshots
                        SET delivery_mode = $2,
                            runtime_type = COALESCE($3, runtime_type),
                            model = COALESCE($4, model)
                        WHERE snapshot_id = $1
                        RETURNING *
                        """,
                        latest["snapshot_id"],
                        mode,
                        runtime_type,
                        model,
                    )
                return _row_to_dict(updated)

            # Case 3: new system prompt, model, or runtime revision -> carry forward existing first_user_prompt
            next_revision = int(latest["revision"]) + 1
            if sys_hash is None:
                sys_hash = latest_sys_hash
                sys_chars = int(latest["system_prompt_char_count"] or 0)
                sys_tokens = int(latest["system_prompt_est_tokens"] or 0)
                if not section_entries:
                    section_entries = _parse_sections(latest.get("system_prompt_sections_json"))
            if mode == "unknown" and latest_delivery != "unknown":
                mode = latest_delivery
            if latest_fup_hash is not None:
                eff_fup_hash = latest_fup_hash
                eff_fup_chars = int(latest["first_user_prompt_char_count"] or 0)
                eff_fup_tokens = int(latest["first_user_prompt_est_tokens"] or 0)
                blobs_to_write = dict(sys_blobs)
            else:
                eff_fup_hash = fup_hash
                eff_fup_chars = fup_chars
                eff_fup_tokens = fup_tokens
                blobs_to_write = {**sys_blobs, **fup_blobs}

            eff_task_id = task_id if task_id is not None else latest["task_id"]
            eff_bot_id = bot_id if bot_id is not None else latest["bot_id"]
            eff_agent_id = agent_id if agent_id is not None else latest["agent_id"]
            eff_runtime = runtime_type if runtime_type is not None else latest["runtime_type"]
            eff_model = model if model is not None else latest["model"]
        else:
            next_revision = 1
            eff_fup_hash = fup_hash
            eff_fup_chars = fup_chars
            eff_fup_tokens = fup_tokens
            eff_task_id = task_id
            eff_bot_id = bot_id
            eff_agent_id = agent_id
            eff_runtime = runtime_type
            eff_model = model
            blobs_to_write = {**sys_blobs, **fup_blobs}

        await _upsert_blobs(conn, blobs_to_write)
        snapshot_id = f"sps-{uuid.uuid4().hex[:16]}"
        inserted = await conn.fetchrow(
            """
            INSERT INTO session_prompt_snapshots (
                snapshot_id, session_key, session_kind, task_id, bot_id, agent_id,
                runtime_type, model, delivery_mode, revision,
                system_prompt_blob_hash, system_prompt_char_count, system_prompt_est_tokens,
                system_prompt_sections_json,
                first_user_prompt_blob_hash, first_user_prompt_char_count, first_user_prompt_est_tokens
            )
            VALUES (
                $1, $2, $3, $4, $5, $6,
                $7, $8, $9, $10,
                $11, $12, $13,
                $14::jsonb,
                $15, $16, $17
            )
            RETURNING *
            """,
            snapshot_id,
            clean_key,
            kind,
            eff_task_id,
            eff_bot_id,
            eff_agent_id,
            eff_runtime,
            eff_model,
            mode,
            next_revision,
            sys_hash,
            sys_chars,
            sys_tokens,
            json.dumps(section_entries, ensure_ascii=False),
            eff_fup_hash,
            eff_fup_chars,
            eff_fup_tokens,
        )
        return _row_to_dict(inserted)


async def list_revisions(
    session_key: str,
    *,
    pool: asyncpg.Pool | None = None,
) -> list[dict[str, Any]]:
    pool = pool or get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT snapshot_id, session_key, session_kind, task_id, bot_id, agent_id,
                   runtime_type, model, delivery_mode, revision,
                   system_prompt_blob_hash, system_prompt_char_count, system_prompt_est_tokens,
                   system_prompt_sections_json,
                   first_user_prompt_blob_hash, first_user_prompt_char_count, first_user_prompt_est_tokens,
                   created_at
            FROM session_prompt_snapshots
            WHERE session_key = $1
            ORDER BY revision ASC
            """,
            session_key,
        )
    return [_row_to_dict(r) for r in rows]


async def get_snapshot(
    session_key: str,
    *,
    revision: int | None = None,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any] | None:
    pool = pool or get_pool()
    async with pool.acquire() as conn:
        if revision is not None:
            row = await conn.fetchrow(
                "SELECT * FROM session_prompt_snapshots WHERE session_key = $1 AND revision = $2",
                session_key,
                int(revision),
            )
        else:
            row = await conn.fetchrow(
                """
                SELECT * FROM session_prompt_snapshots
                WHERE session_key = $1
                ORDER BY revision DESC
                LIMIT 1
                """,
                session_key,
            )
    return _row_to_dict(row) if row is not None else None


async def list_sessions_for_scope(
    *,
    task_id: str | None = None,
    bot_id: str | None = None,
    limit: int = 50,
    pool: asyncpg.Pool | None = None,
) -> list[dict[str, Any]]:
    """Return latest snapshot metadata per distinct ``session_key`` for a task or bot.

    Selects the latest revision per session first, then orders by kind priority, recency,
    revision, and stable key before applying ``limit`` so newer sessions are never truncated
    by alphabetical key order.
    """
    pool = pool or get_pool()
    bounded = max(1, min(int(limit), 200))
    order_clause = """
        ORDER BY
            CASE session_kind
                WHEN 'coordinator' THEN 0
                WHEN 'bot' THEN 1
                WHEN 'worker' THEN 2
                ELSE 9
            END ASC,
            created_at DESC,
            revision DESC,
            session_key ASC
        LIMIT $%d
    """
    async with pool.acquire() as conn:
        if task_id is not None:
            rows = await conn.fetch(
                f"""
                SELECT * FROM (
                    SELECT DISTINCT ON (session_key) *
                    FROM session_prompt_snapshots
                    WHERE task_id = $1
                    ORDER BY session_key, revision DESC
                ) AS latest
                {order_clause % 2}
                """,
                task_id,
                bounded,
            )
        elif bot_id is not None:
            rows = await conn.fetch(
                f"""
                SELECT * FROM (
                    SELECT DISTINCT ON (session_key) *
                    FROM session_prompt_snapshots
                    WHERE bot_id = $1
                    ORDER BY session_key, revision DESC
                ) AS latest
                {order_clause % 2}
                """,
                bot_id,
                bounded,
            )
        else:
            rows = await conn.fetch(
                f"""
                SELECT * FROM (
                    SELECT DISTINCT ON (session_key) *
                    FROM session_prompt_snapshots
                    ORDER BY session_key, revision DESC
                ) AS latest
                {order_clause % 1}
                """,
                bounded,
            )
    return [_row_to_dict(r) for r in rows]


async def llmrec_summary(
    *,
    task_id: str | None = None,
    agent_id: str | None = None,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any]:
    """Count matching ``llm_requests`` rows and return latest request ID if any exist."""
    pool = pool or get_pool()
    try:
        async with pool.acquire() as conn:
            if task_id is not None and agent_id is not None:
                row = await conn.fetchrow(
                    """
                    SELECT COUNT(*)::int AS cnt, MAX(id)::bigint AS latest_id
                    FROM llm_requests
                    WHERE task_id = $1 AND agent_id = $2
                    """,
                    task_id,
                    agent_id,
                )
            elif agent_id is not None:
                row = await conn.fetchrow(
                    """
                    SELECT COUNT(*)::int AS cnt, MAX(id)::bigint AS latest_id
                    FROM llm_requests
                    WHERE agent_id = $1
                    """,
                    agent_id,
                )
            elif task_id is not None:
                row = await conn.fetchrow(
                    """
                    SELECT COUNT(*)::int AS cnt, MAX(id)::bigint AS latest_id
                    FROM llm_requests
                    WHERE task_id = $1
                    """,
                    task_id,
                )
            else:
                return {"request_count": 0, "task_id": None, "latest_request_id": None}
            return {
                "request_count": int(row["cnt"] or 0) if row else 0,
                "task_id": task_id,
                "latest_request_id": int(row["latest_id"]) if row and row["latest_id"] is not None else None,
            }
    except Exception:
        return {"request_count": 0, "task_id": task_id, "latest_request_id": None}
