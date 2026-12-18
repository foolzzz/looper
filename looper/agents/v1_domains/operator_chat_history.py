"""Operator conversation history and dashboard target projections.

Database read failures now return unavailable instead of an empty history, and
save failures return unavailable instead of claiming persistence succeeded.
Client-owned ``chat.*`` operations and channel delivery are unchanged.
"""

import asyncio
import base64
from datetime import datetime, timezone
import hashlib
import json
import logging
from typing import Any
import uuid

from cryptography.fernet import Fernet, InvalidToken

from ...db import (
    chat,
    managers as db_managers,
    operator_sessions as db_operator_sessions,
    system_settings as db_system_settings,
    task_chat,
)
from ...db.connection import PoolNotInitializedError
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _array, _object, _STR, _NULL_STR, _INT, _BOOL
from ..chat_targets import list_chat_targets
from ..operator_sessions import MAX_ACTIVE_OPERATOR_SESSIONS, MAX_NAME_LENGTH, InvalidName, normalize_name
from ..ops import ErrorCode, OpError
from ..ops.service import _plain
from ..session_routing import new_operator_thread_id

logger = logging.getLogger(__name__)

SESSION_PREFS_KEY = "chat.session_prefs"
_SESSION_PREFS_LOCK = asyncio.Lock()
WIRE_DIET_MAX_CHARS = 2048


_ID = {"type": "string", "minLength": 1}
_ROLE = _object({"id": _STR, "kind": {"enum": ["work", "review"]}, "version": _INT}, closed=True)
MANAGER_TARGET = _object({"kind": {"const": "manager"}, "id": _STR, "name": _STR,
                          "can_send": {"const": True}}, ["kind", "id", "can_send"], closed=True)
PLANNER_TARGET = _object({"kind": {"const": "planner"}, "id": _STR, "task_id": _STR,
                          "requirement": _STR, "name": _STR, "status": _STR, "can_send": _BOOL}, closed=True)
_STEP_FIELDS = {"id": _STR, "task_id": _STR, "status": _STR,
                "step_index": {"type": ["integer", "null"]}, "instruction": _STR,
                "started_at": _STR, "can_send": {"const": False}, "task_role": _ROLE}
CHAT_TARGET_INFO = {"oneOf": [MANAGER_TARGET, PLANNER_TARGET, *(
    _object({"kind": {"const": kind}, **_STEP_FIELDS},
            ["kind", *(key for key in _STEP_FIELDS if key != "task_role")], closed=True)
    for kind in ("worker", "reviewer"))]}
_CHAT_SESSION_REQUIRED = (
    "session_id", "channel", "first_message_at", "last_message_at",
    "last_role", "last_content", "message_count", "client",
)
CHAT_SESSION = _object({
    **dict.fromkeys(("session_id", "channel", "first_message_at", "last_message_at",
                     "last_role", "last_content"), _STR),
    "message_count": _INT,
    "client": {"oneOf": [_object({"id": _STR, "name": _STR}, closed=True), {"type": "null"}]},
    "title": _NULL_STR,
    "state": {"enum": ["active", "archived"]},
}, _CHAT_SESSION_REQUIRED, closed=True)
DB_CHAT_MESSAGE = _object({**dict.fromkeys(("message_id", "role", "content", "created_at", "channel"), _STR),
    "delivery_failure": {"enum": ["no_chat", "send_failed", None]}, "delivery_error": _NULL_STR,
    "content_truncated": _BOOL, "full_content_length": _INT},
    ["message_id", "role", "content", "created_at"], closed=True)


def _op(action, fields, result, required=None, risk="read"):
    description = f"Operator chat: {action.replace('_', ' ')}."
    return Operation(f"operator_chat.{action}", "POST", f"/api/v1/operator_chat/{action}",
                     description, description, _object(fields, required, closed=True), result,
                     risk=risk, operator_only=True, level=ActionLevel.INSIDE)


OPERATIONS = (
    _op("targets", {}, _object({"targets": _array(CHAT_TARGET_INFO)})),
    _op("sessions", {"manager": _STR, "session_id": _STR}, _object({"sessions": _array(CHAT_SESSION)}), []),
    _op("messages", {"session_id": _ID, "manager": _STR, "before": _STR,
        "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 200},
        "wire_diet": {"type": "boolean", "default": False}},
        _object({"messages": _array(DB_CHAT_MESSAGE), "has_more": _BOOL, "next_before": _NULL_STR,
                 "turn_state": {"enum": ["idle", "running", "interrupted"]}},
                ["messages", "has_more", "next_before"], closed=True),
        ["session_id"]),
    _op("message_detail", {"session_id": _ID, "message_id": _ID, "manager": _STR},
        _object({"message": DB_CHAT_MESSAGE}, ["message"], closed=True),
        ["session_id", "message_id"]),
    _op("save_message", {"session_id": _ID, "message_id": _ID, "role": _ID, "content": _STR},
        _object({"ok": _BOOL}), risk="write"),
    _op("fork_session", {
        "session_id": _ID,
        "manager": _STR,
        "up_to_message_id": {"type": ["integer", "string", "null"]},
        "title": _NULL_STR,
    }, _object({
        "session_id": _STR,
        "manager": _STR,
        "source_session_id": _STR,
        "copied_count": _INT,
        "title": _STR,
    }, closed=True), ["session_id"], risk="write"),
    _op("update_session", {
        "session_id": _ID,
        "title": _NULL_STR,
        "state": {"enum": ["active", "archived"]},
    }, _object({
        "session_id": _STR,
        "title": _NULL_STR,
        "state": {"enum": ["active", "archived"]},
        "archived_at": _NULL_STR,
        "updated_at": _STR,
    }, closed=True), ["session_id"], risk="write"),
)
RESULTS = {}


def _cursor_codec(server):
    # The operator credential survives restarts. Domain separation keeps cursor encryption independent of auth.
    if server._operator_token:
        key = hashlib.sha256(("operator-chat-cursor-v1:" + server._operator_token).encode()).digest()
        return Fernet(base64.urlsafe_b64encode(key))
    # In-process servers without an operator credential still need an unpredictable key.
    if not hasattr(server, "_history_cursor_codec"):
        server._history_cursor_codec = Fernet(Fernet.generate_key())
    return server._history_cursor_codec


def _read_cursor(server, cursor, session_id):
    try:
        if len(cursor) > 4096 or not cursor.startswith("v1."):
            raise ValueError
        data = json.loads(_cursor_codec(server).decrypt(cursor[3:].encode()))
        if (not isinstance(data, dict) or set(data) != {"id", "session"}
                or type(data["id"]) is not int or not 0 < data["id"] < 2**63
                or not isinstance(data["session"], str)):
            raise ValueError
    except (InvalidToken, ValueError, UnicodeError):
        raise OpError(ErrorCode.INVALID_CURSOR, "invalid history cursor") from None
    if data["session"] != session_id:
        raise OpError(ErrorCode.CURSOR_SESSION_MISMATCH, "history cursor belongs to another session")
    return data["id"]


def _build_fork_name(raw_title: str | None, source_session_id: str, source_name: str | None = None) -> tuple[str, str]:
    if raw_title is not None and raw_title.strip():
        try:
            return normalize_name(raw_title)
        except InvalidName as exc:
            raise OpError(ErrorCode.INVALID, f"invalid fork title ({exc.reason.value})", field="title") from None
    base = f"{source_name} 分叉" if source_name else f"分叉 {source_session_id[-6:]}"
    trimmed = base[:MAX_NAME_LENGTH].strip()
    try:
        return normalize_name(trimmed)
    except InvalidName:
        return normalize_name(f"分叉 {uuid.uuid4().hex[:6]}")


def _with_unique_suffix(name: str) -> tuple[str, str]:
    suffix = f" {uuid.uuid4().hex[:4]}"
    stem = name[: MAX_NAME_LENGTH - len(suffix)].rstrip()
    return normalize_name(f"{stem}{suffix}")


async def _fork_session(server, arguments):
    manager_id = (arguments.get("manager") or "manager").strip() or "manager"
    source_session_id = arguments["session_id"]
    if (source_session_id.startswith(chat.TASK_THREAD_PREFIX)
            or source_session_id.startswith(chat.PLANNER_THREAD_PREFIX)
            or source_session_id.startswith(chat.WORKER_CHAT_PREFIX)):
        raise OpError(ErrorCode.INVALID, "cannot fork a task, planner, or worker-chat thread", field="session_id")
    if manager_id != "manager" and await db_managers.get_manager(manager_id) is None:
        raise OpError(ErrorCode.NOT_FOUND, f"no Manager '{manager_id}'")
    if (server is not None and hasattr(server, "_thread_owner_elsewhere")
            and (owner := await server._thread_owner_elsewhere(source_session_id, manager_id))):
        raise await server._foreign_thread_error(owner)

    up_to = arguments.get("up_to_message_id")
    cutoff_id = None
    if up_to is not None:
        try:
            cutoff_id = await chat.resolve_message_row_id(source_session_id, up_to)
        except chat.UnknownCursor:
            raise OpError(ErrorCode.NOT_FOUND, "message not found in source session", field="up_to_message_id") from None
        except ValueError as exc:
            raise OpError(ErrorCode.INVALID, str(exc), field="up_to_message_id") from None

    source_name = None
    if manager_id == "manager":
        source_row = await db_operator_sessions.get(manager_id, source_session_id)
        if source_row is not None:
            source_name = source_row.get("name")
    title, title_key = _build_fork_name(arguments.get("title"), source_session_id, source_name)

    if manager_id == "manager":
        new_session_id = new_operator_thread_id()
        try:
            created = await db_operator_sessions.create(
                manager_id, new_session_id, title, title_key, None, limit=MAX_ACTIVE_OPERATOR_SESSIONS
            )
            new_session_id = created["thread_id"]
            title = created["name"]
        except db_operator_sessions.NameTaken:
            title, title_key = _with_unique_suffix(title)
            try:
                created = await db_operator_sessions.create(
                    manager_id, new_session_id, title, title_key, None, limit=MAX_ACTIVE_OPERATOR_SESSIONS
                )
                new_session_id = created["thread_id"]
                title = created["name"]
            except db_operator_sessions.ActiveLimitReached:
                new_session_id = f"fork-{uuid.uuid4().hex[:12]}"
                await chat.claim_thread(new_session_id, manager_id)
        except db_operator_sessions.ActiveLimitReached:
            new_session_id = f"fork-{uuid.uuid4().hex[:12]}"
            await chat.claim_thread(new_session_id, manager_id)
    else:
        new_session_id = f"fork-{uuid.uuid4().hex[:12]}"
        await chat.claim_thread(new_session_id, manager_id)

    copied_count = await chat.copy_session_messages(
        source_session_id,
        new_session_id,
        up_to_message_id=cutoff_id,
        limit=200,
    )
    return _plain({
        "session_id": new_session_id,
        "manager": manager_id,
        "source_session_id": source_session_id,
        "copied_count": copied_count,
        "title": title,
    })


def _parse_session_prefs(raw: str | None) -> dict[str, dict[str, Any]]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        logger.warning("ignoring malformed %s value in system_settings", SESSION_PREFS_KEY)
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {
        str(sid): dict(entry)
        for sid, entry in parsed.items()
        if isinstance(sid, str) and isinstance(entry, dict)
    }


async def _load_session_prefs(*, ignore_uninitialized: bool = False) -> dict[str, dict[str, Any]]:
    try:
        stored = await db_system_settings.get_settings([SESSION_PREFS_KEY])
    except PoolNotInitializedError:
        if ignore_uninitialized:
            return {}
        raise
    return _parse_session_prefs(stored.get(SESSION_PREFS_KEY))


async def _update_session(arguments: dict[str, Any]) -> dict[str, Any]:
    has_title = "title" in arguments
    has_state = "state" in arguments
    if not has_title and not has_state:
        raise OpError(ErrorCode.INVALID, "at least one of title or state is required")

    session_id = arguments["session_id"]
    validated_title: str | None = None
    if has_title:
        raw_title = arguments["title"]
        if raw_title is None:
            validated_title = None
        else:
            try:
                validated_title, _ = normalize_name(raw_title)
            except InvalidName as exc:
                raise OpError(
                    ErrorCode.INVALID,
                    f"the session name is not allowed ({exc.reason.value})",
                    field="title",
                    details={"reason": exc.reason.value},
                ) from None

    next_entry: dict[str, Any] = {}

    def apply(current_raw: str | None) -> str:
        prefs = _parse_session_prefs(current_raw)
        existing = prefs.get(session_id) or {}
        prev_title = existing.get("title") if isinstance(existing.get("title"), str) else None
        prev_state = "archived" if existing.get("state") == "archived" else "active"
        prev_archived_at = existing.get("archived_at") if isinstance(existing.get("archived_at"), str) else None
        now = datetime.now(timezone.utc).isoformat()

        title = validated_title if has_title else prev_title
        state = arguments["state"] if has_state else prev_state
        if has_state:
            if state == "archived":
                archived_at = prev_archived_at if (prev_state == "archived" and prev_archived_at) else now
            else:
                archived_at = None
        else:
            archived_at = prev_archived_at if state == "archived" else None

        entry = {
            "title": title,
            "state": state,
            "archived_at": archived_at,
            "updated_at": now,
        }
        prefs[session_id] = entry
        next_entry.clear()
        next_entry.update(entry)
        return json.dumps(prefs, ensure_ascii=False)

    async with _SESSION_PREFS_LOCK:
        await db_system_settings.update_setting(SESSION_PREFS_KEY, apply)

    return _plain({
        "session_id": session_id,
        "title": next_entry["title"],
        "state": next_entry["state"],
        "archived_at": next_entry["archived_at"],
        "updated_at": next_entry["updated_at"],
    })


def _apply_wire_diet(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    trimmed: list[dict[str, Any]] = []
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str) and len(content) > WIRE_DIET_MAX_CHARS:
            trimmed.append({
                **msg,
                "content": content[:WIRE_DIET_MAX_CHARS],
                "content_truncated": True,
                "full_content_length": len(content),
            })
        else:
            trimmed.append(msg)
    return trimmed


async def run(server, operation, arguments, principal, headers):
    action = operation.operation_id.removeprefix("operator_chat.")
    if action == "targets":
        managers = None if server._managers is None else [
            {"id": agent.agent_id, "name": agent.name} for agent in server._managers.agents()]
        return _plain({"targets": await list_chat_targets(server._task_router, managers=managers)})
    if action == "save_message":
        await chat.save_message(**arguments)
        return {"ok": True}
    if action == "fork_session":
        return await _fork_session(server, arguments)
    if action == "update_session":
        return await _update_session(arguments)
    manager_id = arguments.get("manager") or "manager"
    session_id = arguments.get("session_id") or None
    if action == "sessions" and manager_id != "manager" and await db_managers.get_manager(manager_id) is None:
        raise OpError(ErrorCode.NOT_FOUND, f"no Manager '{manager_id}'")
    # A task or direct worker-chat conversation belongs to its task/dispatch, not a Manager.
    task_thread = (
        action in ("messages", "message_detail")
        and bool(session_id)
        and session_id.startswith(chat.TASK_THREAD_PREFIX)
    )
    worker_thread = bool(session_id) and session_id.startswith(chat.WORKER_CHAT_PREFIX)
    if (
        session_id
        and not task_thread
        and not worker_thread
        and (owner := await server._thread_owner_elsewhere(session_id, manager_id))
    ):
        raise await server._foreign_thread_error(owner)
    if action == "sessions":
        sessions = await chat.list_sessions(session_id=session_id, manager_id=manager_id)
        prefs = await _load_session_prefs(ignore_uninitialized=True)
        for session in sessions:
            client_id, client_name = session.pop("client_id"), session.pop("client_name")
            session["client"] = {"id": client_id, "name": client_name} if client_id is not None else None
            pref = prefs.get(session["session_id"])
            raw_title = pref.get("title") if isinstance(pref, dict) else None
            raw_state = pref.get("state") if isinstance(pref, dict) else None
            session["title"] = raw_title if isinstance(raw_title, str) and raw_title else None
            session["state"] = "archived" if raw_state == "archived" else "active"
        return _plain({"sessions": sessions})
    if action == "message_detail":
        row = await chat.get_message(session_id, arguments["message_id"])
        if row is None:
            raise OpError(ErrorCode.NOT_FOUND, "message not found")
        return _plain({"message": row})
    before = _read_cursor(server, arguments["before"], session_id) if "before" in arguments else None
    messages, has_more, next_id = await chat.older_messages(session_id, before=before, limit=arguments.get("limit", 200))
    if arguments.get("wire_diet"):
        messages = _apply_wire_diet(messages)
    next_before = ("v1." + _cursor_codec(server).encrypt(json.dumps({"id": next_id, "session": session_id}).encode()).decode()
                   if next_id is not None else None)
    result = {"messages": messages, "has_more": has_more, "next_before": next_before}
    if task_thread:
        result["turn_state"] = await task_chat.turn_state(session_id.removeprefix(chat.TASK_THREAD_PREFIX))
    return _plain(result)
