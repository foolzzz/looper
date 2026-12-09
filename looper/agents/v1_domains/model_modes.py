"""Dashboard and CLI operations for model mode settings."""

from .. import model_modes
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _STR, _array, _object

_ASSIGNMENTS = {"type": "object", "additionalProperties": {"type": ["string", "null"]}}
_NAME = {**_STR, "description": "The unique mode name."}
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
    "current": _BOOL, "deviations": _array(_DEVIATION), "strict": _BOOL,
}
_MODE = _object(_MODE_FIELDS, closed=True)
_DETAIL = _object({**_MODE_FIELDS, "operator": _BOOL}, closed=True)
_LIST = _object({
    "modes": _array(_MODE), "current_key": _NULL_STR, "active_key": _NULL_STR, "matching_keys": _array(_STR),
    "assignments": {"type": "object", "additionalProperties": _NULL_STR}, "operator": _BOOL,
}, closed=True)
_SWITCH = _object({
    "status": {"type": "string", "enum": ["applied", "needs_acknowledgement"]},
    "mode": _MODE, "affected_subscriptions": _INT,
    "running_steps": _object({"worker": _INT, "reviewer": _INT}, closed=True),
    "unchanged_overrides": _object({**_OVERRIDES["properties"], "total": _INT}, closed=True),
    "warnings": _array(_object({"reason": _STR, "message": _STR, "fixes": _array(_STR)}, closed=True)),
}, ["status", "mode"], closed=True)
RESULTS = {}


def _operation(name, summary, arguments, result, required=(), *, write=False):
    return Operation(
        f"model_modes.{name}", "POST", f"/api/v1/model_modes/{name}", summary, summary,
        _object(arguments, list(required), closed=True), result,
        risk="write" if write else "read", level=ActionLevel.INSIDE, operator_only=write,
    )


OPERATIONS = (
    _operation("list", "List model modes, compatibility, and current assignments.", {}, _LIST),
    _operation("create", "Create a custom model mode.",
               {"name": _NAME, "assignments": _ASSIGNMENTS, "source_key": _KEY},
               _MODE, ("name", "assignments"), write=True),
    _operation("update", "Edit mode policy or a custom model mode’s assignments.",
               {"key": _KEY, "name": _NAME, "assignments": _ASSIGNMENTS,
                "strict": {**_BOOL, "description": "Refuse explicit agent choices outside this mode."},
                "acknowledge": _BOOL}, {"oneOf": [_MODE, _SWITCH]}, ("key",), write=True),
    _operation("delete", "Delete an inactive custom model mode.",
               {"key": _KEY}, _object({"key": _KEY}, closed=True), ("key",), write=True),
    _operation("copy", "Copy a model mode to a new custom mode.",
               {"key": _KEY, "name": _NAME}, _MODE, ("key", "name"), write=True),
    _operation("switch", "Apply a model mode to all global model uses together.",
               {"key": _KEY, "acknowledge": _BOOL}, _SWITCH, ("key",), write=True),
    _operation("save_current", "Save the current global assignments as a custom mode.",
               {"name": _NAME, "use": _BOOL, "acknowledge": _BOOL}, _SWITCH, ("name",), write=True),
    _operation("get", "Read the assignments and compatibility of one model mode.", {"key": _KEY}, _DETAIL, ("key",)),
)


async def run(server, operation, arguments, principal, headers):
    action = operation.operation_id.split(".")[-1]
    if action in ("create", "update", "delete", "copy"):
        handler = getattr(model_modes, f"{action}_mode")
        return await handler(**arguments)
    if action == "switch":
        return await model_modes.switch_mode(**arguments)
    if action == "save_current":
        return await model_modes.save_current(**arguments)
    if action == "get":
        body = await model_modes.get_mode(arguments["key"])
    else:
        body = await model_modes.list_modes()
    return {**body, "operator": principal.kind == "operator"}
