"""Dashboard and CLI operations for model mode settings."""

from .. import model_modes
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _STR, _array, _object

_KEY = {**_STR, "description": "The mode key returned by model_modes.list."}
_NULL_STR = {"type": ["string", "null"]}
_OVERRIDES = _object({key: _INT for key in ("project", "task", "schedule", "manager", "conversation")}, closed=True)
_ITEM = _object({
    "use_id": _STR, "profile_id": _NULL_STR, "profile_name": _STR, "follows": _NULL_STR,
    "reasons": _array(_STR), "overrides": _OVERRIDES,
}, closed=True)
_DEVIATION = _object({
    "use_id": _STR, "current_profile_id": _NULL_STR, "current_profile_name": _STR,
    "assigned_profile_id": _NULL_STR, "assigned_profile_name": _STR,
}, closed=True)
_MODE_FIELDS = {
    "key": _STR, "name": _STR, "builtin": _BOOL, "usable": _BOOL, "items": _array(_ITEM),
    "current": _BOOL, "deviations": _array(_DEVIATION),
}
_MODE = _object(_MODE_FIELDS, closed=True)
_DETAIL = _object({**_MODE_FIELDS, "operator": _BOOL}, closed=True)
_LIST = _object({
    "modes": _array(_MODE), "current_key": _NULL_STR, "matching_keys": _array(_STR),
    "assignments": {"type": "object", "additionalProperties": _NULL_STR}, "operator": _BOOL,
}, closed=True)
RESULTS = {}


def _operation(name, summary, arguments, result, required=(), *, write=False):
    return Operation(
        f"model_modes.{name}", "POST", f"/api/v1/model_modes/{name}", summary, summary,
        _object(arguments, list(required), closed=True), result,
        risk="write" if write else "read", level=ActionLevel.INSIDE, operator_only=write,
    )


OPERATIONS = (
    _operation("list", "List model modes, compatibility, and current assignments.", {}, _LIST),
    _operation("get", "Read the assignments and compatibility of one model mode.", {"key": _KEY}, _DETAIL, ("key",)),
)


async def run(server, operation, arguments, principal, headers):
    if operation.operation_id == "model_modes.get":
        body = await model_modes.get_mode(arguments["key"])
    else:
        body = await model_modes.list_modes()
    return {**body, "operator": principal.kind == "operator"}
