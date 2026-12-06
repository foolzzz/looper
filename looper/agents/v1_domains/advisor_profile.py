"""Task-level advisor / advice_check profile selection and operator-only project advisor default."""

from __future__ import annotations

from ...db import projects as db_projects, tasks as db_tasks
from .. import projects
from ..action_levels import ActionLevel
from ..advisor_profile import (
    REASON_MAX_CHARS,
    AdvisorProfileCaller,
    resolve_default_advisor,
    set_task_advice_check_profile,
    set_task_advisor_profile,
    validate_advisor_profile,
)
from ..agent_settings import AgentType
from ..api_v1 import Operation, _BOOL, _NULL_STR, _OBJ, _STR, _array, _object
from ..ops import ErrorCode, OpError
from ..ops.config import answered

_ID = {"type": "string", "minLength": 1}
_ADVISOR_PROFILE_SUMMARY = "Set or clear a task's advisor or advice_check Agent Profile."
_PROJECT_DEFAULT_GET_SUMMARY = "Read a project's default advisor Agent Profile."
_PROJECT_DEFAULT_UPDATE_SUMMARY = "Set or clear a project's default advisor Agent Profile."

_COMPAT = _object({"profile_id": _STR, "name": _STR, "compatible": _BOOL, "reasons": _array(_STR)}, closed=True)
_PROJECT_DEFAULT_VIEW = _object({
    "project_id": _STR,
    "advisor_default_profile_id": _NULL_STR,
    "effective_default": _OBJ,
}, closed=True)

RESULTS = {}
OPERATIONS = (
    Operation(
        "tasks.advisor_profile",
        "POST",
        "/api/v1/tasks/advisor_profile",
        _ADVISOR_PROFILE_SUMMARY,
        _ADVISOR_PROFILE_SUMMARY
        + " Writes source 'user' at the task layer (callers cannot supply 'planner'). "
        + "Only accepted when the task's project has the advisor turned on and the profile is compatible.",
        _object({
            "task_id": _ID,
            "role": {"type": "string", "enum": ["advisor", "advice_check"]},
            "profile_id": {"type": ["string", "null"], "minLength": 1},
            "reason": {"type": "string", "maxLength": REASON_MAX_CHARS},
        }, ["task_id", "profile_id"], closed=True),
        _object({"task_id": _STR, "agents": _OBJ, "result": _OBJ}, ["task_id", "agents", "result"]),
        risk="write",
        level=ActionLevel.INSIDE,  # writes only Looper's own task row
    ),
    Operation(
        "advisor_project_default.get",
        "POST",
        "/api/v1/advisor_project_default/get",
        _PROJECT_DEFAULT_GET_SUMMARY,
        _PROJECT_DEFAULT_GET_SUMMARY
        + " The project default is suggested during Planner initialization and never alters pre-upgrade NULL tasks.",
        _object({"project_id": _ID}, closed=True),
        _PROJECT_DEFAULT_VIEW,
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,  # reads only Looper's project configuration
    ),
    Operation(
        "advisor_project_default.update",
        "POST",
        "/api/v1/advisor_project_default/update",
        _PROJECT_DEFAULT_UPDATE_SUMMARY,
        _PROJECT_DEFAULT_UPDATE_SUMMARY
        + " Operator-only. Validated for advisor compatibility; null clears the project default. "
        + "Does not alter existing tasks.",
        _object({
            "project_id": _ID,
            "profile_id": {"type": ["string", "null"], "minLength": 1},
        }, ["project_id", "profile_id"], closed=True),
        _PROJECT_DEFAULT_VIEW,
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,  # stores project configuration only
    ),
)


async def run(server, operation, arguments, principal, headers):
    if operation.operation_id == "tasks.advisor_profile":
        task_id = arguments["task_id"]
        role = arguments.get("role") or "advisor"
        profile_id = arguments.get("profile_id")
        if role == "advice_check":
            saved = await set_task_advice_check_profile(task_id, profile_id=profile_id)
        else:
            saved = await set_task_advisor_profile(
                task_id,
                caller=AdvisorProfileCaller.USER,
                profile_id=profile_id,
                reason=arguments.get("reason") or "",
            )
        task = await db_tasks.get_task(task_id)
        if task is None:
            raise OpError(ErrorCode.NOT_FOUND, "task not found")
        agents = await answered(projects.agents_view(task))
        return {"task_id": task_id, "agents": agents, "result": saved}

    project_id = arguments["project_id"]
    if operation.operation_id == "advisor_project_default.update":
        wanted = arguments.get("profile_id")
        matched_id: str | None = None
        if wanted is not None:
            match, _ = await validate_advisor_profile(AgentType.ADVISOR, wanted, for_planner=False)
            matched_id = str(match["id"])
        if not await db_projects.set_advisor_default_profile(project_id, matched_id):
            raise OpError(ErrorCode.NOT_FOUND, "project not found")
    project = await db_projects.get_project(project_id)
    if project is None:
        raise OpError(ErrorCode.NOT_FOUND, "project not found")
    effective = await resolve_default_advisor(project)
    return {
        "project_id": project_id,
        "advisor_default_profile_id": project.get("advisor_default_profile_id"),
        "effective_default": effective,
    }
