"""Pausing and stopping a task's own containers is switched by an authenticated operator only."""

from .. import task_containers
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _object
from ..ops import ErrorCode, OpError

_HOURS = {"type": "integer", "minimum": 1, "maximum": task_containers.MAX_STOP_AFTER_HOURS}
_DAYS = {"type": ["integer", "null"], "minimum": 0, "maximum": task_containers.MAX_REMOVE_AFTER_DAYS}
VIEW = _object({"enabled": _BOOL, "stop_after_hours": _HOURS, "remove_after_days": _DAYS}, closed=True)
RESULTS = {}
OPERATIONS = (
    Operation("task_container_guard.get", "POST", "/api/v1/task_container_guard/get",
              "Read the task container guard switch.",
              "Read the task container guard switch. It is disabled by default; a paused container is stopped "
              "after stop_after_hours (24), and a ended task's stopped container is removed after "
              "remove_after_days (7; 0 disables removal).",
              _object({}, closed=True), VIEW, risk="read", operator_only=True,
              level=ActionLevel.INSIDE),  # reads only Looper's own switch
    Operation("task_container_guard.update", "POST", "/api/v1/task_container_guard/update",
              "Set the task container guard switch and grace periods.",
              "Set the task container guard switch and grace periods. Only the fields given change; null "
              "restores a default (disabled; 24 hours; remove after 7 days).",
              _object({"enabled": {"type": ["boolean", "null"]},
                       "stop_after_hours": {"type": ["integer", "null"], "minimum": 1,
                                            "maximum": task_containers.MAX_STOP_AFTER_HOURS},
                       "remove_after_days": _DAYS}, required=[], closed=True), VIEW,
              risk="high", confirms=True, operator_only=True,
              level=ActionLevel.INSIDE),  # stores only Looper's settings; acts on containers Looper's own tasks created
)


async def impact(server, operation, arguments, principal, headers):
    if operation.operation_id != "task_container_guard.update":
        return None
    try:
        task_containers.checked(arguments)
    except ValueError as exc:
        raise OpError(ErrorCode.INVALID, str(exc)) from None
    return ("Change the task container guard? When enabled, stopping a task pauses the one-off Docker containers "
            "started from its own worktrees, restarting the task unpauses them, a task that stays stopped has them "
            "stopped after the grace period and a task that ends has them stopped. A ended task's stopped "
            "containers are removed after remove_after_days (seven days by default; zero disables removal). "
            "Newly registered containers also get a default memory cap unless their project overrides it. "
            "Other containers are only listed.")


async def run(server, operation, arguments, principal, headers):
    try:
        if operation.operation_id == "task_container_guard.update":
            return await task_containers.update(arguments)
    except ValueError as exc:
        raise OpError(ErrorCode.INVALID, str(exc)) from None
    return (await task_containers.config()).view()
