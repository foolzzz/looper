"""Read the model-use registry and set or clear a use's global profile.

Level is inside for all three: the calls read and write Looper's own profiles and setting layers only."""

from __future__ import annotations

from ..action_levels import ActionLevel
from ..agent_settings import Layer
from ..ops import ErrorCode, OpError
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _STR, _array, _object
from ..acp_guards import refuse_client_selection
from ..model_use_settings import APPLIED, NEEDS_ACKNOWLEDGEMENT, clear_use, operator_only, set_use
from ..task_manager_runtime import NO_SANDBOX_NOTICE_REASON
from ..fallback_policy import CROSS_RUNTIME
from ..model_uses import REGISTRY, Follows, Group, Incompatibility, Requirement, SideEffect, WriteScope, list_uses
from .global_settings import PROVIDER_NOTICES
from .registry import ENGINE_OPTIONS_VIEW

_SUMMARY = "List every place Looper calls a model, the Agent Profile that applies, and why."
_DESCRIPTION = (
    _SUMMARY
    + " Read only: it does not change a profile or a setting."
    + " operator is true only when the caller holds the operator identity, so a dashboard can lock write"
    + " controls on load instead of waiting for a 403; an API client reads the same list."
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
_GLOBAL_LAYER = {"type": ["string", "null"], "enum": [None, Layer.BUILTIN.value, Layer.SYSTEM.value, Layer.ROLE.value,
                                                        WriteScope.USE_OVERRIDE.value]}
_PROFILE = _object({
    "profile_id": _STR, "name": _STR, "runtime": _STR, "model": _STR, "effort": _NULL_STR,
    "engine_options": ENGINE_OPTIONS_VIEW,
}, ["profile_id", "name", "runtime", "model", "effort"], closed=True)
_PROFILE_OR_NULL = {**_PROFILE, "type": ["object", "null"]}
_SETTING_WARNING = _object({
    "reason": {"type": "string", "enum": [Incompatibility.RESTRICTED_SESSIONS_UNSUPPORTED.value,
                                          NO_SANDBOX_NOTICE_REASON]},
    "message": _STR, "fixes": _array(_STR),
}, closed=True)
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
_FALLBACK_STEP = _object({"profile_id": _STR, "name": _STR, "runtime": _STR, "provider_id": _STR, "provider": _STR},
                        closed=True)
_FALLBACK = {**_object({
    "chain": _array(_FALLBACK_STEP),
    "cross_runtime": _BOOL,
    "code": {"type": ["string", "null"], "enum": [None, CROSS_RUNTIME]},
}, closed=True), "type": ["object", "null"],
    "description": (
        "The profiles a launch of this use falls back to, in order, each with its runtime type and provider; null "
        "for a use whose launch has no fallback. code is cross_runtime_fallback when a step changes the runtime or the provider. "
        "Whether such a launch is allowed is the top-level cross_runtime_fallback mode.")}
_USE = _object({
    "id": _STR,
    "role": {"type": "string", "enum": sorted({use.role.value for use in REGISTRY})},
    "group": {"type": "string", "enum": [item.value for item in Group]},
    "purpose": _STR,
    "layers": _array(_LAYER),
    "requires": _array({"type": "string", "enum": [item.value for item in Requirement]}),
    "follows": {"type": ["string", "null"], "enum": [None, *(item.value for item in Follows)]},
    "editable": _BOOL,
    "write_scope": {"type": "string", "enum": [item.value for item in WriteScope]},
    "uneditable_reason": _NULL_STR,
    "override_source": {"type": ["string", "null"], "enum": [None, WriteScope.USE_OVERRIDE.value]},
    "side_effects": _array({"type": "string", "enum": [item.value for item in SideEffect]}),
    "no_default": _BOOL,
    "profile": _PROFILE_OR_NULL,
    "layer": _GLOBAL_LAYER,
    "problem": _PROBLEM,
    "notes": _array(_STR),
    "fallback": _FALLBACK,
    "compatible_profiles": _array(_COMPATIBLE),
    "overrides": _OVERRIDES,
    "warnings": _array(_SETTING_WARNING),
}, ["id", "role", "group", "purpose", "layers", "requires", "follows", "editable", "write_scope",
    "uneditable_reason", "override_source", "side_effects", "no_default", "profile",
    "layer", "problem", "fallback", "compatible_profiles", "overrides"], closed=True)

_SET_SUMMARY = "Set the global Agent Profile of one model use, refusing a profile that cannot run it."
_SET_DESCRIPTION = (
    _SET_SUMMARY
    + " Role-layer uses write their role layer (the same write as agent_settings.update_role)."
    + " Per-use overrides (manager.background, gate) pin their own profile independently of the use they follow,"
    + " without changing role layers or subscriptions."
    + " Non-editable following uses (manager.handoff, consult) cannot be set."
    + " The processor's four uses share one role layer: a profile has to run all of them."
    + " Refusals are typed in details.reason: unknown_use, follows_other_use, unknown_profile,"
    + " incompatible_profile (details.reasons are the typed incompatibilities), operator_only."
    + " outbound_check, manager.background and gate need the operator."
    + " A change that would invalidate confirmed subscriptions answers status needs_acknowledgement with"
    + " affected_subscriptions and writes nothing until acknowledge_invalidation is true."
    + " Runs already started keep the profile they started with."
)
_CLEAR_SUMMARY = "Clear the global Agent Profile of one model use so it inherits again or uses its built-in one."
_CLEAR_DESCRIPTION = (
    _CLEAR_SUMMARY
    + " For a role-layer use it removes the role-layer choice (a use with no built-in profile, memory_retro,"
    + " will not run until one is chosen again). For a per-use override (manager.background, gate) it removes"
    + " the override so the use follows its default target again. The refusals, operator requirements and"
    + " acknowledgement of invalidated subscriptions are those of model_uses.set."
)
_USE_ID = {**_STR, "description": "A use id from model_uses.list."}
_ACK = {**_BOOL, "description": "true to accept that confirmed subscriptions must be confirmed again."}
_WRITE_RESULT = _object({
    "use_id": _STR,
    "status": {"type": "string", "enum": [APPLIED, NEEDS_ACKNOWLEDGEMENT]},
    "affected_subscriptions": _INT,
    "use": _USE,
    **PROVIDER_NOTICES,
    "warnings": _array(_SETTING_WARNING),
}, ["use_id", "status", "affected_subscriptions", "use"], closed=True)

RESULTS: dict = {}
OPERATIONS = (
    Operation(
        "model_uses.list", "POST", "/api/v1/model_uses/list", _SUMMARY, _DESCRIPTION,
        _object({}, closed=True),
        _object({"uses": _array(_USE), "operator": _BOOL,
                 "cross_runtime_fallback": {"type": "string", "enum": ["allow", "refuse"]}},
                ["uses", "operator", "cross_runtime_fallback"], closed=True),
        risk="read", level=ActionLevel.INSIDE,
    ),
    Operation(
        "model_uses.set", "POST", "/api/v1/model_uses/set", _SET_SUMMARY, _SET_DESCRIPTION,
        _object({"use_id": _USE_ID, "profile_id": {**_STR, "description": "The id of a registered Agent Profile."},
                 "acknowledge_invalidation": _ACK}, ["use_id", "profile_id"], closed=True),
        _WRITE_RESULT, risk="write", level=ActionLevel.INSIDE,
    ),
    Operation(
        "model_uses.clear", "POST", "/api/v1/model_uses/clear", _CLEAR_SUMMARY, _CLEAR_DESCRIPTION,
        _object({"use_id": _USE_ID, "acknowledge_invalidation": _ACK}, ["use_id"], closed=True),
        _WRITE_RESULT, risk="write", level=ActionLevel.INSIDE,
    ),
)


def _require_operator(operation, arguments, principal) -> None:
    if (operation.operation_id != "model_uses.list" and operator_only(arguments["use_id"])
            and principal.kind != "operator"):
        raise OpError(ErrorCode.FORBIDDEN, f"{arguments['use_id']} settings require operator identity",
                      details={"reason": "operator_only"})


async def impact(server, operation, arguments, principal, headers):
    _require_operator(operation, arguments, principal)
    return None


async def run(server, operation, arguments, principal, headers):
    if operation.operation_id == "model_uses.list":
        body = await list_uses()
        # The dashboard locks its write controls on load; the same list stays readable for an API client.
        body["operator"] = principal.kind == "operator"
        return body
    _require_operator(operation, arguments, principal)
    if operation.operation_id == "model_uses.set":
        await refuse_client_selection(principal, operation.operation_id, profile_id=arguments["profile_id"])
        return await set_use(arguments["use_id"], arguments["profile_id"], principal=principal.key,
                             operator=principal.kind == "operator",
                             acknowledge=arguments.get("acknowledge_invalidation", False))
    return await clear_use(arguments["use_id"], principal=principal.key, operator=principal.kind == "operator",
                           acknowledge=arguments.get("acknowledge_invalidation", False))
