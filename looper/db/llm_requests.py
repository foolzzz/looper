"""Recorded model exchanges, with request parts deduplicated within each route."""

from __future__ import annotations

import json
import logging
from copy import copy
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit
import zlib

import asyncpg

from .connection import get_pool

if TYPE_CHECKING:
    from looper.agents.llmrec.capture import Capture

logger = logging.getLogger(__name__)


async def stored_bytes(conn) -> int:
    """Physical table, TOAST and index space, including reusable/dead pages."""
    return int(await conn.fetchval("""
        SELECT pg_total_relation_size('llm_requests') + pg_total_relation_size('llm_request_parts')
             + pg_total_relation_size('llm_request_routes')
    """))


async def logical_bytes(conn) -> int:
    """Recorded content bytes, counting shared parts once and excluding reusable pages."""
    return int(await conn.fetchval("""
        SELECT (SELECT COALESCE(sum(stored_bytes), 0) FROM llm_requests)
             + (SELECT COALESCE(sum(stored_bytes), 0) FROM llm_request_parts)
    """))


async def fill_missing_stored_bytes(conn, batch: int = 2000) -> int:
    """Measure rows inserted by a proxy predating the stored byte counters."""
    count = 0
    for table in ("llm_requests", "llm_request_parts"):
        # Retry busy rows next pass rather than invert the writer/GC row lock order.
        result = await conn.execute(f"""
            UPDATE {table} AS row SET stored_bytes = octet_length(row::text)
            WHERE ctid IN (
                SELECT ctid FROM {table} WHERE stored_bytes = 0
                LIMIT $1 FOR UPDATE SKIP LOCKED
            )
        """, min(batch, 2000))
        count += int(result.split()[-1])
    return count


async def count_requests(conn, *, task_id: str | None = None, agent_id: str | None = None) -> int:
    if task_id is not None:
        return await conn.fetchval("SELECT count(*) FROM llm_requests WHERE task_id = $1", task_id)
    if agent_id is not None:
        return await conn.fetchval("""SELECT count(*) FROM llm_requests request
            JOIN llm_request_routes route ON route.id = request.route_id WHERE route.agent_id = $1""", agent_id)
    return await conn.fetchval("SELECT count(*) FROM llm_requests")


async def _prune_unused_parts(conn, route_ids: list[str]) -> None:
    if not route_ids:
        return
    # Writers upsert the route before inserting its parts and requests. Hold the same row lock,
    # then take a fresh READ COMMITTED snapshot so GC cannot remove an in-flight capture's parts.
    await conn.fetch("SELECT id FROM llm_request_routes WHERE id = ANY($1::text[]) ORDER BY id FOR UPDATE",
                     route_ids)
    await conn.execute("""
        DELETE FROM llm_request_parts part WHERE part.route_id = ANY($1::text[])
        AND NOT EXISTS (
            SELECT 1 FROM llm_requests request,
                LATERAL jsonb_path_query(request.request_body, '$.**."$llmrec_part"') reference
            WHERE request.route_id = part.route_id AND reference #>> '{}' = part.sha256
        )
    """, route_ids)


async def _lock_request_routes(conn, rows) -> list[int]:
    # Keep the writer's route -> request -> parts lock order, including idempotent retries.
    await conn.fetch("SELECT id FROM llm_request_routes WHERE id = ANY($1::text[]) ORDER BY id FOR UPDATE",
                     sorted({row["route_id"] for row in rows}))
    return [row["id"] for row in rows]


def _extract_blob_hashes(skeleton: Any) -> list[str]:
    hashes: list[str] = []
    pending = [skeleton]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            if set(value) == {"$llmrec_blob"} and isinstance(value["$llmrec_blob"], str):
                hashes.append(value["$llmrec_blob"])
            else:
                pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    return hashes


async def _decrement_blob_refs(conn, deleted_bodies: list[Any]) -> None:
    counts: dict[str, int] = {}
    for body in deleted_bodies:
        if isinstance(body, str):
            try:
                body = json.loads(body)
            except ValueError:
                continue
        for h in _extract_blob_hashes(body):
            counts[h] = counts.get(h, 0) + 1
    if not counts:
        return
    hashes = list(counts.keys())
    deltas = [counts[h] for h in hashes]
    await conn.execute("""
        UPDATE llmrec_blobs AS blob
        SET ref_count = GREATEST(blob.ref_count - d.delta, 0),
            last_seen_at = CASE WHEN blob.ref_count - d.delta <= 0 THEN now() ELSE blob.last_seen_at END
        FROM unnest($1::text[], $2::int[]) AS d(content_hash, delta)
        WHERE blob.content_hash = d.content_hash
    """, hashes, deltas)


_SNAPSHOT_BLOB_REFS_CTE = """
    WITH snapshot_refs AS (
        SELECT blob_hash, count(*)::int AS ref_count
        FROM (
            SELECT system_prompt_blob_hash AS blob_hash
            FROM session_prompt_snapshots
            WHERE system_prompt_blob_hash IS NOT NULL
            UNION ALL
            SELECT first_user_prompt_blob_hash AS blob_hash
            FROM session_prompt_snapshots
            WHERE first_user_prompt_blob_hash IS NOT NULL
            UNION ALL
            SELECT elem->>'blob_hash' AS blob_hash
            FROM session_prompt_snapshots,
                 LATERAL jsonb_array_elements(
                     CASE
                         WHEN jsonb_typeof(system_prompt_sections_json) = 'array'
                         THEN system_prompt_sections_json
                         ELSE '[]'::jsonb
                     END
                 ) AS elem
            WHERE elem ? 'blob_hash' AND NULLIF(elem->>'blob_hash', '') IS NOT NULL
        ) AS all_refs
        GROUP BY blob_hash
    )
"""


async def gc_unreferenced_blobs(conn, *, grace_minutes: int = 10, batch: int = 500) -> int:
    """Safely delete unreferenced llmrec_blobs past the grace window using FOR UPDATE SKIP LOCKED."""
    has_snapshots = bool(await conn.fetchval("SELECT to_regclass('session_prompt_snapshots') IS NOT NULL"))
    if has_snapshots:
        rows = await conn.fetch(f"""
            {_SNAPSHOT_BLOB_REFS_CTE}
            DELETE FROM llmrec_blobs
            WHERE content_hash IN (
                SELECT blob.content_hash FROM llmrec_blobs AS blob
                WHERE blob.ref_count = 0
                  AND blob.last_seen_at < now() - make_interval(mins => $1)
                  AND NOT EXISTS (
                      SELECT 1 FROM snapshot_refs ref WHERE ref.blob_hash = blob.content_hash
                  )
                ORDER BY blob.last_seen_at ASC
                LIMIT $2
                FOR UPDATE OF blob SKIP LOCKED
            )
            RETURNING content_hash
        """, max(0, int(grace_minutes)), max(1, min(int(batch), 2000)))
        return len(rows)
    rows = await conn.fetch("""
        DELETE FROM llmrec_blobs
        WHERE content_hash IN (
            SELECT content_hash FROM llmrec_blobs
            WHERE ref_count = 0
              AND last_seen_at < now() - make_interval(mins => $1)
            ORDER BY last_seen_at ASC
            LIMIT $2
            FOR UPDATE SKIP LOCKED
        )
        RETURNING content_hash
    """, max(0, int(grace_minutes)), max(1, min(int(batch), 2000)))
    return len(rows)


async def blob_dedup_stats(conn, *, task_id: str | None = None) -> dict[str, Any]:
    """Return cross-route blob deduplication and compression statistics."""
    if task_id is not None:
        rows = await conn.fetch(
            "SELECT request_body FROM llm_requests WHERE task_id = $1 AND request_body IS NOT NULL",
            task_id,
        )
        ref_counts: dict[str, int] = {}
        for row in rows:
            body = row["request_body"]
            if isinstance(body, str):
                try:
                    body = json.loads(body)
                except ValueError:
                    continue
            for h in _extract_blob_hashes(body):
                ref_counts[h] = ref_counts.get(h, 0) + 1
        if not ref_counts:
            return {"logical_bytes": 0, "compressed_bytes": 0, "saving_ratio": 0.0, "blob_count": 0}
        blobs = await conn.fetch(
            "SELECT content_hash, raw_bytes, compressed_bytes FROM llmrec_blobs WHERE content_hash = ANY($1::text[])",
            list(ref_counts.keys()),
        )
        logical = sum(int(b["raw_bytes"]) * ref_counts.get(b["content_hash"], 1) for b in blobs)
        compressed = sum(int(b["compressed_bytes"]) for b in blobs)
        ratio = round(1.0 - (compressed / logical), 4) if logical > 0 else 0.0
        return {
            "logical_bytes": logical,
            "compressed_bytes": compressed,
            "saving_ratio": max(0.0, ratio),
            "blob_count": len(blobs),
        }
    row = await conn.fetchrow("""
        SELECT COALESCE(SUM(raw_bytes::bigint * GREATEST(ref_count, 1)), 0) AS logical_bytes,
               COALESCE(SUM(compressed_bytes::bigint), 0) AS compressed_bytes,
               COUNT(*)::int AS blob_count
        FROM llmrec_blobs
    """)
    logical = int(row["logical_bytes"] or 0) if row else 0
    compressed = int(row["compressed_bytes"] or 0) if row else 0
    ratio = round(1.0 - (compressed / logical), 4) if logical > 0 else 0.0
    return {
        "logical_bytes": logical,
        "compressed_bytes": compressed,
        "saving_ratio": max(0.0, ratio),
        "blob_count": int(row["blob_count"] or 0) if row else 0,
    }


async def prune_older(conn, before: datetime, batch: int = 2000) -> int:
    candidates = await conn.fetch("SELECT id, route_id FROM llm_requests WHERE started_at < $1 ORDER BY id LIMIT $2",
                                  before, batch)
    ids = await _lock_request_routes(conn, candidates)
    rows = await conn.fetch(
        "DELETE FROM llm_requests WHERE id = ANY($1::bigint[]) RETURNING route_id, request_body", ids
    )
    await _prune_unused_parts(conn, sorted({row["route_id"] for row in rows}))
    await _decrement_blob_refs(conn, [row["request_body"] for row in rows if row["request_body"] is not None])
    return len(rows)


async def prune_oldest(conn, batch: int = 2000, *, byte_budget: int | None = None) -> int:
    # Charge each part to its last referencing request: newer requests keep shared parts.
    # Bound the window before summing so each statement considers at most 2000 candidates.
    candidates = await conn.fetch("""
        WITH oldest AS MATERIALIZED (
            SELECT id, route_id, stored_bytes FROM llm_requests ORDER BY id LIMIT $1
        ), refs AS (
            SELECT request.id, request.route_id, reference #>> '{}' AS sha256
            FROM llm_requests request,
                LATERAL jsonb_path_query(request.request_body, '$.**."$llmrec_part"') reference
            WHERE request.route_id IN (SELECT route_id FROM oldest)
        ), part_owners AS (
            SELECT part.route_id, part.sha256, part.stored_bytes,
                COALESCE(max(refs.id), (SELECT min(id) FROM oldest WHERE route_id = part.route_id)) AS last_id
            FROM llm_request_parts part LEFT JOIN refs
                ON refs.route_id = part.route_id AND refs.sha256 = part.sha256
            WHERE part.route_id IN (SELECT route_id FROM oldest)
            GROUP BY part.route_id, part.sha256, part.stored_bytes
        ), sized AS (
            SELECT oldest.*, stored_bytes + (SELECT COALESCE(sum(part.stored_bytes), 0)
                FROM part_owners part WHERE part.last_id = oldest.id) AS evicted_bytes
            FROM oldest
        ), budgeted AS (
            SELECT *, sum(evicted_bytes) OVER (ORDER BY id) AS cumulative_bytes FROM sized
        )
        SELECT id, route_id FROM budgeted
        WHERE $2::bigint IS NULL OR cumulative_bytes - evicted_bytes < $2 ORDER BY id
        """, min(batch, 2000), byte_budget)
    ids = await _lock_request_routes(conn, candidates)
    rows = await conn.fetch(
        "DELETE FROM llm_requests WHERE id = ANY($1::bigint[]) RETURNING route_id, request_body", ids
    )
    await _prune_unused_parts(conn, sorted({row["route_id"] for row in rows}))
    await _decrement_blob_refs(conn, [row["request_body"] for row in rows if row["request_body"] is not None])
    return len(rows)


async def prune_empty_routes(conn, batch: int = 500, *, grace: bool = True) -> int:
    # Lock before checking emptiness in the DELETE's fresh snapshot. A writer may have held
    # the route lock when candidates were read; its committed first request must survive.
    routes = await conn.fetch("""SELECT id FROM llm_request_routes route
        WHERE NOT EXISTS (SELECT 1 FROM llm_requests WHERE route_id = route.id)
        AND (NOT $2::boolean OR last_request_at < now() - interval '10 minutes')
        ORDER BY id LIMIT $1 FOR UPDATE OF route""", batch, grace)
    result = await conn.execute("""DELETE FROM llm_request_routes route WHERE id = ANY($1::text[])
        AND NOT EXISTS (SELECT 1 FROM llm_requests WHERE route_id = route.id)""",
        [row["id"] for row in routes])
    return int(result.split()[-1])


async def purge(conn, *, task_id: str | None = None, agent_id: str | None = None,
                everything: bool = False) -> dict[str, int]:
    """Remove exactly one scope in the caller's transaction; future captures can recreate it."""
    if sum((task_id is not None, agent_id is not None, everything)) != 1:
        raise ValueError("provide exactly one of task_id, agent_id or all: true")
    if everything:
        # Serialize with writers before counting so the reported impact equals what is removed.
        await conn.execute("LOCK TABLE llm_request_routes, llm_request_parts, llm_requests IN ACCESS EXCLUSIVE MODE")
        requests = await count_requests(conn)
        routes = await conn.fetchval("SELECT count(*) FROM llm_request_routes")
        await conn.execute("TRUNCATE llm_request_parts, llm_requests, llm_request_routes")
        if await conn.fetchval("SELECT to_regclass('llmrec_blobs') IS NOT NULL"):
            if await conn.fetchval("SELECT to_regclass('session_prompt_snapshots') IS NOT NULL"):
                # Serialize against concurrent session_prompt_snapshots writes without inverting their
                # (session_prompt_snapshots SELECT -> llmrec_blobs INSERT -> session_prompt_snapshots write) order.
                await conn.execute("LOCK TABLE llmrec_blobs IN EXCLUSIVE MODE")
                await conn.execute(f"""
                    {_SNAPSHOT_BLOB_REFS_CTE},
                    deleted AS (
                        DELETE FROM llmrec_blobs AS blob
                        WHERE NOT EXISTS (
                            SELECT 1 FROM snapshot_refs ref WHERE ref.blob_hash = blob.content_hash
                        )
                    )
                    UPDATE llmrec_blobs AS blob
                    SET ref_count = ref.ref_count
                    FROM snapshot_refs ref
                    WHERE blob.content_hash = ref.blob_hash
                      AND blob.ref_count <> ref.ref_count
                """)
            else:
                await conn.execute("TRUNCATE llmrec_blobs")
        return {"requests": requests, "routes": routes}
    if agent_id is not None:
        candidates = await conn.fetch("""SELECT request.id, request.route_id FROM llm_requests request
            JOIN llm_request_routes route ON route.id = request.route_id WHERE route.agent_id = $1""", agent_id)
    else:
        candidates = await conn.fetch("SELECT id, route_id FROM llm_requests WHERE task_id = $1", task_id)
    ids = await _lock_request_routes(conn, candidates)
    rows = await conn.fetch(
        "DELETE FROM llm_requests WHERE id = ANY($1::bigint[]) RETURNING route_id, request_body", ids
    )
    affected = sorted({row["route_id"] for row in rows})
    await _prune_unused_parts(conn, affected)
    await _decrement_blob_refs(conn, [row["request_body"] for row in rows if row["request_body"] is not None])
    result = await conn.execute("""DELETE FROM llm_request_routes route WHERE id = ANY($1::text[])
        AND NOT EXISTS (SELECT 1 FROM llm_requests WHERE route_id = route.id)""", affected)
    requests, routes = len(rows), int(result.split()[-1])
    return {"requests": requests, "routes": routes}


_COLUMNS = (
    "route_id", "proxy_instance", "proxy_seq", "record_id", "after_record_id", "agent_id", "task_id",
    "started_at", "method", "path", "kind", "model", "stream", "status", "outcome", "error", "ttfb_ms",
    "duration_ms", "request_headers", "response_headers", "request_body", "request_bytes", "request_sha256",
    "response_body", "response_raw", "response_bytes", "input_tokens", "output_tokens", "cache_read_tokens",
    "cache_write_tokens", "usage", "translation", "record_gap", "body_sanitized", "stored_bytes",
)
_JSON_COLUMNS = {"request_headers", "response_headers", "request_body", "response_body", "usage",
                 "route", "previous_body", "translation"}
_LIST_COLUMNS = ", ".join(["id", *(c for c in _COLUMNS if c not in {"request_body", "response_body", "response_raw", "stored_bytes"})])


def _sanitize(value: Any, capture: Capture) -> Any:
    if isinstance(value, str):
        if "\0" in value:
            capture.body_sanitized = True
            return value.replace("\0", "\\u0000")
    elif isinstance(value, list):
        return [_sanitize(item, capture) for item in value]
    elif isinstance(value, dict):
        return {key: _sanitize(item, capture) for key, item in value.items()}
    return value


def _json(value: Any, capture: Capture | None = None) -> str | None:
    if capture is not None:
        value = _sanitize(value, capture)
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")) if value is not None else None


def _time(value: datetime | str) -> datetime:
    return datetime.fromisoformat(value) if isinstance(value, str) else value


def _row(row: asyncpg.Record) -> dict[str, Any]:
    result = dict(row)
    for internal in ("stored_bytes", "search_tsv", "system_blob_hash", "tool_names", "has_error", "cache_miss"):
        result.pop(internal, None)
    for name, value in result.items():
        if isinstance(value, datetime):
            result[name] = value.isoformat()
        elif name in _JSON_COLUMNS and isinstance(value, str):
            result[name] = json.loads(value)
    return result


def _extract_text_chunks(value: Any, *, max_chars: int = 4096) -> str:
    """Extract human-readable text snippets from structured message/system payloads."""
    chunks: list[str] = []
    total = 0

    def walk(node: Any) -> None:
        nonlocal total
        if total >= max_chars:
            return
        if isinstance(node, str):
            take = node[: max_chars - total]
            if take:
                chunks.append(take)
                total += len(take)
        elif isinstance(node, list):
            for item in node:
                if total >= max_chars:
                    break
                walk(item)
        elif isinstance(node, dict):
            for key in ("text", "content", "thinking", "name", "message", "error"):
                if key in node and total < max_chars:
                    walk(node[key])

    walk(value)
    return " ".join(chunks)


def _extract_tool_names(capture: Capture, resolved_parts: dict[str, Any]) -> list[str]:
    names: set[str] = set()
    skeleton = getattr(capture, "skeleton", None)
    if isinstance(skeleton, dict):
        tools_ref = skeleton.get("tools")
        tools_val = tools_ref
        if isinstance(tools_ref, dict):
            if set(tools_ref) == {"$llmrec_blob"}:
                tools_val = resolved_parts.get(tools_ref["$llmrec_blob"])
            elif set(tools_ref) == {"$llmrec_part"}:
                tools_val = resolved_parts.get(tools_ref["$llmrec_part"])
        if isinstance(tools_val, list):
            for tool in tools_val:
                if isinstance(tool, dict):
                    name = tool.get("name")
                    if not name and isinstance(tool.get("function"), dict):
                        name = tool["function"].get("name")
                    if isinstance(name, str) and name.strip():
                        names.add(name.strip()[:128])
    response = getattr(capture, "response_body", None)
    if isinstance(response, dict):
        content = response.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    name = block.get("name")
                    if isinstance(name, str) and name.strip():
                        names.add(name.strip()[:128])
        choices = response.get("choices")
        if isinstance(choices, list):
            for choice in choices:
                msg = choice.get("message") if isinstance(choice, dict) else None
                tool_calls = msg.get("tool_calls") if isinstance(msg, dict) else None
                if isinstance(tool_calls, list):
                    for tc in tool_calls:
                        fn = tc.get("function") if isinstance(tc, dict) else None
                        name = fn.get("name") if isinstance(fn, dict) else None
                        if isinstance(name, str) and name.strip():
                            names.add(name.strip()[:128])
    return sorted(names)


def _compute_index_fields(capture: Capture) -> tuple[str | None, list[str], bool, bool, str]:
    """Derive Migration 2970 index fields strictly from sanitized content."""
    from looper.agents.llmrec.capture import redact_secret_text, sanitize_payload

    blobs: dict[str, tuple[str, Any]] = getattr(capture, "blobs", None) or {}
    parts: dict[str, Any] = getattr(capture, "parts", None) or {}
    resolved: dict[str, Any] = {}
    for sha, (_kind, val) in blobs.items():
        resolved[sha] = val
    for sha, val in parts.items():
        if sha not in resolved:
            sanitized_val, _ = sanitize_payload(val)
            resolved[sha] = sanitized_val

    system_blob_hash = getattr(capture, "system_blob_hash", None)
    tool_names = _extract_tool_names(capture, resolved)
    status = getattr(capture, "status", None)
    outcome = getattr(capture, "outcome", "completed")
    error_text = getattr(capture, "error", None)
    has_error = bool(
        outcome != "completed"
        or (isinstance(error_text, str) and error_text.strip())
        or (isinstance(status, int) and status >= 400)
    )

    cache_read = getattr(capture, "cache_read_tokens", None)
    cache_write = getattr(capture, "cache_write_tokens", None)
    input_tokens = getattr(capture, "input_tokens", None)
    cache_miss = bool(
        (cache_read is not None and cache_read == 0 and (cache_write or 0) > 0)
        or (cache_read == 0 and (input_tokens or 0) > 0 and (cache_write or 0) > 0)
    )

    summary_parts: list[str] = []
    model = getattr(capture, "model", None)
    if isinstance(model, str) and model:
        summary_parts.append(model)
    if isinstance(error_text, str) and error_text:
        clean_err, _ = redact_secret_text(error_text[:1024])
        summary_parts.append(clean_err)
    if tool_names:
        summary_parts.append(" ".join(tool_names))

    skeleton = getattr(capture, "skeleton", None)
    if isinstance(skeleton, dict):
        for sys_key in ("system", "instructions"):
            if sys_key in skeleton:
                ref = skeleton[sys_key]
                val = ref
                if isinstance(ref, dict):
                    val = resolved.get(ref.get("$llmrec_blob") or ref.get("$llmrec_part") or "", ref)
                sys_text = _extract_text_chunks(val, max_chars=4096)
                if sys_text:
                    clean_sys, _ = redact_secret_text(sys_text)
                    summary_parts.append(clean_sys)
        for msg_key in ("messages", "input"):
            msgs = skeleton.get(msg_key)
            if isinstance(msgs, list) and msgs:
                sample = [msgs[0]] if len(msgs) == 1 else [msgs[0], msgs[-1]]
                for item in sample:
                    val = item
                    if isinstance(item, dict):
                        if set(item) == {"$llmrec_blob"}:
                            val = resolved.get(item["$llmrec_blob"], item)
                        elif set(item) == {"$llmrec_part"}:
                            val = resolved.get(item["$llmrec_part"], item)
                    msg_text = _extract_text_chunks(val, max_chars=2048)
                    if msg_text:
                        clean_msg, _ = redact_secret_text(msg_text)
                        summary_parts.append(clean_msg)

    response_body = getattr(capture, "response_body", None)
    if response_body is not None:
        resp_text = _extract_text_chunks(response_body, max_chars=2048)
        if resp_text:
            clean_resp, _ = redact_secret_text(resp_text)
            summary_parts.append(clean_resp)

    search_text = " ".join(part for part in summary_parts if part)[:12000]
    return system_blob_hash, tool_names, has_error, cache_miss, search_text


async def write_batch(captures: list[Capture], *, pool: asyncpg.Pool) -> None:
    """Commit a batch with rejected bodies isolated; sequence retries are harmless."""
    if not captures:
        return
    base_len = len(_COLUMNS)
    values = [f"${i}::jsonb" if name in _JSON_COLUMNS else f"${i}"
              for i, name in enumerate(_COLUMNS, 1)]
    record_position = _COLUMNS.index("record_id") + 1
    values[record_position - 1] = f"(SELECT id FROM llm_records WHERE id = ${record_position})"
    extra_cols = ("system_blob_hash", "tool_names", "has_error", "cache_miss", "search_tsv")
    extra_vals = [
        f"${base_len + 1}",
        f"${base_len + 2}::text[]",
        f"${base_len + 3}",
        f"${base_len + 4}",
        f"to_tsvector('simple', ${base_len + 5})",
    ]
    statement = (
        f"INSERT INTO llm_requests ({', '.join((*_COLUMNS, *extra_cols))}) "
        f"VALUES ({', '.join((*values, *extra_vals))}) "
        "ON CONFLICT (proxy_instance, proxy_seq) DO NOTHING RETURNING id"
    )
    async with pool.acquire() as conn, conn.transaction():
        async def write(capture):
            route = capture.route
            upstream = urlsplit(route.upstream)
            await conn.execute("""
                INSERT INTO llm_request_routes
                    (id, agent_id, task_id, step_id, role, runtime_type, provider_id, protocol, model,
                     upstream_host, upstream_path, created_at, last_request_at)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13)
                ON CONFLICT (id) DO UPDATE SET last_request_at =
                    GREATEST(llm_request_routes.last_request_at, EXCLUDED.last_request_at)
                """, route.id, route.agent_id, route.task_id, route.step_id, route.role, route.runtime_type,
                route.provider_id, route.protocol, route.model, upstream.hostname or "", upstream.path,
                _time(route.created_at), _time(capture.started_at))
            if capture.parts:
                parts = [(sha, _json(body, capture), len(_json(body).encode("utf-8")))
                         for sha, body in capture.parts.items()]
                await conn.executemany("""
                    INSERT INTO llm_request_parts (route_id, sha256, body, bytes, stored_bytes)
                    VALUES ($1,$2,$3::jsonb,$4,$5) ON CONFLICT DO NOTHING
                    """, [(route.id, sha, body, original_bytes, len(body.encode("utf-8")))
                          for sha, body, original_bytes in parts])
            args = []
            for name in _COLUMNS:
                if name == "route_id":
                    value = route.id
                elif name == "proxy_instance":
                    value = capture.instance
                elif name == "proxy_seq":
                    value = capture.seq
                elif name in {"agent_id", "task_id"}:
                    value = getattr(route, name)
                elif name == "request_body":
                    value = capture.skeleton
                elif name == "stored_bytes":
                    # Count the actual serialized/sanitized JSON and text inserted above.
                    value = sum(len(arg.encode("utf-8")) for arg in args if isinstance(arg, str))
                else:
                    value = getattr(capture, name)
                if name in _JSON_COLUMNS:
                    value = _json(value, capture)
                elif name == "response_raw":
                    value = _sanitize(value, capture)
                elif name == "started_at":
                    value = _time(value)
                args.append(value)
            system_blob_hash, tool_names, has_error, cache_miss, search_text = _compute_index_fields(capture)
            args.extend([system_blob_hash, tool_names, has_error, cache_miss, search_text])
            inserted_id = await conn.fetchval(statement, *args)
            blobs = getattr(capture, "blobs", None) or {}
            if inserted_id is not None and blobs:
                blob_rows = []
                for content_hash, (kind, sanitized_body) in blobs.items():
                    raw_json = _json(sanitized_body, capture) or "null"
                    raw_bytes_data = raw_json.encode("utf-8")
                    compressed = zlib.compress(raw_bytes_data, level=6)
                    blob_rows.append((
                        content_hash,
                        kind if kind in ("system", "tools", "message", "block") else "block",
                        "zlib",
                        compressed,
                        len(raw_bytes_data),
                        len(compressed),
                    ))
                await conn.executemany("""
                    INSERT INTO llmrec_blobs
                        (content_hash, kind, codec, body_compressed, raw_bytes, compressed_bytes, sanitized, ref_count)
                    VALUES ($1, $2, $3, $4, $5, $6, TRUE, 1)
                    ON CONFLICT (content_hash) DO UPDATE
                        SET ref_count = llmrec_blobs.ref_count + 1,
                            last_seen_at = now()
                """, blob_rows)

        for capture in captures:
            capture.body_sanitized = getattr(capture, "body_sanitized", False)
            try:
                # PostgreSQL aborts a failed transaction: roll back this row before its fallback.
                async with conn.transaction():
                    await write(capture)
            except asyncpg.DataError as error:
                capture.record_gap = "rejected_by_database"
                capture.error = type(error).__name__
                fallback = copy(capture)
                fallback.skeleton, fallback.parts = None, {}
                fallback.blobs = {}
                fallback.system_blob_hash = None
                fallback.response_body = fallback.response_raw = fallback.usage = None
                try:
                    async with conn.transaction():
                        await write(fallback)
                except asyncpg.DataError as fallback_error:
                    # Even metadata may be invalid. Never let one rejected row block later captures.
                    logger.warning("model request metadata rejected; error_class=%s", type(fallback_error).__name__)


async def list_requests(*, record_id: int | None = None, agent_id: str | None = None,
                        task_id: str | None = None, route_id: str | None = None, between_turns: bool = False,
                        before_id: int | None = None, limit: int = 100,
                        pool: asyncpg.Pool | None = None) -> list[dict[str, Any]]:
    """Return metadata only, newest first; between-turn requests follow the named record."""
    if between_turns and record_id is None:
        raise ValueError("between_turns requires record_id")
    pool = pool or get_pool()
    clauses, args = [], []
    if between_turns:
        clauses.append("record_id IS NULL")
    for column, value in (("after_record_id" if between_turns else "record_id", record_id),
                          ("agent_id", agent_id), ("task_id", task_id), ("route_id", route_id)):
        if value is not None:
            args.append(value)
            clauses.append(f"{column} = ${len(args)}")
    if before_id is not None:
        args.append(before_id)
        clauses.append(f"id < ${len(args)}")
    args.append(max(1, min(limit, 500)))
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    rows = await pool.fetch(f"SELECT {_LIST_COLUMNS} FROM llm_requests{where} ORDER BY id DESC LIMIT ${len(args)}",
                            *args)
    return [_row(row) for row in rows]


class MissingRequestPart(Exception):
    """A captured request cannot be reconstructed; never serve a partial body."""

    def __init__(self, request_id: int):
        super().__init__(f"model request {request_id} has a missing body part")


# The predecessor is independent of the export filter and its id cursor: insert order can differ from capture time.
_FULL_SELECT = """
    SELECT request.*, json_build_object(
        'id', route.id, 'agent_id', route.agent_id, 'task_id', route.task_id, 'step_id', route.step_id,
        'role', route.role, 'runtime_type', route.runtime_type, 'provider_id', route.provider_id,
        'protocol', route.protocol, 'model', route.model,
        'upstream_host', route.upstream_host, 'upstream_path', route.upstream_path) AS route,
        previous.request_body AS previous_body
    FROM llm_requests request JOIN llm_request_routes route ON route.id = request.route_id
    LEFT JOIN LATERAL (
        SELECT request_body FROM llm_requests
        WHERE route_id = request.route_id AND (started_at, id) < (request.started_at, request.id)
        ORDER BY started_at DESC, id DESC LIMIT 1
    ) previous ON true
"""


def _new_from_index(skeleton: Any, previous: Any, path: str) -> int | None:
    """Compare only message references, without reading their deduplicated bodies."""
    key = "input" if urlsplit(path).path.endswith("/responses") else "messages"
    def hashes(body):
        if not isinstance(body, dict) or not isinstance(body.get(key), list):
            return None
        messages = body[key]
        out = []
        for part in messages:
            if isinstance(part, dict) and set(part) == {"$llmrec_part"}:
                out.append(part["$llmrec_part"])
            elif isinstance(part, dict) and set(part) == {"$llmrec_blob"}:
                out.append(part["$llmrec_blob"])
            else:
                return None
        return out
    current, before = hashes(skeleton), hashes(previous)
    if current is None or before is None:
        return None
    return next((index for index, sha in enumerate(current)
                 if index >= len(before) or sha != before[index]), None)


def _decode_blob(codec: str, body_compressed: bytes) -> Any:
    raw = zlib.decompress(body_compressed) if codec == "zlib" else bytes(body_compressed)
    return json.loads(raw.decode("utf-8"))


async def _restore(rows, conn) -> list[dict[str, Any]]:
    from looper.agents.llmrec.capture import join_request

    if not rows:
        return []
    items = [_row(row) for row in rows]
    references = set()
    blob_hashes = set()
    for item in items:
        pending = [item["request_body"]]
        while pending:
            value = pending.pop()
            if isinstance(value, dict):
                if set(value) == {"$llmrec_part"}:
                    references.add((item["route_id"], value["$llmrec_part"]))
                elif set(value) == {"$llmrec_blob"}:
                    blob_hashes.add(value["$llmrec_blob"])
                else:
                    pending.extend(value.values())
            elif isinstance(value, list):
                pending.extend(value)
    parts = await conn.fetch(
        "SELECT route_id, sha256, body FROM llm_request_parts WHERE (route_id, sha256) IN "
        "(SELECT * FROM unnest($1::text[], $2::text[]))",
        [route_id for route_id, _ in references], [sha for _, sha in references]) if references else []
    by_route: dict[str, dict[str, Any]] = {}
    for part in parts:
        by_route.setdefault(part["route_id"], {})[part["sha256"]] = (json.loads(part["body"])
            if isinstance(part["body"], str) else part["body"])
    blobs_map: dict[str, Any] = {}
    if blob_hashes:
        blob_rows = await conn.fetch(
            "SELECT content_hash, codec, body_compressed FROM llmrec_blobs WHERE content_hash = ANY($1::text[])",
            list(blob_hashes),
        )
        for brow in blob_rows:
            blobs_map[brow["content_hash"]] = _decode_blob(brow["codec"], brow["body_compressed"])
    result = []
    for item in items:
        skeleton = item["request_body"]
        item["new_from_index"] = _new_from_index(skeleton, item.pop("previous_body"), item["path"])
        try:
            item["request_body"] = join_request(
                skeleton, by_route.get(item["route_id"], {}), item["path"], blobs=blobs_map
            )
        except KeyError:
            raise MissingRequestPart(item["id"]) from None
        result.append(item)
    return result


async def get_request(request_id: int, *, pool: asyncpg.Pool | None = None) -> dict[str, Any] | None:
    """Read one complete exchange, its route and the first message changed since its predecessor."""
    pool = pool or get_pool()
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        rows = await conn.fetch(_FULL_SELECT + " WHERE request.id = $1", request_id)
        restored = await _restore(rows, conn)
        return restored[0] if restored else None


async def export_page(*, task_id: str | None = None, agent_id: str | None = None,
                      record_id: int | None = None, since: str | None = None, until: str | None = None,
                      after_id: int | None = None, limit: int = 50,
                      pool: asyncpg.Pool | None = None) -> dict[str, Any]:
    """Restore an id-ordered page with one rows query and one route-parts query."""
    if sum(value is not None for value in (task_id, agent_id, record_id)) > 1:
        raise ValueError("provide only one of task_id, agent_id or record_id")
    if all(value is None for value in (task_id, agent_id, record_id, since)):
        raise ValueError("provide task_id, agent_id, record_id or since")
    clauses, args = [], []
    for column, value in (("task_id", task_id), ("agent_id", agent_id), ("record_id", record_id),
                          ("started_at >=", since), ("started_at <", until), ("id >", after_id)):
        if value is not None:
            if column.startswith("started_at"):
                value = _time(value)
                if value.tzinfo is None:
                    value = value.replace(tzinfo=timezone.utc)
            args.append(value)
            if column == "record_id":
                clauses.append(f"(request.record_id = ${len(args)} OR "
                               f"(request.record_id IS NULL AND request.after_record_id = ${len(args)}))")
                continue
            operator = "" if column.endswith((">=", "<", ">")) else " ="
            clauses.append(f"request.{column}{operator} ${len(args)}")
    limit = max(1, min(limit, 50))
    args.append(limit + 1)
    pool = pool or get_pool()
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        rows = await conn.fetch(_FULL_SELECT + " WHERE " + " AND ".join(clauses)
                                + f" ORDER BY request.id ASC LIMIT ${len(args)}", *args)
        page = await _restore(rows[:limit], conn)
    return {"requests": page, "next_after_id": page[-1]["id"] if len(rows) > limit else None}
