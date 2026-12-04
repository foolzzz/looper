"""Operator-only profile reads, relative vault source aliases and resident injection setting."""

from .. import operator_profile
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _STR, _array, _object
from ..model_uses import Incompatibility
from ..ops import ErrorCode, OpError

_ITEM = {"type": "object", "properties": {
    "value": _STR, "path": _STR, "heading": _STR, "line": _INT, "kind": _STR, "truncated": _BOOL},
         "required": ["value", "path", "heading", "line"], "additionalProperties": False}
_FIELD = {**_ITEM, "type": ["object", "null"]}
_FIELDS = _object({
    "name": _FIELD, "address": _FIELD, "working_hours": _FIELD, "time_zone": _FIELD, "reply_language": _FIELD,
    "communication_preferences": _array(_ITEM), "standing_rules": _array(_ITEM), "about": _array(_ITEM),
}, closed=True)
_CITE = _object({"field": _STR, "path": _STR, "heading": _STR, "line": _INT}, closed=True)
_SKIP = _object({"path": _STR, "reason": _STR}, closed=True)
PROFILE = _object({
    "configured": _BOOL, "version": {"type": ["integer", "null"]}, "cap": _INT, "text": _STR,
    "fields": _FIELDS, "omitted": _array(_CITE), "skipped": _array(_SKIP), "sources": _array(_STR),
}, closed=True)
SOURCE = _object({"source": _NULL_STR}, closed=True)
RESULTS: dict = {}
_MISSING_BOT = _object({"channel_id": _STR, "channel_type": _STR, "name": _STR}, closed=True)
# ``missing_operator_ids`` is present only while the stored switch is on, so it stays optional in the shared VIEW.
VIEW = _object({"enabled": _BOOL, "group_turns_isolated": _BOOL, "group_isolation_reason": _NULL_STR,
                "missing_operator_ids": _array(_MISSING_BOT),
                "warnings": _array(_object({
                    "reason": {"type": "string",
                               "enum": [Incompatibility.RESTRICTED_SESSIONS_UNSUPPORTED.value]},
                    "message": _STR, "fixes": _array(_STR)}, closed=True))},
               ["enabled", "group_turns_isolated", "group_isolation_reason"], closed=True)
HOLD_RULE_EN = ("Once the profile has been on, group turns return to main only when the profile is off AND main has "
                "started a new session.")
HOLD_RULE_ZH = "资料开启过之后，只有「资料关闭」且「主会话已开启新会话」，群聊回合才会回到主会话。"
OPERATIONS = (
    Operation("profile.get", "POST", "/api/v1/profile/get",
              "Read the compiled operator profile.",
              "Read the compiled operator profile. The source is the knowledge vault's profile_source note. "
              "An unavailable or invalid note produces an empty profile, never a cached value.",
              _object({}, closed=True), PROFILE, risk="read", operator_only=True, level=ActionLevel.INSIDE),
    Operation("profile_source.get", "POST", "/api/v1/profile_source/get",
              "Read the operator profile source file.",
              "Read the operator profile source file. Alias for knowledge_vault.profile_source, "
              "relative to the vault root, default 关于我.md.",
              _object({}, closed=True), SOURCE, risk="read", operator_only=True, level=ActionLevel.INSIDE),
    Operation("profile_source.update", "POST", "/api/v1/profile_source/update",
              "Set the operator profile source file.",
              "Set the operator profile source file. Alias for knowledge_vault.profile_source; the relative "
              "Markdown path must resolve to a regular file inside the vault, including through symlinks. "
              "Null restores 关于我.md. The independent resident injection switch is unchanged.",
              _object({"source": _NULL_STR}, closed=True), SOURCE,
              risk="high", confirms=True, operator_only=True, level=ActionLevel.INSIDE),
    Operation("profile_settings.get", "POST", "/api/v1/profile_settings/get",
              "Read the Manager resident profile setting.",
              "Read the Manager resident profile setting. Injection is disabled by default.",
              _object({}, closed=True), VIEW, operator_only=True, level=ActionLevel.INSIDE),
    Operation("profile_settings.update", "POST", "/api/v1/profile_settings/update",
              "Set the Manager resident profile setting.",
              "Set the Manager resident profile setting. Null restores the disabled default. "
              "The source file remains configured in knowledge_vault.profile_source.",
              _object({"enabled": {"type": ["boolean", "null"]}}, closed=True), VIEW,
              risk="high", confirms=True, operator_only=True, level=ActionLevel.INSIDE),
)


def _invalid(exc: operator_profile.ProfileError) -> OpError:
    return OpError(ErrorCode.INVALID, str(exc))


async def impact(server, operation, arguments, principal, headers):
    if operation.operation_id == "profile_settings.update":
        if arguments["enabled"] is True:
            return (f"Set {operator_profile.ENABLED_KEY} to true? The compiled profile goes into the Manager's private "
                    "resident content of the main session, so group turns no longer run in main: each group gets "
                    "sessions of its own that hold only that group's chat, and groups no longer see your direct chats. "
                    "A session search setting that is stored as enabled takes effect while this holds. Direct chats stay in main. "
                    "For a bot without a My ID, your own group messages there also run in the restricted shared session, "
                    "which can use only Looper's platform tools; a Manager profile whose runtime cannot run such a "
                    "session is refused there. Set My ID for each bot in Settings → Channels to keep your full-capability session in groups.")
        return (f"Set {operator_profile.ENABLED_KEY} to false? New main turns get no profile. "
                f"{HOLD_RULE_EN} Until then group turns stay in sessions of their own, because main's current "
                f"session keeps what it was given. {HOLD_RULE_ZH}")
    if operation.operation_id != "profile_source.update":
        return None
    try:
        source = await operator_profile.bound_source(operator_profile.checked_update(arguments))
    except operator_profile.ProfileError as exc:
        raise _invalid(exc) from None
    return (f"Set knowledge_vault.profile_source to {source}? "
            "This changes the source file without changing the resident injection switch.")


async def run(server, operation, arguments, principal, headers):
    try:
        if operation.operation_id == "profile.get":
            return await operator_profile.profile_view()
        if operation.operation_id == "profile_source.get":
            return await operator_profile.source_view()
        if operation.operation_id == "profile_settings.get":
            return await operator_profile.settings_view()
        if operation.operation_id == "profile_settings.update":
            return await operator_profile.update_enabled(arguments["enabled"])
        return await operator_profile.update_source(operator_profile.checked_update(arguments))
    except operator_profile.ProfileError as exc:
        raise _invalid(exc) from None
