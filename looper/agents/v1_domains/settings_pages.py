"""Full dashboard settings projections and the existing compact settings tool results."""

from dataclasses import replace

from .. import scheduler_settings, schedules, vault, wait_service, waits
from ..api_v1 import _array, _object, _STR, _NULL_STR, _INT, _BOOL, _OBJ
from ..ops import API_CHANNEL, Call, Turn
from ..ops.config import answered
from ..ops.settings import _confirming
from .global_settings import _operation
from .gateway import SETTINGS as GATEWAY_SETTINGS

SCHEDULER_SETTING = _object({
    "value": {"type": ["integer", "null"]},
    "source": {"type": "string", "enum": ["setting", "built-in"]},
    "built_in": {"type": ["integer", "null"]}, "minimum": _INT, "maximum": _INT,
}, ["value", "source", "built_in", "minimum"], closed=True)
SCHEDULER_SETTINGS = _object({
    "min_interval_seconds": _object({**SCHEDULER_SETTING["properties"], "gated_value": _INT},
        [*SCHEDULER_SETTING["required"], "gated_value"], closed=True),
    "run_timeout_seconds": SCHEDULER_SETTING,
    "run_retention_days": SCHEDULER_SETTING,
    "session_context_max_tokens": SCHEDULER_SETTING,
}, closed=True)
WAIT_SETTING = _object({
    "value": _INT, "default": _INT, "min": _INT, "max": _INT,
    "source": {"type": "string", "enum": ["setting", "built-in"]},
}, closed=True)
WAIT_SETTINGS = _object({name: WAIT_SETTING for name in ("max_wait_seconds", "min_check_seconds")}, closed=True)
VAULT_SETTINGS = _object({
    "configured": _BOOL, "path": _NULL_STR, "writable": _array(_STR), "rules_file": _NULL_STR,
    "manager_read": _BOOL, "profile_source": _STR, "worktree_root": _NULL_STR, "git": _BOOL, "problem": _NULL_STR,
    "backend": {"type": "string", "enum": ["obs-srv"]}, "obs_srv_url": _NULL_STR, "token_configured": _BOOL,
    "obs_srv_token_file": _NULL_STR, "obs_srv_vault": _NULL_STR, "obs_srv_root": _NULL_STR,
    "obs_srv_scope": {"anyOf": [{"type": "string", "enum": ["root", "whole_vault"]}, {"type": "null"}]},
    "generated_folders": _array(_STR),
    "obs_srv_admin_url": _NULL_STR,
    "probe": _object({"ok": _BOOL, "problem": _NULL_STR}, ["ok", "problem"], closed=True),
    "unattended_writes": _object({
        "enabled": _BOOL,
        "reason": {"type": "string", "enum": ["registered", "no_generated_folders", "no_writable_folder",
                                               "not_configured", "setting_invalid"]},
    }, ["enabled", "reason"], closed=True),
}, ["configured", "path", "writable", "rules_file", "manager_read", "profile_source", "git", "problem",
    "unattended_writes"], closed=True)
SCHEMAS = {"SchedulerSetting": SCHEDULER_SETTING, "SchedulerSettings": SCHEDULER_SETTINGS,
           "WaitSetting": WAIT_SETTING, "WaitSettings": WAIT_SETTINGS, "VaultSettings": VAULT_SETTINGS}

LLMREC_LIMIT = _object({"value": {"type": "number"}, "built_in": {"type": "number"},
                        "minimum": {"type": "number"}, "maximum": {"type": "number"},
                        "source": {"type": "string", "enum": ["setting", "built-in"]}}, closed=True)
LLMREC_LIMITS = _object({name: LLMREC_LIMIT for name in ("retention_days", "max_total_mb")}, closed=True)

# Stripped from the Manager's compact view. The two shapes below put backend, URL,
# root and scope back on the obs-srv shape only. The token, token file, admin URL and probe stay out.
# generated_folders and unattended_writes stay on knowledge_vault.get, not on this compact view.
_COMPACT_VAULT_EXCLUDED = (
    "git", "manager_read", "profile_source", "worktree_root", "backend",
    "obs_srv_url", "token_configured", "obs_srv_token_file",
    "obs_srv_vault", "obs_srv_root", "obs_srv_scope", "generated_folders",
    "obs_srv_admin_url", "probe", "unattended_writes",
)
_COMPACT_VAULT_FILES = _object({
    name: schema for name, schema in VAULT_SETTINGS["properties"].items() if name not in _COMPACT_VAULT_EXCLUDED
}, closed=True)
_COMPACT_VAULT_OBS_SRV = _object({
    "configured": _BOOL, "backend": VAULT_SETTINGS["properties"]["backend"],
    "obs_srv_url": VAULT_SETTINGS["properties"]["obs_srv_url"],
    "obs_srv_root": VAULT_SETTINGS["properties"]["obs_srv_root"],
    "obs_srv_scope": VAULT_SETTINGS["properties"]["obs_srv_scope"],
    "writable": _array(_STR), "rules_file": _NULL_STR, "problem": _NULL_STR,
}, closed=True)
_COMPACT_VAULT = {"oneOf": [_COMPACT_VAULT_FILES, _COMPACT_VAULT_OBS_SRV]}
_COMPACT_GATEWAY = _object({name: GATEWAY_SETTINGS["properties"][name] for name in
                           ("enabled", "port", "aliases")}, closed=True)
RESULTS = {
    "settings.gateway": _object({"gateway": _COMPACT_GATEWAY}, closed=True),
    "settings.scheduler": _object({"changes": _array(_object({
        "setting": _STR, "before": _STR, "after": _STR}, closed=True))}, closed=True),
    "settings.llmrec": _object({"changes": _array(_object({
        "setting": _STR, "before": LLMREC_LIMIT, "after": LLMREC_LIMIT}, closed=True))}, closed=True),
    "settings.waits": _object({"changes": _array(_object({
        "setting": _STR, "before": WAIT_SETTING, "after": WAIT_SETTING}, closed=True))}, closed=True),
    "settings.knowledge_vault": _object({"knowledge_vault": VAULT_SETTINGS}, closed=True),
    "settings.view": {"oneOf": [
        _object({"scheduler": {"type": "object", "additionalProperties": _STR}, "waits": WAIT_SETTINGS,
                 "llmrec": LLMREC_LIMITS, "gateway": _COMPACT_GATEWAY,
                 "shared_defaults": _OBJ, "roles": _OBJ, "knowledge_vault": _COMPACT_VAULT,
                 "manager_session": _OBJ},
                ["scheduler", "waits", "llmrec", "gateway", "shared_defaults", "roles", "knowledge_vault"], closed=True),
        _object({"project": _STR, "project_layer": _OBJ, "roles": _OBJ,
                 "allowed_profiles": _array(_STR), "allowed_profiles_note": _NULL_STR}, closed=True),
    ]},
}


def _seconds(minimum, maximum=None):
    return {"type": ["integer", "null"], "minimum": minimum,
            **({"maximum": maximum} if maximum is not None else {})}


_SCHEDULER_UPDATE = _object({
    "min_interval_seconds": _seconds(1),
    "run_timeout_seconds": _seconds(1, scheduler_settings.RUN_TIMEOUT_MAX_SECONDS),
    "run_retention_days": _seconds(1, scheduler_settings.RUN_RETENTION_MAX_DAYS),
    **{name: _seconds(scheduler_settings.SESSION_CONTEXT_MIN_TOKENS, high)
       for name, high in scheduler_settings.SESSION_SETTING_LIMITS.items()},
}, [], closed=True) | {"minProperties": 1}
_WAIT_UPDATE = _object({
    "max_wait_seconds": _seconds(*waits.MAX_WAIT_RANGE),
    "min_check_seconds": _seconds(*waits.MIN_CHECK_RANGE),
}, [], closed=True) | {"minProperties": 1}
_VAULT_UPDATE = _object({"path": _NULL_STR, "writable": _array(_STR), "rules_file": _NULL_STR,
                         "manager_read": _BOOL, "profile_source": _STR, "worktree_root": _NULL_STR,
                         "backend": {"type": "string", "enum": ["files", "obs-srv"]}, "obs_srv_url": _STR,
                         "obs_srv_token_file": _NULL_STR, "obs_srv_token": _NULL_STR,
                         "obs_srv_vault": _NULL_STR, "obs_srv_root": _NULL_STR, "obs_srv_admin_url": _NULL_STR,
                         "obs_srv_scope": {"type": "string", "enum": ["root", "whole_vault"]},
                         "generated_folders": _array(_STR)}, [], closed=True) | {"minProperties": 1}

OPERATIONS = (
    _operation("scheduler_settings.get", "Read scheduler settings and their effective sources.",
               _object({}, closed=True), SCHEDULER_SETTINGS),
    _operation("scheduler_settings.update", "Update scheduler settings; null restores the fallback.",
               _SCHEDULER_UPDATE, SCHEDULER_SETTINGS, "high", True),
    _operation("wait_settings.get", "Read wait limits and their defaults.",
               _object({}, closed=True), WAIT_SETTINGS),
    _operation("wait_settings.update", "Update wait limits; null restores the built-in default.",
               _WAIT_UPDATE, WAIT_SETTINGS, "high", True),
    replace(_operation("knowledge_vault.get", "Read knowledge vault configuration, any problem, and unattended-write state.",
                       _object({"probe": _BOOL}, [], closed=True), VAULT_SETTINGS), operator_only=True),
    replace(_operation("knowledge_vault.update", "Replace knowledge vault configuration; a null path clears it.",
                       _VAULT_UPDATE, VAULT_SETTINGS, "high", True), operator_only=True),
)


def _services(family):
    # Resolve the current service functions at dispatch, rather than retaining import-time copies.
    return {
        "scheduler_settings": ("scheduler", scheduler_settings.settings_view, schedules.update_scheduler_settings),
        "wait_settings": ("waits", wait_service.settings_view, wait_service.update_settings),
        "knowledge_vault": ("knowledge_vault", vault.settings_view, vault.update_settings),
    }[family]


async def impact(server, operation, arguments, principal, headers):
    family = operation.operation_id.split(".")[0]
    action = _services(family)[0]
    values = arguments
    # The service also permits empty optional fields when clearing the vault.
    if (family == "knowledge_vault" and "path" in arguments and arguments["path"] is None
            and arguments.get("writable", []) == [] and arguments.get("rules_file") in (None, "")):
        values = {"path": None}
    # Carry the authenticated API principal into the shared confirmation helper's operator check.
    turn = Turn(channel=API_CHANNEL, chat=None, client_id=principal.client_id)
    return await _confirming(Call({"action": action, action: values}, turn, None))


async def run(server, operation, arguments, principal, headers):
    family, action = operation.operation_id.split(".")
    _, view, update = _services(family)
    if action == "get":
        return await view(probe=True) if family == "knowledge_vault" and arguments.get("probe") is True else await view()
    # Recheck filesystem and current limits at execution, including after client confirmation.
    await impact(server, operation, arguments, principal, headers)
    return await answered(update(arguments))
