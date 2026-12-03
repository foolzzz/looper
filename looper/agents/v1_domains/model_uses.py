"""Read the model-use registry. Level is inside: the call reads Looper's own profiles and setting layers only."""

from __future__ import annotations

from ..action_levels import ActionLevel
from ..agent_settings import Layer
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _STR, _array, _object
from ..model_uses import REGISTRY, Follows, Group, Incompatibility, Requirement, SideEffect, list_uses
from .registry import ENGINE_OPTIONS_VIEW

_SUMMARY = "List every place Looper calls a model, the Agent Profile that applies, and why."
_DESCRIPTION = (
    _SUMMARY
    + " Read only: it does not change a profile or a setting."
    + " problem is null when every evaluated check passes, and null does not mean a launch will succeed."
    + " Evaluated checks, each the function the launch calls: profile_problem;"
    + " api_key_missing (whether an API-key provider has a stored key; the value is not read);"
    + " unrecorded_run_problem for a processor run, the leads check, a spawned run and explorer;"
    + " price_blocks_cap for consult and, through unrecorded_run_problem, for those runs."
    + " Not evaluated: whether the runtime is signed in, whether the runtime is available on this machine,"
    + " whether the role is turned off, and whether the runtime accepts consult"
    + " (coco's consult_command refuses, and that refusal is not a separate check)."
)
_PROBLEM = {
    **_NULL_STR,
    "description": (
        "Why an evaluated check refuses this use, or null when every evaluated check passes. "
        "Null does not mean a launch will succeed. "
        "Evaluated: profile_problem, api_key_missing (key presence only), "
        "unrecorded_run_problem (processor, leads check, spawned run, explorer), "
        "and price_blocks_cap (consult and those runs). "
        "Not evaluated: whether the runtime is signed in, whether the runtime is available on this machine, "
        "whether the role is turned off, and coco's consult_command."
    ),
}

_LAYER = {"type": "string", "enum": sorted({layer.value for use in REGISTRY for layer in use.layers})}
_GLOBAL_LAYER = {"type": ["string", "null"], "enum": [None, Layer.BUILTIN.value, Layer.SYSTEM.value, Layer.ROLE.value]}
_PROFILE = _object({
    "profile_id": _STR, "name": _STR, "runtime": _STR, "model": _STR, "effort": _NULL_STR,
    "engine_options": ENGINE_OPTIONS_VIEW,
}, ["profile_id", "name", "runtime", "model", "effort"], closed=True)
_PROFILE_OR_NULL = {**_PROFILE, "type": ["object", "null"]}
_REASON = {
    "type": "string",
    "enum": [item.value for item in Incompatibility],
    "description": (
        "A typed incompatibility. api_key_missing and price_blocks_cap are those launch checks. "
        "Not evaluated: whether the runtime is signed in, whether the runtime is available on this machine, "
        "whether the role is turned off, and coco's consult_command."
    ),
}
_COMPATIBLE = _object({
    "profile_id": _STR, "name": _STR, "compatible": _BOOL, "reasons": _array(_REASON),
}, closed=True)
_OVERRIDES = _object({name: _INT for name in ("project", "task", "schedule", "manager", "conversation")},
                     closed=True)
_USE = _object({
    "id": _STR,
    "role": {"type": "string", "enum": sorted({use.role.value for use in REGISTRY})},
    "group": {"type": "string", "enum": [item.value for item in Group]},
    "purpose": _STR,
    "layers": _array(_LAYER),
    "requires": _array({"type": "string", "enum": [item.value for item in Requirement]}),
    "follows": {"type": ["string", "null"], "enum": [None, *(item.value for item in Follows)]},
    "side_effects": _array({"type": "string", "enum": [item.value for item in SideEffect]}),
    "no_default": _BOOL,
    "profile": _PROFILE_OR_NULL,
    "layer": _GLOBAL_LAYER,
    "problem": _PROBLEM,
    "compatible_profiles": _array(_COMPATIBLE),
    "overrides": _OVERRIDES,
}, closed=True)

RESULTS: dict = {}
OPERATIONS = (
    Operation(
        "model_uses.list", "POST", "/api/v1/model_uses/list", _SUMMARY, _DESCRIPTION,
        _object({}, closed=True), _object({"uses": _array(_USE)}, closed=True),
        risk="read", level=ActionLevel.INSIDE,
    ),
)


async def run(server, operation, arguments, principal, headers):
    return await list_uses()
