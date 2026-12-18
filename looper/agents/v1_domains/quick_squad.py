"""Operator-only Quick Squad & 3-field custom agent launch and preset management."""

from .. import quick_squad
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _NULL_STR, _STR, _array, _object
from ..ops.config import answered
from .task_create import WORKSPACE_MODE

_ROLE_KIND = {**_STR, "enum": ["work", "review"]}

_MEMBER_INPUT = _object({
    "name": {**_STR, "minLength": 1, "maxLength": quick_squad.MAX_MEMBER_NAME_CHARS},
    "kind": _ROLE_KIND,
    "profile_id": {"type": ["string", "null"], "minLength": 1},
    "instructions": {**_STR, "minLength": 1, "maxLength": quick_squad.DEFAULT_PRESET_INSTRUCTIONS_MAX},
}, ["name", "kind", "instructions"], closed=True)

_MEMBER_VIEW = _object({
    "name": _STR,
    "kind": _ROLE_KIND,
    "profile_id": _NULL_STR,
    "instructions": _STR,
}, closed=True)

_LAUNCHED_MEMBER = _object({
    "role_key": _STR,
    "name": _STR,
    "kind": _ROLE_KIND,
    "profile_id": _NULL_STR,
}, closed=True)

_PRESET_VIEW = _object({
    "id": _STR,
    "name": _STR,
    "description": _STR,
    "builtin": _BOOL,
    "updated_at": _NULL_STR,
    "members": _array(_MEMBER_VIEW),
}, closed=True)

RESULTS = {}

OPERATIONS = (
    Operation(
        "quick_squad.launch",
        "POST",
        "/api/v1/quick_squad/launch",
        "Launch a Quick Squad or 3-field custom agent task.",
        "Launch a Quick Squad or 3-field custom agent task. Validates 1 to 6 custom work/review role members "
        "(referencing configured Agent Profiles) and compiles them into a governed Looper task with task_roles "
        "overrides and optional preset persistence.",
        _object({
            "project_id": {**_STR, "minLength": 1},
            "title": {**_STR, "minLength": 1, "maxLength": quick_squad.MAX_TITLE_CHARS},
            "goal": {**_STR, "minLength": 1, "maxLength": quick_squad.MAX_GOAL_CHARS},
            "members": {**_array(_MEMBER_INPUT), "minItems": quick_squad.MIN_MEMBERS,
                        "maxItems": quick_squad.MAX_MEMBERS},
            "save_preset_name": {"type": ["string", "null"], "maxLength": quick_squad.MAX_PRESET_NAME_CHARS},
            "work_dir": _STR,
            "workspace_mode": WORKSPACE_MODE,
        }, ["project_id", "title", "goal", "members"], closed=True),
        _object({
            "task_id": _STR,
            "status": _STR,
            "created_at": _STR,
            "project_id": _STR,
            "title": _STR,
            "members": _array(_LAUNCHED_MEMBER),
            "saved_preset": {"oneOf": [_PRESET_VIEW, {"type": "null"}]},
        }, closed=True),
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,  # creates only Looper task/role/preset rows
    ),
    Operation(
        "quick_squad.presets_list",
        "POST",
        "/api/v1/quick_squad/presets_list",
        "List built-in and custom Quick Squad presets.",
        "List built-in and custom Quick Squad presets. Returns built-in starter squad templates alongside "
        "operator-saved custom Quick Squad presets.",
        _object({}, closed=True),
        _object({"presets": _array(_PRESET_VIEW)}, closed=True),
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,  # reads only Looper settings
    ),
    Operation(
        "quick_squad.presets_save",
        "POST",
        "/api/v1/quick_squad/presets_save",
        "Save or update a custom Quick Squad preset.",
        "Save or update a custom Quick Squad preset. Validates 1 to 6 squad role definitions and persists a named "
        "Quick Squad preset in Looper settings.",
        _object({
            "name": {**_STR, "minLength": 1, "maxLength": quick_squad.MAX_PRESET_NAME_CHARS},
            "description": {**_STR, "maxLength": quick_squad.MAX_PRESET_DESC_CHARS},
            "members": {**_array(_MEMBER_INPUT), "minItems": quick_squad.MIN_MEMBERS,
                        "maxItems": quick_squad.MAX_MEMBERS},
        }, ["name", "members"], closed=True),
        _object({"preset": _PRESET_VIEW, "presets": _array(_PRESET_VIEW)}, closed=True),
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,  # writes only Looper settings
    ),
    Operation(
        "quick_squad.presets_delete",
        "POST",
        "/api/v1/quick_squad/presets_delete",
        "Delete a custom Quick Squad preset.",
        "Delete a custom Quick Squad preset. Removes an operator-saved Quick Squad preset by id; built-in starter "
        "templates cannot be deleted.",
        _object({"id": {**_STR, "minLength": 1}}, ["id"], closed=True),
        _object({"deleted": _STR, "presets": _array(_PRESET_VIEW)}, closed=True),
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,  # deletes only a Looper settings entry
    ),
)


async def run(server, operation, arguments, principal, headers):
    name = operation.operation_id
    if name == "quick_squad.presets_list":
        return {"presets": await answered(quick_squad.list_presets())}
    if name == "quick_squad.presets_save":
        return await answered(quick_squad.save_preset(
            name=arguments["name"],
            description=arguments.get("description", ""),
            members=arguments["members"],
        ))
    if name == "quick_squad.presets_delete":
        return await answered(quick_squad.delete_preset(arguments["id"]))
    return await answered(quick_squad.launch_squad(
        project_id=arguments["project_id"],
        title=arguments["title"],
        goal=arguments["goal"],
        members=arguments["members"],
        save_preset_name=arguments.get("save_preset_name"),
        work_dir=arguments.get("work_dir"),
        workspace_mode=arguments.get("workspace_mode"),
        client_id=principal.client_id,
        initiator="operator" if principal.kind == "operator" else "client",
        live_workers=getattr(server, "_live_workers", None) or getattr(server, "live_workers", None),
    ))
