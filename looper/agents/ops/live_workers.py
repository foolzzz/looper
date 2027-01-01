"""Coordinator tools for duplex Live Workers and the live worker completion tool."""

from __future__ import annotations

from typing import Any

from . import Call, ErrorCode, OpError, Risk, Tool


def _pool(call: Call) -> Any:
    pool = getattr(call.platform, "live_workers", None)
    if pool is None:
        raise OpError(ErrorCode.UNAVAILABLE, "live worker pool is unavailable right now")
    return pool


def _coordinator_session_key(call: Call) -> str | None:
    turn = call.turn
    env = getattr(turn, "envelope", None)
    if env is not None and isinstance(env.metadata, dict):
        target = env.metadata.get("target_session_key")
        if isinstance(target, str) and target.startswith("task:web:"):
            return target
    if isinstance(turn.chat, str) and turn.chat.startswith("task:web:"):
        return turn.chat
    return None


async def _worker_start(call: Call) -> dict[str, Any]:
    pool = _pool(call)
    args = call.arguments
    result = await pool.start_workers(
        task_id=args.get("task_id"),
        manager_id=call.manager_id,
        title=args.get("title"),
        project=args.get("project"),
        work_dir=args.get("work_dir"),
        workers=args.get("workers") or (),
        coordinator_session_key=_coordinator_session_key(call),
        review_enabled=args.get("review_enabled"),
    )
    if result.get("task_id"):
        call.turn.task_ids.add(str(result["task_id"]))
    return result


async def _worker_send(call: Call) -> dict[str, Any]:
    pool = _pool(call)
    args = call.arguments
    return await pool.send_to_worker(
        task_id=str(args["task_id"]),
        to=str(args["to"]),
        body=str(args["body"]),
        kind=str(args.get("kind") or "instruct"),
        delivery=str(args.get("delivery") or "steer"),
        interrupt=bool(args.get("interrupt", False)),
        keep_open=args.get("keep_open"),
        reply_to=args.get("reply_to"),
        resolved=bool(args["resolved"]) if args.get("resolved") is not None else None,
    )


async def _worker_list(call: Call) -> dict[str, Any]:
    pool = _pool(call)
    return await pool.list_workers(str(call.arguments["task_id"]))


async def _worker_read(call: Call) -> dict[str, Any]:
    pool = _pool(call)
    args = call.arguments
    return await pool.read_worker(
        str(args["dispatch_id"]),
        limit=int(args.get("limit") or 50),
    )


async def _worker_stop(call: Call) -> dict[str, Any]:
    pool = _pool(call)
    args = call.arguments
    return await pool.stop_workers(
        task_id=str(args["task_id"]),
        dispatch_id=args.get("dispatch_id"),
        action=str(args.get("action") or "release"),
        reason=args.get("reason"),
    )


async def _task_finish(call: Call) -> dict[str, Any]:
    pool = _pool(call)
    args = call.arguments
    return await pool.finish_task(
        task_id=str(args["task_id"]),
        status=str(args["status"]),
        summary=str(args["summary"]),
        release_workers=bool(args.get("release_workers", True)),
        skip_pending_review=bool(args.get("skip_pending_review", False)),
        override_consensus=bool(args.get("override_consensus", False)),
    )


async def _specialist_list(call: Call) -> dict[str, Any]:
    from ...db import managers as db_managers, specialists as db_specialists

    args = call.arguments
    allowed_projects: list[str] | None = None
    mgr = await db_managers.get_manager(call.manager_id)
    if mgr is not None and mgr.get("task_scope") == "projects":
        allowed_projects = list(mgr.get("scope_project_ids") or ())
    scope = args.get("scope")
    rows = await db_specialists.list_specialists(
        scope=None if scope in (None, "all") else str(scope),
        project_id=args.get("project_id"),
        status="active",
        role_kind=args.get("role_kind"),
        allowed_project_ids=allowed_projects,
    )
    return {
        "specialists": [
            {
                "id": r["id"],
                "scope": r["scope"],
                "project_id": r["project_id"],
                "slug": r["slug"],
                "display_name": r["display_name"],
                "role_kind": r["role_kind"],
                "role_key": r["role_key"],
                "charter": r["charter"],
                "owned_paths": r["owned_paths"],
                "worktree_mode": r["worktree_mode"],
                "max_concurrency": r["max_concurrency"],
                "active_dispatch_count": r["active_dispatch_count"],
                "memory_version": r["memory_version"],
            }
            for r in rows
        ],
    }


async def _never_worker_done(call: Call) -> dict[str, Any]:
    raise AssertionError("looper_worker_done runs through RoomOps.call")


_WORKER_SPEC_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["spec"],
    "properties": {
        "specialist_id": {
            "type": "string",
            "minLength": 1,
            "maxLength": 96,
            "description": "Optional resident specialist ID from looper_specialist_list to inherit charter, owned_paths, and frozen module memory.",
        },
        "name": {"type": "string", "minLength": 1, "maxLength": 80},
        "seat_key": {"type": "string", "minLength": 1, "maxLength": 80},
        "role_kind": {"type": "string", "enum": ["work", "review"]},
        "role_key": {"type": "string", "minLength": 1, "maxLength": 64},
        "role_charter": {"type": "string", "maxLength": 4000},
        "title": {"type": "string", "maxLength": 160},
        "spec": {"type": "string", "minLength": 1, "maxLength": 16000},
        "profile_id": {"type": "string", "minLength": 1, "maxLength": 128},
        "allow_smart_routing": {
            "type": "boolean",
            "description": "Opt-in flag allowing Smart Tiered Routing to override an explicit profile_id for this seat (defaults to false).",
        },
        "worktree_mode": {"type": "string", "enum": ["shared", "worktree"]},
        "work_dir": {"type": "string", "minLength": 1, "maxLength": 512},
        "owned_paths": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Disjoint file/directory paths owned by this seat when sharing a workspace.",
        },
        "keep_open": {"type": "boolean"},
        "review_mode": {"type": "string", "enum": ["async", "on_demand"]},
        "reuse_existing": {"type": "boolean"},
        "fresh_session": {"type": "boolean"},
    },
}

TOOLS: tuple[Tool, ...] = (
    Tool(
        name="looper_worker_start",
        description=(
            "Start or reuse one or more resident duplex live workers (and optional async reviewer) for an "
            "employee-coordinated task. Creates the task automatically when task_id is omitted without starting a Planner."
        ),
        schema={
            "type": "object",
            "additionalProperties": False,
            "required": ["workers"],
            "properties": {
                "task_id": {"type": "string", "minLength": 1, "maxLength": 96},
                "title": {"type": "string", "minLength": 1, "maxLength": 160},
                "project": {"type": "string", "minLength": 1, "maxLength": 120},
                "work_dir": {"type": "string", "minLength": 1, "maxLength": 512},
                "review_enabled": {
                    "type": "boolean",
                    "description": "Optional per-task override to enable or disable async shadow reviewer.",
                },
                "workers": {
                    "type": "array",
                    "minItems": 1,
                    "items": _WORKER_SPEC_SCHEMA,
                },
            },
        },
        risk=Risk.WRITE,
        run=_worker_start,
        task_id=lambda args: args.get("task_id") if isinstance(args.get("task_id"), str) else None,
    ),
    Tool(
        name="looper_worker_send",
        description=(
            "Send an instruction, follow-up, steer, interrupt, or Task Room (@lead) message to one or more live "
            "workers (by dispatch_id, seat_key, @all, @idle, or @<role>)."
        ),
        schema={
            "type": "object",
            "additionalProperties": False,
            "required": ["task_id", "to", "body"],
            "properties": {
                "task_id": {"type": "string", "minLength": 1, "maxLength": 96},
                "to": {"type": "string", "minLength": 1, "maxLength": 96},
                "body": {"type": "string", "minLength": 1, "maxLength": 16000},
                "kind": {"type": "string", "enum": ["instruct", "question", "answer", "status", "review", "fast_fix", "room"]},
                "delivery": {"type": "string", "enum": ["steer", "interrupt", "queue"]},
                "interrupt": {"type": "boolean"},
                "keep_open": {"type": "boolean"},
                "reply_to": {"type": "integer", "minimum": 1},
                "resolved": {"type": "boolean"},
            },
        },
        risk=Risk.WRITE,
        run=_worker_send,
        task_id=lambda args: args.get("task_id") if isinstance(args.get("task_id"), str) else None,
    ),
    Tool(
        name="looper_worker_list",
        description="List all live worker and reviewer seats of a task along with cache hit ratios and review state.",
        schema={
            "type": "object",
            "additionalProperties": False,
            "required": ["task_id"],
            "properties": {
                "task_id": {"type": "string", "minLength": 1, "maxLength": 96},
            },
        },
        risk=Risk.READ,
        run=_worker_list,
        task_id=lambda args: args.get("task_id") if isinstance(args.get("task_id"), str) else None,
    ),
    Tool(
        name="looper_worker_read",
        description="Read a live worker's latest state, recent turn events, and room messages.",
        schema={
            "type": "object",
            "additionalProperties": False,
            "required": ["dispatch_id"],
            "properties": {
                "dispatch_id": {"type": "string", "minLength": 1, "maxLength": 96},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
        },
        risk=Risk.READ,
        run=_worker_read,
    ),
    Tool(
        name="looper_worker_stop",
        description=(
            "Interrupt, release, kill, or abandon/fence one live worker (or all active workers of a task). "
            "Use action='abandon' to immediately fence a hung worker and free its seat for replacement."
        ),
        schema={
            "type": "object",
            "additionalProperties": False,
            "required": ["task_id"],
            "properties": {
                "task_id": {"type": "string", "minLength": 1, "maxLength": 96},
                "dispatch_id": {"type": "string", "minLength": 1, "maxLength": 96},
                "action": {"type": "string", "enum": ["interrupt", "release", "kill", "abandon"]},
                "reason": {"type": "string", "maxLength": 500},
            },
        },
        risk=Risk.WRITE,
        run=_worker_stop,
        task_id=lambda args: args.get("task_id") if isinstance(args.get("task_id"), str) else None,
    ),
    Tool(
        name="looper_task_finish",
        description=(
            "Complete or fail an employee-coordinated task directly with a final delivery summary. "
            "Converges any active async reviewer before closing when status is 'completed'."
        ),
        schema={
            "type": "object",
            "additionalProperties": False,
            "required": ["task_id", "status", "summary"],
            "properties": {
                "task_id": {"type": "string", "minLength": 1, "maxLength": 96},
                "status": {"type": "string", "enum": ["completed", "failed"]},
                "summary": {"type": "string", "minLength": 1, "maxLength": 16000},
                "release_workers": {"type": "boolean"},
                "skip_pending_review": {"type": "boolean"},
                "override_consensus": {
                    "type": "boolean",
                    "description": "Explicitly override open room consensus concerns (e.g. after @lead settles a disagreement).",
                },
            },
        },
        risk=Risk.WRITE,
        run=_task_finish,
        task_id=lambda args: args.get("task_id") if isinstance(args.get("task_id"), str) else None,
    ),
    Tool(
        name="looper_specialist_list",
        description=(
            "List active Global and Project Resident Specialists visible to this Digital Employee "
            "(filtered by managers.scope_project_ids) so you can dispatch them via looper_worker_start(specialist_id=...)."
        ),
        schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "scope": {"type": "string", "enum": ["global", "project", "all"]},
                "project_id": {"type": "string", "minLength": 1, "maxLength": 96},
                "role_kind": {"type": "string", "enum": ["work", "review"]},
            },
        },
        risk=Risk.READ,
        run=_specialist_list,
    ),
)

TOOL_NAMES = frozenset(tool.name for tool in TOOLS)

WORKER_DONE_TOOL = Tool(
    name="looper_worker_done",
    description=(
        "Report turn completion from a live worker or async live reviewer seat, optionally with "
        "modified files or a review verdict ('approved' | 'changes_requested')."
    ),
    schema={
        "type": "object",
        "additionalProperties": False,
        "required": ["outcome", "summary"],
        "properties": {
            "outcome": {"type": "string", "enum": ["succeeded", "failed"]},
            "summary": {"type": "string", "minLength": 1, "maxLength": 8000},
            "files_modified": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Relative paths modified during this turn.",
            },
            "verdict": {"type": "string", "enum": ["approved", "changes_requested"]},
            "reviewed_sha": {"type": "string", "maxLength": 64},
            "target_seat": {"type": "string", "maxLength": 80},
        },
    },
    risk=Risk.WRITE,
    run=_never_worker_done,
)
