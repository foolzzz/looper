"""Read-only, secret-redacted Agent & MCP self-debug tools for LLM traces.

Mounted dynamically by ``ManagerOps._with_trace_tools`` ONLY when ``workbench.trace_mcp_tools.enabled``
is true (default False, keeping default-off tool lists byte-identical).
Enforces a hard 32 KiB response cap so agents cannot blow up their context window.
"""

from __future__ import annotations

import json
from typing import Any

from ..llmrec import trace_inspector
from . import Call, OpError, PublicOpError, Risk, Tool

TRACE_SEARCH_TOOL_NAME = "looper_trace_search"
TRACE_GET_REQUEST_TOOL_NAME = "looper_trace_get_request"
TRACE_DIFF_TURNS_TOOL_NAME = "looper_trace_diff_turns"

MAX_TOOL_RESPONSE_BYTES = 32 * 1024
DEFAULT_GET_MAX_CHARS = 16_000
HARD_GET_MAX_CHARS = 24_000


def _rethrow_op_error(exc: PublicOpError) -> None:
    raise OpError(exc.code, str(exc), details=exc.details) from None


def _cap_payload(payload: dict[str, Any], *, max_bytes: int = MAX_TOOL_RESPONSE_BYTES) -> dict[str, Any]:
    encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if len(encoded) <= max_bytes:
        return payload
    preview = encoded[: max_bytes - 256].decode("utf-8", errors="ignore")
    return {
        "truncated": True,
        "max_bytes": max_bytes,
        "original_bytes": len(encoded),
        "preview": preview,
    }


async def enabled() -> bool:
    return await trace_inspector.is_trace_mcp_tools_enabled()


async def _run_trace_search(call: Call) -> dict[str, Any]:
    args = call.arguments
    try:
        await trace_inspector.require_trace_mcp_tools_enabled()
        limit = max(1, min(int(args.get("limit") or 10), 20))
        res = await trace_inspector.search_traces(
            query=args.get("query"),
            task_id=args.get("task_id"),
            agent_id=args.get("agent_id"),
            tool_name=args.get("tool_name"),
            has_error=args.get("has_error"),
            cache_miss=args.get("cache_miss"),
            limit=limit,
        )
        return _cap_payload(res)
    except PublicOpError as exc:
        _rethrow_op_error(exc)
        raise  # pragma: no cover


async def _run_trace_get_request(call: Call) -> dict[str, Any]:
    args = call.arguments
    try:
        await trace_inspector.require_trace_mcp_tools_enabled()
        res = await trace_inspector.get_request_detail(
            request_id=int(args["request_id"]),
            include_raw_json=False,
        )
        full = res["request"]
        wanted = set(args.get("sections") or ["metadata", "usage", "cache", "context_window"])
        max_chars = max(500, min(int(args.get("max_chars") or DEFAULT_GET_MAX_CHARS), HARD_GET_MAX_CHARS))

        section_map = {
            "metadata": "metadata",
            "system": "system_blocks",
            "tools": "tools_schema",
            "messages": "messages",
            "thinking": "thinking_blocks",
            "response": "response_blocks",
            "usage": "usage",
        }
        out: dict[str, Any] = {
            "body_sanitized": True,
            "cache": full.get("cache"),
            "context_window": full.get("context_window"),
            "prev_request_id": full.get("prev_request_id"),
            "next_request_id": full.get("next_request_id"),
        }
        for key in wanted:
            src_key = section_map.get(key)
            if src_key and src_key in full:
                out[src_key] = full[src_key]
        return _cap_payload(out, max_bytes=min(MAX_TOOL_RESPONSE_BYTES, max_chars + 4096))
    except PublicOpError as exc:
        _rethrow_op_error(exc)
        raise  # pragma: no cover


async def _run_trace_diff_turns(call: Call) -> dict[str, Any]:
    args = call.arguments
    try:
        await trace_inspector.require_trace_mcp_tools_enabled()
        res = await trace_inspector.diff_turns(
            base_request_id=int(args["base_request_id"]),
            target_request_id=int(args["target_request_id"]),
        )
        return _cap_payload(res)
    except PublicOpError as exc:
        _rethrow_op_error(exc)
        raise  # pragma: no cover


TRACE_SEARCH_TOOL = Tool(
    name=TRACE_SEARCH_TOOL_NAME,
    description=(
        "Search secret-redacted recorded LLM traces using PostgreSQL full-text search and filters "
        "(task_id, agent_id, tool_name, has_error, cache_miss). Read-only."
    ),
    schema={
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "query": {"type": ["string", "null"], "maxLength": 500},
            "task_id": {"type": ["string", "null"], "maxLength": 128},
            "agent_id": {"type": ["string", "null"], "maxLength": 128},
            "tool_name": {"type": ["string", "null"], "maxLength": 128},
            "has_error": {"type": ["boolean", "null"]},
            "cache_miss": {"type": ["boolean", "null"]},
            "limit": {"type": "integer", "minimum": 1, "maximum": 20},
        },
    },
    risk=Risk.READ,
    run=_run_trace_search,
)

TRACE_GET_REQUEST_TOOL = Tool(
    name=TRACE_GET_REQUEST_TOOL_NAME,
    description=(
        "Inspect a single secret-redacted LLM request by ID, returning requested sections "
        "(metadata, system, tools, messages, thinking, usage) with cache hit/miss and context occupancy. Read-only."
    ),
    schema={
        "type": "object",
        "required": ["request_id"],
        "additionalProperties": False,
        "properties": {
            "request_id": {"type": "integer", "minimum": 1},
            "sections": {
                "type": "array",
                "items": {
                    "type": "string",
                    "enum": ["metadata", "system", "tools", "messages", "thinking", "response", "usage"],
                },
                "maxItems": 7,
            },
            "max_chars": {"type": "integer", "minimum": 500, "maximum": HARD_GET_MAX_CHARS},
        },
    },
    risk=Risk.READ,
    run=_run_trace_get_request,
)

TRACE_DIFF_TURNS_TOOL = Tool(
    name=TRACE_DIFF_TURNS_TOOL_NAME,
    description=(
        "Diff two recorded LLM requests (Turn N vs Turn N+1) to pinpoint where the KV-cache prefix "
        "diverged and what caused token growth. Read-only."
    ),
    schema={
        "type": "object",
        "required": ["base_request_id", "target_request_id"],
        "additionalProperties": False,
        "properties": {
            "base_request_id": {"type": "integer", "minimum": 1},
            "target_request_id": {"type": "integer", "minimum": 1},
        },
    },
    risk=Risk.READ,
    run=_run_trace_diff_turns,
)

TOOLS: tuple[Tool, ...] = (TRACE_SEARCH_TOOL, TRACE_GET_REQUEST_TOOL, TRACE_DIFF_TURNS_TOOL)
TOOL_NAMES: tuple[str, ...] = tuple(tool.name for tool in TOOLS)
