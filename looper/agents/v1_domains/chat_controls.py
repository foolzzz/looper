"""Manager session profiles and operator chat controls, backed by the existing services."""

from .. import api_v1, chat_settings, mid_turn_input, profile_registry, task_conversations_settings
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _array, _object, _STR, _NULL_STR, _INT, _BOOL
from ..model_uses import Incompatibility
from ..operator_sessions import OperatorSessionError
from ..ops import ErrorCode, OpError
from ..session_routing import OPERATOR_THREAD
from ...db import operator_sessions as db_operator_sessions


def _nullable(schema):
    return {**schema, "type": ["object", "null"]}


_SETTING_WARNING = _object({
    "reason": {"type": "string", "enum": [Incompatibility.RESTRICTED_SESSIONS_UNSUPPORTED.value]},
    "message": _STR, "fixes": _array(_STR),
}, closed=True)
_SETTING_WARNINGS = _array(_SETTING_WARNING)


EFFECT = {"type": "string", "enum": ["current", "resumes", "new_session", "starts"]}
SOURCE = {"type": "string", "enum": ["builtin", "system", "role", "project", "role_project", "session",
                                       "profile", "task", "planner_task", "planner_step"]}
PROFILE_SUMMARY = _object({"profile_id": _STR, "name": _STR, "runtime": _STR, "provider": _STR,
                           "model": _STR, "effort": _NULL_STR})
PROFILE_CHOICE = _object({"number": _INT, "profile_id": _STR, "name": _STR, "runtime": _STR,
                          "provider": _STR, "model": _STR, "effect": EFFECT, "problem": _NULL_STR,
                          "checking": _BOOL},
                         required=["number", "profile_id", "name", "runtime", "provider", "model", "effect", "problem"])
SESSION_VIEW = _object({
    "session": _object({"active": _BOOL, "runtime": _NULL_STR, "profile_id": _NULL_STR}),
    "selected": _nullable(_object({"profile_id": _STR, "name": _STR})),
    "effective": _object({"profile": _nullable(PROFILE_SUMMARY), "source": SOURCE}),
    "problem": _NULL_STR,
    "follow_settings": _nullable(_object({"name": _STR, "effect": EFFECT})),
    "choices": _array(PROFILE_CHOICE),
})
CHAT_TURN = _object({"message_id": _STR, "client_message_id": _NULL_STR, "channel": _STR,
                     "started_at": _STR, "state": _STR, "method": _NULL_STR,
                     "stopping": _BOOL, "can_interrupt": _BOOL, "can_steer": _BOOL})
COMPLETION_TURNS = {"type": "string", "enum": [turns.value for turns in chat_settings.CompletionTurns]}
_MISSING_BOT = _object({"channel_id": _STR, "channel_type": _STR, "name": _STR}, closed=True)
_MAX_RESIDENT = {"type": "integer", "minimum": chat_settings.session_routing.MAX_RESIDENT_RANGE[0],
                 "maximum": chat_settings.session_routing.MAX_RESIDENT_RANGE[1]}
CHAT_SETTINGS = _object({"stop_enabled": _BOOL, "completion_turns": COMPLETION_TURNS,
                         "completion_turns_is_default": _BOOL, "research_order": _BOOL,
                         "research_order_is_default": _BOOL, "ledger_enabled": _BOOL,
                         "ledger_enabled_is_default": _BOOL})
SESSION_ROUTING = _object({"session_routing_enabled": _BOOL, "max_resident": _MAX_RESIDENT,
                          "group_turns_isolated": _BOOL, "group_isolation_reason": _NULL_STR})
SESSION_ROUTING_UPDATED = _object({**SESSION_ROUTING["properties"], "missing_operator_ids": _array(_MISSING_BOT),
                                   "warnings": _SETTING_WARNINGS},
                                  required=SESSION_ROUTING["required"])
CHAT_SETTINGS_UPDATED = _object({**CHAT_SETTINGS["properties"], "missing_operator_ids": _array(_MISSING_BOT)},
                                required=CHAT_SETTINGS["required"])
CHAT_SETTINGS_UPDATE = _object({
    "stop_enabled": {"type": ["boolean", "null"]},
    "completion_turns": {"type": ["string", "null"], "enum": [*COMPLETION_TURNS["enum"], None]},
    "research_order": {"type": ["boolean", "null"]},
    "ledger_enabled": {"type": ["boolean", "null"]},
}, [], closed=True)
SCHEMAS = {"ManagerSessionEffect": EFFECT, "SettingSource": SOURCE,
           "ManagerSessionProfileSummary": PROFILE_SUMMARY, "ManagerProfileChoice": PROFILE_CHOICE,
           "ManagerSessionView": SESSION_VIEW, "ChatTurn": CHAT_TURN, "ChatSettings": CHAT_SETTINGS}
RESULTS = {}
_ID = {"type": "string", "minLength": 1}


def _op(name, description, request, result, risk="read", *, operator_only=False):
    return Operation(name, "POST", "/api/v1/" + name.replace(".", "/"), description, description,
                     request, result, risk=risk, confirms=risk == "high", operator_only=operator_only,
                     level=ActionLevel.INSIDE)  # reads or changes only Looper's own session and chat controls


OPERATIONS = (
    _op("manager_session.get", "Read a Manager's session and available Agent Profiles.",
        _object({"manager": _STR, "session_id": _ID}, [], closed=True), SESSION_VIEW),
    _op("manager_session.select_profile", "Choose a Manager session's profile; null follows Settings.",
        _object({"manager": _STR, "session_id": _ID, "profile_id": _NULL_STR}, ["profile_id"], closed=True),
        _object({**SESSION_VIEW["properties"], "effect": EFFECT, "text": _STR}), "write"),
    _op("operator_chat.turn", "Read the live Manager turn answering a dashboard conversation.",
        _object({"session_id": _ID}, closed=True), _object({"turn": _nullable(CHAT_TURN)}), operator_only=True),
    _op("operator_chat.stop", "Stop the Manager reply to this message.",
        _object({"message_id": _ID}, closed=True),
        _object({"state": {"type": "string", "enum": ["stopping", "already_stopping"]},
                 "phase": _NULL_STR, "method": _NULL_STR}), "write", operator_only=True),
    _op("chat_settings.get", "Read chat settings: reply stopping, completion turns, research order and the ledger.",
        _object({}, closed=True), CHAT_SETTINGS),
    _op("chat_settings.update", "Change chat settings; null restores a default. Turning the ledger on lists bots with no operator id.",
        CHAT_SETTINGS_UPDATE, CHAT_SETTINGS_UPDATED, "high"),
    _op("session_routing.get", "Read the session routing controls.",
        _object({}, closed=True), SESSION_ROUTING, operator_only=True),
    _op("session_routing.update", "Change session routing; null restores a default. Enabling it lists bots with no operator id.",
        _object({"session_routing_enabled": {"type": ["boolean", "null"]},
                 "max_resident": {**_MAX_RESIDENT, "type": ["integer", "null"]}},
                [], closed=True), SESSION_ROUTING_UPDATED, "high", operator_only=True),
)


def validate_arguments(schema, arguments):
    # Explain unknown chat settings before closed-schema validation obscures the setting name.
    if schema is CHAT_SETTINGS_UPDATE and isinstance(arguments, dict):
        try:
            chat_settings.checked(arguments)
        except ValueError as exc:
            raise OpError(ErrorCode.INVALID, str(exc)) from None
    return api_v1.validate_arguments(schema, arguments)


async def impact(server, operation, arguments, principal, headers):
    if operation.operation_id not in ("chat_settings.update", "session_routing.update"):
        return None
    try:
        values = (chat_settings.checked_session_routing(arguments) if operation.operation_id == "session_routing.update"
                  else chat_settings.checked(arguments))
    except ValueError as exc:
        raise OpError(ErrorCode.INVALID, str(exc)) from None
    _check_operator(values, principal)
    changes = []
    if "stop_enabled" in values:
        value = values["stop_enabled"]
        enabled = chat_settings.DEFAULT_STOP_ENABLED if value is None else value
        changes.append(f"Set chat.stop_enabled to {str(enabled).lower()}"
                       f"{' (built-in default)' if value is None else ''}? "
                       "This immediately enables or disables stopping Manager replies through the dashboard, "
                       "Telegram and Lark. It does not stop a running reply by itself.")
    if "completion_turns" in values:
        value = values["completion_turns"]
        turns = chat_settings.DEFAULT_COMPLETION_TURNS.value if value is None else value
        changes.append(f"Set manager.completion_turns to {turns}{' (built-in default)' if value is None else ''}? "
                       + ("From the next task end, the Manager tells direct chats and the dashboard chat that a task "
                          "ended, in a read-only turn of its own, instead of the code notice; a group chat still "
                          "gets the code notice. " + ("Scheduled runs are excluded under the built-in default."
                                                      if value is None else "Scheduled runs are included.")
                          if turns != "off" else
                          "From the next task end, every chat gets the code notice again."))
    if "research_order" in values:
        value = values["research_order"]
        enabled = chat_settings.DEFAULT_RESEARCH_ORDER if value is None else value
        changes.append(f"Set manager.research_order to {str(enabled).lower()}"
                       f"{' (built-in default)' if value is None else ''}? "
                       + ("From its next turn, the default Manager's instructions say where to look things up, in "
                          "order, before it asks the user; its process starts again to read them." if enabled else
                          "From its next turn, the default Manager's instructions no longer say where to look things "
                          "up; its process starts again."))
    if "ledger_enabled" in values:
        value = values["ledger_enabled"]
        from ...db import ledger as db_ledger

        enabled = db_ledger.DEFAULT_ENABLED if value is None else value
        default = " (built-in default)" if value is None else ""
        if enabled:
            from ..channels.operator_ids import missing

            names = [bot.name for bot in await missing()]
            listed = ("" if not names else
                      " These bots have no My ID, so a decision in their direct chats is recorded as relayed until "
                      "Settings → Channels has one: " + ", ".join(names) + ".")
            changes.append("Set ledger.enabled to true" + default + "? Waiting items, decisions and who does what "
                           "start being recorded, and the default Manager gains the ledger tools." + listed)
        else:
            changes.append(f"Set ledger.enabled to false{default}? "
                           "New items stop being recorded. Items already recorded stay.")
    if "session_routing_enabled" in values:
        value = values["session_routing_enabled"]
        if value:
            from ..channels.operator_ids import missing

            names = [bot.name for bot in await missing()]
            listed = ("" if not names else
                      " These bots have no My ID, so their direct chats stay in the main session until Settings → "
                      "Channels has one: " + ", ".join(names) + ".")
            changes.append("Set manager.session_routing.enabled to true? From the next message, each group and each "
                           "other sender's direct chat of the default Manager runs in a session of its own, in "
                           "parallel with the main one." + listed)
        else:
            changes.append(f"Set manager.session_routing.enabled to false"
                           f"{' (built-in default)' if value is None else ''}? New messages go to the main session "
                           "again; replies under way finish, and the other sessions stop once idle."
                           + _isolation_tail())
    if "max_resident" in values:
        value = values["max_resident"]
        count = chat_settings.session_routing.DEFAULT_MAX_RESIDENT if value is None else value
        changes.append(f"Set manager.sessions.max_resident to {count}{' (built-in default)' if value is None else ''}? "
                       "At most this many sessions keep a process running; an idle one beyond it is stopped and "
                       "resumes on its next message.")
    return " ".join(changes)


def _isolation_tail() -> str:
    """What switching routing off does not undo: group turns stay out of main while the operator profile keeps them
    there (the switch says 'back to main' only when that is true)."""
    from ..managers_api import DEFAULT_MANAGER_ID

    reason = chat_settings.session_routing.profile_reason(DEFAULT_MANAGER_ID)
    if reason is chat_settings.session_routing.IsolationReason.PROFILE_ON:
        return (" Group turns do not go back to main: the operator profile is on, so they stay in sessions of their "
                "own (each group's own session, never main).")
    if reason is chat_settings.session_routing.IsolationReason.MAIN_HOLDS_PROFILE:
        return (" Group turns do not go back to main: main's current session still holds the operator profile. "
                "They return after main starts a new session (/new).")
    return ""


def _check_operator(values, principal):
    """The ledger is the operator's: a client that names it is refused whole."""
    for field in chat_settings.OPERATOR_FIELDS:
        if field in values and principal.kind != "operator":
            raise OpError(ErrorCode.FORBIDDEN, f"{field} requires operator identity")


async def operator_session_row(agent, session_id, principal):
    """The registry row of an operator session of ``agent``. Only the operator reaches one (403 otherwise, before
    any read); an id that is no operator thread or has no row is 404."""
    if principal.kind != "operator":
        raise OpError(ErrorCode.FORBIDDEN, "operator identity is required")
    row = None
    if OPERATOR_THREAD.fullmatch(session_id) is not None:
        row = await db_operator_sessions.get(agent.agent_id, session_id)
    if row is None:
        raise OpError(ErrorCode.NOT_FOUND, "no such operator session",
                      details={"reason": OperatorSessionError.SESSION_NOT_FOUND.value})
    return row


def _manager(server, manager_id):
    agent = server._manager_for(manager_id)
    if server._managers is None and manager_id not in (None, "", "manager"):
        agent = None
    if agent is None:
        if server._managers is not None or manager_id not in (None, "", "manager"):
            raise OpError(ErrorCode.NOT_FOUND, f"no running Manager {manager_id or 'manager'!r}")
        raise OpError(ErrorCode.UNAVAILABLE, "the Manager is not running")
    return agent


def _stop_state(agent, message_id, fallback=None):
    current = agent.turn_for(message_id) or fallback
    phase = current.stop.phase if current is not None and current.stop is not None else None
    phase = phase if phase is not None else (current.phase if current is not None else None)
    method = current.method if current is not None else None
    return {"phase": getattr(phase, "value", phase), "method": getattr(method, "value", method)}


async def run(server, operation, arguments, principal, headers):
    name = operation.operation_id
    if name == "session_routing.get":
        return chat_settings.session_routing_view()
    if name == "session_routing.update":
        try:
            return await chat_settings.update_session_routing(arguments)
        except ValueError as exc:
            raise OpError(ErrorCode.INVALID, str(exc)) from None
    if name == "chat_settings.get":
        return await chat_settings.settings_view()
    if name == "chat_settings.update":
        _check_operator(arguments, principal)
        try:
            return await chat_settings.update(arguments)
        except ValueError as exc:
            raise OpError(ErrorCode.INVALID, str(exc)) from None
    if name.startswith("manager_session."):
        agent = _manager(server, arguments.get("manager"))
        operator_row = None
        if "session_id" in arguments:  # an operator session's own profile; absent: main, as before
            operator_row = await operator_session_row(agent, arguments["session_id"], principal)
        if name == "manager_session.get":
            return await agent.session_view(operator_row)
        # The caller cannot supply provenance, or impersonate the dashboard or a Manager.
        origin = {"channel": "web", "chat": None, "sender": "dashboard", "group": False}
        via = "api"
        if principal.kind == "client":
            origin = {"channel": "api", "chat": None, "sender": principal.client_id, "group": False,
                      "client": {"id": principal.client_id, "name": principal.client_name}}
            via = f"client:{principal.client_name or principal.client_id}"
        try:
            if operator_row is not None:
                if operator_row["state"] != "active":
                    raise OpError(ErrorCode.CONFLICT, "session_archived: restore the session before choosing its profile",
                                  details={"state": "archived", "reason": "session_archived"})
                result = await agent.select_operator_profile(operator_row, arguments["profile_id"])
                operator_row = await db_operator_sessions.get(agent.agent_id, operator_row["thread_id"])
            else:
                result = await agent.select_session_profile(arguments["profile_id"], origin=origin, via=via,
                                                            input_text="POST /api/v1/manager_session/select_profile")
        except db_operator_sessions.WrongState:
            raise OpError(ErrorCode.CONFLICT, "session_archived: restore the session before choosing its profile",
                          details={"state": "archived", "reason": "session_archived"}) from None
        except (ValueError, profile_registry.RegistryError) as exc:
            raise OpError(ErrorCode.INVALID, str(exc)) from None
        return {**await agent.session_view(operator_row), "effect": result.effect.value, "text": result.text}
    if name == "operator_chat.turn":
        session_id = arguments["session_id"]
        if server._managers is None:
            agent = _manager(server, None)
        else:
            from ...db import managers as db_managers

            agent = server._managers.get(await db_managers.thread_owner(session_id) or "manager")
        current = None if agent is None else agent.current_turn_for("web", session_id)
        return {"turn": None if current is None else {
            "message_id": current.message_id, "client_message_id": current.client_message_id,
            "channel": current.channel, "started_at": current.received_at.isoformat(), "state": current.phase.value,
            "method": getattr(current.method, "value", current.method), "stopping": current.stop is not None,
            "can_interrupt": agent.can_interrupt or current.admission_waiting,
            "can_steer": mid_turn_input.can_steer(agent, token=current)}}
    if name == "operator_chat.stop" and task_conversations_settings.enabled():
        from ..tiers.task_manager import current_pool
        pool = current_pool()
        if pool is not None and await pool.stop_by_message(arguments["message_id"]):
            return {"state": "stopping", "phase": None, "method": None}
    if not chat_settings.stop_enabled():
        raise OpError(ErrorCode.CONFLICT, "Stopping a reply is off (Settings → Chat; experimental).",
                      details={"state": "disabled"})
    message_id = arguments["message_id"]
    agent = server._stop_agent(message_id)
    if agent is None:
        raise OpError(ErrorCode.UNAVAILABLE, "the Manager is not running")
    before = agent.turn_for(message_id)
    result = await agent.stop_turn(message_id, via="web")
    details = {"state": result.value, **_stop_state(agent, message_id, fallback=before)}
    if result.value in ("stopping", "already_stopping"):
        return details
    if result.value == "unconfirmed":
        raise OpError(ErrorCode.UNAVAILABLE, "Stop requested in this process, but the restart marker was not confirmed.",
                      details=details)
    errors = {"not_running": "No turn is running.",
              "other_message": "The running turn answers a different message.",
              "cannot_interrupt": "This runtime cannot interrupt a reply."}
    raise OpError(ErrorCode.CONFLICT, errors[result.value], details=details)
