"""A per-project override of the default memory cap applied to its tasks' containers; operator only."""

from ...db import projects
from .. import task_containers as tc
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _STR, _object
from ..ops import ErrorCode, OpError

# A byte limit, the literal "none", or null to inherit the computed default.
_CAP = {"oneOf": [
    {"type": "integer", "minimum": tc.MIN_CAP_BYTES, "maximum": tc.MAX_CAP_BYTES},
    {"type": "string", "enum": ["none"]},
    {"type": "null"},
]}
VIEW = _object({"task_container_memory_cap": _CAP}, closed=True)
RESULTS = {}
OPERATIONS = (
    Operation("task_container_memory_cap.get", "POST", "/api/v1/task_container_memory_cap/get",
              "Read a project's task container memory cap override.",
              "Read a project's task container memory cap override. Null inherits the computed default; "
              "\"none\" runs the project's task containers without a cap.",
              _object({"project_id": _STR}, closed=True), VIEW, risk="read", operator_only=True,
              level=ActionLevel.INSIDE),  # reads only Looper's own project configuration
    Operation("task_container_memory_cap.update", "POST", "/api/v1/task_container_memory_cap/update",
              "Set a project's task container memory cap override.",
              "Set a project's task container memory cap override. A whole number is an explicit byte limit, "
              "\"none\" removes the cap, and null restores the computed default. The cap is applied only while "
              "the task container guard is enabled.",
              _object({"project_id": _STR, "task_container_memory_cap": _CAP}, required=[], closed=True), VIEW,
              risk="high", confirms=True, operator_only=True,
              level=ActionLevel.INSIDE),  # stores only Looper's project setting; the steward applies it to containers
)


async def impact(server, operation, arguments, principal, headers):
    if operation.operation_id != "task_container_memory_cap.update":
        return None
    try:
        tc.checked_cap(arguments["task_container_memory_cap"])
    except ValueError as exc:
        raise OpError(ErrorCode.INVALID, str(exc)) from None
    return ("Change this project's task container memory cap? Newly registered containers of its tasks get the "
            "override; null restores the default computed from the Docker machine's memory, and \"none\" runs "
            "them without a cap. Containers already registered are not changed.")


async def run(server, operation, arguments, principal, headers):
    project_id = arguments["project_id"]
    if operation.operation_id == "task_container_memory_cap.update":
        try:
            stored = tc.checked_cap(arguments["task_container_memory_cap"])
        except ValueError as exc:
            raise OpError(ErrorCode.INVALID, str(exc)) from None
        if not await projects.set_task_container_memory_cap(project_id, stored):
            raise OpError(ErrorCode.NOT_FOUND, "project not found")
    project = await projects.get_project(project_id)
    if project is None:
        raise OpError(ErrorCode.NOT_FOUND, "project not found")
    return {"task_container_memory_cap": _view(project.get("task_container_memory_cap"))}


def _view(stored: str | None):
    if stored is None:
        return None
    if stored == "none":
        return "none"
    return int(stored)
