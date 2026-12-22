"""The operator's list of a Manager's sessions, and resetting one of the default Manager's.

``main`` lives in ``agent_sessions``. Each group and each other sender's direct chat lives in
``manager_sessions``. An operator's named dashboard sessions are registered in ``operator_sessions`` (created,
renamed, archived and restored here); their runtime rows are ``manager_sessions`` rows of kind ``operator``. Reset does what ``/new`` does in that session (clear the session id and stop
the process once the turn lock is free) and does not post into the chat.
"""

from __future__ import annotations

import json
import re
from typing import Any

from .. import session_routing
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _array, _object, _STR, _BOOL, _INT, _NULL_STR
from ..managers_api import DEFAULT_MANAGER_ID
from ..ops import ErrorCode, OpError
from ..operator_sessions import (MAX_ACTIVE_OPERATOR_SESSIONS, InvalidName, OperatorSessionError,
                                 normalize_name)
from ..session_routing import (MAIN_KEY, OPERATOR_THREAD, TASK_THREAD, SessionKey, SessionKind,
                               new_operator_thread_id, operator_key, task_key)
from ...db import live_workers as db_live_workers
from ...db import manager_sessions as db_manager_sessions
from ...db import operator_sessions as db_operator_sessions
from ...db.connection import get_pool
from ..profile_registry import RegistryError
from .chat_controls import _manager

_IDENTIFIER = re.compile(r"^(?:ou|on|oc|cli)_[0-9A-Za-z]+$")
_NULL_NUM = {"type": ["number", "null"]}
_SCOPE = _object({"id": _STR, "version": {"type": "integer", "minimum": 1},
                  "audience": {"type": "string", "enum": ["operator", "shared"]}})
_SESSION_FIELDS = {
    "key": _STR, "kind": {"type": "string", "enum": ["main", "group", "dm", "operator", "task"]}, "name": _STR,
    "resident": _BOOL, "last_active_at": {"type": ["string", "null"]}, "context_tokens": {"type": ["integer", "null"]},
    "cost_usd": _NULL_NUM, "scope": {"anyOf": [_SCOPE, {"type": "null"}]}, "retired": _BOOL,
}
# An operator session's row adds its registry fields; a task session adds its task/worker summary fields.
_SESSION = _object({
    **_SESSION_FIELDS, "session_id": _STR, "state": {"type": "string", "enum": ["active", "archived"]},
    "profile_id": _NULL_STR, "created_at": _STR, "name_updated_at": _NULL_STR, "archived_at": _NULL_STR,
    "task_id": _NULL_STR, "task_status": _NULL_STR, "coordinator_mode": _NULL_STR,
    "active_worker_count": _INT, "total_worker_count": _INT,
}, list(_SESSION_FIELDS))
_RENAMED = {**_SESSION, "properties": {**_SESSION["properties"], "previous_name": _STR},
            "required": [*_SESSION["required"], "previous_name"]}
_NAME = {"type": "string"}  # no length bound in the schema: an empty or long name is a typed name_empty / name_too_long
_SESSION_ID = {"type": "string"}  # an id that is no operator thread is a typed 404
VIEW = _object({"routing_enabled": _BOOL, "group_turns_isolated": _BOOL, "group_isolation_reason": _NULL_STR,
               "sessions": _array(_SESSION)})
RESULTS = {}
_RESET = "重置这个会话？管家会忘掉这里之前的对话，下一条消息开一个新会话。"
_OPERATOR_OP = dict(risk="write", confirms=False, operator_only=True,
                    level=ActionLevel.INSIDE)  # changes only Looper's own session registry; sends nothing
OPERATIONS = (
    Operation("manager_sessions.list", "POST", "/api/v1/manager_sessions/list",
              "List a Manager's sessions.",
              "List a Manager's sessions. Defaults to the default Manager. Each row includes its name, resident state, "
              "last activity, cost, scope and retirement state.",
              _object({"manager_id": {"type": "string", "minLength": 1}}, [], closed=True), VIEW,
              risk="read", operator_only=True,
              level=ActionLevel.INSIDE),  # reads the selected Manager's own session rows; sends nothing
    Operation("manager_sessions.reset", "POST", "/api/v1/manager_sessions/reset",
              "Reset one Manager session.",
              "Reset one Manager session. Clears its session id and stops its process once idle, the same as /new "
              "in that session. The next message there starts a new session.",
              _object({"key": {"type": "string", "minLength": 1}}, ["key"], closed=True), _SESSION,
              risk="write", confirms=True, operator_only=True,
              level=ActionLevel.INSIDE),  # clears one Looper session and stops its process; sends nothing
    Operation("manager_sessions.create", "POST", "/api/v1/manager_sessions/create",
              "Create a named operator session of a Manager.",
              "Create a named operator session of a Manager. Defaults to the default Manager. The name is 1-40 "
              "characters, unique among active sessions; at most 20 sessions are active. An optional profile_id "
              "selects its Agent Profile.",
              _object({"name": _NAME, "profile_id": _NULL_STR, "manager_id": {"type": "string", "minLength": 1}},
                      ["name"], closed=True), _SESSION, **_OPERATOR_OP),
    Operation("manager_sessions.rename", "POST", "/api/v1/manager_sessions/rename",
              "Rename an operator session of a Manager.",
              "Rename an operator session of a Manager. Defaults to the default Manager. Works in either state; the "
              "result carries the previous name.",
              _object({"session_id": _SESSION_ID, "name": _NAME, "manager_id": {"type": "string", "minLength": 1}},
                      ["session_id", "name"], closed=True), _RENAMED, **_OPERATOR_OP),
    Operation("manager_sessions.archive", "POST", "/api/v1/manager_sessions/archive",
              "Archive an operator session; its process stops and its history is kept.",
              "Archive an operator session; its process stops and its history is kept. Messages sent to its thread "
              "are refused until it is restored.",
              _object({"session_id": _SESSION_ID, "manager_id": {"type": "string", "minLength": 1}},
                      ["session_id"], closed=True), _SESSION, **_OPERATOR_OP),
    Operation("manager_sessions.restore", "POST", "/api/v1/manager_sessions/restore",
              "Restore an archived operator session.",
              "Restore an archived operator session. Refused when another active session has its name or 20 "
              "sessions are already active.",
              _object({"session_id": _SESSION_ID, "manager_id": {"type": "string", "minLength": 1}},
                      ["session_id"], closed=True), _SESSION, **_OPERATOR_OP),
)


def display_name(kind: str, chat: str | None, *candidates: str | None) -> str:
    """A stored chat name, or the chat id's last 6 characters. Never a raw open_id. Main has no chat."""
    if kind == "main":
        return "主会话"
    raw = {chat}
    for candidate in candidates:
        text = (candidate or "").strip()
        if not text or text in raw or _IDENTIFIER.fullmatch(text):
            continue
        return text
    return (chat or "")[-6:] or "会话"


def parse_key(text: str) -> SessionKey:
    """``main``, or ``kind:channel_id:chat`` (the chat may contain colons). Anything else is refused. An operator
    session's key (``operator:web:op-…``) is not parsed here: ``run`` builds it from a registry row."""
    if "~" in text:
        raise ValueError("session key must be main or kind:channel:chat")
    if text == SessionKind.MAIN.value:
        return MAIN_KEY
    kind, _, rest = text.partition(":")
    channel, separator, chat = rest.partition(":")
    if kind not in (SessionKind.GROUP.value, SessionKind.DM.value) or not separator or not channel or not chat:
        raise ValueError("session key must be main or kind:channel:chat")
    return SessionKey(SessionKind(kind), channel, chat)


def _cost(totals: Any) -> float | None:
    if isinstance(totals, str):
        try:
            totals = json.loads(totals)
        except ValueError:
            return None
    if not isinstance(totals, dict):
        return None
    value = totals.get("cost_usd")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _resident(agent: Any, key: str) -> bool:
    session = agent._sessions.get(key)
    return bool(session is not None and session.claude.started)


def _view(agent: Any, *, key: str, kind: str, name: str, last_active_at: Any, totals: Any,
          scope: dict[str, Any] | None = None, retired: bool = False) -> dict[str, Any]:
    return {"key": key, "kind": kind, "name": name, "resident": _resident(agent, key),
            "last_active_at": last_active_at, "context_tokens": None,  # filled in by 1.4
            "cost_usd": _cost(totals), "scope": scope, "retired": retired}


async def _seen_names(rows: list[dict[str, Any]]) -> dict[tuple[str, str], str | None]:
    channels = list({row["channel_id"] for row in rows})
    if not channels:
        return {}
    found = await get_pool().fetch(
        "SELECT channel_id, chat_id, name FROM channel_seen_chats WHERE channel_id = ANY($1::text[])", channels)
    return {(row["channel_id"], row["chat_id"]): row["name"] for row in found}


async def _main_row(agent: Any) -> dict[str, Any]:
    saved = await get_pool().fetchrow(
        "SELECT session_totals, updated_at FROM agent_sessions WHERE agent_id = $1", agent.agent_id)
    totals = None if saved is None else saved["session_totals"]
    updated = None if saved is None else saved["updated_at"]
    return _view(agent, key=SessionKind.MAIN.value, kind="main", name=display_name("main", None),
                 last_active_at=updated, totals=totals)


def _stamp(value: Any) -> str | None:
    return None if value is None else value.isoformat()


def _operator_view(agent: Any, row: dict[str, Any], runtime: dict[str, Any] | None) -> dict[str, Any]:
    """A registry row with the runtime facts of its ``manager_sessions`` row, when the session has run."""
    key = operator_key(row["thread_id"]).text
    shown = _view(agent, key=key, kind=SessionKind.OPERATOR.value, name=row["name"],
                  last_active_at=None if runtime is None else runtime["last_active_at"],
                  totals=None if runtime is None else runtime["session_totals"])
    return {**shown, "session_id": row["thread_id"], "state": row["state"], "profile_id": row["selected_profile_id"],
            "created_at": _stamp(row["created_at"]), "name_updated_at": _stamp(row["name_updated_at"]),
            "archived_at": _stamp(row["archived_at"])}


async def _operator_row(agent: Any, row: dict[str, Any]) -> dict[str, Any]:
    runtime = await db_manager_sessions.get(agent.agent_id, operator_key(row["thread_id"]).text)
    return _operator_view(agent, row, runtime)


async def _rows(agent: Any) -> list[dict[str, Any]]:
    stored = await db_manager_sessions.list(agent.agent_id)
    names = await _seen_names(stored)
    rows = [await _main_row(agent)]
    registered = await db_operator_sessions.list_rows(agent.agent_id)
    runtime = {row["session_key"]: row for row in stored if row["kind"] == SessionKind.OPERATOR.value}
    rows.extend(_operator_view(agent, row, runtime.get(operator_key(row["thread_id"]).text)) for row in registered)

    # Collect per-task coordinator sessions (both persisted manager_sessions rows and employee tasks before first turn).
    task_runtime = {row["session_key"]: row for row in stored if row["kind"] == SessionKind.TASK.value}
    employee_tasks = await db_live_workers.list_employee_tasks_for_manager(agent.agent_id)
    tasks_by_id = {str(t["id"]): t for t in employee_tasks}
    task_ids_needed = set(tasks_by_id)
    for row in task_runtime.values():
        if row.get("chat"):
            task_ids_needed.add(str(row["chat"]))
    worker_counts = await db_live_workers.count_by_tasks(task_ids_needed) if task_ids_needed else {}
    emitted_task_keys: set[str] = set()

    for task in employee_tasks:
        tid = str(task["id"])
        skey = str(task.get("coordinator_session_key") or task_key(tid).text)
        emitted_task_keys.add(skey)
        rt = task_runtime.get(skey)
        active_cnt, total_cnt = worker_counts.get(tid, (0, 0))
        task_title = (str(task.get("title") or "").strip() or tid)[:60]
        base = _view(
            agent,
            key=skey,
            kind=SessionKind.TASK.value,
            name=task_title,
            last_active_at=rt["last_active_at"] if rt is not None else task.get("updated_at"),
            totals=rt["session_totals"] if rt is not None else None,
            retired=bool(rt is not None and rt["retired_at"] is not None),
        )
        rows.append({
            **base,
            "task_id": tid,
            "task_status": str(task.get("status") or ""),
            "coordinator_mode": str(task.get("coordinator_mode") or "employee"),
            "active_worker_count": active_cnt,
            "total_worker_count": total_cnt,
        })

    missing_task_ids = {
        str(row["chat"])
        for row in stored
        if row["kind"] == SessionKind.TASK.value
        and row["session_key"] not in emitted_task_keys
        and row.get("chat")
        and str(row["chat"]) not in tasks_by_id
    }
    if missing_task_ids:
        tasks_by_id.update(await db_live_workers.get_task_coordinators(missing_task_ids))

    for row in stored:
        if row["kind"] in (SessionKind.CLIENT.value, SessionKind.OPERATOR.value):
            continue  # a client's session is its own thread's; an operator session is listed from its registry row
        if row["kind"] == SessionKind.TASK.value:
            if row["session_key"] in emitted_task_keys:
                continue
            tid = str(row.get("chat") or "")
            active_cnt, total_cnt = worker_counts.get(tid, (0, 0))
            tinfo = tasks_by_id.get(tid) if tid else None
            task_title = (str((tinfo or {}).get("title") or "").strip() or tid or "任务会话")[:60]
            base = _view(
                agent,
                key=row["session_key"],
                kind=SessionKind.TASK.value,
                name=task_title,
                last_active_at=row["last_active_at"],
                totals=row["session_totals"],
                retired=row["retired_at"] is not None,
            )
            rows.append({
                **base,
                "task_id": tid or None,
                "task_status": str(tinfo.get("status")) if tinfo and tinfo.get("status") else None,
                "coordinator_mode": str(tinfo.get("coordinator_mode")) if tinfo else "employee",
                "active_worker_count": active_cnt,
                "total_worker_count": total_cnt,
            })
            continue
        rows.append(_view(agent, key=row["session_key"], kind=row["kind"],
                          name=display_name(row["kind"], row["chat"], names.get((row["channel_id"], row["chat"]))),
                          last_active_at=row["last_active_at"], totals=row["session_totals"],
                          scope=({"id": row["scope_id"], "version": row["scope_version"], "audience": row["audience"]}
                                 if row["scope_id"] is not None else None),
                          retired=row["retired_at"] is not None))
    return rows


def _default(server: Any) -> Any:
    agent = _manager(server, DEFAULT_MANAGER_ID)
    if agent.agent_id != DEFAULT_MANAGER_ID:
        raise OpError(ErrorCode.UNAVAILABLE, "the default Manager is not running")
    return agent


async def impact(server, operation, arguments, principal, headers):
    if operation.operation_id != "manager_sessions.reset":
        return None
    return _RESET


async def run(server, operation, arguments, principal, headers):
    if operation.operation_id == "manager_sessions.reset":
        agent = _default(server)
    else:
        manager_id = arguments.get("manager_id", DEFAULT_MANAGER_ID)
        agent = _default(server) if manager_id == DEFAULT_MANAGER_ID else _manager(server, manager_id)
    if operation.operation_id == "manager_sessions.list":
        reason = session_routing.isolation_reason(agent.agent_id)
        return {"routing_enabled": session_routing.routes(agent.agent_id), "group_turns_isolated": reason is not None,
                "group_isolation_reason": None if reason is None else reason.value, "sessions": await _rows(agent)}
    if operation.operation_id != "manager_sessions.reset":
        return await _operate(agent, operation.operation_id, arguments)
    text = arguments["key"]
    try:
        if text.startswith("operator:"):
            key = _operator_key(text)
        elif text.startswith("task:"):
            key = _task_key(text)
        else:
            key = parse_key(text)
    except ValueError as exc:
        raise OpError(ErrorCode.INVALID, str(exc)) from None
    if key.kind is SessionKind.OPERATOR:
        row = await db_operator_sessions.get(agent.agent_id, key.chat)
        if row is None:
            raise _not_found()
        if row["state"] != "active":
            raise OpError(ErrorCode.CONFLICT, "session_archived: restore the session before resetting it",
                          details={"state": "archived", "reason": OperatorSessionError.SESSION_ARCHIVED.value})
    elif key.kind is SessionKind.TASK:
        task_row = await db_live_workers.get_task_coordinator(key.chat or "")
        owned_task = task_row is not None and (task_row.get("manager_id") or DEFAULT_MANAGER_ID) == agent.agent_id
        if not owned_task and await db_manager_sessions.get(agent.agent_id, key.text) is None:
            raise OpError(ErrorCode.NOT_FOUND, "no such Manager session")
    elif key.kind is not SessionKind.MAIN and await db_manager_sessions.get(agent.agent_id, key.text) is None:
        raise OpError(ErrorCode.NOT_FOUND, "no such Manager session")
    await agent.reset_named_session(key)
    if hasattr(agent, "schedule_prime_session"):
        agent.schedule_prime_session(key)
    rows = await _rows(agent)
    found = next((row for row in rows if row["key"] == key.text), None)
    if found is None:
        raise OpError(ErrorCode.NOT_FOUND, "no such Manager session")
    return found


def _operator_key(text: str) -> SessionKey:
    """``operator:web:op-<32 hex>`` as the key of a registry row (the caller reads the row); else ValueError."""
    kind, _, rest = text.partition(":")
    channel, _, chat = rest.partition(":")
    if kind != SessionKind.OPERATOR.value or channel != "web" or OPERATOR_THREAD.fullmatch(chat) is None:
        raise ValueError("session key must be main or kind:channel:chat")
    return operator_key(chat)


def _task_key(text: str) -> SessionKey:
    """``task:web:<task_id>`` as the key of a task coordinator session; else ValueError."""
    kind, _, rest = text.partition(":")
    channel, _, chat = rest.partition(":")
    if kind != SessionKind.TASK.value or channel != "web" or TASK_THREAD.fullmatch(chat) is None:
        raise ValueError("session key must be main or kind:channel:chat")
    return task_key(chat)


def _refused(reason: OperatorSessionError, message: str, code: ErrorCode, *, field: str | None = None,
             state: str | None = None) -> OpError:
    details: dict[str, Any] = {"reason": reason.value}
    if state is not None:
        details["state"] = state
    return OpError(code, message, details=details, field=field)  # type: ignore[arg-type]


def _invalid_name(exc: InvalidName) -> OpError:
    return _refused(exc.reason, f"the session name is not allowed ({exc.reason.value})", ErrorCode.INVALID, field="name")


def _not_found() -> OpError:
    return _refused(OperatorSessionError.SESSION_NOT_FOUND, "no such operator session", ErrorCode.NOT_FOUND)


def _name_taken() -> OpError:
    return _refused(OperatorSessionError.NAME_TAKEN, "an active session already has this name", ErrorCode.CONFLICT,
                    field="name")


def _limit() -> OpError:
    return _refused(OperatorSessionError.ACTIVE_LIMIT_REACHED,
                    f"{MAX_ACTIVE_OPERATOR_SESSIONS} sessions are already active", ErrorCode.CONFLICT)


async def _operate(agent: Any, operation_id: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """create / rename / archive / restore. Every refusal is typed; nothing is written on one."""
    manager_id = agent.agent_id
    limit = MAX_ACTIVE_OPERATOR_SESSIONS
    thread_id = arguments.get("session_id")
    if thread_id is not None and OPERATOR_THREAD.fullmatch(thread_id) is None:
        raise _not_found()
    try:
        if operation_id == "manager_sessions.create":
            name, name_key = normalize_name(arguments["name"])
            if arguments.get("profile_id") is not None:  # the rule select_profile applies, before anything is written
                await agent._selectable_profile(arguments["profile_id"])
            row = await db_operator_sessions.create(
                manager_id, new_operator_thread_id(), name, name_key, arguments.get("profile_id"), limit=limit)
            if hasattr(agent, "schedule_prime_session"):
                agent.schedule_prime_session(operator_key(row["thread_id"]))
            return await _operator_row(agent, row)
        if operation_id == "manager_sessions.rename":
            name, name_key = normalize_name(arguments["name"])
            row, previous = await db_operator_sessions.rename(manager_id, thread_id, name, name_key)
            return {**await _operator_row(agent, row), "previous_name": previous}
        if operation_id == "manager_sessions.archive":
            row = await db_operator_sessions.archive(manager_id, thread_id)
            # Stored first: the router refuses new messages to this thread from here on, then the process stops.
            await agent.archive_operator_session(operator_key(thread_id))
            return await _operator_row(agent, row)
        row = await db_operator_sessions.restore(manager_id, thread_id, limit=limit)
        return await _operator_row(agent, row)
    except InvalidName as exc:
        raise _invalid_name(exc) from None
    except db_operator_sessions.SessionNotFound:
        raise _not_found() from None
    except db_operator_sessions.NameTaken:
        raise _name_taken() from None
    except db_operator_sessions.ActiveLimitReached:
        raise _limit() from None
    except (db_operator_sessions.ProfileNotFound, RegistryError) as exc:
        message = str(exc) if isinstance(exc, RegistryError) else "no such Agent Profile"
        raise _refused(OperatorSessionError.PROFILE_NOT_FOUND, message, ErrorCode.INVALID,
                       field="profile_id") from None
    except db_operator_sessions.WrongState as exc:
        archived = operation_id == "manager_sessions.archive"
        reason = OperatorSessionError.ALREADY_ARCHIVED if archived else OperatorSessionError.ALREADY_ACTIVE
        raise _refused(reason, f"the session is already {exc.state}", ErrorCode.CONFLICT, state=exc.state) from None
