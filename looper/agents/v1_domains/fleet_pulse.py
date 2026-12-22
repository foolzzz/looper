"""Real-time Multi-Agent Fleet Pulse snapshot endpoint (`POST /api/v1/fleet/pulse`)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from ...db import bot_sessions as db_bot_sessions
from ...db import live_workers as db_live_workers
from ...db import managers as db_managers
from ...db.connection import get_pool
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _INT, _NULL_STR, _STR, _array, _object
from ..live_workers import serialize_worker
from ..ops import ErrorCode, OpError

_MAX_PULSE_LIMIT = 50
_ACTIVE_WORKER_STATES = ("starting", "working", "idle", "stopping")
_WORKER_SORT_PRIORITY = {"working": 0, "starting": 1, "stopping": 2, "idle": 3}

_FLEET_SUMMARY = _object(
    {
        "working_sessions": _INT,
        "active_workers": _INT,
        "needs_you_sessions": _INT,
        "waiting_gates": _INT,
    },
    ["working_sessions", "active_workers", "needs_you_sessions", "waiting_gates"],
)

_FLEET_SESSION = _object(
    {
        "bot_id": _STR,
        "bot_name": _STR,
        "session_key": _STR,
        "chat_session_id": _STR,
        "kind": _STR,
        "title": _STR,
        "project_id": _NULL_STR,
        "project_name": _NULL_STR,
        "runtime_state": {"type": "string", "enum": ["working", "needs_you", "idle"]},
        "status": {"type": "string", "enum": ["working", "needs_you", "idle", "archived"]},
        "legacy_task_id": _NULL_STR,
        "task_status": _NULL_STR,
        "primary_work_dir": _NULL_STR,
        "worktree_path": _NULL_STR,
        "waiting_gates": _INT,
        "active_worker_count": _INT,
        "total_worker_count": _INT,
        "last_active_at": _NULL_STR,
    },
    [
        "bot_id",
        "bot_name",
        "session_key",
        "chat_session_id",
        "kind",
        "title",
        "runtime_state",
        "status",
        "waiting_gates",
        "active_worker_count",
        "total_worker_count",
    ],
)

_FLEET_WORKER = _object(
    {
        "dispatch_id": _STR,
        "task_id": _NULL_STR,
        "manager_id": _STR,
        "bot_name": _STR,
        "coordinator_session_key": _NULL_STR,
        "chat_session_id": _NULL_STR,
        "seat_key": _STR,
        "role_kind": {"type": "string", "enum": ["work", "review"]},
        "role_key": _STR,
        "title": _STR,
        "state": {"type": "string", "enum": ["starting", "working", "idle", "stopping", "released", "failed"]},
        "work_dir": _STR,
        "worktree_mode": {"type": "string", "enum": ["shared", "worktree"]},
        "project_id": _NULL_STR,
        "parent_dispatch_id": _NULL_STR,
        "tree_depth": _INT,
        "current_activity": _NULL_STR,
        "current_activity_kind": {
            "type": ["string", "null"],
            "enum": ["tool", "thinking", "assistant", "room", "idle", None],
        },
        "current_activity_started_at": _NULL_STR,
        "updated_at": _NULL_STR,
    },
    [
        "dispatch_id",
        "task_id",
        "manager_id",
        "bot_name",
        "seat_key",
        "role_kind",
        "role_key",
        "title",
        "state",
        "work_dir",
        "worktree_mode",
        "tree_depth",
        "current_activity",
        "current_activity_kind",
        "current_activity_started_at",
    ],
)

_PULSE_RES = _object(
    {
        "server_time": _STR,
        "summary": _FLEET_SUMMARY,
        "active_sessions": _array(_FLEET_SESSION),
        "active_workers": _array(_FLEET_WORKER),
    },
    ["server_time", "summary", "active_sessions", "active_workers"],
)

RESULTS: dict[str, Any] = {}

OPERATIONS = (
    Operation(
        "fleet.pulse",
        "POST",
        "/api/v1/fleet/pulse",
        "Get a real-time fleet pulse snapshot of active Bot sessions and live workers.",
        "Get a real-time fleet pulse snapshot of active Bot sessions and live workers. "
        "Merges live in-memory worker micro-activity with active Bot sessions and waiting user gates.",
        _object(
            {
                "limit": {"type": "integer", "minimum": 1, "maximum": _MAX_PULSE_LIMIT},
                "bot_id": {"type": "string", "minLength": 1, "maxLength": 96},
                "project_id": {"type": "string", "minLength": 1, "maxLength": 96},
            },
            [],
            closed=True,
        ),
        _PULSE_RES,
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
)


def _live_worker_pool(server: Any) -> Any:
    if server is None:
        return None
    return getattr(server, "_live_workers", None) or getattr(server, "live_workers", None)


async def _count_waiting_gates() -> int:
    try:
        pool = get_pool()
        count = await pool.fetchval(
            "SELECT count(*)::int FROM task_user_gates WHERE state IN ('open', 'discussing')"
        )
        return int(count or 0)
    except Exception:
        return 0


async def _manager_name_map() -> dict[str, str]:
    try:
        rows = await db_managers.list_managers()
        return {str(r["id"]): str(r.get("name") or r["id"]) for r in rows if r.get("id")}
    except Exception:
        return {}


def _project_session_row(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "bot_id": str(item["bot_id"]),
        "bot_name": str(item.get("bot_name") or item["bot_id"]),
        "session_key": str(item["session_key"]),
        "chat_session_id": str(item.get("chat_session_id") or ""),
        "kind": str(item.get("kind") or "workspace"),
        "title": str(item.get("title") or item["session_key"]),
        "project_id": item.get("project_id"),
        "project_name": item.get("project_name"),
        "runtime_state": str(item.get("runtime_state") or "idle"),
        "status": str(item.get("status") or "idle"),
        "legacy_task_id": item.get("legacy_task_id"),
        "task_status": item.get("task_status"),
        "primary_work_dir": item.get("primary_work_dir"),
        "worktree_path": item.get("worktree_path"),
        "waiting_gates": int(item.get("waiting_gates") or 0),
        "active_worker_count": int(item.get("active_worker_count") or 0),
        "total_worker_count": int(item.get("total_worker_count") or 0),
        "last_active_at": item.get("last_active_at"),
    }


def _project_worker_row(
    row: dict[str, Any],
    *,
    live_handle: Any,
    bot_names: dict[str, str],
) -> dict[str, Any]:
    wire = serialize_worker(row, live_handle=live_handle)
    manager_id = str(wire["manager_id"])
    return {
        "dispatch_id": wire["dispatch_id"],
        "task_id": wire["task_id"],
        "manager_id": manager_id,
        "bot_name": bot_names.get(manager_id, manager_id),
        "coordinator_session_key": str(row["coordinator_session_key"]) if row.get("coordinator_session_key") else None,
        "chat_session_id": wire["chat_session_id"],
        "seat_key": wire["seat_key"],
        "role_kind": wire["role_kind"],
        "role_key": wire["role_key"],
        "title": wire["title"],
        "state": wire["state"],
        "work_dir": wire["work_dir"],
        "worktree_mode": wire["worktree_mode"],
        "project_id": wire["project_id"],
        "parent_dispatch_id": wire["parent_dispatch_id"],
        "tree_depth": wire["tree_depth"],
        "current_activity": wire["current_activity"],
        "current_activity_kind": wire["current_activity_kind"],
        "current_activity_started_at": wire["current_activity_started_at"],
        "updated_at": wire["updated_at"],
    }


async def run(
    server: Any,
    operation: Operation,
    arguments: dict[str, Any],
    principal: Any,
    headers: Any,
) -> dict[str, Any]:
    del principal, headers
    if operation.operation_id != "fleet.pulse":
        raise OpError(ErrorCode.INVALID, f"unknown fleet operation {operation.operation_id!r}")

    limit = max(1, min(int(arguments.get("limit") or _MAX_PULSE_LIMIT), _MAX_PULSE_LIMIT))
    bot_id = str(arguments["bot_id"]).strip() if arguments.get("bot_id") else None
    project_id = str(arguments["project_id"]).strip() if arguments.get("project_id") else None

    sessions_res = await db_bot_sessions.list_sessions(
        bot_id=bot_id,
        project_id=project_id,
        lifecycle_state="active",
        limit=limit,
    )
    active_sessions = [_project_session_row(item) for item in sessions_res.get("items") or ()]

    bot_names = await _manager_name_map()
    for sess in active_sessions:
        bot_names.setdefault(sess["bot_id"], sess["bot_name"])

    worker_rows = await db_live_workers.list_dispatches(
        manager_id=bot_id,
        project_id=project_id,
        states=_ACTIVE_WORKER_STATES,
    )
    lw_pool = _live_worker_pool(server)
    live_handle_getter = getattr(lw_pool, "live_handle_for", None)

    projected_workers: list[dict[str, Any]] = []
    seen_dispatch_ids: set[str] = set()
    for row in worker_rows:
        did = str(row["id"])
        seen_dispatch_ids.add(did)
        handle = live_handle_getter(did) if callable(live_handle_getter) else None
        projected_workers.append(_project_worker_row(row, live_handle=handle, bot_names=bot_names))

    # Merge any live in-memory handles not yet present in the DB query result.
    live_snap_fn = getattr(lw_pool, "live_activity_snapshot", None)
    if callable(live_snap_fn):
        for did, snap in live_snap_fn().items():
            if did in seen_dispatch_ids:
                continue
            state = str(snap.get("state") or "")
            if state not in _ACTIVE_WORKER_STATES:
                continue
            if bot_id and str(snap.get("manager_id") or "") != bot_id:
                continue
            if project_id and str(snap.get("project_id") or "") != project_id:
                continue
            manager_id = str(snap.get("manager_id") or "manager")
            projected_workers.append(
                {
                    "dispatch_id": did,
                    "task_id": snap.get("task_id"),
                    "manager_id": manager_id,
                    "bot_name": bot_names.get(manager_id, manager_id),
                    "coordinator_session_key": None,
                    "chat_session_id": snap.get("chat_session_id"),
                    "seat_key": str(snap.get("seat_key") or did),
                    "role_kind": "review" if snap.get("role_kind") == "review" else "work",
                    "role_key": str(snap.get("role_key") or "worker"),
                    "title": str(snap.get("seat_key") or did),
                    "state": state,
                    "work_dir": str(snap.get("work_dir") or ""),
                    "worktree_mode": "worktree" if snap.get("worktree_mode") == "worktree" else "shared",
                    "project_id": snap.get("project_id"),
                    "parent_dispatch_id": None,
                    "tree_depth": 1,
                    "current_activity": snap.get("current_activity"),
                    "current_activity_kind": snap.get("current_activity_kind"),
                    "current_activity_started_at": snap.get("current_activity_started_at"),
                    "updated_at": snap.get("current_activity_started_at"),
                }
            )

    projected_workers.sort(
        key=lambda w: (
            _WORKER_SORT_PRIORITY.get(str(w["state"]), 9),
            "" if not w.get("current_activity_started_at") else "0",
            str(w.get("updated_at") or ""),
        ),
    )
    active_workers = projected_workers[:limit]

    session_waiting_gates = sum(int(s["waiting_gates"]) for s in active_sessions)
    waiting_gates = session_waiting_gates if (bot_id or project_id) else max(
        session_waiting_gates,
        await _count_waiting_gates(),
    )
    working_sessions = sum(1 for s in active_sessions if s["runtime_state"] == "working")
    needs_you_sessions = sum(1 for s in active_sessions if s["runtime_state"] == "needs_you")

    return {
        "server_time": datetime.now(timezone.utc).isoformat(),
        "summary": {
            "working_sessions": working_sessions,
            "active_workers": len(active_workers),
            "needs_you_sessions": needs_you_sessions,
            "waiting_gates": waiting_gates,
        },
        "active_sessions": active_sessions,
        "active_workers": active_workers,
    }
