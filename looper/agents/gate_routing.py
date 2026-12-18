"""A Lark or Telegram message that replies to a user gate's message goes to that gate, before the Manager's model
(user gates RFC, section 9.2).

The adapters put what a message replies to in its ``channel_context``: Lark's
``reply_to`` and ``root_id`` (the thread's first message), Telegram's
``reply_to_message_id``, with the message's own ``message_id``. ``route`` looks
up the message it answers directly (in Lark ``root_id`` only when it names
none: a reply to the Manager's own answer in a gate's thread is the Manager's)
among the messages Looper posted for gates and the user's messages in gates
(``db.user_gates.find_reference``):

- a gate that waits for the user, in a task that has not completed: the message
  is added to it (``gate_service.post_message``: its Planner is woken, or, when
  the task is not running, it is kept for the restart, and the user is told so);
  the Manager's model never sees it;
- a gate that no longer waits, or a completed task: the Manager gets the message
  with a note saying so, and may pass it on as a supplement;
- nothing found: the Manager gets it as before.

In a Lark group only a message that @-mentions the bot reaches Looper at all
(``channels.lark``), so a reply there must @-mention it (the gate's messages
say so).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from enum import Enum
from typing import Any

from ..db import tasks as db_tasks
from ..db import user_gates as db_user_gates
from .bus import MessageBus
from .gate_service import HTTP_409, origin_chat, post_message, receipt, sender_is_operator, task_name
from .message import AgentAddress, MessageEnvelope, is_lark
from .projects import RequestError
from .user_gates import MESSAGE_MAX_CHARS, GateState

logger = logging.getLogger(__name__)

# What the user is told when the gate cannot take their reply as it is.
EMPTY_REPLY = "这条回复没有文字，没能交给关卡：请写下你的回答再回复一次。"
TOO_LONG_REPLY = f"这条回答太长（最多 {MESSAGE_MAX_CHARS} 个字），没能交给关卡：请分几条回复。"
# A reply under a gate's card with exactly this text ends the gate instead of being a message.
END_WORDS = ("end", "/end")
ENDED_REPLY = "这个关卡已经不在等你了，没有结束它：它已被关闭，或任务已完成。"
REFUSED_REPLY = "这条回答没能交给关卡，请到任务页查看。"
_MAX_BIGINT = 9223372036854775807
# Stable short-id addressing: "G-12 <answer>", "G-12: <answer>", "G-12：<answer>", "G-12 end".
_SHORT_ID = re.compile(r"^[Gg]-([1-9][0-9]{0,18})(?:\s*[:：]\s*|\s+)(.+)$", re.DOTALL)


def parse_short_id(text: str) -> tuple[int, str] | None:
    """Parse ``G-<gate_id> <answer>`` or ``G-<gate_id>: <answer>``; None for any other text."""
    match = _SHORT_ID.match(text.strip())
    if match is None:
        return None
    gate_id = int(match.group(1))
    body = match.group(2).strip()
    if gate_id > _MAX_BIGINT or not body:
        return None
    return gate_id, body


async def is_private_operator_chat(envelope: MessageEnvelope) -> bool:
    """Whether ``envelope`` comes from a private operator chat (configured operator DM or web without API client)."""
    from . import operator_identity

    channel = envelope.source.channel or ""
    context = envelope.payload.get("channel_context")
    context = context if isinstance(context, dict) else {}
    if channel == "web":
        return not context.get("client")
    if not (is_lark(channel) or channel == "telegram"):
        return False
    if _group(channel, context):
        return False
    if is_lark(channel) and context.get("chat_type") not in (None, "p2p"):
        return False
    sender = str(context.get("sender_id") or context.get("user_id") or "")
    if not sender:
        return False
    try:
        operator = await operator_identity.operator_sender_id(envelope.source.agent_id)
    except Exception:
        logger.warning("could not read the operator's sender id of %s; private operator shortcut refused",
                       envelope.source.agent_id, exc_info=True)
        return False
    return operator_identity.is_operator(
        channel=channel, group=False, sender=sender, client_id=None, operator_id=operator)


class RouteKind(str, Enum):
    NONE = "none"  # not a reply to a gate: the Manager answers it
    DELIVERED = "delivered"  # added to the gate; its Planner takes it
    KEPT = "kept"  # added to the gate of a task that is not running: ``Route.reply`` tells the user
    REFUSED = "refused"  # the gate cannot take it as it is (too long): ``Route.reply`` says why
    CLOSED = "closed"  # a reply to a gate that no longer waits: the Manager answers it, with ``Route.note``


@dataclass(frozen=True)
class Route:
    kind: RouteKind
    reply: str = ""  # DELIVERED (the receipt), KEPT, REFUSED: what the user is told
    note: str = ""  # CLOSED: what the Manager is told before the message


NOT_A_REPLY = Route(RouteKind.NONE)


def references(envelope: MessageEnvelope) -> tuple[str, str, str, str, dict[str, Any]] | None:
    """The channel (its type), the channel id (the bot), the chat and the channel message a Lark or Telegram message replies to, with its context: the
    one it answers directly, and in Lark the first of its thread only when it names none; None for a message from
    elsewhere, or one that replies to nothing."""
    channel = envelope.source.channel or ""
    context = envelope.payload.get("channel_context")
    if not (is_lark(channel) or channel == "telegram") or not isinstance(context, dict):
        return None
    keys = ("reply_to", "root_id") if is_lark(channel) else ("reply_to_message_id",)
    ref = next((str(context[key]) for key in keys if context.get(key)), None)
    chat = str(context.get("chat_id") or "")
    if ref is None or not chat:
        return None
    return channel, envelope.source.agent_id, chat, ref, context


def _group(channel: str, context: dict[str, Any]) -> bool:
    if is_lark(channel):
        return context.get("chat_type") == "group"
    return str(context.get("chat_id") or "").startswith("-")


def _author(channel: str, context: dict[str, Any]) -> str | None:
    """Who wrote it, for the discussion: in a Lark group the sender's name, in a Telegram group their username;
    None in a direct message."""
    name = context.get("sender_name") if is_lark(channel) else context.get("username") or context.get("user_id")
    return str(name) if _group(channel, context) and name else None


def _refused(text: str) -> Route:
    """Why the gate cannot take ``text``, in the user's words."""
    if not text:
        return Route(RouteKind.REFUSED, reply=EMPTY_REPLY)
    if len(text) > MESSAGE_MAX_CHARS:
        return Route(RouteKind.REFUSED, reply=TOO_LONG_REPLY)
    return Route(RouteKind.REFUSED, reply=REFUSED_REPLY)


async def _deliver(
    gate: dict[str, Any], text: str, *, channel: str, channel_id: str, chat: str, context: dict[str, Any],
    envelope: MessageEnvelope, has_planner: Any, bus: MessageBus, source: AgentAddress,
) -> Route:
    task_id, label = gate["task_id"], gate["step_key"]
    end = text.lower() in END_WORDS
    if GateState(gate["state"]).waiting:
        chat_origin = is_lark(channel) or channel == "telegram"
        group = _group(channel, context) if chat_origin else False
        origin = {
            "author": _author(channel, context) if chat_origin else None,
            "channel": channel,
            "channel_id": channel_id,
            "chat": origin_chat(channel, chat, group=group, sender=str(context.get("sender_id") or ""))
            if chat_origin else None,
            "external_id": str(context.get("message_id") or "") or None if chat_origin else None,
        }
        from_operator = (
            await sender_is_operator(
                channel_id, channel, group=group,
                sender=str(context.get("sender_id") or context.get("user_id") or ""),
                principal_kind=context.get("sender_kind"),
                bound=envelope.explicitly_bound_chat)
            if chat_origin else not context.get("client")
        )
        try:
            posted = await post_message(task_id, label, {"text": "" if end else text},
                                        has_planner=has_planner(task_id), bus=bus, source=source, via=channel,
                                        end=end, origin=origin, from_operator=from_operator)
        except RequestError as exc:
            if exc.status != HTTP_409:
                logger.info("a %s reply to gate %s of task %s was refused: %s", channel, label, task_id, exc)
                return _refused(text)
            # It stopped waiting meanwhile, or the task completed: the Manager hears it as a closed gate's.
            if end:
                return Route(RouteKind.REFUSED, reply=ENDED_REPLY)
            return _closed(task_id, label, str(exc))
        kept = posted["delivered"] == "kept"
        said = receipt(await task_name(task_id), label, end=end, kept=kept)
        return Route(RouteKind.KEPT if kept else RouteKind.DELIVERED, reply=said)
    if end:  # nothing to end, and not the Manager's to answer
        return Route(RouteKind.REFUSED, reply=ENDED_REPLY)
    return _closed(task_id, label, f"gate {label} is {gate['state']}")


def matches_quick_syntax(envelope: MessageEnvelope) -> bool:
    """In-memory 0-DB check: True only when the message carries a reply reference or short gate id."""
    if references(envelope) is not None:
        return True
    raw_text = str(envelope.payload.get("text") or "")
    return parse_short_id(raw_text) is not None


async def route(envelope: MessageEnvelope, *, has_planner: Any, bus: MessageBus, source: AgentAddress,
                scope: db_tasks.TaskFilter | None = None) -> Route:
    """Where the user's message goes (module docstring). ``has_planner(task_id)`` says whether the task's Planner
    runs; ``source`` is who wakes it."""
    found_refs = references(envelope)
    if found_refs is not None:
        channel, channel_id, chat, ref, context = found_refs
        try:
            gate = await db_user_gates.find_reference(channel, chat, [ref], channel_id=channel_id)
        except Exception:
            logger.warning("could not look up the gate a %s message replies to", channel, exc_info=True)
            gate = None
        if gate is not None:
            text = str(envelope.payload.get("text") or "").strip()
            return await _deliver(gate, text, channel=channel, channel_id=channel_id, chat=chat, context=context,
                                  envelope=envelope, has_planner=has_planner, bus=bus, source=source)

    raw_text = str(envelope.payload.get("text") or "")
    parsed = parse_short_id(raw_text)
    if parsed is None:
        return NOT_A_REPLY
    if not await is_private_operator_chat(envelope):
        return NOT_A_REPLY
    gate_id, body = parsed
    try:
        gate = await db_user_gates.get_by_gate_id(gate_id)
    except Exception:
        logger.warning("could not look up gate G-%s", gate_id, exc_info=True)
        return NOT_A_REPLY
    if gate is None or not GateState(gate["state"]).waiting:
        return NOT_A_REPLY
    if scope is not None and scope.bounded:
        task = ({"manager_id": gate.get("task_manager_id"), "project_id": gate.get("project_id")}
                if "task_manager_id" in gate else await db_tasks.get_task(str(gate["task_id"])))
        if task is None or not scope.admits(task):
            return NOT_A_REPLY
    channel = envelope.source.channel or envelope.source.agent_id
    context = envelope.payload.get("channel_context")
    context = context if isinstance(context, dict) else {}
    chat = str(context.get("chat_id") or context.get("session_id") or "")
    return await _deliver(gate, body, channel=channel, channel_id=envelope.source.agent_id, chat=chat,
                          context=context, envelope=envelope, has_planner=has_planner, bus=bus, source=source)


def _closed(task_id: str, label: str, why: str) -> Route:
    return Route(RouteKind.CLOSED, note=(
        f"[Looper] This message replies to a message of gate {label} of task {task_id}, which no longer takes "
        f"answers ({why}). If what the user says still matters to the task, pass it on with looper_task_instruct."))
