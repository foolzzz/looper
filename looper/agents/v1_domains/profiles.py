"""Full dashboard profiles and previews, alongside compact Manager results."""

from .. import env_guard, profile_registry, prompt_preview, task_manager_runtime
from ..acp_guards import refuse_client_selection
from ..fallback_policy import CROSS_RUNTIME, save_notices
from ..api_v1 import Operation, _array, _object, _STR, _NULL_STR, _BOOL, _OBJ
from ..ops import OPERATOR, SELF
from ..ops.config import answered, profile_deletion_impact
from .global_settings import ROLE
from .task_direct import SETTING_WARNING
from .registry import AGENT_PROFILE, ENGINE_OPTIONS_VIEW, PROFILE_MODEL, PROFILE_PROVIDER, RUNTIME_TYPE

# The plugins a profile loads: written by the operator only (``env_guard.profile_data``).
PLUGIN_ENTRY = _object({"id": _STR, "name": _STR, "version": _STR, "fingerprint": _STR, "config": _OBJ},
                       ["id", "name", "version", "fingerprint"], closed=True)
ENGINE_OPTIONS = _object({"dsh_plugins": _array(PLUGIN_ENTRY)}, [], closed=True)
_FIELDS = {"name": _STR, "runtime_id": _STR, "model_id": _STR, "effort": _NULL_STR,
           "agent_teams": _BOOL, "web_search": _BOOL, "custom_prompt": _STR, "fallback_profile_id": _NULL_STR,
           "engine_options": ENGINE_OPTIONS}
PROFILE_PATCH = {**_object(_FIELDS, [], closed=True), "minProperties": 1,
                 "anyOf": [{"required": [name]} for name in _FIELDS]}
FALLBACK_NOTICES = _array(_object({
    "kind": {"const": CROSS_RUNTIME}, "profile_id": _STR, "chain": _array(_object(
        {"profile_id": _STR, "name": _STR, "runtime": _STR, "provider_id": _STR, "provider": _STR},
        closed=True)), "message": _STR}, closed=True))
PROFILE_RESULT = _object({"profile": AGENT_PROFILE, "warnings": _array(_STR),
                          "task_manager_warnings": _array(SETTING_WARNING),
                          "fallback_notices": FALLBACK_NOTICES}, ["profile", "warnings"], closed=True)
COMPACT_PROFILE = _object({
    "profile_id": _STR, "name": _STR, "runtime": _STR, "provider": PROFILE_PROVIDER,
    "model_id": _STR, "model": PROFILE_MODEL, "effort": _NULL_STR, "agent_teams": _BOOL, "web_search": _BOOL,
    "model_path": AGENT_PROFILE["properties"]["model_path"],
    "custom_prompt": _STR, "roles": _array(ROLE), "builtin": _BOOL, "used_by": _NULL_STR,
    "fallback_profile_id": _NULL_STR, "fallback_profile_name": _NULL_STR, "engine_options": ENGINE_OPTIONS_VIEW,
}, ["profile_id", "name", "runtime", "provider", "model_id", "model", "effort", "agent_teams", "web_search",
    "model_path", "custom_prompt", "roles", "builtin", "used_by", "fallback_profile_id", "fallback_profile_name"],
    closed=True)  # engine_options appears only for a profile that has plugins (or an unreadable stored value)
PROMPT_BLOCK = _object({"name": _STR, "owner": {"type": "string", "enum": ["looper", "runtime"]},
                        "text": _NULL_STR, "note": _STR}, closed=True)
PROMPT_PREVIEW = _object({
    "profile": _object({"id": _STR, "name": _STR}, closed=True), "role": _STR,
    "runtime": _STR, "system_prompt_mode": _STR, "role_system_prompt_mode": _STR,
    "system_prompt_mode_source": _STR, "role_system_prompt_mode_source": _STR,
    "custom_prompt_set": _BOOL, "looper_prompt_sha256": _STR, "prompt_layers": _OBJ,
    "blocks": _array(PROMPT_BLOCK), "notes": _array(_STR), "engine_options": ENGINE_OPTIONS_VIEW,
}, closed=True)
SCHEMAS = {"EngineOptions": ENGINE_OPTIONS, "ProfilePatch": PROFILE_PATCH, "CompactProfile": COMPACT_PROFILE,
           "PromptPreview": PROMPT_PREVIEW, "PromptBlock": PROMPT_BLOCK}
_COMPACT_RESULT = _object({"profile": COMPACT_PROFILE, "warnings": _array(_STR),
                         "fallback_notices": FALLBACK_NOTICES}, ["profile", "warnings"], closed=True)
RESULTS = {
    "agent_profiles.list": _object({
        "profiles": _array(COMPACT_PROFILE),
        "runtimes": _array(_object({"runtime_id": _STR, "name": _STR, "type": _STR,
                                    "roles": _array(ROLE)}, closed=True)),
        "runtime_types": _array(RUNTIME_TYPE),
        "models": _array(_object({**PROFILE_MODEL["properties"], "provider_name": _STR}, closed=True)),
    }, closed=True),
    "agent_profiles.create": _COMPACT_RESULT,
    "agent_profiles.update": _COMPACT_RESULT,
    "agent_profiles.delete": _object({"deleted": _STR}, closed=True),
}


def _op(action, request, result, risk="write", *, client_confirm=SELF, operator_only=False):
    name = f"profiles.{action}"
    description = {"list": "List configured Agent Profiles.",
                   "create": "Create an Agent Profile.", "update": "Patch an Agent Profile.",
                   "delete": "Delete an unused Agent Profile.",
                   "prompt_preview": "Preview an Agent Profile's prompt without starting a runtime or writing files."}[action]
    return Operation(name, "POST", "/api/v1/" + name.replace(".", "/"), description, description,
                     request, result, risk=risk, confirms=risk == "high", client_confirm=client_confirm,
                     operator_only=operator_only)


OPERATIONS = (
    _op("list", _object({}, closed=True), _object({"profiles": _array(AGENT_PROFILE)}, closed=True), "read",
        operator_only=True),
    _op("create", _object(_FIELDS, ["name", "runtime_id", "model_id"], closed=True), PROFILE_RESULT),
    _op("update", _object({"profile_id": _STR, "fields": PROFILE_PATCH}, closed=True), PROFILE_RESULT,
        client_confirm=OPERATOR("custom_prompt")),
    _op("delete", _object({"profile_id": _STR}, closed=True), _object({"deleted": _STR}, closed=True), "high"),
    _op("prompt_preview", _object({"profile_id": _STR, "role": ROLE, "project_id": _STR},
                                  ["profile_id", "role"], closed=True), PROMPT_PREVIEW, "read"),
)


async def _selection(operation, arguments, principal):
    name = operation.operation_id
    if name not in ("profiles.create", "profiles.update"):
        return
    fields = arguments if name == "profiles.create" else arguments["fields"]
    await refuse_client_selection(principal, name, profile_id=arguments.get("profile_id"),
                                  runtime_id=fields.get("runtime_id"))
    await refuse_client_selection(principal, name, profile_id=fields.get("fallback_profile_id"))
    await answered(env_guard.profile_data(principal.kind != "operator", fields,
                                          arguments.get("profile_id") if name == "profiles.update" else None))


async def impact(server, operation, arguments, principal, headers):
    await _selection(operation, arguments, principal)
    if operation.operation_id != "profiles.delete":
        return None
    row = await answered(profile_registry.deletable_profile(arguments["profile_id"]))
    return profile_deletion_impact(row)


async def run(server, operation, arguments, principal, headers):
    await _selection(operation, arguments, principal)
    name = operation.operation_id
    if name == "profiles.list":
        view = await answered(profile_registry.registry_view(server_claude=getattr(server, "_claude_bin", "claude")))
        return {"profiles": view["profiles"]}
    if name == "profiles.prompt_preview":
        return await answered(prompt_preview.preview(arguments["profile_id"], arguments["role"],
                                                     arguments.get("project_id")))
    if name == "profiles.create":
        data = await answered(env_guard.profile_data(principal.kind != "operator", arguments, None))
        result = await answered(profile_registry.create_profile(data))
        if notices := await save_notices(result["profile"]["profile_id"]):
            result["fallback_notices"] = notices
        return result
    if name == "profiles.update":
        data = await answered(env_guard.profile_data(principal.kind != "operator", arguments["fields"],
                                                     arguments["profile_id"]))
        if not data:
            # Nothing but an unchanged engine option was sent: there is nothing to write.
            return await answered(profile_registry.profile_result(arguments["profile_id"]))
        result = await answered(profile_registry.update_profile(arguments["profile_id"], data,
                                                                operator=principal.kind == "operator"))
        # An edit can move the runtime of a profile the task Manager uses: say what that runtime lacks.
        if found := await task_manager_runtime.in_use_notice(arguments["profile_id"]):
            result["task_manager_warnings"] = [found]
        if notices := await save_notices(arguments["profile_id"]):
            result["fallback_notices"] = notices
        return result
    # The service repeats every usage check at execution, including after client confirmation.
    return await answered(profile_registry.delete_profile(arguments["profile_id"]))
