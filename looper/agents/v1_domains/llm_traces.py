"""Operator-only Magpie-style LLM Trace Inspector & Prompt Diff API (`/api/v1/llm_traces/*`)."""

from __future__ import annotations

import logging
from typing import Any

from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _STR, _array, _object
from ..llmrec import trace_inspector
from ..ops import ErrorCode, OpError, PublicOpError
from ..ops.service import _plain

logger = logging.getLogger(__name__)

_NULL_INT: dict[str, Any] = {"type": ["integer", "null"]}
_NUM: dict[str, Any] = {"type": "number"}
_OPEN_OBJ: dict[str, Any] = {"type": "object", "additionalProperties": True}

_SEARCH_ITEM = _object(
    {
        "id": _INT,
        "task_id": _NULL_STR,
        "agent_id": _STR,
        "route_id": _STR,
        "started_at": _STR,
        "duration_ms": _NULL_INT,
        "ttfb_ms": _NULL_INT,
        "model": _NULL_STR,
        "status": _NULL_INT,
        "outcome": _STR,
        "error": _NULL_STR,
        "tool_names": _array(_STR),
        "input_tokens": _NULL_INT,
        "output_tokens": _NULL_INT,
        "cache_read_tokens": _NULL_INT,
        "cache_write_tokens": _NULL_INT,
        "cache_hit_ratio": _NUM,
        "cache_miss": _BOOL,
        "context_window_ratio": _NUM,
        "snippet": _STR,
    },
    closed=True,
)

_WATERFALL_SPAN = _object(
    {
        "request_id": _INT,
        "turn_index": _INT,
        "started_at": _STR,
        "offset_ms": _INT,
        "duration_ms": _INT,
        "ttfb_ms": _NULL_INT,
        "model": _NULL_STR,
        "outcome": _STR,
        "has_error": _BOOL,
        "tool_names": _array(_STR),
        "input_tokens": _NULL_INT,
        "output_tokens": _NULL_INT,
        "cache_read_tokens": _NULL_INT,
        "cache_write_tokens": _NULL_INT,
        "cache_miss": _BOOL,
    },
    closed=True,
)

_WATERFALL_LANE = _object(
    {
        "agent_id": _STR,
        "role": _STR,
        "label": _STR,
        "parent_agent_id": _NULL_STR,
        "spans": _array(_WATERFALL_SPAN),
    },
    closed=True,
)

_DEDUP_STATS = _object(
    {
        "logical_bytes": _INT,
        "compressed_bytes": _INT,
        "saving_ratio": _NUM,
    },
    closed=True,
)

_DIFF_MUTATED = _object(
    {
        "index": _INT,
        "role": _STR,
        "summary_diff": _STR,
    },
    closed=True,
)

_DIFF_RES = _object(
    {
        "base_request_id": _INT,
        "target_request_id": _INT,
        "prefix_broken": _BOOL,
        "first_diverged_section": {"type": ["string", "null"], "enum": ["system", "tools", "messages", None]},
        "first_diverged_index": _NULL_INT,
        "token_delta": _object(
            {
                "input_delta": _INT,
                "cache_read_delta": _INT,
                "cache_write_delta": _INT,
                "estimated_bloat_cause": _NULL_STR,
            },
            closed=True,
        ),
        "sections": _object(
            {
                "system_diff": _NULL_STR,
                "tools_added": _array(_STR),
                "tools_removed": _array(_STR),
                "tools_modified": _array(_STR),
                "messages_added_count": _INT,
                "messages_mutated": _array(_DIFF_MUTATED),
            },
            closed=True,
        ),
    },
    closed=True,
)

RESULTS: dict[str, Any] = {}

OPERATIONS = (
    Operation(
        "llm_traces.search",
        "POST",
        "/api/v1/llm_traces/search",
        "Full-text and structured search over recorded LLM traces.",
        "Full-text and structured search over recorded LLM traces. Uses PostgreSQL GIN tsvector with filters for task, agent, model, tool, error, and cache miss.",
        _object(
            {
                "query": _NULL_STR,
                "task_id": _NULL_STR,
                "agent_id": _NULL_STR,
                "model": _NULL_STR,
                "tool_name": _NULL_STR,
                "has_error": {"type": ["boolean", "null"]},
                "cache_miss": {"type": ["boolean", "null"]},
                "since": _NULL_STR,
                "until": _NULL_STR,
                "cursor_id": {"type": ["integer", "null"], "minimum": 1},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                "include_total": {"type": ["boolean", "null"]},
            },
            [],
            closed=True,
        ),
        _object(
            {
                "items": _array(_SEARCH_ITEM),
                "next_cursor_id": _NULL_INT,
                "total_matched_estimate": _INT,
            },
            closed=True,
        ),
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "llm_traces.waterfall",
        "POST",
        "/api/v1/llm_traces/waterfall",
        "Build a multi-worker Gantt Waterfall timeline for a task's LLM traces.",
        "Build a multi-worker Gantt Waterfall timeline for a task's LLM traces. Returns wall-clock aligned spans and cross-route blob deduplication stats.",
        _object(
            {
                "task_id": {**_STR, "minLength": 1},
                "include_subworkers": _BOOL,
                "limit": {"type": "integer", "minimum": 1, "maximum": 500},
            },
            ["task_id"],
            closed=True,
        ),
        _object(
            {
                "task_id": _STR,
                "axis_start_at": _NULL_STR,
                "axis_end_at": _NULL_STR,
                "total_duration_ms": _INT,
                "lanes": _array(_WATERFALL_LANE),
                "dedup_stats": _DEDUP_STATS,
            },
            closed=True,
        ),
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "llm_traces.request_detail",
        "POST",
        "/api/v1/llm_traces/request_detail",
        "Inspect one recorded LLM request in structured, secret-redacted sections.",
        "Inspect one recorded LLM request in structured, secret-redacted sections. Returns system blocks, tools schema, messages, thinking, response, cache hit/miss and context occupancy.",
        _object(
            {
                "request_id": {
                    "oneOf": [
                        {"type": "integer", "minimum": 1},
                        {"type": "string", "pattern": "^[1-9][0-9]*$"},
                    ]
                },
                "include_raw_json": _BOOL,
            },
            ["request_id"],
            closed=True,
        ),
        _object({"request": _OPEN_OBJ}, closed=True),
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "llm_traces.diff_turns",
        "POST",
        "/api/v1/llm_traces/diff_turns",
        "Compute an adjacent-turn Prompt Diff to locate KV-cache prefix breaks and token bloat.",
        "Compute an adjacent-turn Prompt Diff to locate KV-cache prefix breaks and token bloat. Compares two recorded LLM requests in system -> tools -> messages prefix order.",
        _object(
            {
                "base_request_id": {
                    "oneOf": [
                        {"type": "integer", "minimum": 1},
                        {"type": "string", "pattern": "^[1-9][0-9]*$"},
                    ]
                },
                "target_request_id": {
                    "oneOf": [
                        {"type": "integer", "minimum": 1},
                        {"type": "string", "pattern": "^[1-9][0-9]*$"},
                    ]
                },
            },
            ["base_request_id", "target_request_id"],
            closed=True,
        ),
        _DIFF_RES,
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
)


def _parse_positive_request_id(value: Any, field: str) -> int:
    if type(value) is int and value >= 1:
        return value
    if isinstance(value, str):
        raw = value.strip()
        if raw.isdigit() and not raw.startswith("0"):
            return int(raw)
    raise OpError(ErrorCode.INVALID, f"{field} must be a positive integer", field=field)


async def run(
    server: Any,
    operation: Operation,
    arguments: dict[str, Any],
    principal: Any,
    headers: Any,
) -> dict[str, Any]:
    del server, principal, headers
    try:
        await trace_inspector.require_trace_inspector_enabled()
        op_id = operation.operation_id
        if op_id == "llm_traces.search":
            res = await trace_inspector.search_traces(
                query=arguments.get("query"),
                task_id=arguments.get("task_id"),
                agent_id=arguments.get("agent_id"),
                model=arguments.get("model"),
                tool_name=arguments.get("tool_name"),
                has_error=arguments.get("has_error"),
                cache_miss=arguments.get("cache_miss"),
                since=arguments.get("since"),
                until=arguments.get("until"),
                cursor_id=arguments.get("cursor_id"),
                limit=int(arguments.get("limit") or 30),
                include_total=arguments.get("include_total"),
            )
            return _plain(res)
        if op_id == "llm_traces.waterfall":
            res = await trace_inspector.get_waterfall(
                task_id=str(arguments["task_id"]),
                include_subworkers=bool(arguments.get("include_subworkers", True)),
                limit=int(arguments.get("limit") or 200),
            )
            return _plain(res)
        if op_id == "llm_traces.request_detail":
            res = await trace_inspector.get_request_detail(
                request_id=_parse_positive_request_id(arguments["request_id"], "request_id"),
                include_raw_json=bool(arguments.get("include_raw_json", False)),
            )
            return _plain(res)
        if op_id == "llm_traces.diff_turns":
            res = await trace_inspector.diff_turns(
                base_request_id=_parse_positive_request_id(arguments["base_request_id"], "base_request_id"),
                target_request_id=_parse_positive_request_id(arguments["target_request_id"], "target_request_id"),
            )
            return _plain(res)
    except PublicOpError:
        raise
    except OpError:
        raise
    except Exception as exc:
        logger.warning("llm_traces operation failed op=%s error_type=%s", operation.operation_id, type(exc).__name__)
        raise OpError(ErrorCode.UNAVAILABLE, "trace inspector unavailable") from None
    raise OpError(ErrorCode.NOT_FOUND, f"unknown llm_traces operation: {operation.operation_id}")
