"""Operator-only switch: may a profile's fallback start a different runtime (``fallback_policy``)?"""

from ..action_levels import ActionLevel
from ..api_v1 import Operation, _object
from ..fallback_policy import DEFAULT, KEY, Mode, checked, load, update
from ..ops import ErrorCode, OpError

_MODE = {"type": "string", "enum": [mode.value for mode in Mode]}
VIEW = _object({"mode": _MODE}, closed=True)
RESULTS = {}
OPERATIONS = (
    Operation("cross_runtime_fallback.get", "POST", "/api/v1/cross_runtime_fallback/get",
              "Read whether a profile fallback may start another runtime or provider.",
              "Read whether a profile fallback may start another runtime or provider. The mode is allow (the default) or refuse.",
              _object({}, closed=True), VIEW, operator_only=True,
              level=ActionLevel.INSIDE),  # reads only Looper's own setting
    Operation("cross_runtime_fallback.update", "POST", "/api/v1/cross_runtime_fallback/update",
              "Set whether a profile fallback may start another runtime or provider.",
              "Set whether a profile fallback may start another runtime or provider. With refuse, a launch whose "
              "fallback would change the runtime or the provider fails with cross_runtime_fallback_refused. Null restores the default, allow.",
              _object({"mode": {**_MODE, "type": ["string", "null"], "enum": [None, *_MODE["enum"]]}},
                      closed=True),
              VIEW, risk="high", confirms=True, operator_only=True,
              level=ActionLevel.INSIDE),  # changes only which of Looper's own profiles a launch may use
)


async def impact(server, operation, arguments, principal, headers):
    if operation.operation_id != "cross_runtime_fallback.update":
        return None
    try:
        checked(arguments["mode"])
    except ValueError as exc:
        raise OpError(ErrorCode.INVALID, str(exc)) from None
    mode = DEFAULT.value if arguments["mode"] is None else arguments["mode"]
    return (f"Set {KEY} to {mode}{' (built-in default)' if arguments['mode'] is None else ''}? "
            "With refuse, a launch whose fallback would start another runtime or another provider account fails "
            "instead; with allow it starts that profile, as before.")


async def run(server, operation, arguments, principal, headers):
    if operation.operation_id == "cross_runtime_fallback.get":
        return {"mode": (await load()).value}
    try:
        return {"mode": (await update(arguments["mode"])).value}
    except ValueError as exc:
        raise OpError(ErrorCode.INVALID, str(exc)) from None
