"""Operator-only first-class archival for non-active tasks."""

from __future__ import annotations

from typing import Any

from ...db import task_archive as db_task_archive
from ...db import tasks as db_tasks
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _STR, _array, _object
from ..ops import ErrorCode, OpError

_TASK_ID: dict[str, Any] = {"type": "string", "minLength": 1, "pattern": r"\S"}

_ARCHIVED_ROW = _object(
    {
        "task_id": _STR,
        "title": _STR,
        "project_id": _STR,
        "project_name": _STR,
        "status": _STR,
        "archived_at": _STR,
    },
    closed=True,
)

RESULTS: dict[str, dict[str, Any]] = {}

OPERATIONS = (
    Operation(
        "tasks.archive",
        "POST",
        "/api/v1/tasks/archive",
        "Archive a non-active task.",
        "Archive a non-active task. Supports stopped, draft, init, failed, cancelled or completed tasks while "
        "keeping their real status, git history, logs and lessons intact. Active tasks or tasks with a running "
        "Planner are refused with 409 conflict. Operator-only.",
        _object({"task_id": _TASK_ID}, closed=True),
        _object({"task_id": _STR, "status": _STR, "archived": _BOOL, "archived_at": _STR}, closed=True),
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,  # updates only Looper's own archive metadata; sends nothing
    ),
    Operation(
        "tasks.unarchive",
        "POST",
        "/api/v1/tasks/unarchive",
        "Restore an archived task to active views.",
        "Restore an archived task to active views. Removes the archive marker from a task so it appears in active "
        "overview counts and work lists again. Operator-only.",
        _object({"task_id": _TASK_ID}, closed=True),
        _object({"task_id": _STR, "status": _STR, "archived": _BOOL}, closed=True),
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,  # updates only Looper's own archive metadata; sends nothing
    ),
    Operation(
        "tasks.archived_list",
        "POST",
        "/api/v1/tasks/archived_list",
        "List archived tasks.",
        "List archived tasks. Ordered by archived_at descending, skipping any deleted tasks. Operator-only.",
        _object({}, closed=True),
        _object({"items": _array(_ARCHIVED_ROW), "count": _INT}, closed=True),
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,  # reads only Looper's stored archive metadata and task summaries
    ),
)


async def run(server, operation, arguments, principal, headers):
    if operation.operation_id == "tasks.archived_list":
        items = await db_task_archive.list_archived_tasks()
        return {"items": items, "count": len(items)}

    task_id = arguments["task_id"]
    task = await db_tasks.get_task(task_id)
    if task is None:
        raise OpError(ErrorCode.NOT_FOUND, "task not found", field="task_id")

    if operation.operation_id == "tasks.archive":
        task_router = getattr(server, "_task_router", None)
        if task["status"] in db_tasks.ACTIVE_STATUSES or (
            task_router is not None and task_router.has_planner(task_id)
        ):
            raise OpError(
                ErrorCode.CONFLICT,
                "task is active: stop the task before archiving it",
                details={"status": task["status"], "reason": "task_active"},
            )
        entry = await db_task_archive.archive_task(task_id, status=task["status"])
        return {
            "task_id": task_id,
            "status": task["status"],
            "archived": True,
            "archived_at": entry["archived_at"],
        }

    await db_task_archive.unarchive_task(task_id)
    return {
        "task_id": task_id,
        "status": task["status"],
        "archived": False,
    }
