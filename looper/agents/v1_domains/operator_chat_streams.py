"""Operator dashboard chat delivery and its reply and open-thread streams."""

import asyncio
import base64
import binascii
from collections import OrderedDict, deque
from collections.abc import Callable
from datetime import datetime, timezone
import json
import logging
import shutil
import time
from uuid import uuid4

from ...db import chat as db_chat
from .. import chat_attachments, profile_registry
from ..channels.web import _enqueue_sse_event, reply_message_id
from ..chat_attachments import AttachmentState, PER_MESSAGE_MAX, WEB_TOTAL_MAX_BYTES
from ..api_v1 import Operation, _array, _object, _STR
from ..chat_targets import HTTP_409, ChatTargetError, resolve_chat_target
from ..ops import ErrorCode, OpError
from ..tiers.manager import is_new_session_command
from ..task_manager_settings import ModelSwitchRejection
from ..task_manager_project_instructions import SKIPPED_NOTICE
from ..task_manager_refs import NOTICES, Change, NotRestorable


logger = logging.getLogger(__name__)
_ID = {"type": "string", "minLength": 1}
_NULL_STR = {"type": ["string", "null"]}
_REF_CHANGE = _object({"ref": _STR, "change": {"enum": [change.value for change in Change]},
                       "old": _NULL_STR, "new": _NULL_STR, "restore": _NULL_STR,
                       "not_restorable": {"enum": [reason.value for reason in NotRestorable]}},
                      ["ref", "change", "old", "new", "restore"], closed=True)
# A change has a restore command or a typed reason why it has none, never both.
_REF_CHANGE["oneOf"] = [{"properties": {"restore": _STR}, "not": {"required": ["not_restorable"]}},
                        {"properties": {"restore": {"type": "null"}}, "required": ["not_restorable"]}]
CHAT_TARGET = {"oneOf": [
    _object({"kind": {"const": "manager"}, "id": _STR}, ["kind"], closed=True),
    _object({"kind": {"const": "planner"}, "task_id": _ID}, closed=True),
    _object({"kind": {"const": "task"}, "task_id": _ID}, closed=True),
    _object({"kind": {"const": "live_worker"}, "dispatch_id": _ID}, ["kind", "dispatch_id"], closed=True),
    _object({"kind": {"const": "specialist"}, "specialist_id": _ID, "project_id": _ID}, ["kind", "specialist_id"], closed=True),
]}
SCHEMAS = {
    "OperatorChatAnswerDelta": _object({"text": _STR}, closed=True),
    "OperatorChatAnswerThinking": _object({"delta": _STR}, closed=True),
    "OperatorChatAnswerFinal": _object({"text": _STR,
        "response": _object({"message": _STR}, closed=True), "outcome": _STR,
        "persisted": {"type": "boolean"}, "save_failed": {"type": "boolean"},
        "persistence_error": _NULL_STR}, ["text", "response", "outcome"], closed=True),
    "OperatorChatTurnStarted": _object({"can_stop": {"type": "boolean"}, "can_steer": {"type": "boolean"}}, closed=True),
    "OperatorChatAgentPhase": _object({"label": _STR, "activity": _STR, "tool": _STR,
        "steer": {"enum": ["merged", "queued"]}}, ["label"], closed=True),
    "OperatorChatAgentToolStart": _object({"tool_use_id": _STR, "name": _STR, "label": _STR}, closed=True),
    "OperatorChatAgentTool": _object({"tool_use_id": _STR, "name": _STR, "args": _STR, "result": _STR,
        "is_error": {"type": "boolean"}}, closed=True),
    "OperatorChatTaskEvent": {"oneOf": [
        _object({"kind": {"const": "accepted"}, "reason": {"const": "duplicate"}}, closed=True),
        _object({"kind": {"const": "starting"}, "status": _STR}, closed=True),
        _object({"kind": {"const": "command"}, "command": {"enum": [
            "/stop", "/done", "/pause", "/background", "/takeover", "/start"]}}, closed=True),
        _object({"kind": {"const": "queued"}, "reason": {"enum": ["cap", "turn"]},
                 "position": {"type": "integer"}, "active": {"type": "integer", "minimum": 0}}, closed=True),
        _object({"kind": {"const": "model_switched"}, "from_profile_id": _STR, "to_profile_id": _STR}, closed=True),
        _object({"kind": {"const": "model_switch_rejected"}, "profile_id": {"type": ["string", "null"]},
                 "reason": {"enum": [reason.value for reason in ModelSwitchRejection]}}, closed=True),
        _object({"kind": {"const": "session_fresh"}, "reason": {"enum": [
            "context_bound", "read_only_open", "resume_failed"]}, "detail": _STR}, closed=True),
        _object({"kind": {"const": "stopped"}, "method": {"enum": ["control", "cancel", "kill"]}}, closed=True),
        _object({"kind": {"const": "sandbox_denial"}, "tool_use_id": _STR,
                 "category": {"enum": ["network", "write", "other"]},
                 "case": {"enum": ["not_allowed", "unsupported_client", "unknown", "not_allowable"]},
                 "target": {"type": ["string", "null"]}, "client": {"enum": ["go_tls", None]},
                 "command_name": _STR}, closed=True),
        _object({"kind": {"const": "turn_summary"}, "files": _array(_STR),
                 "commit": {"type": ["string", "null"]},
                 "mode": {"enum": ["direct", "orchestrated"]},
                 "uncommitted": _array(_STR), "unverified": _array(_STR)}, ["kind", "files", "commit", "mode"], closed=True),
        _object({"kind": {"const": "ref_report"}, "message_id": _NULL_STR, "report_id": {"type": ["integer", "null"]},
                 "changes": _array(_REF_CHANGE), "info": _array(_REF_CHANGE),
                 "head": {"oneOf": [{"type": "null"}, _object({"before": _NULL_STR, "after": _NULL_STR},
                                                              ["before", "after"], closed=True)]},
                 "own_commits": {"type": "integer", "minimum": 0}, "needs_you": {"type": "boolean"}},
                ["kind", "message_id", "report_id", "changes", "info", "head", "own_commits", "needs_you"], closed=True),
        _object({"kind": {"const": "sandbox_notice"}, "notice": {"enum": [*NOTICES, SKIPPED_NOTICE]}, "detail": _STR, "message_id": _NULL_STR},
                ["kind", "notice", "detail"], closed=True),
        _object({"kind": {"const": "refused"}, "reason": {"const": "orchestrated"}, "status": _STR}, closed=True),
        _object({"kind": {"const": "refused"}, "reason": {"enum": [
            "work_mode_off", "runtime_unsupported", "sandbox_required_runtime_unsupported", "budget", "outbound_review_unavailable", "workspace",
            "shutting_down", "review_hook_disabled", "cli_unverified", "manager_answers_off", "mcp_unresolved",
            "sandbox_unavailable", "readback_unavailable", "launch_setting_mismatch", "mcp_set_mismatch", "mcp_launcher_unsafe", "network_policy_invalid", "workspace_not_repo_root", "workspace_is_home", "workspace_contains_trusted_config", "workspace_in_system_dir", "workspace_overlaps_session", "workspace_unavailable", "worktree_unsupported", "head_moved", "head_detached", "private_tmpdir_unusable", "ref_symlink", "mcp_unsupported_on_runtime", "runner_setup_mismatch", "outside_model_mode"]}}, closed=True),
    ]},
    "OperatorChatMessage": _object({"message_id": _STR, "role": {"const": "assistant"},
        "content": _STR, "created_at": _STR}, closed=True),
    "OperatorChatHeartbeat": _object({}, closed=True),
    "OperatorChatError": _object({"code": _STR, "message": _STR, "reply_id": _STR, "persisted": {"type": "boolean"}},
        ["message"], closed=True),
    "OperatorChatResyncRequired": _object({"reason": _STR, "correlation_id": _STR, "current_event_id": _NULL_STR},
        ["reason", "correlation_id"], closed=True),
    # The adapter forwards other bus messages with their original payload fields.
    "OperatorChatSystemEvent": _object({"type": _STR}),
}
_EVENTS = {kind: {"data": {"$ref": "#/components/schemas/OperatorChat" + name}} for kind, name in (
    ("answer.delta", "AnswerDelta"), ("answer.thinking", "AnswerThinking"), ("answer.final", "AnswerFinal"),
    ("turn.started", "TurnStarted"), ("agent.phase", "AgentPhase"),
    ("agent.tool.start", "AgentToolStart"), ("agent.tool", "AgentTool"), ("task.event", "TaskEvent"),
    ("chat.message", "Message"), ("heartbeat", "Heartbeat"), ("error", "Error"),
    ("resync_required", "ResyncRequired"), ("system.event", "SystemEvent"))}
RESULTS = {}


def _stream(action, fields, required, description, kinds):
    return Operation("operator_chat." + action, "POST", "/api/v1/operator_chat/" + action,
        description, description, _object(fields, required, closed=True), _STR, risk="read", operator_only=True,
        stream=True, stream_description=description + " Named events carry their original dashboard payloads; "
        "heartbeat carries {}. Errors before headers use OpError. Disconnect closes the subscription.",
        stream_events={"type": "string", "x-looper-events": {kind: _EVENTS[kind] for kind in kinds}})


OPERATIONS = (
    Operation("operator_chat.send", "POST", "/api/v1/operator_chat/send", "Send a dashboard chat message.",
        "Send a dashboard chat message. Send to a Manager (default) or a running task's Planner, saving the user "
        "message once. Planner messages use the shared durable supplement dispatch. "
        "new_session_profile_id requires /new to a Manager. delivery=steer asks to join the target agent's "
        "running reply now (queue, the default, waits for its own turn); it conflicts with mid_turn_input_off when "
        "mid-turn input is off and is invalid with attachments or unsupported targets. "
        "Returns correlation_id for reply_events; a thread owned by another Manager returns conflict with manager_id.",
        _object({"text": {"type": "string", "minLength": 1, "maxLength": 32000}, "session_id": _STR,
            "message_id": _STR, "target": CHAT_TARGET, "new_session_profile_id": _STR,
            "language": {"enum": ["zh", "en"]}, "goal_id": _STR,
            "delivery": {"enum": ["queue", "steer"]}, "attachments": {
                **_array(_object({"filename": {"type": "string", "minLength": 1, "maxLength": 255},
                    "content_base64": {"type": "string", "maxLength": 4 * ((WEB_TOTAL_MAX_BYTES + 2) // 3)}},
                    ["filename", "content_base64"], closed=True)), "maxItems": PER_MESSAGE_MAX}},
            ["text"], closed=True), _object({"correlation_id": _STR}, closed=True),
        risk="write", operator_only=True),
    _stream("reply_events", {"correlation_id": _ID, "last_event_id": _NULL_STR}, ["correlation_id"],
        "Follow one dashboard reply until its final answer or timeout; unknown correlations end immediately.",
        ("answer.delta", "answer.thinking", "answer.final", "turn.started", "agent.phase", "heartbeat",
         "error", "resync_required", "system.event", "agent.tool.start", "agent.tool", "task.event")),
    _stream("thread_events", {"session_id": _ID, "manager": _STR}, ["session_id"],
        "Follow saved answers and autonomous messages in an open dashboard thread, checking its Manager owner.",
        ("chat.message", "task.event", "heartbeat")),
)


class _LiveWorkerChatSink:
    """Streams live worker turn events directly into WebChannelAdapter's SSE queue and saves final reply."""

    def __init__(self, adapter: object | None, correlation_id: str, session_id: str, message_id: str) -> None:
        self._adapter = adapter
        self._correlation_id = correlation_id
        self._session_id = session_id
        self._message_id = message_id
        self._persisted = False
        self._notified_chat = False
        self._notified_final = False

    def set_session_id(self, session_id: str) -> None:
        self._session_id = session_id

    def _push(self, kind: str, payload: dict) -> None:
        if self._adapter is None:
            return
        publish_fn = getattr(self._adapter, "publish_sse_event", None)
        if callable(publish_fn):
            publish_fn(self._correlation_id, {"kind": kind, "payload": payload})
            return
        sse_q = getattr(self._adapter, "_sse_queues", {}).get(self._correlation_id)
        if sse_q is not None:
            _enqueue_sse_event(sse_q, {"kind": kind, "payload": payload})

    async def on_turn_started(self, *, can_stop: bool = True, can_steer: bool = False) -> None:
        self._push("turn.started", {"can_stop": bool(can_stop), "can_steer": bool(can_steer)})

    async def on_thinking(self, delta: str) -> None:
        if delta:
            self._push("answer.thinking", {"delta": delta})

    async def on_delta(self, text: str) -> None:
        if text:
            self._push("answer.delta", {"text": text})

    async def on_tool_start(self, tool_use_id: str, name: str, label: str) -> None:
        self._push("agent.tool.start", {"tool_use_id": tool_use_id, "name": name, "label": label})

    async def on_tool_end(self, tool_use_id: str, name: str, args: str, result: str, is_error: bool) -> None:
        self._push("agent.tool", {
            "tool_use_id": tool_use_id,
            "name": name,
            "args": args,
            "result": result,
            "is_error": bool(is_error),
        })

    async def on_final(self, text: str, outcome: str = "answered") -> None:
        if self._persisted and self._notified_final:
            return
        reply_id = reply_message_id(self._message_id)
        if not self._persisted:
            try:
                await db_chat.save_message(
                    session_id=self._session_id,
                    message_id=reply_id,
                    role="assistant",
                    content=text,
                )
                self._persisted = True
            except Exception as exc:
                logger.warning("failed to persist live worker assistant reply %s", reply_id, exc_info=True)
                err_text = str(exc) or type(exc).__name__
                self._push("error", {
                    "code": "persistence_failed",
                    "message": f"failed to persist assistant reply: {err_text}",
                    "reply_id": reply_id,
                    "persisted": False,
                })
                self._push("answer.final", {
                    "text": text,
                    "response": {"message": text},
                    "outcome": "persistence_failed",
                    "persisted": False,
                    "save_failed": True,
                    "persistence_error": err_text,
                })
                return
        if self._adapter is not None and not self._notified_chat:
            chats = getattr(self._adapter, "_chats", None)
            if chats is not None:
                chats.publish(self._session_id, {
                    "kind": "chat.message",
                    "payload": {
                        "message_id": reply_id,
                        "role": "assistant",
                        "content": text,
                        "created_at": datetime.now(timezone.utc).isoformat(),
                    },
                })
            self._notified_chat = True
        if not self._notified_final:
            self._notified_final = True
            self._push("answer.final", {
                "text": text,
                "response": {"message": text},
                "outcome": outcome,
                "persisted": True,
            })


_LIVE_CHAT_IDEMPOTENCY_MAX = 2048
_LIVE_CHAT_IDEMPOTENCY: OrderedDict[tuple[str, ...], dict[str, str]] = OrderedDict()
_LIVE_CHAT_IDEMPOTENCY_LOCKS: dict[tuple[str, ...], asyncio.Lock] = {}


def _live_chat_idempotency_key(target_arg: dict, message_id: str) -> tuple[str, ...]:
    kind = str(target_arg.get("kind") or "")
    if kind == "live_worker":
        return ("live_worker", str(target_arg.get("dispatch_id") or ""), message_id)
    return (
        "specialist",
        str(target_arg.get("specialist_id") or ""),
        str(target_arg.get("project_id") or ""),
        message_id,
    )


async def _deliver_live_worker_chat(
    server,
    *,
    target_arg: dict,
    text: str,
    session_id: str | None,
    message_id: str | None,
    delivery: str | None,
    new_session_profile_id: str | None,
    attachments,
) -> dict[str, str]:
    if new_session_profile_id is not None:
        raise OpError(ErrorCode.INVALID, "new_session_profile_id goes only with /new to the Manager")
    if attachments:
        raise OpError(ErrorCode.INVALID, "attachments go only to a Manager")
    pool = getattr(server, "_live_workers", None) or getattr(server, "live_workers", None)
    if pool is None:
        raise OpError(ErrorCode.UNAVAILABLE, "live worker pool is not running")
    adapter = getattr(server, "_web_adapter", None)
    explicit_msg_id = message_id.strip() if isinstance(message_id, str) and message_id.strip() else None
    msg_id = explicit_msg_id or uuid4().hex

    idem_key = _live_chat_idempotency_key(target_arg, explicit_msg_id) if explicit_msg_id is not None else None
    lock = _LIVE_CHAT_IDEMPOTENCY_LOCKS.setdefault(idem_key, asyncio.Lock()) if idem_key is not None else None

    async def _execute() -> dict[str, str]:
        if idem_key is not None and idem_key in _LIVE_CHAT_IDEMPOTENCY:
            _LIVE_CHAT_IDEMPOTENCY.move_to_end(idem_key)
            return {"correlation_id": _LIVE_CHAT_IDEMPOTENCY[idem_key]["correlation_id"]}

        # Durable duplicate guard for known live_worker threads (e.g. after server restart).
        if (
            explicit_msg_id is not None
            and target_arg.get("kind") == "live_worker"
            and target_arg.get("dispatch_id")
            and hasattr(db_chat, "has_message")
        ):
            known_thread = db_chat.worker_chat_thread(str(target_arg["dispatch_id"]))
            try:
                already_saved = await db_chat.has_message(known_thread, explicit_msg_id)
            except Exception:
                already_saved = False
            if already_saved:
                correlation_id = (
                    await adapter.begin_reply(None, msg_id, persist=False)
                    if adapter is not None
                    else str(uuid4())
                )
                if adapter is not None and hasattr(adapter, "publish_sse_event"):
                    adapter.publish_sse_event(
                        correlation_id,
                        {"kind": "task.event", "payload": {"kind": "accepted", "reason": "duplicate"}},
                    )
                    adapter.publish_sse_event(
                        correlation_id,
                        {"kind": "answer.final", "payload": {"text": "", "response": {"message": ""}, "outcome": "duplicate"}},
                    )
                if idem_key is not None:
                    _LIVE_CHAT_IDEMPOTENCY[idem_key] = {"correlation_id": correlation_id}
                    _LIVE_CHAT_IDEMPOTENCY.move_to_end(idem_key)
                    while len(_LIVE_CHAT_IDEMPOTENCY) > _LIVE_CHAT_IDEMPOTENCY_MAX:
                        _LIVE_CHAT_IDEMPOTENCY.popitem(last=False)
                return {"correlation_id": correlation_id}

        correlation_id = (
            await adapter.begin_reply(None, msg_id, persist=False)
            if adapter is not None
            else str(uuid4())
        )
        # Create sink with a placeholder thread until operator_send resolves the exact dispatch_id.
        initial_thread = (
            db_chat.worker_chat_thread(str(target_arg["dispatch_id"]))
            if target_arg.get("kind") == "live_worker" and target_arg.get("dispatch_id")
            else (session_id or f"{db_chat.WORKER_CHAT_PREFIX}pending")
        )
        sink = _LiveWorkerChatSink(adapter, correlation_id, initial_thread, msg_id)
        user_saved = False

        async def _persist_user_before_launch(resolved_thread: str) -> None:
            nonlocal user_saved
            if user_saved:
                return
            sink.set_session_id(resolved_thread)
            user_saved = True
            try:
                await db_chat.save_message(
                    session_id=resolved_thread,
                    message_id=msg_id,
                    role="user",
                    content=text,
                )
            except Exception:
                logger.debug("failed to persist live worker user chat message", exc_info=True)

        try:
            res = await pool.operator_send(
                target_kind=str(target_arg["kind"]),
                text=text,
                dispatch_id=target_arg.get("dispatch_id"),
                specialist_id=target_arg.get("specialist_id"),
                project_id=target_arg.get("project_id"),
                delivery=delivery,
                message_id=msg_id,
                chat_sink=sink,
                before_launch=_persist_user_before_launch,
            )
        except Exception:
            if adapter is not None and hasattr(adapter, "close_sse_stream"):
                try:
                    adapter.close_sse_stream(correlation_id, force=True)
                except TypeError:
                    adapter.close_sse_stream(correlation_id)
            raise

        resolved_thread = str(res["session_id"])
        await _persist_user_before_launch(resolved_thread)
        if idem_key is not None:
            _LIVE_CHAT_IDEMPOTENCY[idem_key] = {
                "correlation_id": correlation_id,
                "dispatch_id": str(res.get("dispatch_id") or ""),
                "session_id": resolved_thread,
            }
            _LIVE_CHAT_IDEMPOTENCY.move_to_end(idem_key)
            while len(_LIVE_CHAT_IDEMPOTENCY) > _LIVE_CHAT_IDEMPOTENCY_MAX:
                _LIVE_CHAT_IDEMPOTENCY.popitem(last=False)
        return {"correlation_id": correlation_id}

    if lock is not None:
        async with lock:
            try:
                return await _execute()
            finally:
                if not lock.locked() and len(_LIVE_CHAT_IDEMPOTENCY_LOCKS) > _LIVE_CHAT_IDEMPOTENCY_MAX:
                    _LIVE_CHAT_IDEMPOTENCY_LOCKS.pop(idem_key, None)
    return await _execute()


async def run(server, operation, arguments, principal, headers):
    raw_text = arguments["text"]
    # Manager and Planner messages stay trimmed. A task message is stored and delivered unchanged; only the empty
    # check and the fixed-command match use the trimmed copy.
    text = raw_text.strip()
    if not text:
        raise OpError(ErrorCode.INVALID, "text is required")
    raw_target = arguments.get("target")
    if isinstance(raw_target, dict) and raw_target.get("kind") in ("live_worker", "specialist"):
        return await _deliver_live_worker_chat(
            server,
            target_arg=raw_target,
            text=text,
            session_id=arguments.get("session_id"),
            message_id=arguments.get("message_id"),
            delivery=arguments.get("delivery"),
            new_session_profile_id=arguments.get("new_session_profile_id"),
            attachments=arguments.get("attachments"),
        )
    try:
        target = await resolve_chat_target(arguments.get("target"), server._task_router, server._managers)
    except ChatTargetError as exc:
        raise OpError(ErrorCode.CONFLICT if exc.status == HTTP_409 else ErrorCode.INVALID, str(exc)) from None
    delivery = arguments.get("delivery")
    if delivery == "steer":
        from ..mid_turn_input import MidTurnMode, mode

        if target.agent_type not in ("manager", "planner", "task_manager"):
            raise OpError(ErrorCode.INVALID, "delivery=steer goes only to a Manager, Planner or task agent",
                          field="delivery")
        if arguments.get("attachments"):
            raise OpError(ErrorCode.INVALID, "delivery=steer cannot carry attachments", field="delivery")
        if mode(target.agent_id) is MidTurnMode.OFF:
            logger.info("steer message refused: mid-turn input is off")
            raise OpError(ErrorCode.MID_TURN_INPUT_OFF, "Mid-turn input is off; the message was not sent.")
    profile = arguments.get("new_session_profile_id")
    if profile is not None:
        if target.agent_type != "manager" or not is_new_session_command(text):
            raise OpError(ErrorCode.INVALID, "new_session_profile_id goes only with /new to the Manager")
        try:
            await profile_registry.check_selection(profile, ["manager"])
        except profile_registry.RegistryError as exc:
            raise OpError(ErrorCode.INVALID, str(exc)) from None
    session_id = arguments.get("session_id")
    if target.agent_type == "task_manager":
        from ...db.chat import task_thread
        thread = task_thread(target.agent_id.removeprefix("task-manager-"))
        if session_id not in (None, thread):
            raise OpError(ErrorCode.INVALID, "a task's conversation is its own thread")
        if not arguments.get("message_id"):
            raise OpError(ErrorCode.INVALID, "a task message needs a message_id")
    if target.agent_type == "manager" and session_id and server._managers is not None:
        owner = await server._thread_owner_for_send(session_id, target.agent_id)
        if owner != target.agent_id:
            raise await server._foreign_thread_error(owner)
    if target.agent_type == "manager" and session_id:
        from ...db import operator_sessions
        from ..managers_api import DEFAULT_MANAGER_ID
        from ..session_routing import OPERATOR_THREAD

        # A message to an archived operator session is refused before anything is saved.
        if target.agent_id == DEFAULT_MANAGER_ID and OPERATOR_THREAD.fullmatch(session_id):
            row = await operator_sessions.get(target.agent_id, session_id)
            if row is not None and row["state"] == "archived":
                raise OpError(ErrorCode.CONFLICT, "session_archived: this dashboard session is archived; restore it "
                              "before sending", details={"state": "archived", "reason": "session_archived"})
    attachments = arguments.get("attachments")
    if attachments:
        if target.agent_type != "manager":
            raise OpError(ErrorCode.INVALID, "attachments go only to a Manager")
        if server._runtime_root is None:
            raise OpError(ErrorCode.INVALID, "attachment storage is unavailable")
        items = []
        total = 0
        for upload in attachments:
            name = upload["filename"]
            try:
                content = base64.b64decode(upload["content_base64"], validate=True)
            except (binascii.Error, ValueError):
                raise OpError(ErrorCode.INVALID, f"{name}: invalid base64") from None
            total += len(content)
            if total > WEB_TOTAL_MAX_BYTES:
                raise OpError(ErrorCode.INVALID, f"{name}: attachments exceed {WEB_TOTAL_MAX_BYTES} bytes")
            items.append((name, content))
        upload_id = uuid4().hex
        saved = await asyncio.to_thread(chat_attachments.store_upload, server._runtime_root, "web", upload_id, items)
        if rejected := next((item for item in saved if item.state is not AttachmentState.SAVED), None):
            await asyncio.to_thread(shutil.rmtree, chat_attachments.root(server._runtime_root) / "web" / upload_id)
            raise OpError(ErrorCode.INVALID, f"{rejected.name}: {rejected.reason or rejected.state.value}")
        attachments = [item.to_payload() for item in saved]
    delivered = raw_text if target.agent_type == "task_manager" else text
    return await server._deliver_chat(text=delivered, target=target, session_id=session_id,
        message_id=arguments.get("message_id"), language=arguments.get("language", "zh"),
        goal_id=arguments.get("goal_id"), attachments=attachments, new_session_profile_id=profile,
        **({"delivery": delivery} if delivery is not None else {}))


_DELTA_COALESCE_FIELDS = {"answer.delta": "text", "answer.thinking": "delta"}
_SSE_COALESCE_WINDOW_SECONDS = 0.030
_SSE_COALESCE_MAX_CHARS = 256


async def _coalesce_reply_events(
    events,
    *,
    window: float = _SSE_COALESCE_WINDOW_SECONDS,
    max_chars: int = _SSE_COALESCE_MAX_CHARS,
):
    """Coalesce adjacent ``answer.delta`` / ``answer.thinking`` events up to ``window`` or ``max_chars``.

    Uses a persistent ``anext`` task with ``asyncio.wait(..., timeout=...)`` so flushing after
    the coalescing window never cancels the underlying async generator. Any non-delta barrier
    (tool start, final answer, phase, heartbeat, error, or kind switch) flushes immediately.
    """
    loop = asyncio.get_running_loop()
    pending_kind: str | None = None
    pending_field: str | None = None
    pending_chunks: list[str] = []
    pending_len = 0
    pending_event_id: str | None = None
    flush_deadline = 0.0
    next_task: asyncio.Task | None = None

    def take_pending() -> dict | None:
        nonlocal pending_kind, pending_field, pending_chunks, pending_len, pending_event_id
        if pending_kind is None or pending_field is None:
            return None
        ev: dict = {"kind": pending_kind, "payload": {pending_field: "".join(pending_chunks)}}
        if pending_event_id is not None:
            ev["_event_id"] = pending_event_id
        pending_kind = None
        pending_field = None
        pending_chunks = []
        pending_len = 0
        pending_event_id = None
        return ev

    try:
        while True:
            if next_task is None:
                next_task = asyncio.create_task(anext(events))
            if pending_kind is None:
                try:
                    event = await next_task
                except StopAsyncIteration:
                    return
                finally:
                    next_task = None
            else:
                remaining = max(0.0, flush_deadline - loop.time())
                done, _ = await asyncio.wait({next_task}, timeout=remaining)
                if not done:
                    flushed = take_pending()
                    if flushed is not None:
                        yield flushed
                    continue
                try:
                    event = next_task.result()
                except StopAsyncIteration:
                    flushed = take_pending()
                    if flushed is not None:
                        yield flushed
                    return
                finally:
                    next_task = None

            kind = event.get("kind") if isinstance(event, dict) else None
            field = _DELTA_COALESCE_FIELDS.get(kind) if isinstance(kind, str) else None
            payload = event.get("payload") if isinstance(event, dict) else None
            chunk = payload.get(field) if field and isinstance(payload, dict) else None
            if field is not None and isinstance(chunk, str):
                if pending_kind is not None and pending_kind != kind:
                    flushed = take_pending()
                    if flushed is not None:
                        yield flushed
                if pending_kind is None:
                    pending_kind = kind
                    pending_field = field
                    pending_chunks = [chunk]
                    pending_len = len(chunk)
                    pending_event_id = event.get("_event_id") if isinstance(event.get("_event_id"), str) else None
                    flush_deadline = loop.time() + window
                else:
                    pending_chunks.append(chunk)
                    pending_len += len(chunk)
                    if isinstance(event.get("_event_id"), str):
                        pending_event_id = event["_event_id"]
                if window <= 0 or pending_len >= max_chars:
                    flushed = take_pending()
                    if flushed is not None:
                        yield flushed
                continue

            flushed = take_pending()
            if flushed is not None:
                yield flushed
            yield event
    finally:
        if next_task is not None and not next_task.done():
            next_task.cancel()
            await asyncio.gather(next_task, return_exceptions=True)


_REPLY_RING_SIZE = 200
_REPLY_RING_TTL_SECONDS = 180.0
_REPLY_MAX_CORRELATIONS = 512


class ReplyEventReplayStore:
    """Bounded per-``correlation_id`` replay ring for ``operator_chat.reply_events``."""

    def __init__(
        self,
        *,
        ring_size: int = _REPLY_RING_SIZE,
        ttl_seconds: float = _REPLY_RING_TTL_SECONDS,
        max_correlations: int = _REPLY_MAX_CORRELATIONS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ring_size = max(1, int(ring_size))
        self._ttl_seconds = max(0.0, float(ttl_seconds))
        self._max_correlations = max(1, int(max_correlations))
        self._clock = clock
        self._rings: OrderedDict[str, deque[tuple[str, int, float, str, dict]]] = OrderedDict()
        # Monotonic per-correlation sequence and eviction watermarks retained across ring evictions
        # so re-created rings never reuse an earlier sequence number under the same correlation_id.
        self._seqs: OrderedDict[str, int] = OrderedDict()
        self._evicted: OrderedDict[str, int] = OrderedDict()

    def _cap_watermarks(self) -> None:
        cap = max(self._max_correlations * 16, 4096)
        while len(self._seqs) > cap:
            self._seqs.popitem(last=False)
        while len(self._evicted) > cap:
            self._evicted.popitem(last=False)

    @staticmethod
    def parse_cursor(correlation_id: str, last_event_id: str | None) -> int | None:
        if not isinstance(last_event_id, str):
            return None
        raw = last_event_id.strip()
        prefix = f"{correlation_id}:"
        if not raw.startswith(prefix):
            return None
        seq_str = raw[len(prefix):]
        return int(seq_str) if seq_str.isdigit() else None

    def _prune_expired(self, now: float) -> None:
        if self._ttl_seconds <= 0:
            return
        for cid in list(self._rings):
            ring = self._rings[cid]
            if ring and (now - ring[-1][2]) > self._ttl_seconds:
                self._rings.pop(cid, None)
                last_seq = self._seqs.get(cid, 0)
                if last_seq > 0:
                    self._evicted[cid] = max(self._evicted.get(cid, 0), last_seq)
                    self._evicted.move_to_end(cid)
                self._cap_watermarks()

    def record(self, correlation_id: str, kind: str, payload: dict) -> str:
        now = self._clock()
        self._prune_expired(now)
        ring = self._rings.get(correlation_id)
        if ring is None:
            while len(self._rings) >= self._max_correlations:
                old_cid, _ = self._rings.popitem(last=False)
                old_seq = self._seqs.get(old_cid, 0)
                if old_seq > 0:
                    self._evicted[old_cid] = max(self._evicted.get(old_cid, 0), old_seq)
                    self._evicted.move_to_end(old_cid)
            ring = deque(maxlen=self._ring_size)
            self._rings[correlation_id] = ring
        else:
            self._rings.move_to_end(correlation_id)

        seq = self._seqs.get(correlation_id, 0) + 1
        self._seqs[correlation_id] = seq
        self._seqs.move_to_end(correlation_id)
        event_id = f"{correlation_id}:{seq}"
        if len(ring) == self._ring_size:
            self._evicted[correlation_id] = max(self._evicted.get(correlation_id, 0), ring[0][1])
            self._evicted.move_to_end(correlation_id)
        ring.append((event_id, seq, now, kind, dict(payload)))
        self._cap_watermarks()
        return event_id

    def replay_since(
        self,
        correlation_id: str,
        last_event_id: str,
    ) -> tuple[list[tuple[str, str, dict]], bool, str | None]:
        """Return ``(missed_frames, needs_resync, reason)`` for ``correlation_id``."""
        now = self._clock()
        last_seq = self.parse_cursor(correlation_id, last_event_id)
        if last_seq is None:
            return [], True, "stale_cursor"
        ring = self._rings.get(correlation_id)
        current_seq = self._seqs.get(correlation_id, 0)
        if ring is None or last_seq > current_seq:
            return [], True, "stale_cursor"
        evicted = self._evicted.get(correlation_id, 0)
        if last_seq < evicted:
            return [], True, "stale_cursor"
        if self._ttl_seconds > 0:
            for _, s, ts, _, _ in ring:
                if s == last_seq and (now - ts) > self._ttl_seconds:
                    return [], True, "ttl_expired"
        missed = [(eid, s, ts, kind, payload) for (eid, s, ts, kind, payload) in ring if s > last_seq]
        if self._ttl_seconds > 0 and missed and (now - missed[0][2]) > self._ttl_seconds:
            return [], True, "ttl_expired"
        return [(eid, kind, dict(payload)) for (eid, _, _, kind, payload) in missed], False, None

    def current_event_id(self, correlation_id: str) -> str | None:
        seq = self._seqs.get(correlation_id)
        return f"{correlation_id}:{seq}" if seq is not None else None


_REPLY_REPLAY_STORE = ReplyEventReplayStore()


async def stream(server, operation, arguments, principal, headers, writer):
    correlation_id = arguments.get("correlation_id")
    if correlation_id is None:
        session_id = arguments["session_id"]
        if not session_id.startswith(db_chat.WORKER_CHAT_PREFIX):
            if owner := await server._thread_owner_elsewhere(session_id, arguments.get("manager") or "manager"):
                raise await server._foreign_thread_error(owner)
    writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-store\r\n"
                 b"X-Content-Type-Options: nosniff\r\nConnection: close\r\nX-Accel-Buffering: no\r\n\r\n")
    adapter = server._web_adapter
    producer_owned = bool(
        correlation_id is not None
        and hasattr(adapter, "has_reply_stream")
        and adapter.has_reply_stream(correlation_id)
    )
    resume_after_seq = 0
    if correlation_id is not None:
        raw_last_id = (
            (headers.get("last-event-id") if headers else None)
            or arguments.get("last_event_id")
            or ""
        ).strip()
        if raw_last_id:
            from .. import worktree_diff as _worktree_diff

            resume_on = await _worktree_diff.is_sse_resume_enabled()
            if not resume_on:
                missed_frames: list[tuple[str, str, dict]] = []
                needs_resync, reason = True, "resume_disabled"
            elif producer_owned:
                missed_raw, needs_resync, reason = adapter.replay_reply_stream(correlation_id, raw_last_id)
                missed_frames = [(eid, str(ev.get("kind", "message")), ev.get("payload", {})) for eid, _, ev in missed_raw]
                if missed_raw:
                    resume_after_seq = missed_raw[-1][1]
                elif not needs_resync:
                    parsed_seq = ReplyEventReplayStore.parse_cursor(correlation_id, raw_last_id)
                    resume_after_seq = parsed_seq or 0
            else:
                missed_frames, needs_resync, reason = _REPLY_REPLAY_STORE.replay_since(correlation_id, raw_last_id)
            if needs_resync:
                current_id = (
                    adapter.current_reply_event_id(correlation_id)
                    if producer_owned and hasattr(adapter, "current_reply_event_id")
                    else _REPLY_REPLAY_STORE.current_event_id(correlation_id)
                )
                resync_payload = json.dumps(
                    {
                        "reason": reason or "stale_cursor",
                        "correlation_id": correlation_id,
                        "current_event_id": current_id,
                    },
                    ensure_ascii=False,
                )
                writer.write(f"event: resync_required\ndata: {resync_payload}\n\n".encode("utf-8"))
                await writer.drain()
                if not producer_owned and not adapter.has_sse_stream(correlation_id):
                    return
            else:
                saw_replayed_terminal = False
                for eid, kind, ev_payload in missed_frames:
                    payload = json.dumps(ev_payload, ensure_ascii=False)
                    writer.write(f"event: {kind}\ndata: {payload}\nid: {eid}\n\n".encode("utf-8"))
                    await writer.drain()
                    if kind in ("answer.final", "turn.completed", "turn.failed"):
                        saw_replayed_terminal = True
                if saw_replayed_terminal:
                    return

    if correlation_id is None:
        events = adapter.iter_chat_events(session_id)
    elif producer_owned:
        events = adapter.iter_sse_events(
            correlation_id,
            after_seq=resume_after_seq,
            preserve_on_disconnect=True,
            include_event_id=True,
        )
    else:
        events = adapter.iter_sse_events(correlation_id)
    source = events if correlation_id is None else _coalesce_reply_events(events)
    saw_terminal = False
    disconnected = False
    try:
        # Enter the generator before the first await so cancellation always runs its unsubscribe finally.
        async for event in source:
            kind = event.get("kind", "message")
            raw_payload = event.get("payload", {})
            payload = json.dumps(raw_payload, ensure_ascii=False)
            if correlation_id is not None:
                if kind in ("answer.final", "turn.completed", "turn.failed"):
                    saw_terminal = True
                eid = event.get("_event_id") if isinstance(event, dict) else None
                if not isinstance(eid, str) or not eid:
                    eid = _REPLY_REPLAY_STORE.record(
                        correlation_id, kind, raw_payload if isinstance(raw_payload, dict) else {}
                    )
                writer.write(f"event: {kind}\ndata: {payload}\nid: {eid}\n\n".encode("utf-8"))
            else:
                writer.write(f"event: {kind}\ndata: {payload}\n\n".encode("utf-8"))
            await writer.drain()
        if correlation_id is not None and producer_owned and not saw_terminal:
            current_id = (
                adapter.current_reply_event_id(correlation_id)
                if hasattr(adapter, "current_reply_event_id")
                else _REPLY_REPLAY_STORE.current_event_id(correlation_id)
            )
            resync_payload = json.dumps(
                {
                    "reason": "stream_ended_without_terminal",
                    "correlation_id": correlation_id,
                    "current_event_id": current_id,
                },
                ensure_ascii=False,
            )
            writer.write(f"event: resync_required\ndata: {resync_payload}\n\n".encode("utf-8"))
        await writer.drain()
    except (ConnectionError, asyncio.CancelledError):
        disconnected = True
        if isinstance(asyncio.current_task(), asyncio.Task) and asyncio.current_task().cancelling():
            raise
    finally:
        if source is not events:
            await source.aclose()
        await events.aclose()
        if correlation_id is not None and (saw_terminal or not producer_owned or not disconnected):
            adapter.close_sse_stream(correlation_id)
