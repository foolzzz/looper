"""Recorded model exchanges, with request parts deduplicated within each route."""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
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
        # Each request increments a content_hash at most once in write_batch;
        # deduplicate per request so ref_count decrements match increments exactly.
        for h in set(_extract_blob_hashes(body)):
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


async def blob_dedup_stats(
    conn,
    *,
    task_id: str | None = None,
    request_ids: list[int] | tuple[int, ...] | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """Return cross-route blob deduplication and compression statistics without loading full JSON bodies."""
    if request_ids is not None:
        ids = [int(rid) for rid in request_ids]
        if not ids:
            return {"logical_bytes": 0, "compressed_bytes": 0, "saving_ratio": 0.0, "blob_count": 0}
        row = await conn.fetchrow("""
            WITH refs AS (
                SELECT reference #>> '{}' AS content_hash, COUNT(*)::bigint AS occurrences
                FROM llm_requests request,
                     LATERAL jsonb_path_query(request.request_body, '$.**."$llmrec_blob"') reference
                WHERE request.id = ANY($1::bigint[])
                  AND request.request_body IS NOT NULL
                GROUP BY 1
            )
            SELECT COALESCE(SUM(blob.raw_bytes::bigint * refs.occurrences), 0) AS logical_bytes,
                   COALESCE(SUM(blob.compressed_bytes::bigint), 0) AS compressed_bytes,
                   COUNT(blob.content_hash)::int AS blob_count
            FROM refs
            JOIN llmrec_blobs blob ON blob.content_hash = refs.content_hash
        """, ids)
        logical = int(row["logical_bytes"] or 0) if row else 0
        compressed = int(row["compressed_bytes"] or 0) if row else 0
        ratio = round(1.0 - (compressed / logical), 4) if logical > 0 else 0.0
        return {
            "logical_bytes": logical,
            "compressed_bytes": compressed,
            "saving_ratio": max(0.0, ratio),
            "blob_count": int(row["blob_count"] or 0) if row else 0,
        }
    if task_id is not None:
        if limit is not None:
            bounded = max(1, min(int(limit), 5000))
            row = await conn.fetchrow("""
                WITH scoped AS (
                    SELECT request_body
                    FROM llm_requests
                    WHERE task_id = $1 AND request_body IS NOT NULL
                    ORDER BY started_at ASC, id ASC
                    LIMIT $2
                ),
                refs AS (
                    SELECT reference #>> '{}' AS content_hash, COUNT(*)::bigint AS occurrences
                    FROM scoped,
                         LATERAL jsonb_path_query(scoped.request_body, '$.**."$llmrec_blob"') reference
                    GROUP BY 1
                )
                SELECT COALESCE(SUM(blob.raw_bytes::bigint * refs.occurrences), 0) AS logical_bytes,
                       COALESCE(SUM(blob.compressed_bytes::bigint), 0) AS compressed_bytes,
                       COUNT(blob.content_hash)::int AS blob_count
                FROM refs
                JOIN llmrec_blobs blob ON blob.content_hash = refs.content_hash
            """, task_id, bounded)
        else:
            row = await conn.fetchrow("""
                WITH refs AS (
                    SELECT reference #>> '{}' AS content_hash, COUNT(*)::bigint AS occurrences
                    FROM llm_requests request,
                         LATERAL jsonb_path_query(request.request_body, '$.**."$llmrec_blob"') reference
                    WHERE request.task_id = $1
                      AND request.request_body IS NOT NULL
                    GROUP BY 1
                )
                SELECT COALESCE(SUM(blob.raw_bytes::bigint * refs.occurrences), 0) AS logical_bytes,
                       COALESCE(SUM(blob.compressed_bytes::bigint), 0) AS compressed_bytes,
                       COUNT(blob.content_hash)::int AS blob_count
                FROM refs
                JOIN llmrec_blobs blob ON blob.content_hash = refs.content_hash
            """, task_id)
        logical = int(row["logical_bytes"] or 0) if row else 0
        compressed = int(row["compressed_bytes"] or 0) if row else 0
        ratio = round(1.0 - (compressed / logical), 4) if logical > 0 else 0.0
        return {
            "logical_bytes": logical,
            "compressed_bytes": compressed,
            "saving_ratio": max(0.0, ratio),
            "blob_count": int(row["blob_count"] or 0) if row else 0,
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


def compute_cache_metrics(
    input_tokens: int | None,
    cache_read_tokens: int | None,
    cache_write_tokens: int | None,
) -> dict[str, Any]:
    """Shared cache classification used by both write/backfill indexing and trace detail views."""
    if cache_read_tokens is None and cache_write_tokens is None:
        return {"read_tokens": 0, "write_tokens": 0, "hit_ratio": 0.0, "status": "na"}
    read = int(cache_read_tokens or 0)
    write = int(cache_write_tokens or 0)
    fresh = int(input_tokens or 0)
    total_prompt = fresh + read + write
    ratio = round(read / total_prompt, 4) if total_prompt > 0 else 0.0
    if read > 0 and ratio >= 0.7:
        status = "hit"
    elif read > 0:
        status = "partial"
    elif write > 0 or fresh > 0:
        status = "miss"
    else:
        status = "na"
    return {"read_tokens": read, "write_tokens": write, "hit_ratio": ratio, "status": status}


def _resolve_ref(value: Any, resolved_parts: dict[str, Any]) -> Any:
    if isinstance(value, dict):
        if set(value) == {"$llmrec_blob"} and isinstance(value["$llmrec_blob"], str):
            return resolved_parts.get(value["$llmrec_blob"], value)
        if set(value) == {"$llmrec_part"} and isinstance(value["$llmrec_part"], str):
            return resolved_parts.get(value["$llmrec_part"], value)
    return value


def _extract_text_chunks(value: Any, *, max_chars: int = 4096) -> str:
    """Extract human-readable text snippets from structured multi-protocol payloads."""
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
            if set(node) in ({"$llmrec_blob"}, {"$llmrec_part"}):
                return
            for key in (
                "text",
                "content",
                "thinking",
                "reasoning_content",
                "summary",
                "parts",
                "choices",
                "candidates",
                "output",
                "response",
                "message",
                "name",
                "error",
                "arguments",
                "functionCall",
                "functionResponse",
                "args",
            ):
                if key in node and total < max_chars:
                    walk(node[key])

    walk(value)
    return " ".join(chunks)


def _extract_tool_names_from_payload(
    skeleton: Any,
    response: Any,
    resolved_parts: dict[str, Any],
) -> list[str]:
    names: set[str] = set()
    if isinstance(skeleton, dict):
        req_targets = [skeleton]
        if isinstance(skeleton.get("request"), dict):
            req_targets.append(skeleton["request"])
        for target in req_targets:
            tools_val = _resolve_ref(target.get("tools"), resolved_parts)
            if isinstance(tools_val, list):
                for tool in tools_val:
                    if not isinstance(tool, dict):
                        continue
                    if isinstance(tool.get("functionDeclarations"), list):
                        for decl in tool["functionDeclarations"]:
                            if isinstance(decl, dict):
                                dname = decl.get("name")
                                if isinstance(dname, str) and dname.strip():
                                    names.add(dname.strip()[:128])
                        continue
                    name = tool.get("name")
                    if not name and isinstance(tool.get("function"), dict):
                        name = tool["function"].get("name")
                    if isinstance(name, str) and name.strip():
                        names.add(name.strip()[:128])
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
        output = response.get("output")
        if isinstance(output, list):
            for item in output:
                if isinstance(item, dict) and item.get("type") == "function_call":
                    name = item.get("name")
                    if isinstance(name, str) and name.strip():
                        names.add(name.strip()[:128])
        gemini_resp = response.get("response") if isinstance(response.get("response"), dict) else response
        candidates = gemini_resp.get("candidates") if isinstance(gemini_resp, dict) else None
        if isinstance(candidates, list):
            for cand in candidates:
                c_content = cand.get("content") if isinstance(cand, dict) else None
                parts = c_content.get("parts") if isinstance(c_content, dict) else None
                if isinstance(parts, list):
                    for part in parts:
                        fn_call = part.get("functionCall") if isinstance(part, dict) else None
                        name = fn_call.get("name") if isinstance(fn_call, dict) else None
                        if isinstance(name, str) and name.strip():
                            names.add(name.strip()[:128])
    return sorted(names)


def _extract_tool_names(capture: Capture, resolved_parts: dict[str, Any]) -> list[str]:
    return _extract_tool_names_from_payload(
        getattr(capture, "skeleton", None),
        getattr(capture, "response_body", None),
        resolved_parts,
    )


def compute_index_fields_from_payload(
    *,
    skeleton: Any,
    response_body: Any,
    resolved_parts: dict[str, Any],
    model: str | None = None,
    status: int | None = None,
    outcome: str = "completed",
    error: str | None = None,
    input_tokens: int | None = None,
    cache_read_tokens: int | None = None,
    cache_write_tokens: int | None = None,
    system_blob_hash: str | None = None,
) -> tuple[str | None, list[str], bool, bool, str]:
    """Derive Migration 2970 index fields strictly from sanitized multi-protocol content."""
    from looper.agents.llmrec.capture import redact_secret_text

    tool_names = _extract_tool_names_from_payload(skeleton, response_body, resolved_parts)
    has_error = bool(
        outcome != "completed"
        or (isinstance(error, str) and error.strip())
        or (isinstance(status, int) and status >= 400)
    )
    cache_miss = compute_cache_metrics(input_tokens, cache_read_tokens, cache_write_tokens)["status"] == "miss"

    summary_parts: list[str] = []
    if isinstance(model, str) and model:
        summary_parts.append(model)
    if isinstance(error, str) and error:
        clean_err, _ = redact_secret_text(error[:1024])
        summary_parts.append(clean_err)
    if tool_names:
        summary_parts.append(" ".join(tool_names))

    if isinstance(skeleton, dict):
        targets = [skeleton["request"]] if isinstance(skeleton.get("request"), dict) else [skeleton]
        for target in targets:
            for sys_key in ("system", "instructions", "systemInstruction"):
                if sys_key in target:
                    ref = target[sys_key]
                    if system_blob_hash is None and isinstance(ref, dict) and set(ref) == {"$llmrec_blob"}:
                        if isinstance(ref["$llmrec_blob"], str):
                            system_blob_hash = ref["$llmrec_blob"]
                    val = _resolve_ref(ref, resolved_parts)
                    sys_text = _extract_text_chunks(val, max_chars=4096)
                    if sys_text:
                        clean_sys, _ = redact_secret_text(sys_text)
                        summary_parts.append(clean_sys)
            for msg_key in ("messages", "input", "contents"):
                if msg_key not in target:
                    continue
                msgs = _resolve_ref(target[msg_key], resolved_parts)
                if isinstance(msgs, list) and msgs:
                    sample = [msgs[0]] if len(msgs) == 1 else [msgs[0], msgs[-1]]
                    for item in sample:
                        val = _resolve_ref(item, resolved_parts)
                        msg_text = _extract_text_chunks(val, max_chars=2048)
                        if msg_text:
                            clean_msg, _ = redact_secret_text(msg_text)
                            summary_parts.append(clean_msg)
                elif isinstance(msgs, (str, dict)):
                    msg_text = _extract_text_chunks(msgs, max_chars=2048)
                    if msg_text:
                        clean_msg, _ = redact_secret_text(msg_text)
                        summary_parts.append(clean_msg)

    if response_body is not None:
        resp_text = _extract_text_chunks(response_body, max_chars=2048)
        if resp_text:
            clean_resp, _ = redact_secret_text(resp_text)
            summary_parts.append(clean_resp)

    search_text = " ".join(part for part in summary_parts if part)[:12000]
    return system_blob_hash, tool_names, has_error, cache_miss, search_text


def _compute_index_fields(capture: Capture) -> tuple[str | None, list[str], bool, bool, str]:
    """Derive Migration 2970 index fields strictly from sanitized content."""
    from looper.agents.llmrec.capture import sanitize_payload

    blobs: dict[str, tuple[str, Any]] = getattr(capture, "blobs", None) or {}
    parts: dict[str, Any] = getattr(capture, "parts", None) or {}
    resolved: dict[str, Any] = {}
    for sha, (_kind, val) in blobs.items():
        resolved[sha] = val
    for sha, val in parts.items():
        if sha not in resolved:
            sanitized_val, _ = sanitize_payload(val)
            resolved[sha] = sanitized_val

    return compute_index_fields_from_payload(
        skeleton=getattr(capture, "skeleton", None),
        response_body=getattr(capture, "response_body", None),
        resolved_parts=resolved,
        model=getattr(capture, "model", None),
        status=getattr(capture, "status", None),
        outcome=getattr(capture, "outcome", "completed"),
        error=getattr(capture, "error", None),
        input_tokens=getattr(capture, "input_tokens", None),
        cache_read_tokens=getattr(capture, "cache_read_tokens", None),
        cache_write_tokens=getattr(capture, "cache_write_tokens", None),
        system_blob_hash=getattr(capture, "system_blob_hash", None),
    )


async def backfill_index_fields(conn, *, batch: int = 200) -> int:
    """Backfill search_tsv, tool_names, has_error, cache_miss for pre-upgrade llm_requests rows."""
    from looper.agents.llmrec.capture import sanitize_payload

    bounded = max(1, min(int(batch), 1000))
    rows = await conn.fetch(
        """
        SELECT id, route_id, model, status, outcome, error,
               request_body, response_body,
               input_tokens, cache_read_tokens, cache_write_tokens, system_blob_hash
        FROM llm_requests
        WHERE search_tsv IS NULL
        ORDER BY id ASC
        LIMIT $1
        FOR UPDATE SKIP LOCKED
        """,
        bounded,
    )
    if not rows:
        return 0

    part_refs: set[tuple[str, str]] = set()
    blob_hashes: set[str] = set()
    parsed_rows: list[tuple[asyncpg.Record, Any, Any]] = []
    for row in rows:
        req = row["request_body"]
        if isinstance(req, str):
            try:
                req = json.loads(req)
            except ValueError:
                req = None
        resp = row["response_body"]
        if isinstance(resp, str):
            try:
                resp = json.loads(resp)
            except ValueError:
                resp = None
        parsed_rows.append((row, req, resp))
        pending = [req]
        while pending:
            val = pending.pop()
            if isinstance(val, dict):
                if set(val) == {"$llmrec_part"} and isinstance(val["$llmrec_part"], str):
                    part_refs.add((row["route_id"], val["$llmrec_part"]))
                elif set(val) == {"$llmrec_blob"} and isinstance(val["$llmrec_blob"], str):
                    blob_hashes.add(val["$llmrec_blob"])
                else:
                    pending.extend(val.values())
            elif isinstance(val, list):
                pending.extend(val)

    parts_by_route: dict[str, dict[str, Any]] = {}
    if part_refs:
        part_rows = await conn.fetch(
            "SELECT route_id, sha256, body FROM llm_request_parts WHERE (route_id, sha256) IN "
            "(SELECT * FROM unnest($1::text[], $2::text[]))",
            [r for r, _ in part_refs],
            [s for _, s in part_refs],
        )
        for prow in part_rows:
            body = json.loads(prow["body"]) if isinstance(prow["body"], str) else prow["body"]
            sanitized, _ = sanitize_payload(body)
            parts_by_route.setdefault(prow["route_id"], {})[prow["sha256"]] = sanitized

    blobs_map: dict[str, Any] = {}
    if blob_hashes:
        blob_rows = await conn.fetch(
            "SELECT content_hash, codec, body_compressed FROM llmrec_blobs WHERE content_hash = ANY($1::text[])",
            list(blob_hashes),
        )
        for brow in blob_rows:
            try:
                blobs_map[brow["content_hash"]] = _decode_blob(brow["codec"], brow["body_compressed"])
            except Exception:
                continue

    updates = []
    for row, req, resp in parsed_rows:
        resolved = dict(blobs_map)
        resolved.update(parts_by_route.get(row["route_id"], {}))
        sys_hash, tool_names, has_error, cache_miss, search_text = compute_index_fields_from_payload(
            skeleton=req,
            response_body=resp,
            resolved_parts=resolved,
            model=row["model"],
            status=row["status"],
            outcome=str(row["outcome"] or "completed"),
            error=row["error"],
            input_tokens=row["input_tokens"],
            cache_read_tokens=row["cache_read_tokens"],
            cache_write_tokens=row["cache_write_tokens"],
            system_blob_hash=row["system_blob_hash"],
        )
        updates.append((row["id"], sys_hash, tool_names, has_error, cache_miss, search_text))

    await conn.executemany(
        """
        UPDATE llm_requests
        SET system_blob_hash = COALESCE($2, system_blob_hash),
            tool_names = $3::text[],
            has_error = $4,
            cache_miss = $5,
            search_tsv = to_tsvector('simple', $6)
        WHERE id = $1
        """,
        updates,
    )
    return len(updates)


async def write_batch(captures: list[Capture], *, pool: asyncpg.Pool) -> list[str]:
    """Commit a batch with deterministic route lock ordering and per-row error isolation.

    Returns one outcome per capture in input order: ``recorded``, ``metadata_only``, ``duplicate``, or ``dropped``.
    """
    if not captures:
        return []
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
    outcomes: list[str] = ["dropped"] * len(captures)

    async def upsert_route(conn, route, last_request_at: datetime) -> None:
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
            _time(route.created_at), last_request_at)

    async with pool.acquire() as conn, conn.transaction():
        # Acquire route row locks in the same ascending route.id order as prune/purge
        # to eliminate multi-route lock-order deadlocks.
        routes_by_id: dict[str, tuple[Any, datetime]] = {}
        for capture in captures:
            route = capture.route
            started = _time(capture.started_at)
            existing = routes_by_id.get(route.id)
            if existing is None or started > existing[1]:
                routes_by_id[route.id] = (route, started)

        rejected_routes: set[str] = set()
        for route_id in sorted(routes_by_id):
            route, latest_started = routes_by_id[route_id]
            try:
                async with conn.transaction():
                    await upsert_route(conn, route, latest_started)
            except asyncpg.DataError as route_error:
                rejected_routes.add(route_id)
                logger.warning(
                    "model request route metadata rejected; error_class=%s route_id=%s",
                    type(route_error).__name__,
                    route_id,
                )

        async def write(capture) -> bool:
            route = capture.route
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
            return inserted_id is not None

        for idx, capture in enumerate(captures):
            capture.body_sanitized = getattr(capture, "body_sanitized", False)
            if capture.route.id in rejected_routes:
                capture.record_gap = "rejected_by_database"
                outcomes[idx] = "dropped"
                continue
            try:
                # PostgreSQL aborts a failed transaction: roll back this row before its fallback.
                async with conn.transaction():
                    inserted = await write(capture)
                outcomes[idx] = "recorded" if inserted else "duplicate"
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
                        inserted = await write(fallback)
                    outcomes[idx] = "metadata_only" if inserted else "duplicate"
                except asyncpg.DataError as fallback_error:
                    # Even metadata may be invalid. Never let one rejected row block later captures.
                    outcomes[idx] = "dropped"
                    logger.warning(
                        "model request metadata rejected; error_class=%s instance=%s seq=%s",
                        type(fallback_error).__name__,
                        capture.instance,
                        capture.seq,
                    )
    return outcomes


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

    def __init__(self, request_id: int, *, missing_parts: Sequence[str] = ()):
        self.request_id = int(request_id)
        self.missing_parts: tuple[str, ...] = tuple(str(p) for p in missing_parts if p)
        super().__init__(f"model request {self.request_id} has a missing body part")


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
        except KeyError as exc:
            missing = (str(exc.args[0]),) if exc.args else ()
            raise MissingRequestPart(item["id"], missing_parts=missing) from None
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
