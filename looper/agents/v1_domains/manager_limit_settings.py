"""The operator-only cap on enabled Managers, in its own operations (never the agent-accessible chat settings)."""

from ..action_levels import ActionLevel
from ..api_v1 import Operation, _INT, _object
from .. import manager_limit_settings as settings
from ..ops import ErrorCode, OpError

VIEW = _object({
    "limit": _INT,
    "source": {"type": "string", "enum": ["built-in", "setting"]},
    "built_in": _INT,
}, closed=True)
RESULTS = {}
# Both stay inside Looper: they read or store one local setting, and call no model and send nothing.
OPERATIONS = (
    Operation("manager_limit_settings.get", "POST", "/api/v1/manager_limit_settings/get",
              "Read the enabled Manager limit.",
              "Read the enabled Manager limit. An unset row keeps the built-in limit of 8.",
              _object({}, closed=True), VIEW, operator_only=True, level=ActionLevel.INSIDE),
    Operation("manager_limit_settings.update", "POST", "/api/v1/manager_limit_settings/update",
              "Set the enabled Manager limit.",
              "Set the enabled Manager limit. The value is an integer from 1 to 32; null restores the built-in 8. "
              "Lowering it never stops a running Manager: new enables are refused until the enabled count is under "
              "the limit.",
              _object({"limit": {"type": ["integer", "null"]}}, closed=True), VIEW,
              risk="high", confirms=True, operator_only=True, level=ActionLevel.INSIDE),
)


async def impact(server, operation, arguments, principal, headers):
    if operation.operation_id != "manager_limit_settings.update":
        return None
    value = arguments["limit"]
    if value is None:
        return ("Reset the enabled Manager limit to the built-in 8? The stored row is removed and every limit "
                "check answers 8 again.")
    return (f"Set the enabled Manager limit to {value}? Running Managers keep running; when {value} are already "
            "enabled, new enables are refused until one is disabled.")


async def run(server, operation, arguments, principal, headers):
    if operation.operation_id == "manager_limit_settings.get":
        return await settings.view()
    try:
        return await settings.update(arguments["limit"])
    except ValueError as exc:
        raise OpError(ErrorCode.INVALID, str(exc)) from None
