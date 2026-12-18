"""Operator dashboard chat delivery and its reply and open-thread streams."""

import asyncio
import base64
import binascii
import json
import logging
import shutil
from uuid import uuid4

from .. import chat_attachments, profile_registry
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
]}
SCHEMAS = {
    "OperatorChatAnswerDelta": _object({"text": _STR}, closed=True),
    "OperatorChatAnswerThinking": _object({"delta": _STR}, closed=True),
    "OperatorChatAnswerFinal": _object({"text": _STR,
        "response": _object({"message": _STR}, closed=True), "outcome": _STR}, closed=True),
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
    # The adapter forwards other bus messages with their original payload fields.
    "OperatorChatSystemEvent": _object({"type": _STR}),
}
_EVENTS = {kind: {"data": {"$ref": "#/components/schemas/OperatorChat" + name}} for kind, name in (
    ("answer.delta", "AnswerDelta"), ("answer.thinking", "AnswerThinking"), ("answer.final", "AnswerFinal"),
    ("turn.started", "TurnStarted"), ("agent.phase", "AgentPhase"),
    ("agent.tool.start", "AgentToolStart"), ("agent.tool", "AgentTool"), ("task.event", "TaskEvent"),
    ("chat.message", "Message"), ("heartbeat", "Heartbeat"), ("system.event", "SystemEvent"))}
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
    _stream("reply_events", {"correlation_id": _ID}, ["correlation_id"],
        "Follow one dashboard reply until its final answer or timeout; unknown correlations end immediately.",
        ("answer.delta", "answer.thinking", "answer.final", "turn.started", "agent.phase", "heartbeat",
         "system.event", "agent.tool.start", "agent.tool", "task.event")),
    _stream("thread_events", {"session_id": _ID, "manager": _STR}, ["session_id"],
        "Follow saved answers and autonomous messages in an open dashboard thread, checking its Manager owner.",
        ("chat.message", "task.event", "heartbeat")),
)


async def run(server, operation, arguments, principal, headers):
    raw_text = arguments["text"]
    # Manager and Planner messages stay trimmed. A task message is stored and delivered unchanged; only the empty
    # check and the fixed-command match use the trimmed copy.
    text = raw_text.strip()
    if not text:
        raise OpError(ErrorCode.INVALID, "text is required")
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
    flush_deadline = 0.0
    next_task: asyncio.Task | None = None

    def take_pending() -> dict | None:
        nonlocal pending_kind, pending_field, pending_chunks, pending_len
        if pending_kind is None or pending_field is None:
            return None
        ev = {"kind": pending_kind, "payload": {pending_field: "".join(pending_chunks)}}
        pending_kind = None
        pending_field = None
        pending_chunks = []
        pending_len = 0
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
                    flush_deadline = loop.time() + window
                else:
                    pending_chunks.append(chunk)
                    pending_len += len(chunk)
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


async def stream(server, operation, arguments, principal, headers, writer):
    correlation_id = arguments.get("correlation_id")
    if correlation_id is None:
        session_id = arguments["session_id"]
        if owner := await server._thread_owner_elsewhere(session_id, arguments.get("manager") or "manager"):
            raise await server._foreign_thread_error(owner)
    writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-store\r\n"
                 b"X-Content-Type-Options: nosniff\r\nConnection: close\r\nX-Accel-Buffering: no\r\n\r\n")
    events = (server._web_adapter.iter_chat_events(session_id) if correlation_id is None
              else server._web_adapter.iter_sse_events(correlation_id))
    source = events if correlation_id is None else _coalesce_reply_events(events)
    try:
        # Enter the generator before the first await so cancellation always runs its unsubscribe finally.
        async for event in source:
            payload = json.dumps(event.get("payload", {}), ensure_ascii=False)
            writer.write(f"event: {event.get('kind', 'message')}\ndata: {payload}\n\n".encode("utf-8"))
            await writer.drain()
        await writer.drain()
    except ConnectionError:
        pass
    finally:
        if source is not events:
            await source.aclose()
        await events.aclose()
        if correlation_id is not None:
            server._web_adapter.close_sse_stream(correlation_id)
