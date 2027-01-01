"""Operator `/api/v1/live_workers/*` endpoints (frozen Wave 2 ⇄ Wave 3 wire contract)."""

from __future__ import annotations

from typing import Any

from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _OBJ, _STR, _array, _object
from ..managers_api import DEFAULT_MANAGER_ID
from ..ops import ErrorCode, OpError

_NULL_BOOL: dict[str, Any] = {"type": ["boolean", "null"]}
_NULL_INT: dict[str, Any] = {"type": ["integer", "null"]}
_NUM: dict[str, Any] = {"type": "number"}

_WORKER_FIELDS: dict[str, Any] = {
    "dispatch_id": _STR,
    "task_id": _NULL_STR,
    "manager_id": _STR,
    "seat_key": _STR,
    "role_kind": {"type": "string", "enum": ["work", "review"]},
    "role_key": _STR,
    "role_charter": _STR,
    "title": _STR,
    "spec": _STR,
    "state": {"type": "string", "enum": ["starting", "working", "idle", "stopping", "released", "failed"]},
    "transport_mode": {"type": "string", "enum": ["duplex_chat", "per_turn_fallback"]},
    "worktree_mode": {"type": "string", "enum": ["shared", "worktree"]},
    "work_dir": _STR,
    "owned_paths": _array(_STR),
    "turn_count": _INT,
    "cached_input_tokens": _INT,
    "total_input_tokens": _INT,
    "cache_hit_ratio": _NUM,
    "review_mode": {"type": "string", "enum": ["async", "on_demand"]},
    "review_verdict": {"type": ["string", "null"], "enum": ["pending", "approved", "changes_requested", None]},
    "last_reviewed_sha": _NULL_STR,
    "fast_fix_rounds": _INT,
    "last_outcome": {"type": ["string", "null"], "enum": ["succeeded", "failed", None]},
    "last_summary": _NULL_STR,
    "files_modified": _array(_STR),
    "keep_open": _BOOL,
    "idle_expires_at": _NULL_STR,
    "created_at": _NULL_STR,
    "updated_at": _NULL_STR,
    "ended_at": _NULL_STR,
    "dispatch_kind": {"type": "string", "enum": ["task", "direct_chat", "session"]},
    "specialist_id": _NULL_STR,
    "project_id": _NULL_STR,
    "parent_dispatch_id": _NULL_STR,
    "tree_depth": _INT,
    "chat_session_id": _NULL_STR,
    "memory_version_used": _NULL_INT,
    "active_ms": _INT,
    "cold_start_ms": _INT,
    "output_tokens": _INT,
    "cache_creation_tokens": _INT,
    "cost_usd": _NUM,
    "total_fast_fix_rounds": _INT,
    "review_rejections": _INT,
    "first_pass_approved": _NULL_BOOL,
    "current_activity": _NULL_STR,
    "current_activity_kind": {
        "type": ["string", "null"],
        "enum": ["tool", "thinking", "assistant", "room", "idle", None],
    },
    "current_activity_started_at": _NULL_STR,
}
_WORKER = _object(_WORKER_FIELDS, list(_WORKER_FIELDS))
_WORKER_DETAIL = _object({**_WORKER_FIELDS, "system_prompt": _NULL_STR}, [*_WORKER_FIELDS, "system_prompt"])
_STARTED_WORKER = _object({**_WORKER_FIELDS, "reused": _BOOL}, [*_WORKER_FIELDS, "reused"])

_EVENT = _object({
    "seq": _INT,
    "kind": {"type": "string", "enum": ["turn_start", "assistant", "tool", "steer", "interrupt", "room", "done", "error"]},
    "text": _STR,
    "created_at": _STR,
    "metadata": _OBJ,
}, ["seq", "kind", "text", "created_at"])

_ROOM_MESSAGE = _object({
    "id": _INT,
    "sender_seat": _STR,
    "kind": _STR,
    "body": _STR,
    "created_at": _STR,
}, ["id", "sender_seat", "kind", "body", "created_at"])

_WORKER_SPEC = _object(
    {
        "specialist_id": {"type": "string", "minLength": 1, "maxLength": 96},
        "name": {"type": "string", "minLength": 1, "maxLength": 80},
        "seat_key": {"type": "string", "minLength": 1, "maxLength": 80},
        "role_kind": {"type": "string", "enum": ["work", "review"]},
        "role_key": {"type": "string", "minLength": 1, "maxLength": 64},
        "role_charter": {"type": "string", "maxLength": 4000},
        "title": {"type": "string", "maxLength": 160},
        "spec": {"type": "string", "minLength": 1, "maxLength": 16000},
        "profile_id": {"type": "string", "minLength": 1, "maxLength": 128},
        "allow_smart_routing": _BOOL,
        "worktree_mode": {"type": "string", "enum": ["shared", "worktree"]},
        "work_dir": {"type": "string", "minLength": 1, "maxLength": 512},
        "project_id": {"type": "string", "minLength": 1, "maxLength": 96},
        "parent_dispatch_id": {"type": "string", "minLength": 1, "maxLength": 96},
        "owned_paths": _array(_STR),
        "keep_open": _BOOL,
        "review_mode": {"type": "string", "enum": ["async", "on_demand"]},
        "reuse_existing": _BOOL,
        "fresh_session": _BOOL,
    },
    ["spec"],
    closed=True,
)

_CONSENSUS = _object(
    {
        "ready": _BOOL,
        "agreed_seats": _array(_STR),
        "working_seats": _array(_STR),
        "open_concerns": _array(
            _object(
                {
                    "thread_id": _INT,
                    "message_id": _INT,
                    "from": _STR,
                    "to": _array(_STR),
                    "body_preview": _STR,
                },
                ["thread_id", "message_id", "from", "to", "body_preview"],
            )
        ),
    },
    ["ready", "agreed_seats", "working_seats", "open_concerns"],
)

_LIST_RES = _object(
    {
        "task_id": _STR,
        "coordinator_mode": {"type": "string", "enum": ["planner", "employee"]},
        "coordinator_session_key": _NULL_STR,
        "review_enabled": _BOOL,
        "global_review_enabled": _BOOL,
        "task_review_override": _NULL_BOOL,
        "consensus": _CONSENSUS,
        "workers": _array(_WORKER),
    },
    [
        "task_id",
        "coordinator_mode",
        "coordinator_session_key",
        "review_enabled",
        "global_review_enabled",
        "task_review_override",
        "workers",
    ],
)

_READ_RES = _object(
    {
        "worker": _WORKER_DETAIL,
        "events": _array(_EVENT),
        "room_messages": _array(_ROOM_MESSAGE),
    },
    ["worker", "events", "room_messages"],
)

_START_RES = _object(
    {
        "task_id": _STR,
        "coordinator_session_key": _STR,
        "workers": _array(_STARTED_WORKER),
    },
    ["task_id", "coordinator_session_key", "workers"],
)

_SEND_RES = _object(
    {
        "task_id": _STR,
        "to": _STR,
        "matched_dispatches": _array(_STR),
        "delivery_mode": _STR,
        "interrupt_status": _STR,
        "fallback_reason": _NULL_STR,
        "message_id": {"type": ["integer", "null"]},
    },
    ["task_id", "to", "matched_dispatches", "delivery_mode", "interrupt_status", "message_id"],
)

_STOP_RES = _object(
    {
        "task_id": _STR,
        "stopped": _array(_object({"dispatch_id": _STR, "seat_key": _STR, "state": _STR})),
    },
    ["task_id", "stopped"],
)

_SET_REVIEW_RES = _object(
    {
        "task_id": _NULL_STR,
        "review_enabled": _BOOL,
        "global_review_enabled": _BOOL,
        "task_review_override": _NULL_BOOL,
        "reviewer_dispatch_id": _NULL_STR,
    },
    ["task_id", "review_enabled", "global_review_enabled", "task_review_override", "reviewer_dispatch_id"],
)

RESULTS: dict[str, Any] = {}

OPERATIONS = (
    Operation(
        "live_workers.list",
        "POST",
        "/api/v1/live_workers/list",
        "List live worker seats of a task.",
        "List live worker seats of a task. Includes coordinator mode, cache hit metrics, and review toggle state.",
        _object({"task_id": {"type": "string", "minLength": 1}}, ["task_id"], closed=True),
        _LIST_RES,
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "live_workers.read",
        "POST",
        "/api/v1/live_workers/read",
        "Read one live worker's recent events and room messages.",
        "Read one live worker's recent events and room messages. Includes the worker's startup system prompt, in-memory ring buffer, and task room.",
        _object(
            {
                "dispatch_id": {"type": "string", "minLength": 1},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            ["dispatch_id"],
            closed=True,
        ),
        _READ_RES,
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "live_workers.start",
        "POST",
        "/api/v1/live_workers/start",
        "Start or reuse duplex live workers for a task.",
        "Start or reuse duplex live workers for a task. Creates an employee-coordinated task when task_id is omitted.",
        _object(
            {
                "task_id": {"type": "string", "minLength": 1},
                "manager_id": {"type": "string", "minLength": 1},
                "title": {"type": "string", "minLength": 1, "maxLength": 160},
                "project": {"type": "string", "minLength": 1, "maxLength": 120},
                "work_dir": {"type": "string", "minLength": 1, "maxLength": 512},
                "review_enabled": _BOOL,
                "workers": {"type": "array", "minItems": 1, "items": _WORKER_SPEC},
            },
            ["workers"],
            closed=True,
        ),
        _START_RES,
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "live_workers.send",
        "POST",
        "/api/v1/live_workers/send",
        "Send a follow-up, steer, or interrupt message to live workers.",
        "Send a follow-up, steer, or interrupt message to live workers. Matches by dispatch_id, seat_key, or @group.",
        _object(
            {
                "task_id": {"type": "string", "minLength": 1},
                "to": {"type": "string", "minLength": 1},
                "body": {"type": "string", "minLength": 1, "maxLength": 16000},
                "kind": {"type": "string", "enum": ["instruct", "question", "answer", "status", "review", "fast_fix", "room"]},
                "delivery": {"type": "string", "enum": ["steer", "interrupt", "queue"]},
                "interrupt": _BOOL,
                "keep_open": _BOOL,
            },
            ["task_id", "to", "body"],
            closed=True,
        ),
        _SEND_RES,
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "live_workers.stop",
        "POST",
        "/api/v1/live_workers/stop",
        "Interrupt, release, or kill live workers of a task.",
        "Interrupt, release, or kill live workers of a task. Defaults to releasing all active workers of the task.",
        _object(
            {
                "task_id": {"type": "string", "minLength": 1},
                "dispatch_id": {"type": "string", "minLength": 1},
                "action": {"type": "string", "enum": ["interrupt", "release", "kill"]},
            },
            ["task_id"],
            closed=True,
        ),
        _STOP_RES,
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "live_workers.set_review",
        "POST",
        "/api/v1/live_workers/set_review",
        "Toggle async live reviewer On or Off per task or globally.",
        "Toggle async live reviewer On or Off per task or globally. Releases active reviewers immediately when turned off.",
        _object(
            {
                "enabled": _BOOL,
                "task_id": {"type": "string", "minLength": 1},
                "apply_globally": _BOOL,
            },
            ["enabled"],
            closed=True,
        ),
        _SET_REVIEW_RES,
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
)


def _live_workers(server: Any) -> Any:
    pool = getattr(server, "_live_workers", None) or getattr(server, "live_workers", None)
    if pool is None:
        raise OpError(ErrorCode.UNAVAILABLE, "live worker pool is not running")
    return pool


async def run(server: Any, operation: Operation, arguments: dict[str, Any], principal: Any, headers: Any) -> dict[str, Any]:
    del principal, headers
    pool = _live_workers(server)
    op = operation.operation_id
    if op == "live_workers.list":
        return await pool.list_workers(str(arguments["task_id"]))
    if op == "live_workers.read":
        return await pool.read_worker(str(arguments["dispatch_id"]), limit=int(arguments.get("limit") or 50))
    if op == "live_workers.start":
        return await pool.start_workers(
            task_id=arguments.get("task_id"),
            manager_id=str(arguments.get("manager_id") or DEFAULT_MANAGER_ID),
            title=arguments.get("title"),
            project=arguments.get("project"),
            work_dir=arguments.get("work_dir"),
            workers=arguments.get("workers") or (),
            review_enabled=arguments.get("review_enabled"),
        )
    if op == "live_workers.send":
        return await pool.send_to_worker(
            task_id=str(arguments["task_id"]),
            to=str(arguments["to"]),
            body=str(arguments["body"]),
            kind=str(arguments.get("kind") or "instruct"),
            delivery=str(arguments.get("delivery") or "steer"),
            interrupt=bool(arguments.get("interrupt", False)),
            keep_open=arguments.get("keep_open"),
        )
    if op == "live_workers.stop":
        return await pool.stop_workers(
            task_id=str(arguments["task_id"]),
            dispatch_id=arguments.get("dispatch_id"),
            action=str(arguments.get("action") or "release"),
        )
    if op == "live_workers.set_review":
        return await pool.set_review(
            enabled=bool(arguments["enabled"]),
            task_id=arguments.get("task_id"),
            apply_globally=bool(arguments.get("apply_globally", False)),
        )
    raise OpError(ErrorCode.INVALID, f"unknown live_workers operation {op!r}")
