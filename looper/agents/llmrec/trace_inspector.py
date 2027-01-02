"""Magpie-style LLM Trace Inspector, PG FTS search, Gantt Waterfall, and Adjacent-Turn Prompt Diff.

Strictly read-only and secret-redacted. Obeys RFC 0001 (zero hardcoded model/provider names).
"""

from __future__ import annotations

import difflib
import hashlib
import json
import logging
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

import asyncpg

from looper.db import llm_requests as db_llm_requests
from looper.db import system_settings as db_settings
from looper.db.connection import get_pool
from ..ops import ErrorCode, PublicOpError
from .capture import canonical, is_gemini_generate, redact_secret_text, sanitize_payload

logger = logging.getLogger(__name__)

TRACE_INSPECTOR_ENABLED_KEY = "workbench.trace_inspector.enabled"
TRACE_MCP_TOOLS_ENABLED_KEY = "workbench.trace_mcp_tools.enabled"

DEFAULT_TRACE_INSPECTOR_ENABLED = True
DEFAULT_TRACE_MCP_TOOLS_ENABLED = False
DEFAULT_CONTEXT_WINDOW_TOKENS = 200_000
MAX_DIFF_TEXT_CHARS = 4000
MAX_TOTAL_COUNT_SCAN = 10_000

_trace_inspector_enabled_mem: bool = DEFAULT_TRACE_INSPECTOR_ENABLED
_trace_mcp_tools_enabled_mem: bool = DEFAULT_TRACE_MCP_TOOLS_ENABLED


def _parse_bool(raw: str | None, *, default: bool) -> bool:
    if raw is None:
        return default
    cleaned = raw.strip().lower()
    if cleaned in {"1", "true", "yes", "on"}:
        return True
    if cleaned in {"0", "false", "no", "off"}:
        return False
    return default


def trace_inspector_enabled_sync() -> bool:
    return _trace_inspector_enabled_mem


def trace_mcp_tools_enabled_sync() -> bool:
    return _trace_mcp_tools_enabled_mem


def set_trace_inspector_enabled(value: bool) -> None:
    global _trace_inspector_enabled_mem
    _trace_inspector_enabled_mem = bool(value)


def set_trace_mcp_tools_enabled(value: bool) -> None:
    global _trace_mcp_tools_enabled_mem
    _trace_mcp_tools_enabled_mem = bool(value)


async def is_trace_inspector_enabled(*, pool: asyncpg.Pool | None = None) -> bool:
    global _trace_inspector_enabled_mem
    try:
        rows = await db_settings.get_settings([TRACE_INSPECTOR_ENABLED_KEY], pool=pool)
    except Exception:
        return _trace_inspector_enabled_mem
    if TRACE_INSPECTOR_ENABLED_KEY in rows:
        enabled = _parse_bool(rows.get(TRACE_INSPECTOR_ENABLED_KEY), default=DEFAULT_TRACE_INSPECTOR_ENABLED)
        _trace_inspector_enabled_mem = enabled
        return enabled
    return _trace_inspector_enabled_mem


async def is_trace_mcp_tools_enabled(*, pool: asyncpg.Pool | None = None) -> bool:
    global _trace_mcp_tools_enabled_mem
    try:
        rows = await db_settings.get_settings([TRACE_MCP_TOOLS_ENABLED_KEY], pool=pool)
    except Exception:
        return _trace_mcp_tools_enabled_mem
    if TRACE_MCP_TOOLS_ENABLED_KEY in rows:
        enabled = _parse_bool(rows.get(TRACE_MCP_TOOLS_ENABLED_KEY), default=DEFAULT_TRACE_MCP_TOOLS_ENABLED)
        _trace_mcp_tools_enabled_mem = enabled
        return enabled
    return _trace_mcp_tools_enabled_mem


async def require_trace_inspector_enabled(*, pool: asyncpg.Pool | None = None) -> None:
    if not await is_trace_inspector_enabled(pool=pool):
        raise PublicOpError(
            ErrorCode.FORBIDDEN,
            "Trace Inspector is disabled (enable workbench.trace_inspector.enabled to use it).",
            details={"reason": "feature_disabled"},
        )


async def require_trace_mcp_tools_enabled(*, pool: asyncpg.Pool | None = None) -> None:
    if not await is_trace_mcp_tools_enabled(pool=pool):
        raise PublicOpError(
            ErrorCode.FORBIDDEN,
            "Agent/MCP trace tools are disabled (enable workbench.trace_mcp_tools.enabled to use them).",
            details={"reason": "feature_disabled"},
        )


def _hash_value(value: Any) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def _parse_iso(value: str | datetime | None, field_name: str) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        raise PublicOpError(ErrorCode.INVALID, f"{field_name} must be an ISO 8601 timestamp") from None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _compute_cache_metrics(
    input_tokens: int | None,
    cache_read_tokens: int | None,
    cache_write_tokens: int | None,
) -> dict[str, Any]:
    return db_llm_requests.compute_cache_metrics(
        input_tokens, cache_read_tokens, cache_write_tokens
    )


def _valid_nonneg_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _compute_context_window(
    input_tokens: int | None,
    output_tokens: int | None,
    cache_read_tokens: int | None,
    cache_write_tokens: int | None,
    usage: Any = None,
) -> dict[str, Any]:
    usage_map = usage if isinstance(usage, Mapping) else {}
    total_input: int | None
    if input_tokens is not None:
        total_input = int(input_tokens) + int(cache_read_tokens or 0) + int(cache_write_tokens or 0)
    else:
        # When cache breakdown is absent, protocol-level total input already includes cached tokens.
        total_input = (
            _valid_nonneg_int(usage_map.get("input_tokens"))
            if _valid_nonneg_int(usage_map.get("input_tokens")) is not None
            else _valid_nonneg_int(usage_map.get("prompt_tokens"))
        )
        if total_input is None:
            total_input = _valid_nonneg_int(usage_map.get("promptTokenCount"))
        if total_input is None and (cache_read_tokens is not None or cache_write_tokens is not None):
            total_input = int(cache_read_tokens or 0) + int(cache_write_tokens or 0)

    total_output: int | None = int(output_tokens) if output_tokens is not None else None
    if total_output is None:
        total_output = (
            _valid_nonneg_int(usage_map.get("output_tokens"))
            if _valid_nonneg_int(usage_map.get("output_tokens")) is not None
            else _valid_nonneg_int(usage_map.get("completion_tokens"))
        )
        if total_output is None:
            cand = _valid_nonneg_int(usage_map.get("candidatesTokenCount"))
            thoughts = _valid_nonneg_int(usage_map.get("thoughtsTokenCount"))
            if cand is not None or thoughts is not None:
                total_output = (cand or 0) + (thoughts or 0)

    computable = total_input is not None or total_output is not None
    used = (total_input or 0) + (total_output or 0)
    max_tokens = DEFAULT_CONTEXT_WINDOW_TOKENS
    cand = usage_map.get("context_window") or usage_map.get("max_context_tokens")
    if isinstance(cand, int) and cand > 0:
        max_tokens = cand
    ratio = round(min(1.0, used / max_tokens), 4) if (computable and max_tokens > 0) else 0.0
    return {
        "used_tokens": used,
        "max_tokens": max_tokens,
        "occupancy_ratio": ratio,
        "computable": computable,
    }


def _flatten_text(value: Any, *, max_chars: int = 8000) -> str:
    if isinstance(value, str):
        return value[:max_chars]
    if isinstance(value, list):
        parts = []
        total = 0
        for item in value:
            if total >= max_chars:
                break
            chunk = _flatten_text(item, max_chars=max_chars - total)
            if chunk:
                parts.append(chunk)
                total += len(chunk)
        return "\n".join(parts)
    if isinstance(value, dict):
        if isinstance(value.get("text"), str):
            return value["text"][:max_chars]
        if isinstance(value.get("thinking"), str):
            return value["thinking"][:max_chars]
        if "content" in value:
            return _flatten_text(value["content"], max_chars=max_chars)
        return json.dumps(value, ensure_ascii=False, sort_keys=True)[:max_chars]
    return str(value)[:max_chars]


def _gemini_target(body: Any, path: str) -> dict[str, Any] | None:
    if not isinstance(body, dict):
        return None
    if is_gemini_generate(path):
        return body.get("request") if isinstance(body.get("request"), dict) else body
    req = body.get("request")
    if isinstance(req, dict) and any(k in req for k in ("systemInstruction", "contents")):
        return req
    if "systemInstruction" in body or "contents" in body:
        return body
    return None


def _extract_system_blocks(body: Any, path: str) -> list[dict[str, Any]]:
    if not isinstance(body, dict):
        return []
    gemini = _gemini_target(body, path)
    if gemini is not None:
        raw = gemini.get("systemInstruction")
        if raw is None:
            return []
        if isinstance(raw, dict) and isinstance(raw.get("parts"), list):
            items = raw["parts"]
        elif isinstance(raw, list):
            items = raw
        else:
            items = [raw]
        blocks: list[dict[str, Any]] = []
        for item in items:
            text = _flatten_text(item, max_chars=64_000)
            kind = item.get("type", "text") if isinstance(item, dict) else "text"
            blocks.append({
                "kind": str(kind),
                "text": text,
                "char_count": len(text),
                "content_hash": _hash_value(item),
            })
        return blocks
    key = "instructions" if urlsplit(path).path.endswith("/responses") else "system"
    raw = body.get(key)
    if raw is None:
        return []
    blocks = []
    items = raw if isinstance(raw, list) else [raw]
    for item in items:
        text = _flatten_text(item, max_chars=64_000)
        kind = item.get("type", "text") if isinstance(item, dict) else "text"
        blocks.append({
            "kind": str(kind),
            "text": text,
            "char_count": len(text),
            "content_hash": _hash_value(item),
        })
    return blocks


def _extract_tools_schema(body: Any) -> list[dict[str, Any]]:
    if not isinstance(body, dict):
        return []
    raw_tools = body.get("tools")
    if not isinstance(raw_tools, list) and isinstance(body.get("request"), dict):
        raw_tools = body["request"].get("tools")
    if not isinstance(raw_tools, list):
        return []
    out: list[dict[str, Any]] = []
    for tool in raw_tools:
        if not isinstance(tool, dict):
            continue
        if isinstance(tool.get("functionDeclarations"), list):
            for decl in tool["functionDeclarations"]:
                if not isinstance(decl, dict):
                    continue
                out.append({
                    "name": str(decl.get("name") or ""),
                    "description": str(decl.get("description") or ""),
                    "input_schema": decl.get("parameters") or decl.get("parametersJsonSchema") or {},
                    "content_hash": _hash_value(decl),
                })
            continue
        if isinstance(tool.get("function"), dict):
            fn = tool["function"]
            name = str(fn.get("name") or "")
            desc = str(fn.get("description") or "")
            schema = fn.get("parameters") or {}
        else:
            name = str(tool.get("name") or "")
            desc = str(tool.get("description") or "")
            schema = tool.get("input_schema") or tool.get("parameters") or {}
        out.append({
            "name": name,
            "description": desc,
            "input_schema": schema,
            "content_hash": _hash_value(tool),
        })
    return out


def _extract_messages(body: Any, path: str) -> list[dict[str, Any]]:
    if not isinstance(body, dict):
        return []
    gemini = _gemini_target(body, path)
    if gemini is not None:
        raw = gemini.get("contents")
        if not isinstance(raw, list):
            return []
        out: list[dict[str, Any]] = []
        for idx, msg in enumerate(raw):
            role = str(msg.get("role") or "user") if isinstance(msg, dict) else "user"
            parts = msg.get("parts") if isinstance(msg, dict) else msg
            blocks = parts if isinstance(parts, list) else ([{"type": "text", "text": str(parts)}] if parts is not None else [])
            text = _flatten_text(parts, max_chars=32_000)
            out.append({
                "index": idx,
                "role": role,
                "blocks": blocks,
                "char_count": len(text),
                "content_hash": _hash_value(msg),
            })
        return out
    key = "input" if urlsplit(path).path.endswith("/responses") else "messages"
    raw = body.get(key)
    if raw is None:
        return []
    items = raw if isinstance(raw, list) else [{"role": "user", "content": raw}]
    out = []
    for idx, msg in enumerate(items):
        if isinstance(msg, dict):
            role = str(msg.get("role") or msg.get("type") or "unknown")
            if "content" in msg:
                content = msg.get("content")
            elif "output" in msg:
                content = msg.get("output")
            elif "arguments" in msg:
                content = msg.get("arguments")
            else:
                content = msg
        else:
            role = "user"
            content = msg
        if isinstance(content, list):
            blocks = content
        elif content is None:
            blocks = []
        else:
            blocks = [{"type": "text", "text": str(content)}]
        text = _flatten_text(content, max_chars=32_000)
        out.append({
            "index": idx,
            "role": role,
            "blocks": blocks,
            "char_count": len(text),
            "content_hash": _hash_value(msg),
        })
    return out


def _extract_thinking_and_response(response_body: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    thinking: list[dict[str, Any]] = []
    blocks: list[dict[str, Any]] = []
    if not isinstance(response_body, dict):
        return thinking, blocks
    content = response_body.get("content")
    if isinstance(content, list):
        for idx, block in enumerate(content):
            if not isinstance(block, dict):
                continue
            btype = str(block.get("type") or "text")
            if btype == "thinking":
                t_text = str(block.get("thinking") or "")
                thinking.append({"index": idx, "text": t_text, "char_count": len(t_text)})
            blocks.append(block)
        return thinking, blocks
    # Gemini / CCPA candidates[].content.parts[]
    gemini_resp = response_body.get("response") if isinstance(response_body.get("response"), dict) else response_body
    candidates = gemini_resp.get("candidates") if isinstance(gemini_resp, dict) else None
    if isinstance(candidates, list):
        for cand in candidates:
            c_content = cand.get("content") if isinstance(cand, dict) else None
            parts = c_content.get("parts") if isinstance(c_content, dict) else None
            if not isinstance(parts, list):
                continue
            for part in parts:
                if not isinstance(part, dict):
                    continue
                if part.get("thought") is True and isinstance(part.get("text"), str):
                    t_text = part["text"]
                    thinking.append({"index": len(thinking), "text": t_text, "char_count": len(t_text)})
                    blocks.append({"type": "thinking", "thinking": t_text})
                elif isinstance(part.get("text"), str):
                    blocks.append({"type": "text", "text": part["text"]})
                elif isinstance(part.get("functionCall"), dict):
                    blocks.append({"type": "tool_use", "tool_call": part["functionCall"]})
                else:
                    blocks.append(part)
        return thinking, blocks
    # OpenAI Responses API output[]
    output = response_body.get("output")
    if isinstance(output, list):
        for item in output:
            if not isinstance(item, dict):
                continue
            itype = str(item.get("type") or "")
            if itype == "reasoning":
                summary = item.get("summary")
                t_text = _flatten_text(summary, max_chars=32_000) if summary else ""
                if t_text:
                    thinking.append({"index": len(thinking), "text": t_text, "char_count": len(t_text)})
                blocks.append(item)
            elif itype == "message":
                for part in item.get("content") or []:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        blocks.append({"type": "text", "text": part["text"]})
                    elif isinstance(part, dict):
                        blocks.append(part)
            elif itype == "function_call":
                blocks.append({"type": "tool_use", "tool_call": item})
            else:
                blocks.append(item)
        return thinking, blocks
    choices = response_body.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            msg = choice.get("message") if isinstance(choice, dict) else None
            if isinstance(msg, dict):
                if isinstance(msg.get("reasoning_content"), str):
                    t_text = msg["reasoning_content"]
                    thinking.append({"index": len(thinking), "text": t_text, "char_count": len(t_text)})
                if isinstance(msg.get("content"), str) and msg["content"]:
                    blocks.append({"type": "text", "text": msg["content"]})
                for tc in msg.get("tool_calls") or []:
                    if isinstance(tc, dict):
                        blocks.append({"type": "tool_use", "tool_call": tc})
    return thinking, blocks


def _structured_snippet(error: str | None, model: str | None, tool_names: list[str], response_body: Any) -> str:
    parts: list[str] = []
    if error:
        parts.append(f"error: {error[:240]}")
    if model:
        parts.append(f"model={model}")
    if tool_names:
        parts.append("tools=" + ",".join(tool_names[:8]))
    if response_body is not None:
        resp_preview = _flatten_text(response_body, max_chars=240).replace("\n", " ").strip()
        if resp_preview:
            parts.append(resp_preview)
    raw = " | ".join(parts)[:500]
    cleaned, _ = redact_secret_text(raw)
    return cleaned


async def search_traces(
    *,
    query: str | None = None,
    task_id: str | None = None,
    agent_id: str | None = None,
    model: str | None = None,
    tool_name: str | None = None,
    has_error: bool | None = None,
    cache_miss: bool | None = None,
    since: str | datetime | None = None,
    until: str | datetime | None = None,
    cursor_id: int | None = None,
    limit: int = 30,
    include_total: bool | None = None,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any]:
    """Full-text & structured search over recorded LLM requests using PG GIN tsvector."""
    pool = pool or get_pool()
    limit = max(1, min(int(limit), 100))
    clauses: list[str] = []
    args: list[Any] = []

    if query and query.strip():
        args.append(query.strip())
        clauses.append(f"search_tsv @@ plainto_tsquery('simple', ${len(args)})")
    if task_id:
        args.append(task_id.strip())
        clauses.append(f"task_id = ${len(args)}")
    if agent_id:
        args.append(agent_id.strip())
        clauses.append(f"agent_id = ${len(args)}")
    if model:
        args.append(model.strip())
        clauses.append(f"model = ${len(args)}")
    if tool_name:
        args.append(tool_name.strip())
        clauses.append(f"${len(args)} = ANY(tool_names)")
    if has_error is True:
        clauses.append(
            "(has_error = TRUE OR (search_tsv IS NULL AND ("
            "outcome <> 'completed' OR (error IS NOT NULL AND btrim(error) <> '') OR status >= 400)))"
        )
    elif has_error is False:
        clauses.append(
            "(has_error = FALSE AND (search_tsv IS NOT NULL OR ("
            "outcome = 'completed' AND (error IS NULL OR btrim(error) = '') AND (status IS NULL OR status < 400))))"
        )
    if cache_miss is True:
        clauses.append(
            "(cache_miss = TRUE OR (search_tsv IS NULL AND "
            "(cache_read_tokens IS NOT NULL OR cache_write_tokens IS NOT NULL) AND "
            "COALESCE(cache_read_tokens, 0) = 0 AND "
            "(COALESCE(cache_write_tokens, 0) > 0 OR COALESCE(input_tokens, 0) > 0)))"
        )
    elif cache_miss is False:
        clauses.append(
            "(cache_miss = FALSE AND (search_tsv IS NOT NULL OR NOT ("
            "(cache_read_tokens IS NOT NULL OR cache_write_tokens IS NOT NULL) AND "
            "COALESCE(cache_read_tokens, 0) = 0 AND "
            "(COALESCE(cache_write_tokens, 0) > 0 OR COALESCE(input_tokens, 0) > 0))))"
        )
    since_dt = _parse_iso(since, "since")
    until_dt = _parse_iso(until, "until")
    if since_dt is not None:
        args.append(since_dt)
        clauses.append(f"started_at >= ${len(args)}")
    if until_dt is not None:
        args.append(until_dt)
        clauses.append(f"started_at < ${len(args)}")

    count_where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    count_args = list(args)

    if cursor_id is not None:
        args.append(int(cursor_id))
        clauses.append(f"id < ${len(args)}")

    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    args.append(limit + 1)

    should_count = (cursor_id is None) if include_total is None else bool(include_total)

    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        rows = await conn.fetch(
            f"""
            SELECT id, task_id, agent_id, route_id, started_at, duration_ms, ttfb_ms,
                   model, status, outcome, error, tool_names,
                   input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,
                   cache_miss, usage, response_body
            FROM llm_requests
            {where}
            ORDER BY id DESC
            LIMIT ${len(args)}
            """,
            *args,
        )
        has_more = len(rows) > limit
        page = rows[:limit]
        if cursor_id is None and not has_more:
            total_estimate = len(page)
        elif should_count:
            count_limit_param = len(count_args) + 1
            total_estimate = int(
                await conn.fetchval(
                    f"SELECT count(*) FROM (SELECT 1 FROM llm_requests{count_where} LIMIT ${count_limit_param}) _bounded",
                    *count_args,
                    MAX_TOTAL_COUNT_SCAN,
                )
                or 0
            )
        else:
            total_estimate = len(page) + (1 if has_more else 0)

    items: list[dict[str, Any]] = []
    for row in page:
        cache = _compute_cache_metrics(row["input_tokens"], row["cache_read_tokens"], row["cache_write_tokens"])
        usage = json.loads(row["usage"]) if isinstance(row["usage"], str) else row["usage"]
        ctx = _compute_context_window(
            row["input_tokens"], row["output_tokens"], row["cache_read_tokens"], row["cache_write_tokens"], usage
        )
        resp = json.loads(row["response_body"]) if isinstance(row["response_body"], str) else row["response_body"]
        err_clean, _ = redact_secret_text(row["error"]) if isinstance(row["error"], str) else (None, False)
        tools = list(row["tool_names"] or [])
        items.append({
            "id": int(row["id"]),
            "task_id": row["task_id"],
            "agent_id": str(row["agent_id"]),
            "route_id": str(row["route_id"]),
            "started_at": row["started_at"].isoformat() if isinstance(row["started_at"], datetime) else str(row["started_at"]),
            "duration_ms": row["duration_ms"],
            "ttfb_ms": row["ttfb_ms"],
            "model": row["model"],
            "status": row["status"],
            "outcome": str(row["outcome"]),
            "error": err_clean,
            "tool_names": tools,
            "input_tokens": row["input_tokens"],
            "output_tokens": row["output_tokens"],
            "cache_read_tokens": row["cache_read_tokens"],
            "cache_write_tokens": row["cache_write_tokens"],
            "cache_hit_ratio": cache["hit_ratio"],
            "cache_miss": cache["status"] == "miss",
            "context_window_ratio": ctx["occupancy_ratio"],
            "snippet": _structured_snippet(err_clean, row["model"], tools, resp),
        })

    return {
        "items": items,
        "next_cursor_id": items[-1]["id"] if has_more and items else None,
        "total_matched_estimate": total_estimate,
    }


async def get_waterfall(
    *,
    task_id: str,
    include_subworkers: bool = True,
    limit: int = 200,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any]:
    """Return multi-worker Gantt Waterfall timeline aligned on a single wall-clock axis."""
    pool = pool or get_pool()
    limit = max(1, min(int(limit), 500))
    task_id = task_id.strip()
    if not task_id:
        raise PublicOpError(ErrorCode.INVALID, "task_id is required")

    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        rows = await conn.fetch(
            """
            SELECT req.id, req.route_id, req.agent_id, req.started_at, req.duration_ms, req.ttfb_ms,
                   req.model, req.outcome, req.has_error, req.tool_names,
                   req.input_tokens, req.output_tokens, req.cache_read_tokens, req.cache_write_tokens,
                   req.cache_miss, route.role
            FROM llm_requests req
            JOIN llm_request_routes route ON route.id = req.route_id
            WHERE req.task_id = $1
            ORDER BY req.started_at ASC, req.id ASC
            LIMIT $2
            """,
            task_id,
            limit,
        )
        if rows:
            dedup = await db_llm_requests.blob_dedup_stats(
                conn, request_ids=[int(row["id"]) for row in rows]
            )
        else:
            dedup = {"logical_bytes": 0, "compressed_bytes": 0, "saving_ratio": 0.0, "blob_count": 0}

    if not rows:
        return {
            "task_id": task_id,
            "axis_start_at": None,
            "axis_end_at": None,
            "total_duration_ms": 0,
            "lanes": [],
            "dedup_stats": {
                "logical_bytes": dedup["logical_bytes"],
                "compressed_bytes": dedup["compressed_bytes"],
                "saving_ratio": dedup["saving_ratio"],
            },
        }

    axis_start = min(row["started_at"] for row in rows)
    axis_end_ms = 0
    for row in rows:
        offset = int((row["started_at"] - axis_start).total_seconds() * 1000)
        end = offset + max(0, int(row["duration_ms"] or 0))
        if end > axis_end_ms:
            axis_end_ms = end
    axis_end = datetime.fromtimestamp(axis_start.timestamp() + axis_end_ms / 1000.0, tz=timezone.utc)

    lanes_by_agent: dict[str, dict[str, Any]] = {}
    first_agent_id = str(rows[0]["agent_id"])
    for row in rows:
        agent_id = str(row["agent_id"])
        role = str(row["role"] or "worker")
        if not include_subworkers and agent_id != first_agent_id and role not in ("manager", "task_manager", "planner"):
            continue
        lane = lanes_by_agent.get(agent_id)
        if lane is None:
            lane = {
                "agent_id": agent_id,
                "role": role,
                "label": f"{role}:{agent_id}",
                "parent_agent_id": None if agent_id == first_agent_id else first_agent_id,
                "spans": [],
            }
            lanes_by_agent[agent_id] = lane
        offset_ms = max(0, int((row["started_at"] - axis_start).total_seconds() * 1000))
        lane["spans"].append({
            "request_id": int(row["id"]),
            "turn_index": len(lane["spans"]) + 1,
            "started_at": row["started_at"].isoformat(),
            "offset_ms": offset_ms,
            "duration_ms": int(row["duration_ms"] or 0),
            "ttfb_ms": row["ttfb_ms"],
            "model": row["model"],
            "outcome": str(row["outcome"]),
            "has_error": bool(row["has_error"]),
            "tool_names": list(row["tool_names"] or []),
            "input_tokens": row["input_tokens"],
            "output_tokens": row["output_tokens"],
            "cache_read_tokens": row["cache_read_tokens"],
            "cache_write_tokens": row["cache_write_tokens"],
            "cache_miss": bool(row["cache_miss"]),
        })

    return {
        "task_id": task_id,
        "axis_start_at": axis_start.isoformat(),
        "axis_end_at": axis_end.isoformat(),
        "total_duration_ms": axis_end_ms,
        "lanes": list(lanes_by_agent.values()),
        "dedup_stats": {
            "logical_bytes": dedup["logical_bytes"],
            "compressed_bytes": dedup["compressed_bytes"],
            "saving_ratio": dedup["saving_ratio"],
        },
    }


async def get_request_detail(
    *,
    request_id: int,
    include_raw_json: bool = False,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any]:
    """Return structured, secret-redacted per-turn inspection payload for one LLM request."""
    pool = pool or get_pool()
    try:
        row = await db_llm_requests.get_request(int(request_id), pool=pool)
    except db_llm_requests.MissingRequestPart as exc:
        raise PublicOpError(
            ErrorCode.UNAVAILABLE,
            f"missing_request_part: model request {exc.request_id} body is incomplete (referenced parts are missing or evicted)",
            details={
                "reason": "missing_request_part",
                "request_id": exc.request_id,
                "missing_parts": list(exc.missing_parts),
            },
        ) from None
    if row is None:
        raise PublicOpError(
            ErrorCode.NOT_FOUND,
            f"model request {request_id} not found",
            details={"reason": "record_not_found", "request_id": int(request_id)},
        )

    sanitized_req_body, _ = sanitize_payload(row.get("request_body"))
    sanitized_resp_body, _ = sanitize_payload(row.get("response_body"))
    err_clean, _ = redact_secret_text(row["error"]) if isinstance(row.get("error"), str) else (None, False)

    path = str(row.get("path") or "")
    system_blocks = _extract_system_blocks(sanitized_req_body, path)
    tools_schema = _extract_tools_schema(sanitized_req_body)
    messages = _extract_messages(sanitized_req_body, path)
    thinking_blocks, response_blocks = _extract_thinking_and_response(sanitized_resp_body)

    cache = _compute_cache_metrics(
        row.get("input_tokens"), row.get("cache_read_tokens"), row.get("cache_write_tokens")
    )
    context_window = _compute_context_window(
        row.get("input_tokens"),
        row.get("output_tokens"),
        row.get("cache_read_tokens"),
        row.get("cache_write_tokens"),
        row.get("usage"),
    )

    prev_id: int | None = None
    next_id: int | None = None
    async with pool.acquire() as conn:
        started_dt = _parse_iso(row.get("started_at"), "started_at")
        if started_dt is not None:
            prev_id = await conn.fetchval(
                """
                SELECT id FROM llm_requests
                WHERE route_id = $1 AND (started_at, id) < ($2, $3)
                ORDER BY started_at DESC, id DESC LIMIT 1
                """,
                row["route_id"],
                started_dt,
                int(request_id),
            )
            next_id = await conn.fetchval(
                """
                SELECT id FROM llm_requests
                WHERE route_id = $1 AND (started_at, id) > ($2, $3)
                ORDER BY started_at ASC, id ASC LIMIT 1
                """,
                row["route_id"],
                started_dt,
                int(request_id),
            )

    detail: dict[str, Any] = {
        "metadata": {
            "id": int(row["id"]),
            "route_id": row["route_id"],
            "task_id": row.get("task_id"),
            "agent_id": row["agent_id"],
            "started_at": row["started_at"],
            "duration_ms": row.get("duration_ms"),
            "ttfb_ms": row.get("ttfb_ms"),
            "model": row.get("model"),
            "status": row.get("status"),
            "outcome": row["outcome"],
            "error": err_clean,
            "path": path,
            "kind": row["kind"],
            "stream": row.get("stream"),
            "route": row.get("route"),
        },
        "system_blocks": system_blocks,
        "tools_schema": tools_schema,
        "messages": messages,
        "thinking_blocks": thinking_blocks,
        "response_blocks": response_blocks,
        "usage": {
            "input_tokens": row.get("input_tokens"),
            "output_tokens": row.get("output_tokens"),
            "cache_read_tokens": row.get("cache_read_tokens"),
            "cache_write_tokens": row.get("cache_write_tokens"),
            "raw": row.get("usage"),
        },
        "context_window": context_window,
        "cache": cache,
        "prev_request_id": int(prev_id) if prev_id is not None else None,
        "next_request_id": int(next_id) if next_id is not None else None,
        "body_sanitized": True,
    }
    if include_raw_json:
        detail["raw_request_json"] = sanitized_req_body
        detail["raw_response_json"] = sanitized_resp_body
    return {"request": detail}


def _unified_text_diff(before: str, after: str, *, label: str) -> str:
    lines = list(
        difflib.unified_diff(
            before.splitlines(),
            after.splitlines(),
            fromfile=f"{label}:turn_n",
            tofile=f"{label}:turn_n+1",
            lineterm="",
            n=2,
        )
    )
    text = "\n".join(lines)
    if len(text) > MAX_DIFF_TEXT_CHARS:
        text = text[:MAX_DIFF_TEXT_CHARS] + "\n... [truncated]"
    return text


def diff_turns_payload(base_row: Mapping[str, Any], target_row: Mapping[str, Any]) -> dict[str, Any]:
    """Pure adjacent-turn Prompt Diff computing KV-cache prefix break point and token delta.

    Compares ``system`` -> ``tools`` -> ``messages[0..k]`` in KV-cache prefix order using O(1)
    content_hash checks first, falling back to unified diff only on diverged blocks.
    """
    base_body, _ = sanitize_payload(base_row.get("request_body"))
    target_body, _ = sanitize_payload(target_row.get("request_body"))
    base_path = str(base_row.get("path") or "/v1/messages")
    target_path = str(target_row.get("path") or base_path)

    base_sys = _extract_system_blocks(base_body, base_path)
    target_sys = _extract_system_blocks(target_body, target_path)
    base_tools = _extract_tools_schema(base_body)
    target_tools = _extract_tools_schema(target_body)
    base_msgs = _extract_messages(base_body, base_path)
    target_msgs = _extract_messages(target_body, target_path)

    prefix_broken = False
    first_diverged_section: str | None = None
    first_diverged_index: int | None = None

    # 1. Compare system blocks
    system_diff: str | None = None
    sys_hashes_base = [b["content_hash"] for b in base_sys]
    sys_hashes_target = [b["content_hash"] for b in target_sys]
    if sys_hashes_base != sys_hashes_target:
        prefix_broken = True
        first_diverged_section = "system"
        first_diverged_index = next(
            (i for i in range(max(len(sys_hashes_base), len(sys_hashes_target)))
             if i >= len(sys_hashes_base) or i >= len(sys_hashes_target) or sys_hashes_base[i] != sys_hashes_target[i]),
            0,
        )
        before_sys_txt = "\n\n".join(b["text"] for b in base_sys)
        after_sys_txt = "\n\n".join(b["text"] for b in target_sys)
        system_diff = _unified_text_diff(before_sys_txt, after_sys_txt, label="system")

    # 2. Compare tools schema
    base_tool_map = {t["name"]: t for t in base_tools if t["name"]}
    target_tool_map = {t["name"]: t for t in target_tools if t["name"]}
    tools_added = sorted(set(target_tool_map) - set(base_tool_map))
    tools_removed = sorted(set(base_tool_map) - set(target_tool_map))
    tools_modified = sorted(
        name for name in (set(base_tool_map) & set(target_tool_map))
        if base_tool_map[name]["content_hash"] != target_tool_map[name]["content_hash"]
    )
    tool_hashes_base = [t["content_hash"] for t in base_tools]
    tool_hashes_target = [t["content_hash"] for t in target_tools]
    if not prefix_broken and tool_hashes_base != tool_hashes_target:
        prefix_broken = True
        first_diverged_section = "tools"
        first_diverged_index = next(
            (i for i in range(max(len(tool_hashes_base), len(tool_hashes_target)))
             if i >= len(tool_hashes_base) or i >= len(tool_hashes_target) or tool_hashes_base[i] != tool_hashes_target[i]),
            0,
        )

    # 3. Compare messages prefix [0 .. len(base_msgs)-1]
    messages_mutated: list[dict[str, Any]] = []
    common_len = min(len(base_msgs), len(target_msgs))
    for i in range(common_len):
        if base_msgs[i]["content_hash"] != target_msgs[i]["content_hash"]:
            if not prefix_broken:
                prefix_broken = True
                first_diverged_section = "messages"
                first_diverged_index = i
            before_txt = _flatten_text(base_msgs[i]["blocks"], max_chars=4000)
            after_txt = _flatten_text(target_msgs[i]["blocks"], max_chars=4000)
            messages_mutated.append({
                "index": i,
                "role": target_msgs[i]["role"],
                "summary_diff": _unified_text_diff(before_txt, after_txt, label=f"message[{i}]"),
            })
    if len(target_msgs) < len(base_msgs) and not prefix_broken:
        prefix_broken = True
        first_diverged_section = "messages"
        first_diverged_index = len(target_msgs)

    messages_added_count = max(0, len(target_msgs) - len(base_msgs))

    # Token delta & bloat cause
    base_in = int(base_row.get("input_tokens") or 0)
    target_in = int(target_row.get("input_tokens") or 0)
    base_cr = int(base_row.get("cache_read_tokens") or 0)
    target_cr = int(target_row.get("cache_read_tokens") or 0)
    base_cw = int(base_row.get("cache_write_tokens") or 0)
    target_cw = int(target_row.get("cache_write_tokens") or 0)

    bloat_cause: str | None = None
    if prefix_broken:
        bloat_cause = f"kv_cache_prefix_broken_at_{first_diverged_section}[{first_diverged_index}]"
    elif messages_added_count > 0:
        added_chars = sum(m["char_count"] for m in target_msgs[len(base_msgs):])
        bloat_cause = f"appended_{messages_added_count}_messages_{added_chars}_chars"

    return {
        "base_request_id": int(base_row["id"]),
        "target_request_id": int(target_row["id"]),
        "prefix_broken": prefix_broken,
        "first_diverged_section": first_diverged_section,
        "first_diverged_index": first_diverged_index,
        "token_delta": {
            "input_delta": target_in - base_in,
            "cache_read_delta": target_cr - base_cr,
            "cache_write_delta": target_cw - base_cw,
            "estimated_bloat_cause": bloat_cause,
        },
        "sections": {
            "system_diff": system_diff,
            "tools_added": tools_added,
            "tools_removed": tools_removed,
            "tools_modified": tools_modified,
            "messages_added_count": messages_added_count,
            "messages_mutated": messages_mutated,
        },
    }


async def diff_turns(
    *,
    base_request_id: int,
    target_request_id: int,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any]:
    """Load two recorded requests and compute their adjacent-turn Prompt Diff."""
    pool = pool or get_pool()
    try:
        base_row = await db_llm_requests.get_request(int(base_request_id), pool=pool)
    except db_llm_requests.MissingRequestPart as exc:
        raise PublicOpError(
            ErrorCode.UNAVAILABLE,
            f"missing_request_part: base model request {exc.request_id} body is incomplete (referenced parts are missing or evicted)",
            details={
                "reason": "missing_request_part",
                "request_id": exc.request_id,
                "missing_parts": list(exc.missing_parts),
            },
        ) from None
    if base_row is None:
        raise PublicOpError(
            ErrorCode.NOT_FOUND,
            f"base model request {base_request_id} not found",
            details={"reason": "record_not_found", "request_id": int(base_request_id)},
        )
    try:
        target_row = await db_llm_requests.get_request(int(target_request_id), pool=pool)
    except db_llm_requests.MissingRequestPart as exc:
        raise PublicOpError(
            ErrorCode.UNAVAILABLE,
            f"missing_request_part: target model request {exc.request_id} body is incomplete (referenced parts are missing or evicted)",
            details={
                "reason": "missing_request_part",
                "request_id": exc.request_id,
                "missing_parts": list(exc.missing_parts),
            },
        ) from None
    if target_row is None:
        raise PublicOpError(
            ErrorCode.NOT_FOUND,
            f"target model request {target_request_id} not found",
            details={"reason": "record_not_found", "request_id": int(target_request_id)},
        )
    return diff_turns_payload(base_row, target_row)
