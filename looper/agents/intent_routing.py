"""Exact operator replies act on intents before any message reaches the Manager model."""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from ..db.connection import get_pool
from ..db.intents import IntentRefused
from . import card_actions, gate_routing, intents, leads_model, operator_identity
from .message import MessageEnvelope, is_lark
from .projects import RequestError
from .subscriptions import strip_mentions

_BUILD = re.compile(r"建(?:\s*(I-?\d+))?(?:\s+(\d{1,2}))?", re.IGNORECASE)
_REVOKE = re.compile(r"撤销\s+(task-[a-z0-9]+)", re.IGNORECASE)
_REJECT = re.compile(r"驳回(?:\s*(I-?\d+))?(?:\s+(.{1,200}))?", re.IGNORECASE)
_FORBIDDEN = "意图只能由你本人在私聊或意图页处理。"
_GROUP_UNAVAILABLE = "未能处理意图。请在私聊或意图页查看详情。"
# One sentence for every cross-chat refusal: no status, id, amount, or chat name.
CROSS_CHAT_REPLY = "无法处理这条回复。请在私聊或控制台查看。"
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RouteResult:
    reply: str = ""
    action: Callable[[], Awaitable[str]] | None = None


def _state_reply(row: dict[str, Any]) -> str | None:
    label = leads_model.format_intent_id(row["id"])
    match row["state"]:
        case "tasked":
            return f"{label} 已经建过任务 {row['task_id']}。"
        case "rejected":
            return f"{label} 已驳回过。"
        case "merged":
            return f"{label} 已合并到 {leads_model.format_intent_id(row['merged_into'])}，请处理那一条。"
    return None


def _needs_project(label: str, candidates: list[dict[str, Any]]) -> str:
    if not candidates:
        return "请到意图页选择项目。"
    names = "  ".join(f"{index}. {strip_mentions(item['name'])}" for index, item in enumerate(candidates, 1))
    return f"项目：这个会话没有绑定项目。候选：{names}\n回复「建 {label} <编号>」"


def _may_act(*, channel: str, group: bool, sender, client_id, operator, kind, bound: bool) -> bool:
    """Direct chats use ``is_operator``. Group actions require a binding and the verified operator."""
    if group:
        return operator_identity.may_act_in_bound_group(
            bound=bound, sender=str(sender) if sender else None, operator_id=operator, principal_kind=kind)
    return operator_identity.is_operator(channel=channel, group=group, sender=str(sender) if sender else None,
                                        client_id=client_id, operator_id=operator)


def is_reply(text: str) -> bool:
    """Whether text has the exact intent reply grammar, without reading or acting on an intent."""
    text = " ".join(text.split())
    return bool(_BUILD.fullmatch(text) or _REJECT.fullmatch(text))


def is_revoke_syntax(text: str) -> bool:
    """Whether text matches the exact revoke command grammar, without any DB lookup."""
    return bool(_REVOKE.fullmatch(" ".join(text.split())))


def matches_quick_syntax(envelope: MessageEnvelope) -> bool:
    """In-memory 0-DB check: True only when the message could possibly be an intent or revoke command."""
    text = " ".join(str(envelope.payload.get("text") or "").split())
    if _REVOKE.fullmatch(text):
        return True
    match = _BUILD.fullmatch(text) or _REJECT.fullmatch(text)
    if match is None:
        return False
    return bool(match.group(1)) or gate_routing.references(envelope) is not None


def _quoted_chat(channel: str, chat: str, context: dict[str, Any]) -> str:
    """Lark private pushes use the recipient open id instead of the incoming chat id."""
    if is_lark(channel) and not gate_routing._group(channel, context):
        return str(context.get("sender_id") or context.get("user_id") or "")
    return chat


async def route(envelope: MessageEnvelope, *, platform: Any) -> RouteResult | None:
    text = " ".join(str(envelope.payload.get("text") or "").split())
    revoke = _REVOKE.fullmatch(text)
    if revoke:
        return await _prepare_revoke(envelope, revoke.group(1).lower(), platform=platform)
    build = _BUILD.fullmatch(text)
    match = build or _REJECT.fullmatch(text)
    if match is None:
        return None
    explicit = match.group(1)
    if not explicit and gate_routing.references(envelope) is None:
        return None
    if not await leads_model.intents_enabled():
        return None
    pool = get_pool()
    wrong_chat = False
    if explicit:
        # The command grammar also accepts I42; foundation's parser intentionally accepts I-42 only.
        digits = re.sub(r"^[Ii]-?", "", explicit).lstrip("0") or "0"
        number = int(digits) if len(digits) <= 19 else None
        if number is not None and number > 9223372036854775807:
            number = None
        label = f"I-{digits.zfill(4)}"
    else:
        references = gate_routing.references(envelope)
        if references is None:
            return None
        channel, channel_id, chat, external_id, context = references
        # In one channel an external message id identifies one intent thread while intent pushes use
        # a single direct-chat target. The chat predicate keeps a quote from another chat from resolving
        # to an intent even when the platform reuses that message id there.
        row = await pool.fetchrow("SELECT i.id, i.state, i.merged_into FROM intent_posts p "
            "LEFT JOIN intents i ON i.id=p.intent_id AND p.chat=$3 WHERE p.channel_id=$1 AND p.external_id=$2",
            channel_id, external_id, _quoted_chat(channel, chat, context))
        if row is None:
            return None
        wrong_chat = row["id"] is None
        number = row["merged_into"] if row["state"] == "merged" else row["id"]
        label = leads_model.format_intent_id(number) if number is not None else ""
    channel = envelope.source.channel or ""
    context = envelope.payload.get("channel_context")
    context = context if isinstance(context, dict) else {}
    group = gate_routing._group(channel, context) if is_lark(channel) or channel == "telegram" else False
    sender = context.get("sender_id") or context.get("user_id")
    client = context.get("client")
    client_id = client.get("id") if isinstance(client, dict) else None
    operator = await operator_identity.operator_sender_id(envelope.source.agent_id) if channel != "web" else None
    if not _may_act(channel=channel, group=group, sender=sender, client_id=client_id, operator=operator,
                    kind=context.get("sender_kind"), bound=envelope.explicitly_bound_chat):
        return RouteResult(_FORBIDDEN)
    # Build and reject both arrive here. In a group, both quoted messages and explicit ids act only when
    # that intent belongs to this chat (has an intent_posts row here), so notices cannot leak to an
    # unrelated group and every cross-chat refusal shares CROSS_CHAT_REPLY.
    if wrong_chat:
        return RouteResult(CROSS_CHAT_REPLY)
    if number is None:
        return RouteResult(CROSS_CHAT_REPLY if group else f"没有 {label} 这条意图。")
    row = await pool.fetchrow("SELECT * FROM intents WHERE id=$1", number)
    if row is None:
        return RouteResult(CROSS_CHAT_REPLY if group else f"没有 {label} 这条意图。")
    if explicit and group:
        chat = str(context.get("chat_id") or "")
        owned = await pool.fetchval(
            "SELECT EXISTS("
            "SELECT 1 FROM intent_posts p LEFT JOIN intents m ON m.id = p.intent_id "
            "WHERE p.channel_id = $1 AND p.chat = $2 AND (p.intent_id = $3 OR m.merged_into = $3))",
            envelope.source.agent_id, chat, number)
        if not owned:
            return RouteResult(CROSS_CHAT_REPLY)
    # Preparation only reads. The Manager runs this action after its final stop check.
    return RouteResult(action=lambda: _execute(envelope, platform=platform, number=number, label=label,
        build=bool(build), argument=match.group(2), channel=channel, context=context, sender=sender, group=group))


async def _execute(envelope: MessageEnvelope, *, platform: Any, number: int, label: str, build: bool,
                   argument: str | None, channel: str, context: dict, sender: Any, group: bool,
                   card_press: card_actions.Press | None = None) -> str:
    via = "dashboard" if channel == "web" else "lark" if is_lark(channel) else "telegram"
    origin_route = envelope.metadata.get("reply_route")
    reply_in_thread = (
        origin_route["reply_in_thread"]
        if isinstance(origin_route, dict) and isinstance(origin_route.get("reply_in_thread"), bool)
        else (True if is_lark(channel) and group and isinstance(context.get("thread_id"), str) and context["thread_id"]
              else None)
    )
    origin = None if channel == "web" else {
        "channel": channel, "channel_id": envelope.source.agent_id,
        "chat": str(context.get("chat_id") or ""), "sender": str(sender) if sender else None,
        "group": group, "manager_id": envelope.target.agent_id, "correlation_id": envelope.correlation_id,
        "message_id": context.get("message_id"),
        **({"reply_in_thread": reply_in_thread} if reply_in_thread is not None else {})}
    try:
        row = await get_pool().fetchrow("SELECT * FROM intents WHERE id=$1", number)
        if row is None:
            return _GROUP_UNAVAILABLE if group else f"没有 {label} 这条意图。"
        if build and row["state"] == "tasked" and card_press is None:
            try:
                await intents.resume_start(dict(row), platform=platform)
            except Exception:
                logger.exception("intent task start retry failed intent=%s task=%s", number, row["task_id"])
                if group:
                    return _GROUP_UNAVAILABLE
                return f"任务 {row['task_id']} 已建，但启动请求失败，请重试「建 {label}」。"
            if group:
                return "任务已建，已重试启动。详情请在意图页查看。"
        state_reply = _state_reply(dict(row))
        if state_reply:
            return _GROUP_UNAVAILABLE if group else state_reply
        if build:
            result = await intents.build(number, via=via, origin=origin,
                candidate=int(argument) if argument else None, now=datetime.now(timezone.utc),
                platform=platform, **({"card_press": card_press} if card_press is not None else {}))
            if group:
                return "已建任务并开始。详情请在意图页查看。"
            return strip_mentions(f"已建任务 {result['task_id']}：{result['intent']['title']}，已开始。")
        await intents.reject(number, via=via, reason=argument,
                             **({"card_press": card_press} if card_press is not None else {}))
        return "已驳回意图。" if group else f"{label} 已驳回。"
    except intents.NeedsProject as exc:
        if group:
            return _GROUP_UNAVAILABLE
        return _needs_project(label, exc.candidates)
    except intents.NeedsDirectory as exc:
        if group:
            return _GROUP_UNAVAILABLE
        return f"项目 {strip_mentions(exc.project['name'])} 没有默认目录，请到意图页建任务。"
    except intents.CandidateOutOfRange as exc:
        if group:
            return _GROUP_UNAVAILABLE
        return f"没有第 {exc.candidate} 个候选项目。"
    except IntentRefused as exc:
        if group:
            return _GROUP_UNAVAILABLE
        # Another operator turn can have handled it since our read; the transition's locked row wins.
        if exc.code == "not_found":
            return f"没有 {label} 这条意图。"
        state_reply = _state_reply(exc.row) if exc.row else None
        return state_reply or strip_mentions(str(exc))
    except (RequestError, ValueError) as exc:
        if group:
            return _GROUP_UNAVAILABLE
        return f"无法建任务：{strip_mentions(str(exc))}"


def _typed_chat(row: dict[str, Any]) -> tuple[Any, ...] | None:
    """The record's own chat, as typed columns. Mention is who to address, not which chat."""
    from .task_notice import NotifyTarget

    target = NotifyTarget.from_columns(row)
    channel = row.get("origin_channel_id")
    if target is None or not isinstance(channel, str) or not channel:
        return None
    return channel, target.kind, target.id, target.group


def _current_chat(envelope: MessageEnvelope, group: bool) -> tuple[Any, ...] | None:
    from .task_notice import notify_target

    context = envelope.payload.get("channel_context") or {}
    chat = context.get("chat_id")
    sender = context.get("sender_id") or context.get("user_id")
    target = notify_target(envelope.source.agent_id, sender=str(sender) if sender else None,
                           chat=str(chat) if chat else None, group=group)
    channel = envelope.source.agent_id
    if target is None or not isinstance(channel, str) or not channel:
        return None
    return channel, target.kind, target.id, target.group


def _same_chat(record: tuple[Any, ...] | None, current: tuple[Any, ...] | None) -> bool:
    return record is not None and current is not None and record == current


async def _prepare_revoke(envelope, task_id, *, platform):
    # Preparation is read-only; Manager's existing final stop check owns execution.
    context = envelope.payload.get("channel_context") or {}
    channel = envelope.source.channel or ""
    group = gate_routing._group(channel, context) if is_lark(channel) or channel == "telegram" else False
    sender = context.get("sender_id") or context.get("user_id")
    client = context.get("client") or {}
    operator = await operator_identity.operator_sender_id(envelope.source.agent_id) if channel != "web" else None
    if not _may_act(channel=channel, group=group, sender=sender,
                    client_id=client.get("id") if isinstance(client, dict) else None, operator=operator,
                    kind=context.get("sender_kind"), bound=envelope.explicitly_bound_chat):
        return RouteResult(_FORBIDDEN)
    row = await get_pool().fetchrow(
        "SELECT e.id, t.origin_channel_id, t.chat_id, t.chat_kind, t.chat_mention, t.chat_group "
        "FROM intent_rule_executions e LEFT JOIN tasks t ON t.id = e.task_id WHERE e.task_id=$1", task_id)
    if row is None:
        return None
    if group and not _same_chat(_typed_chat(row), _current_chat(envelope, group)):
        return RouteResult(CROSS_CHAT_REPLY)
    async def execute():
        from .api_v1 import OPERATOR
        from .intent_rule_engine import revoke
        result = await revoke(row["id"], principal=OPERATOR, platform=platform)
        labels = {"stopped":"已停止", "requested":"已请求停止，等待任务确认", "already_terminal":"任务已经结束", "failed":"停止失败，请重试"}
        return f"{task_id}：{labels[result['state']]}。已发出的评审评论无法撤回。"
    return RouteResult(action=execute)


async def is_bound_revoke(text: str) -> bool:
    match = _REVOKE.fullmatch(" ".join(text.split()))
    return bool(match and await get_pool().fetchval("SELECT true FROM intent_rule_executions WHERE task_id=$1", match.group(1).lower()))
