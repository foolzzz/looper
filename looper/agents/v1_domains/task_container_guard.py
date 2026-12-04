"""Pausing a stopped task's own containers is switched by an authenticated operator only."""

from .. import task_containers
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _object
from ..ops import ErrorCode, OpError

VIEW = _object({"enabled": _BOOL}, closed=True)
RESULTS = {}
OPERATIONS = (
    Operation("task_container_guard.get", "POST", "/api/v1/task_container_guard/get",
              "Read the task container guard switch.",
              "Read the task container guard switch. It is disabled by default.",
              _object({}, closed=True), VIEW, risk="read", operator_only=True,
              level=ActionLevel.INSIDE),  # reads only Looper's own switch
    Operation("task_container_guard.update", "POST", "/api/v1/task_container_guard/update",
              "Set the task container guard switch.",
              "Set the task container guard switch. Null restores the disabled default.",
              _object({"enabled": {"type": ["boolean", "null"]}}, closed=True), VIEW,
              risk="high", confirms=True, operator_only=True,
              level=ActionLevel.INSIDE),  # stores only Looper's switch; the pause itself is reversible and local
)


async def impact(server, operation, arguments, principal, headers):
    if operation.operation_id != "task_container_guard.update":
        return None
    try:
        task_containers.checked(arguments)
    except ValueError as exc:
        raise OpError(ErrorCode.INVALID, str(exc)) from None
    return ("Change the task container guard? When enabled, stopping a task pauses the one-off Docker containers "
            "started from its own worktree, and restarting the task unpauses them. Other containers are only listed.")


async def run(server, operation, arguments, principal, headers):
    try:
        if operation.operation_id == "task_container_guard.update":
            return {"enabled": await task_containers.update(arguments)}
    except ValueError as exc:
        raise OpError(ErrorCode.INVALID, str(exc)) from None
    return {"enabled": await task_containers.enabled()}
