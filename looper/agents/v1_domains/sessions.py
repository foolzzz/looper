"""Session-First Bot & recursive Worker Session `/api/v1/sessions/*` and `/api/v1/projects/work_summary` endpoints."""

from __future__ import annotations

import asyncio
import contextlib
import os
import uuid
from typing import Any

from ...db import bot_sessions as db_bot_sessions
from ...db import live_workers as db_live_workers
from ...db import operator_sessions as db_operator_sessions
from ...db import projects as db_projects
from ...db import tasks as db_tasks
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _OBJ, _STR, _array, _object
from ..live_workers import inspect_worktree_dirty
from ..managers_api import DEFAULT_MANAGER_ID
from ..message import AgentAddress, manager_address
from ..ops import ErrorCode, OpError
from . import operator_chat_streams

_NULL_INT: dict[str, Any] = {"type": ["integer", "null"]}
_NUM: dict[str, Any] = {"type": "number"}

_SESSION_VIEW_FIELDS: dict[str, Any] = {
    "bot_id": _STR,
    "bot_name": _STR,
    "session_key": _STR,
    "chat_session_id": _STR,
    "kind": _STR,
    "channel": _STR,
    "title": _STR,
    "project_id": _NULL_STR,
    "project_name": _NULL_STR,
    "worker_project_ids": _array(_STR),
    "lifecycle_state": {"type": "string", "enum": ["active", "archived"]},
    "runtime_state": {"type": "string", "enum": ["working", "needs_you", "idle"]},
    "status": {"type": "string", "enum": ["working", "needs_you", "idle", "archived"]},
    "match_kind": _STR,
    "last_error": _NULL_STR,
    "primary_work_dir": _NULL_STR,
    "worktree_path": _NULL_STR,
    "worktree_branch": _NULL_STR,
    "auto_archive_idle_seconds": _NULL_INT,
    "legacy_task_id": _NULL_STR,
    "task_status": _NULL_STR,
    "coordinator_mode": _NULL_STR,
    "waiting_gates": _INT,
    "active_worker_count": _INT,
    "total_worker_count": _INT,
    "created_at": _NULL_STR,
    "last_active_at": _NULL_STR,
    "archived_at": _NULL_STR,
}
_SESSION_VIEW = _object(
    _SESSION_VIEW_FIELDS,
    ["bot_id", "session_key", "kind", "title", "lifecycle_state", "runtime_state", "status"],
)

_SPAWN_WORKER_SPEC = _object(
    {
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
    },
    ["spec"],
    closed=True,
)

RESULTS: dict[str, Any] = {}

OPERATIONS = (
    Operation(
        "sessions.list",
        "POST",
        "/api/v1/sessions/list",
        "List Bot sessions with optional Bot, Project, and lifecycle filters.",
        "List Bot sessions with optional Bot, Project, and lifecycle filters. Returns active or archived sessions across Bots or scoped to one Project.",
        _object(
            {
                "bot_id": {"type": "string", "minLength": 1, "maxLength": 96},
                "project_id": {"type": "string", "minLength": 1, "maxLength": 96},
                "include_worker_projects": _BOOL,
                "lifecycle_state": {"type": "string", "enum": ["active", "archived", "all"]},
                "runtime_state": {"type": "string", "enum": ["working", "needs_you", "idle"]},
                "query": {"type": "string", "maxLength": 200},
                "cursor": {"type": "string", "maxLength": 512},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
            },
            [],
            closed=True,
        ),
        _object(
            {
                "items": _array(_SESSION_VIEW),
                "next_cursor": _NULL_STR,
            },
            ["items", "next_cursor"],
        ),
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "sessions.get",
        "POST",
        "/api/v1/sessions/get",
        "Get one Bot session and its current status metadata.",
        "Get one Bot session and its current status metadata. Resolves the session by bot_id and session_key, legacy_task_id, or chat_session_id.",
        _object(
            {
                "bot_id": {"type": "string", "minLength": 1, "maxLength": 96},
                "session_key": {"type": "string", "minLength": 1, "maxLength": 256},
                "legacy_task_id": {"type": "string", "minLength": 1, "maxLength": 128},
                "chat_session_id": {"type": "string", "minLength": 1, "maxLength": 160},
            },
            [],
            closed=True,
        ),
        _object({"session": _SESSION_VIEW}, ["session"]),
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "sessions.create",
        "POST",
        "/api/v1/sessions/create",
        "Create a new first-class Bot workspace session.",
        "Create a new first-class Bot workspace session. Accepts an optional mutable project_id and optional initial_message for immediate dispatch.",
        _object(
            {
                "bot_id": {"type": "string", "minLength": 1, "maxLength": 96},
                "title": {"type": "string", "maxLength": 160},
                "project_id": {"type": ["string", "null"], "maxLength": 96},
                "primary_work_dir": {"type": ["string", "null"], "maxLength": 512},
                "profile_id": {"type": ["string", "null"], "maxLength": 128},
                "auto_archive_idle_seconds": {"type": ["integer", "null"], "minimum": 60, "maximum": 31536000},
                "initial_message": {"type": "string", "maxLength": 32000},
                "language": {"type": "string", "enum": ["zh", "en"]},
                "message_id": {"type": "string", "minLength": 1, "maxLength": 128},
            },
            [],
            closed=True,
        ),
        _object(
            {
                "session": _SESSION_VIEW,
                "correlation_id": _NULL_STR,
            },
            ["session", "correlation_id"],
        ),
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "sessions.update",
        "POST",
        "/api/v1/sessions/update",
        "Update mutable metadata of a Bot session.",
        "Update mutable metadata of a Bot session. Supports renaming title, binding/rebinding/clearing project_id, updating primary_work_dir, and configuring auto_archive_idle_seconds.",
        _object(
            {
                "bot_id": {"type": "string", "minLength": 1, "maxLength": 96},
                "session_key": {"type": "string", "minLength": 1, "maxLength": 256},
                "title": {"type": ["string", "null"], "maxLength": 160},
                "project_id": {"type": ["string", "null"], "maxLength": 96},
                "primary_work_dir": {"type": ["string", "null"], "maxLength": 512},
                "auto_archive_idle_seconds": {"type": ["integer", "null"], "minimum": 60, "maximum": 31536000},
            },
            ["bot_id", "session_key"],
            closed=True,
        ),
        _object({"session": _SESSION_VIEW}, ["session"]),
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "sessions.tree",
        "POST",
        "/api/v1/sessions/tree",
        "Get the recursive Bot session to Worker session tree.",
        "Get the recursive Bot session to Worker session tree. Returns the root Bot session and its nested Worker sessions up to depth 4.",
        _object(
            {
                "bot_id": {"type": "string", "minLength": 1, "maxLength": 96},
                "session_key": {"type": "string", "minLength": 1, "maxLength": 256},
            },
            ["bot_id", "session_key"],
            closed=True,
        ),
        _object(
            {
                "root": _OBJ,
                "total_workers": _INT,
                "active_workers": _INT,
                "max_depth_reached": _INT,
            },
            ["root", "total_workers", "active_workers", "max_depth_reached"],
        ),
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "sessions.send",
        "POST",
        "/api/v1/sessions/send",
        "Send a message to a Bot session or any nested Worker session.",
        "Send a message to a Bot session or any nested Worker session. Automatically restores archived sessions and hands off finished legacy planner tasks to the owning Bot.",
        _object(
            {
                "bot_id": {"type": "string", "minLength": 1, "maxLength": 96},
                "session_key": {"type": "string", "minLength": 1, "maxLength": 256},
                "text": {"type": "string", "minLength": 1, "maxLength": 32000},
                "target_dispatch_id": {"type": "string", "minLength": 1, "maxLength": 96},
                "delivery": {"type": "string", "enum": ["queue", "steer"]},
                "message_id": {"type": "string", "minLength": 1, "maxLength": 128},
                "language": {"type": "string", "enum": ["zh", "en"]},
            },
            ["bot_id", "session_key", "text"],
            closed=True,
        ),
        _object(
            {
                "correlation_id": _STR,
                "bot_id": _STR,
                "session_key": _STR,
                "session_id": _NULL_STR,
                "auto_restored": _BOOL,
                "handed_off": _BOOL,
            },
            ["correlation_id", "bot_id", "session_key", "session_id", "auto_restored", "handed_off"],
        ),
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "sessions.archive",
        "POST",
        "/api/v1/sessions/archive",
        "Archive a Bot session and stop its nested Worker sessions.",
        "Archive a Bot session and stop its nested Worker sessions. Refuses dirty git worktrees unless force is true, then cascades bottom-up worker release.",
        _object(
            {
                "bot_id": {"type": "string", "minLength": 1, "maxLength": 96},
                "session_key": {"type": "string", "minLength": 1, "maxLength": 256},
                "force": _BOOL,
            },
            ["bot_id", "session_key"],
            closed=True,
        ),
        _object(
            {
                "session": _SESSION_VIEW,
                "stopped_workers": _array(
                    _object(
                        {"dispatch_id": _STR, "seat_key": _STR, "tree_depth": _INT, "state": _STR},
                        ["dispatch_id", "seat_key", "tree_depth", "state"],
                    )
                ),
            },
            ["session", "stopped_workers"],
        ),
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "sessions.restore",
        "POST",
        "/api/v1/sessions/restore",
        "Restore an archived Bot session back to active state.",
        "Restore an archived Bot session back to active state. Keeps existing history and clears auto-archive expiry.",
        _object(
            {
                "bot_id": {"type": "string", "minLength": 1, "maxLength": 96},
                "session_key": {"type": "string", "minLength": 1, "maxLength": 256},
            },
            ["bot_id", "session_key"],
            closed=True,
        ),
        _object({"session": _SESSION_VIEW}, ["session"]),
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "sessions.spawn_workers",
        "POST",
        "/api/v1/sessions/spawn_workers",
        "Spawn Bot-owned Worker sessions under a Bot session.",
        "Spawn Bot-owned Worker sessions under a Bot session. Supports recursive parent_dispatch_id nesting up to depth 4 and optional cross-project work_dir.",
        _object(
            {
                "bot_id": {"type": "string", "minLength": 1, "maxLength": 96},
                "session_key": {"type": "string", "minLength": 1, "maxLength": 256},
                "parent_dispatch_id": {"type": "string", "minLength": 1, "maxLength": 96},
                "project_id": {"type": "string", "minLength": 1, "maxLength": 96},
                "work_dir": {"type": "string", "minLength": 1, "maxLength": 512},
                "workers": {"type": "array", "minItems": 1, "items": _SPAWN_WORKER_SPEC},
            },
            ["bot_id", "session_key", "workers"],
            closed=True,
        ),
        _object(
            {
                "bot_id": _STR,
                "session_key": _STR,
                "workers": _array(_OBJ),
            },
            ["bot_id", "session_key", "workers"],
        ),
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "projects.work_summary",
        "POST",
        "/api/v1/projects/work_summary",
        "Summarize all cross-Bot sessions and active worktrees for a Project.",
        "Summarize all cross-Bot sessions and active worktrees for a Project. Aggregates sessions whose primary project_id or child worker project_id matches the Project.",
        _object(
            {
                "project_id": {"type": "string", "minLength": 1, "maxLength": 96},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
            },
            ["project_id"],
            closed=True,
        ),
        _object(
            {
                "project": _object(
                    {"project_id": _STR, "name": _STR, "description": _STR, "work_dir": _STR},
                    ["project_id", "name", "description", "work_dir"],
                ),
                "counts": _object(
                    {
                        "needs_you": _INT,
                        "working": _INT,
                        "idle": _INT,
                        "active": _INT,
                        "archived": _INT,
                    },
                    ["needs_you", "working", "idle", "active", "archived"],
                ),
                "bots_breakdown": _array(
                    _object(
                        {
                            "bot_id": _STR,
                            "bot_name": _STR,
                            "active_sessions": _INT,
                            "archived_sessions": _INT,
                            "active_workers": _INT,
                            "cost_usd": _NUM,
                        },
                        ["bot_id", "bot_name", "active_sessions", "archived_sessions", "active_workers", "cost_usd"],
                    )
                ),
                "active_worktrees": _array(
                    _object(
                        {
                            "dispatch_id": _STR,
                            "bot_id": _STR,
                            "session_key": _STR,
                            "seat_key": _STR,
                            "state": _STR,
                            "work_dir": _STR,
                            "updated_at": _NULL_STR,
                        },
                        ["dispatch_id", "bot_id", "session_key", "seat_key", "state", "work_dir"],
                    )
                ),
                "sessions": _array(_SESSION_VIEW),
                "archived_sessions": _array(_SESSION_VIEW),
            },
            ["project", "counts", "bots_breakdown", "active_worktrees", "sessions", "archived_sessions"],
        ),
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "sessions.prompt_inspect",
        "POST",
        "/api/v1/sessions/prompt_inspect",
        "Inspect effective system prompt and Turn-1 user prompt for any Bot, Coordinator, or Live Worker session.",
        "Inspect effective system prompt and Turn-1 user prompt for any Bot, Coordinator, or Live Worker session. Returns chunked sections, honest runtime delivery_mode, revision diff, and matching llmrec HTTP trace link.",
        _object(
            {
                "session_key": {"type": "string", "minLength": 1, "maxLength": 256},
                "task_id": {"type": "string", "minLength": 1, "maxLength": 128},
                "worker_id": {"type": "string", "minLength": 1, "maxLength": 128},
                "bot_id": {"type": "string", "minLength": 1, "maxLength": 96},
                "revision": {"type": "integer", "minimum": 1},
                "compare_revision": {"type": "integer", "minimum": 1},
            },
            [],
            closed=True,
        ),
        _object(
            {
                "source": {"type": "string", "enum": ["snapshot", "legacy_fallback", "empty"]},
                "session": {"anyOf": [_OBJ, {"type": "null"}]},
                "system_prompt": _OBJ,
                "first_user_prompt": _OBJ,
                "available_sessions": _array(_OBJ),
                "revisions": _array(_OBJ),
                "diff": {"anyOf": [_OBJ, {"type": "null"}]},
                "llmrec": _OBJ,
            },
            ["source", "session", "system_prompt", "first_user_prompt", "available_sessions", "revisions", "diff", "llmrec"],
        ),
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
)


def _live_worker_pool(server):
    pool = getattr(server, "_live_workers", None) if server is not None else None
    if pool is None:
        raise OpError(ErrorCode.UNAVAILABLE, "live worker pool is not running")
    return pool


async def _finalize_prompt_inspect_result(
    result: dict[str, Any],
    *,
    arguments: dict[str, Any],
    llmrec_summary_fn: Any,
) -> dict[str, Any]:
    """Normalize prompt-inspect payloads so missing snapshot bodies stay explicit and direct sessions resolve recordings."""
    out = dict(result)
    sys_prompt = dict(out.get("system_prompt") or {})
    sys_hash = sys_prompt.get("blob_hash")
    sys_text = str(sys_prompt.get("text") or "")
    sys_chars = int(sys_prompt.get("char_count") or 0)
    sys_missing = (
        bool(sys_prompt.get("blob_missing"))
        or sys_prompt.get("availability") == "missing"
        or (bool(sys_hash) and not sys_text and sys_chars > 0)
    )
    sys_prompt["blob_missing"] = sys_missing
    sys_prompt["availability"] = "missing" if sys_missing else ("available" if sys_text else "empty")
    missing_hashes = list(sys_prompt.get("missing_blob_hashes") or [])
    if sys_missing and sys_hash and str(sys_hash) not in missing_hashes:
        missing_hashes.append(str(sys_hash))
    sys_prompt["missing_blob_hashes"] = sorted(set(missing_hashes))
    out["system_prompt"] = sys_prompt

    fup = dict(out.get("first_user_prompt") or {})
    fup_hash = fup.get("blob_hash")
    fup_text = str(fup.get("text") or "")
    fup_chars = int(fup.get("char_count") or 0)
    fup_missing = (
        bool(fup.get("blob_missing"))
        or fup.get("availability") == "missing"
        or (bool(fup_hash) and not fup_text and fup_chars > 0)
    )
    fup["blob_missing"] = fup_missing
    fup["availability"] = "missing" if fup_missing else ("available" if fup_text else "empty")
    if fup_missing:
        fup["captured"] = False
    out["first_user_prompt"] = fup

    diff_obj = out.get("diff")
    if isinstance(diff_obj, dict) and sys_missing and not diff_obj.get("unavailable"):
        diff_copy = dict(diff_obj)
        diff_copy["unavailable"] = True
        diff_copy["reason"] = diff_copy.get("reason") or "missing_blob"
        diff_missing = list(diff_copy.get("missing_blob_hashes") or [])
        if sys_hash and str(sys_hash) not in diff_missing:
            diff_missing.append(str(sys_hash))
        diff_copy["missing_blob_hashes"] = sorted(set(diff_missing))
        if "unified_diff" in diff_copy:
            diff_copy["unified_diff"] = ""
        if "lines" in diff_copy:
            diff_copy["lines"] = []
        out["diff"] = diff_copy

    session_info = out.get("session") if isinstance(out.get("session"), dict) else {}
    worker_id = str(arguments.get("worker_id") or "").strip()
    snap_key = str(session_info.get("session_key") or arguments.get("session_key") or "").strip()
    resolved_agent_id: str | None = None
    if worker_id:
        resolved_agent_id = f"live-{worker_id}"
    elif snap_key.startswith("worker:"):
        dispatch_id = snap_key.removeprefix("worker:").strip()
        if dispatch_id:
            resolved_agent_id = f"live-{dispatch_id}"
    if not resolved_agent_id:
        raw_agent = session_info.get("agent_id") or session_info.get("bot_id") or arguments.get("bot_id")
        resolved_agent_id = str(raw_agent).strip() if raw_agent else None

    resolved_task_id = session_info.get("task_id") or arguments.get("task_id") or None
    llmrec = dict(out.get("llmrec") or {})
    if int(llmrec.get("request_count") or 0) == 0 and resolved_agent_id and callable(llmrec_summary_fn):
        try:
            refreshed = await llmrec_summary_fn(task_id=resolved_task_id, agent_id=resolved_agent_id)
            if isinstance(refreshed, dict) and int(refreshed.get("request_count") or 0) > 0:
                llmrec = dict(refreshed)
        except Exception:
            pass
    if resolved_agent_id and not llmrec.get("agent_id"):
        llmrec["agent_id"] = resolved_agent_id
    out["llmrec"] = llmrec
    return out


def _build_planner_handoff_brief(task: dict[str, Any], follow_up: str) -> str:
    """Build a structured context Handoff Brief when resuming a finished legacy Planner task under its Bot."""
    lines = [
        "[LEGACY PLANNER HANDOFF]",
        f"Resuming finished historical task `{task['id']}` (status={task.get('status') or 'unknown'}) as a live Bot session.",
    ]
    if task.get("title"):
        lines.append(f"Title: {task['title']}")
    if task.get("project_id"):
        lines.append(f"Project: {task['project_id']}")
    if task.get("work_dir"):
        lines.append(f"Work Dir: {task['work_dir']}")
    req = str(task.get("requirement") or "").strip()
    if req:
        lines.extend(["", "Original Requirement:", req[:2000]])
    summary = str(task.get("result_summary") or "").strip()
    if summary:
        lines.extend(["", "Previous Result Summary:", summary[:2000]])
    err = str(task.get("error") or "").strip()
    if err:
        lines.extend(["", "Previous Error:", err[:1000]])
    lines.extend(["", "---", "User Follow-up:", follow_up])
    return "\n".join(lines)


async def _dispatch_root_session_message(
    server,
    *,
    session_row: dict[str, Any],
    text: str,
    delivery: str | None = None,
    message_id: str | None = None,
    language: str = "zh",
    route_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Deliver a user message to a Bot Session's root coordinator, handling legacy task handoff."""
    bot_id = str(session_row["bot_id"])
    session_key = str(session_row["session_key"])
    kind = str(session_row.get("kind") or "workspace")
    legacy_task_id = str(session_row["legacy_task_id"]) if session_row.get("legacy_task_id") else None

    target: AgentAddress = manager_address(bot_id)
    chat_thread: str | None = None
    deliver_text = text
    handed_off = False

    if kind == "workspace":
        chat_thread = session_key.removeprefix("workspace:web:")
    elif kind == "operator":
        thread_id = session_key.removeprefix("operator:web:")
        chat_thread = thread_id
        with contextlib.suppress(Exception):
            op_row = await db_operator_sessions.get(bot_id, thread_id)
            if op_row is not None and op_row.get("state") == "archived":
                await db_operator_sessions.restore(bot_id, thread_id)
    elif kind == "main":
        chat_thread = None
    elif kind == "task" or legacy_task_id is not None:
        tid = legacy_task_id or session_key.removeprefix("task:web:")
        task = await db_tasks.get_task(tid) if tid else None
        if task is None:
            chat_thread = session_key
        else:
            coord_mode = str(task.get("coordinator_mode") or "planner")
            task_status = str(task.get("status") or "")
            if coord_mode == "planner" and task_status in db_tasks.ACTIVE_STATUSES:
                target = AgentAddress(agent_type="planner", agent_id=db_tasks.planner_agent_id(tid))
                chat_thread = f"task-{tid}"
            elif coord_mode == "planner":
                await db_live_workers.set_task_coordinator(
                    tid,
                    coordinator_mode="employee",
                    coordinator_session_key=session_key,
                )
                deliver_text = _build_planner_handoff_brief(task, text)
                chat_thread = session_key
                handed_off = True
            else:
                chat_thread = session_key
                work_dir = str(task.get("work_dir") or "").strip()
                if work_dir and not await asyncio.to_thread(os.path.isdir, work_dir):
                    deliver_text = (
                        f"[Note: previous task work_dir `{work_dir}` no longer exists on disk; "
                        "recreate a workspace or inspect the base project directory if edits are needed.]\n\n"
                        + text
                    )
    else:
        chat_thread = session_key

    if server is None or not hasattr(server, "_deliver_chat"):
        raise OpError(ErrorCode.UNAVAILABLE, "chat delivery server is not running")

    res = await server._deliver_chat(
        text=deliver_text,
        target=target,
        session_id=chat_thread,
        message_id=message_id or f"sess-{uuid.uuid4().hex[:16]}",
        language=language,
        **({"delivery": delivery} if delivery is not None else {}),
        **({"route_context": route_context} if route_context is not None else {}),
    )
    return {
        "correlation_id": str(res["correlation_id"]),
        "session_id": chat_thread,
        "handed_off": handed_off,
    }


async def run(server, operation, arguments, principal, headers):
    del principal, headers
    op_id = operation.operation_id

    if op_id == "sessions.list":
        try:
            return await db_bot_sessions.list_sessions(
                bot_id=arguments.get("bot_id"),
                project_id=arguments.get("project_id"),
                include_worker_projects=bool(arguments.get("include_worker_projects", True)),
                lifecycle_state=str(arguments.get("lifecycle_state") or "active"),
                runtime_state=arguments.get("runtime_state"),
                query=arguments.get("query"),
                cursor=arguments.get("cursor"),
                limit=int(arguments.get("limit") or 50),
            )
        except ValueError as exc:
            raise OpError(ErrorCode.INVALID, str(exc)) from None

    if op_id == "sessions.get":
        bot_id = arguments.get("bot_id")
        session_key = arguments.get("session_key")
        legacy_task_id = arguments.get("legacy_task_id")
        chat_session_id = arguments.get("chat_session_id")
        if not legacy_task_id and not chat_session_id and not (bot_id and session_key):
            raise OpError(
                ErrorCode.INVALID,
                "provide (bot_id and session_key), legacy_task_id, or chat_session_id",
            )
        row = await db_bot_sessions.get_session(
            bot_id=bot_id,
            session_key=session_key,
            legacy_task_id=legacy_task_id,
            chat_session_id=chat_session_id,
        )
        if row is None:
            raise OpError(ErrorCode.NOT_FOUND, "bot session not found")
        return {"session": row}

    if op_id == "sessions.create":
        bot_id = str(arguments.get("bot_id") or DEFAULT_MANAGER_ID).strip() or DEFAULT_MANAGER_ID
        project_id = arguments.get("project_id")
        primary_work_dir = arguments.get("primary_work_dir")
        if project_id is not None:
            proj = await db_projects.get_project(str(project_id))
            if proj is None:
                raise OpError(ErrorCode.NOT_FOUND, f"project {project_id!r} not found")
            if not primary_work_dir and proj.get("work_dir"):
                primary_work_dir = str(proj["work_dir"])

        initial_message = str(arguments.get("initial_message") or "").strip()
        raw_title = str(arguments.get("title") or "").strip()
        derived_title = raw_title or (initial_message.splitlines()[0][:60].strip() if initial_message else "")

        created = await db_bot_sessions.create_session(
            bot_id=bot_id,
            title=derived_title or None,
            project_id=project_id,
            work_dir=primary_work_dir,
            profile_id=arguments.get("profile_id"),
            auto_archive_idle_seconds=arguments.get("auto_archive_idle_seconds"),
        )
        correlation_id: str | None = None
        if initial_message:
            delivered = await _dispatch_root_session_message(
                server,
                session_row=created,
                text=initial_message,
                message_id=arguments.get("message_id"),
                language=str(arguments.get("language") or "zh"),
            )
            correlation_id = delivered["correlation_id"]
        return {"session": created, "correlation_id": correlation_id}

    if op_id == "sessions.update":
        bot_id = str(arguments["bot_id"])
        session_key = str(arguments["session_key"])
        has_project = "project_id" in arguments
        project_id = arguments.get("project_id") if has_project else db_bot_sessions._UNSET
        if has_project and project_id is not None:
            proj = await db_projects.get_project(str(project_id))
            if proj is None:
                raise OpError(ErrorCode.NOT_FOUND, f"project {project_id!r} not found")
        updated = await db_bot_sessions.update_session(
            bot_id,
            session_key,
            title=arguments["title"] if "title" in arguments else db_bot_sessions._UNSET,
            project_id=project_id,
            primary_work_dir=(
                arguments["primary_work_dir"]
                if "primary_work_dir" in arguments
                else db_bot_sessions._UNSET
            ),
            auto_archive_idle_seconds=(
                arguments["auto_archive_idle_seconds"]
                if "auto_archive_idle_seconds" in arguments
                else db_bot_sessions._UNSET
            ),
        )
        if updated is None:
            raise OpError(ErrorCode.NOT_FOUND, f"bot session ({bot_id!r}, {session_key!r}) not found")
        return {"session": updated}

    if op_id == "sessions.tree":
        tree = await db_bot_sessions.get_session_tree(
            str(arguments["bot_id"]),
            str(arguments["session_key"]),
        )
        if tree is None:
            raise OpError(ErrorCode.NOT_FOUND, "bot session not found")
        return tree

    if op_id == "sessions.send":
        bot_id = str(arguments["bot_id"])
        session_key = str(arguments["session_key"])
        text = str(arguments["text"]).strip()
        if not text:
            raise OpError(ErrorCode.INVALID, "text is required")
        session_row = await db_bot_sessions.get_session(bot_id=bot_id, session_key=session_key)
        if session_row is None:
            raise OpError(ErrorCode.NOT_FOUND, f"bot session ({bot_id!r}, {session_key!r}) not found")

        auto_restored = False
        if session_row.get("lifecycle_state") == "archived":
            restored = await db_bot_sessions.set_lifecycle_state(
                bot_id,
                session_key,
                state="active",
                clear_auto_archive=True,
            )
            if restored is not None:
                session_row = restored
            auto_restored = True

        target_dispatch_id = str(arguments.get("target_dispatch_id") or "").strip() or None
        if target_dispatch_id is not None:
            dispatch = await db_live_workers.get_dispatch(target_dispatch_id)
            if dispatch is None:
                raise OpError(ErrorCode.NOT_FOUND, f"worker dispatch {target_dispatch_id!r} not found")
            legacy_tid = str(session_row["legacy_task_id"]) if session_row.get("legacy_task_id") else None
            belongs = str(dispatch.get("manager_id") or "") == bot_id and (
                str(dispatch.get("coordinator_session_key") or "") == session_key
                or (legacy_tid is not None and str(dispatch.get("task_id") or "") == legacy_tid)
            )
            if not belongs:
                raise OpError(
                    ErrorCode.INVALID,
                    f"worker dispatch {target_dispatch_id!r} does not belong to session ({bot_id!r}, {session_key!r})",
                )
            delivered = await operator_chat_streams._deliver_live_worker_chat(
                server,
                target_arg={"kind": "live_worker", "dispatch_id": target_dispatch_id},
                text=text,
                session_id=None,
                message_id=arguments.get("message_id"),
                delivery=arguments.get("delivery"),
                new_session_profile_id=None,
                attachments=None,
            )
            return {
                "correlation_id": str(delivered["correlation_id"]),
                "bot_id": bot_id,
                "session_key": session_key,
                "session_id": f"worker-{target_dispatch_id}",
                "auto_restored": auto_restored,
                "handed_off": False,
            }

        delivered = await _dispatch_root_session_message(
            server,
            session_row=session_row,
            text=text,
            delivery=arguments.get("delivery"),
            message_id=arguments.get("message_id"),
            language=str(arguments.get("language") or "zh"),
        )
        return {
            "correlation_id": delivered["correlation_id"],
            "bot_id": bot_id,
            "session_key": session_key,
            "session_id": delivered["session_id"],
            "auto_restored": auto_restored,
            "handed_off": delivered["handed_off"],
        }

    if op_id == "sessions.archive":
        bot_id = str(arguments["bot_id"])
        session_key = str(arguments["session_key"])
        force = bool(arguments.get("force", False))
        session_row = await db_bot_sessions.get_session(bot_id=bot_id, session_key=session_key)
        if session_row is None:
            raise OpError(ErrorCode.NOT_FOUND, f"bot session ({bot_id!r}, {session_key!r}) not found")
        legacy_tid = str(session_row["legacy_task_id"]) if session_row.get("legacy_task_id") else None

        dispatches_by_id: dict[str, dict[str, Any]] = {}
        for row in await db_live_workers.list_dispatches(manager_id=bot_id, coordinator_session_key=session_key):
            dispatches_by_id[str(row["id"])] = row
        if legacy_tid:
            for row in await db_live_workers.list_dispatches(task_id=legacy_tid):
                dispatches_by_id[str(row["id"])] = row

        if not force:
            dirty_list: list[dict[str, Any]] = []
            for row in dispatches_by_id.values():
                if row.get("worktree_mode") == "worktree" and row.get("work_dir"):
                    info = await asyncio.to_thread(
                        inspect_worktree_dirty,
                        str(row["work_dir"]),
                        row.get("workspace_id"),
                    )
                    if info["dirty"]:
                        dirty_list.append({
                            "dispatch_id": str(row["id"]),
                            "seat_key": str(row.get("seat_key") or ""),
                            "worktree_path": str(row["work_dir"]),
                            "branch": str(info.get("branch") or ""),
                            "dirty_files": list(info.get("dirty_files") or ()),
                            "unmerged_commits": list(info.get("unmerged_commits") or ()),
                        })
            if session_row.get("worktree_path"):
                info = await asyncio.to_thread(
                    inspect_worktree_dirty,
                    str(session_row["worktree_path"]),
                    session_row.get("primary_work_dir"),
                )
                if info["dirty"]:
                    dirty_list.append({
                        "dispatch_id": "",
                        "seat_key": "session",
                        "worktree_path": str(session_row["worktree_path"]),
                        "branch": str(info.get("branch") or ""),
                        "dirty_files": list(info.get("dirty_files") or ()),
                        "unmerged_commits": list(info.get("unmerged_commits") or ()),
                    })
            if dirty_list:
                raise OpError(
                    ErrorCode.CONFLICT,
                    "session has dirty or unmerged git worktrees; pass force=true to archive and discard",
                    details={"reason": "dirty_worktree", "dirty_worktrees": dirty_list},
                )

        stopped_workers: list[dict[str, Any]] = []
        pool = getattr(server, "_live_workers", None) if server is not None else None
        if pool is not None:
            stopped_workers = await pool.stop_session_tree(
                bot_id=bot_id,
                session_key=session_key,
                legacy_task_id=legacy_tid,
                cleanup_worktrees=True,
            )

        archived = await db_bot_sessions.set_lifecycle_state(
            bot_id,
            session_key,
            state="archived",
        )
        return {"session": archived or session_row, "stopped_workers": stopped_workers}

    if op_id == "sessions.restore":
        bot_id = str(arguments["bot_id"])
        session_key = str(arguments["session_key"])
        restored = await db_bot_sessions.set_lifecycle_state(
            bot_id,
            session_key,
            state="active",
            clear_auto_archive=True,
        )
        if restored is None:
            raise OpError(ErrorCode.NOT_FOUND, f"bot session ({bot_id!r}, {session_key!r}) not found")
        return {"session": restored}

    if op_id == "sessions.spawn_workers":
        pool = _live_worker_pool(server)
        return await pool.start_session_workers(
            manager_id=str(arguments["bot_id"]),
            session_key=str(arguments["session_key"]),
            workers=arguments["workers"],
            work_dir=arguments.get("work_dir"),
            project_id=arguments.get("project_id"),
            parent_dispatch_id=arguments.get("parent_dispatch_id"),
        )

    if op_id == "sessions.prompt_inspect":
        from .. import session_prompts as _session_prompts
        from ...db import session_prompts as _db_session_prompts

        runtime_root = getattr(server, "_runtime_root", None) if server is not None else None
        result = await _session_prompts.inspect_session_prompt(
            session_key=arguments.get("session_key"),
            task_id=arguments.get("task_id"),
            worker_id=arguments.get("worker_id"),
            bot_id=arguments.get("bot_id"),
            revision=arguments.get("revision"),
            compare_revision=arguments.get("compare_revision"),
            runtime_root=runtime_root,
        )
        return await _finalize_prompt_inspect_result(
            result,
            arguments=arguments,
            llmrec_summary_fn=_db_session_prompts.llmrec_summary,
        )

    if op_id == "projects.work_summary":
        project_id = str(arguments["project_id"])
        summary = await db_bot_sessions.get_project_work_summary(
            project_id,
            limit=int(arguments.get("limit") or 50),
        )
        if summary is None:
            raise OpError(ErrorCode.NOT_FOUND, f"project {project_id!r} not found")
        return summary

    raise OpError(ErrorCode.INVALID, f"unknown sessions operation: {op_id}")
