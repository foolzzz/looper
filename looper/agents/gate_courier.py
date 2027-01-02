"""Posting a user gate's discussion to the chat its task came from (user gates RFC, section 9.1).

The Planner and the reminders only write a gate's discussion (``db.user_gates``).
``GateCourier``, in ``looper serve``, posts each message of the Planner's and
Looper's that no pass has handled yet (``post_state``), oldest first, to the
gate's chat (``gate_service.gate_chat``) through the channel's ``post``, and
notes what that did: the channel messages it became (``task_user_gate_posts``;
a reply to any of them is about the gate, ``gate_routing``), why it failed
(the task page shows it, and the activity), or that the gate has no chat. The
card (the gate opened) is a message of its own; every later message replies
under it, but a Planner's reply goes under the user's message it answers when
that came from the gate's chat. The texts are code's, in Chinese like a task's
end notice; a Planner's reply goes as it wrote it. In a Lark group a reply
reaches the bot only when it @-mentions it, so what waits for an answer there
says so.

With card buttons on (``card_actions``), a message that asks for an answer goes, in a channel with buttons, as a
card: its text with a button per option of the gate's open questions and one that ends the discussion
(``post_card``).

With the system setting ``delivery.enabled`` on, notices that a gate needs the user (opened, updated or resumed)
and its reminders pass the delivery layer (``proactive_delivery``) before posting: the decision goes into the
message's ``proactive_deliveries`` row, under the key its post and its receipt use (``gate-<message id>``), and the
receipt follows the post. A waiting gate holds back the steps after it, so these are ``blocking`` and always sent,
at night and over the daily cap too. A decision that cannot be made (the database refused it) is logged and the
notice posted as with the layer off: the layer never holds a blocking message back.

A post that sent nothing is tried again, after ``POST_RETRY_SEC``, up to
``POST_ATTEMPTS`` in all, and the gate's later messages wait behind it; only
then is it ``failed``. Each post carries an idempotency key of its message
(Lark sends one message per key; Telegram has none, so a post retried after a
lost answer may arrive twice), and a reply whose message is gone is posted on
its own. A card, reminder, update or "still waits" message whose gate no longer
waits by the time it is posted (after a backlog) is not posted.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

from ..db import activity as db_activity, proactive_deliveries as db_deliveries, tasks as db_tasks
from .supervisor import cancel_tasks
from ..db import user_gates as db_user_gates
from . import card_actions, chat_settings, proactive_delivery as delivery, research, turn_metrics
from .channels.base import PostReceipt
from .gate_service import GateChat, _offered, dashboard_target, gate_chat, task_dashboard_chat
from .links import task_link
from .task_notice import NAME_CHARS, task_link_line
from .user_gates import RETRY_WAIT_SEC, GateState, MessageKind

logger = logging.getLogger(__name__)

# How often the courier looks for messages to post.
POST_CHECK_SEC = 2.0
# What one pass takes at most; the rest wait for the next.
POST_BATCH = 50
FINDINGS_CHARS = 300
QUESTION_CHARS = 200
ANSWER_LINE = "直接回复这条消息作答。"
COMMANDS_LINE = "/gates 查看所有等你回答的关卡；/gate 编号 回答，/gate 编号 end 结束讨论"
GROUP_LINE = "在群里回复请 @机器人。"
# Tries of a post that sends nothing, and the waits between them: about ten minutes in all.
POST_ATTEMPTS = 3
POST_RETRY_SEC = (120.0, 480.0)
# The kinds that ask for an answer: not posted once the gate no longer waits.
WHILE_WAITING = frozenset({MessageKind.OPENED, MessageKind.UPDATED, MessageKind.REMINDER, MessageKind.RESUMED})

# Posts ``text`` to ``target`` in the channel named (a reply to ``reply_to`` when given): ``ChannelRegistry.post``.
Poster = Callable[..., Awaitable[PostReceipt]]


def _extract_error_reason(text: Any) -> str:
    """Pull the concise failure reason from a gate error notice when present."""
    raw = str(text or "").strip()
    if not raw:
        return ""
    prefix = "The Planner could not take this ("
    if raw.startswith(prefix):
        body = raw[len(prefix):]
        end = body.rfind("); ")
        if end > 0:
            return body[:end].strip()
        if body.endswith(")"):
            return body[:-1].strip()
    return raw


def _clip(text: Any, limit: int) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else f"{flat[:limit - 1]}…"


def _name(row: Mapping[str, Any]) -> str:
    """The task's name for a chat: what the user asked for, short."""
    name = db_tasks.task_name(title=row.get("title"), goal_id=row.get("goal_id"), requirement=row.get("requirement"),
                              task_id=row["task_id"])
    return _clip(name, NAME_CHARS)


def _questions(agenda: Sequence[Mapping[str, Any]]) -> list[str]:
    """The questions still open, numbered, with their options."""
    lines = []
    for item in agenda:
        if item.get("status") not in (None, "open"):
            continue
        options = [str(o) for o in item.get("options") or []]
        choice = f"（选项：{' / '.join(options)}）" if options else ""
        lines.append(f"{len(lines) + 1}. {_clip(item.get('question'), QUESTION_CHARS)}{choice}")
    return lines


def _hours_since(moment: datetime | None) -> int:
    if moment is None:
        return 0
    return int((datetime.now(timezone.utc) - moment).total_seconds() // 3600)


def _summary_lines(summary: Mapping[str, Any] | None, plan_change: Mapping[str, Any] | None) -> list[str]:
    lines: list[str] = []
    for key, heading in (("decisions", "决定"), ("assumptions", "假设（没有经你确认）"), ("open", "仍开着")):
        items = [str(i) for i in (summary or {}).get(key) or []]
        if items:
            lines += [f"{heading}：", *(f"- {_clip(i, QUESTION_CHARS)}" for i in items)]
    change = [f"{word} {', '.join(labels)}" for key, word in (("added", "加了"), ("dropped", "去掉了"),
                                                              ("stopped", "停掉了"))
              if (labels := [str(label) for label in (plan_change or {}).get(key) or []])]
    if change:
        lines.append(f"计划：{'；'.join(change)}")
    return lines


def message_text(row: Mapping[str, Any], chat: GateChat, *, dashboard_url: str = "") -> str | None:
    """What a message of the gate's discussion (``row``, from ``db.user_gates.unposted``) says in ``chat``; None
    for one that is not posted (the user's own)."""
    try:
        kind = MessageKind(row["kind"])
    except ValueError:
        return None
    waiting = GateState(row["state"]).waiting
    group = [GROUP_LINE] if chat.lark_group and waiting else []
    if chat.channel == "web":
        link = task_link(dashboard_url, row["task_id"])
        ref = [f"编号：G-{row['gate_id']}"] if row.get("gate_id") is not None else []
        answer = [*ref, f"[在任务页面作答]({link})"]
    else:
        link = task_link_line(dashboard_url, row["task_id"], chat.channel, group=chat.in_group) or ""
        if row.get("gate_id") is not None:
            ref = ([f"编号：G-{row['gate_id']}"] if chat.in_group else
                   [f"编号：G-{row['gate_id']}（私聊可直接回复「G-{row['gate_id']} 回答」或「/gate 回答」）"])
        else:
            ref = []
        answer = [ANSWER_LINE, *group, link, *ref, COMMANDS_LINE]
    agenda = row.get("agenda") or []
    findings = [f"目前的发现：{_clip(row['findings'], FINDINGS_CHARS)}"] if row.get("findings") else []
    match kind:
        case MessageKind.OPENED:
            lines = [f"⏸ 需要你决定 · {_name(row)}", _clip(row["topic"], QUESTION_CHARS), *_questions(agenda),
                     *findings, *answer]
        case MessageKind.REPLY:
            lines = [str(row.get("text") or "").strip(), *group]
        case MessageKind.UPDATED:
            note = f"：{_clip(row.get('text'), QUESTION_CHARS)}" if row.get("text") else ""
            lines = [f"✏️ 规划者更新了问题{note}", *_questions(agenda), *findings, *group]
        case MessageKind.REMINDER:
            lines = [f"⏰ 还在等你 · 已等 {_hours_since(row.get('opened_at'))} 小时 · {_name(row)}",
                     _clip(row["topic"], QUESTION_CHARS), *_questions(agenda), *answer]
        case MessageKind.CANCELLED:
            lines = [f"✅ 不用回答了：{_clip(row.get('resolution') or row.get('text'), QUESTION_CHARS)}"]
        case MessageKind.CLOSED:
            lines = [f"✅ 讨论结束 · {_clip(row['topic'], QUESTION_CHARS)}",
                     *_summary_lines(row.get("summary"), row.get("plan_change")), link]
        case MessageKind.RESUMED:
            lines = [f"▶️ 任务继续了，这个问题仍在等你：{_clip(row['topic'], QUESTION_CHARS)}", *group]
        case MessageKind.ERROR:
            failures = int(row.get("failures") or 0)
            if 0 < failures <= len(RETRY_WAIT_SEC):
                again = (f"约 {max(1, round(RETRY_WAIT_SEC[failures - 1] / 60))} 分钟后会自动重试，"
                         "你的下一条消息也会一起交给它。")
            else:
                again = "你的下一条消息会把它一起交给规划者。"
            reason = _extract_error_reason(row.get("text"))
            reason_line = [f"原因：{_clip(reason, FINDINGS_CHARS)}"] if reason else []
            lines = [f"⚠️ 规划者没能处理你的消息：{again}", *reason_line, *group]
        case MessageKind.LATE:
            lines = ["你在讨论结束时发的消息已作为补充说明交给规划者。"]
        case _:
            return None
    text = "\n".join(line for line in lines if line)
    return text or None


def _task_columns(row: Mapping[str, Any]) -> dict[str, Any]:
    """The task's columns ``gate_chat`` reads, from a message's row."""
    return {"origin_channel_id": row.get("origin_channel_id"), "schedule_id": row.get("schedule_id"),
            "chat_id": row.get("task_chat_id"), "chat_kind": row.get("chat_kind"),
            "chat_mention": row.get("chat_mention"), "chat_group": row.get("chat_group"),
            "schedule_notify_channel": row.get("schedule_notify_channel"),
            "schedule_notify_chat": row.get("schedule_notify_chat")}


class GateCourier:
    """Every ``interval`` seconds, post the gates' messages no pass has handled (``post``: ``ChannelRegistry.post``)
    and note what each did. The dashboard's target is read each pass, so a change to it applies at once."""

    def __init__(self, post: Poster, *, dashboard_url: str = "", interval: float = POST_CHECK_SEC,
                 post_card: Poster | None = None) -> None:
        self._post = post
        self._post_card = post_card  # ``ChannelRegistry.post_card``: a card with buttons; None for text only
        self._dashboard_url = dashboard_url
        self._interval = interval
        self._task: asyncio.Task[Any] | None = None

    async def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        task, self._task = self._task, None
        await cancel_tasks([task])

    async def _loop(self) -> None:
        while True:
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("the gate courier failed; trying again later")
            await asyncio.sleep(self._interval)

    async def run_once(self) -> int:
        """Post the messages waiting now; how many were handled."""
        rows = await db_user_gates.unposted(POST_BATCH)
        if not rows:
            return 0
        dashboard = await dashboard_target()
        held: set[str] = set()  # gates whose message waits for its next try: their later messages wait too
        for row in rows:
            if row["step_id"] in held:
                continue
            if not await self._handle(row, dashboard):
                held.add(row["step_id"])
        return len(rows)

    async def _research_task(self, task_id: str) -> bool:
        """Whether the stored task only reads and reports. A row that cannot be read is treated as ordinary."""
        try:
            task = await db_tasks.get_task(task_id)
        except Exception:
            logger.warning("gate courier: cannot read whether task %s is a research task", task_id, exc_info=True)
            return False
        return research.is_research(task)

    async def _handle(self, row: Mapping[str, Any], dashboard: GateChat | None) -> bool:
        """Post one message and note what that did; False when it waits for its next try."""
        dashboard_thread = (await task_dashboard_chat(row["task_id"])
                            if row.get("origin_channel_id") == "channel-web" else None)
        chat = dashboard_thread or gate_chat(_task_columns(row), dashboard)
        if dashboard_thread is None and row.get("schedule_id") and chat is not None:
            from .schedules import notify_targets

            if not _offered(chat, await notify_targets()):
                chat = None
        current = await db_user_gates.gate_state(row["step_id"])
        if current is not None:
            row = {**row, "state": current}
        text = message_text(row, chat, dashboard_url=self._dashboard_url) if chat is not None else None
        msg_kind = MessageKind(row["kind"])
        stale = text is not None and msg_kind in WHILE_WAITING and not GateState(row["state"]).waiting
        if not stale and text is not None and msg_kind is MessageKind.REMINDER:
            if await db_user_gates.is_waiting_for_planner(
                row["step_id"],
                after_message_id=int(row["id"]) if row.get("id") is not None else None,
            ):
                stale = True
        if chat is None or text is None or stale:
            await db_user_gates.record_post(row["id"], row["task_id"], "none")
            return True
        if chat.in_group and await self._research_task(row["task_id"]):
            await db_user_gates.record_post(row["id"], row["task_id"], "none")
            return True
        decided = await self._decide(row, chat)
        if decided is not None and decided.outcome is not delivery.Outcome.SEND:
            await db_user_gates.record_post(row["id"], row["task_id"], "none")
            return True
        reply_to = await self._reply_to(row, chat)
        key = _key(row)
        card = await self._card(row, chat, text)
        post = self._post if card is None else self._post_card
        body: Any = text if card is None else card
        with turn_metrics.proactive_send(
                turn_metrics.ProactiveSource.GATE_REMINDER if MessageKind(row["kind"]) is MessageKind.REMINDER
                else turn_metrics.ProactiveSource.GATE, row["step_id"], row.get("manager_id"), dedupe_key=key):
            receipt = await post(chat.channel_id, chat.target, body, reply_to=reply_to, idempotency_key=key)
            if receipt.parent_gone:
                # The message it replies to was recalled (or deleted, which Lark counts as recalled): post it on its own.
                receipt = await post(chat.channel_id, chat.target, body, reply_to=None, idempotency_key=f"{key}-own")
        attempt = int(row.get("post_attempts") or 0) + 1
        if not receipt.success and not receipt.external_ids and attempt < POST_ATTEMPTS:
            await db_user_gates.record_retry(row["id"], receipt.error or "not sent", datetime.now(timezone.utc)
                                             + timedelta(seconds=POST_RETRY_SEC[attempt - 1]))
            return False
        await db_user_gates.record_post(row["id"], row["task_id"], "sent" if receipt.success else "failed",
                                        error=None if receipt.success else receipt.error or "not sent",
                                        channel=chat.channel_type, channel_id=chat.channel_id, chat=chat.target.id,
                                        # Dashboard replies use the task page or /gate, so only native
                                        # channel replies need a persisted external message binding.
                                        external_ids=receipt.external_ids if dashboard_thread is None else ())
        if decided is not None:
            await db_deliveries.record_receipt(key, "sent" if receipt.success else "rejected",
                                               receipt.external_ids[0] if receipt.external_ids else None)
        if not receipt.success:
            await db_activity.insert_activity(
                task_id=row["task_id"], worker="planner", kind="error", category=db_activity.ActivityCategory.PROGRESS,
                summary=f"Gate {row['step_key']}: could not send to {chat.label()}: {receipt.error}"[:500])
        return True

    async def _card(self, row: Mapping[str, Any], chat: GateChat, text: str) -> card_actions.Card | None:
        """The card the message goes as (``card_actions.gate_card``); None for its text alone, and when the card
        cannot be made (a failure only logs)."""
        if self._post_card is None:
            return None
        try:
            return await card_actions.gate_card(row, chat.channel_id, chat.target.id, mention=chat.target.mention,
                                                group=chat.in_group, text=text)
        except Exception:
            logger.warning("could not make the card of gate %s's message", row.get("step_key"), exc_info=True)
            return None

    @staticmethod
    async def _decide(row: Mapping[str, Any], chat: GateChat) -> delivery.Decision | None:
        """Decide on a reminder or needs-you notice. User replies and the Planner's answers keep their own path.

        The first needs-you notice of a gate and its first reminder stay blocking: they hold back a task, so neither
        quiet hours nor the daily cap applies. From the second reminder on, the message is ordinary proactive traffic
        and respects both."""
        message = MessageKind(row["kind"])
        if message not in WHILE_WAITING or not chat_settings.delivery_enabled():
            return None
        kind = delivery.ChatKind.GROUP if chat.in_group else delivery.ChatKind.DIRECT
        source = delivery.DeliveryKind.GATE_REMINDER if message is MessageKind.REMINDER else delivery.DeliveryKind.TASK_NOTICE
        later_reminder = message is MessageKind.REMINDER and int(row.get("reminder_ordinal") or 0) > 1
        if later_reminder:
            urgency = delivery.Urgency.NORMAL
            last_user_message_at = await db_user_gates.last_user_message_at(row["step_id"])
        else:
            # Blocking: neither the cap nor the grace after the user wrote applies, so no last message is looked up.
            urgency = delivery.Urgency.BLOCKING
            last_user_message_at = None
        try:
            return await delivery.decide(
                delivery.Delivery(source, urgency, kind),
                dedupe_key=_key(row), channel_id=chat.channel_id, chat=chat.target.id,
                last_user_message_at=last_user_message_at, source_ref=row["step_id"], manager_id=row.get("manager_id"),
                task_id=row["task_id"], step_id=row["step_id"], schedule_id=row.get("schedule_id"))
        except Exception:
            logger.exception("no delivery decision on gate message %s; posting it as with the layer off", row["id"])
            return None

    @staticmethod
    async def _reply_to(row: Mapping[str, Any], chat: GateChat) -> str | None:
        """What the message replies to in ``chat``: nothing for the card; the user's message a Planner's reply (or
        a note on that message) answers, when it came from this chat (one the user sent the Manager from another
        chat is not there); else the gate's first message there (its card)."""
        if row["kind"] == MessageKind.OPENED.value:
            return None
        if row["kind"] in (MessageKind.REPLY.value, MessageKind.ERROR.value, MessageKind.LATE.value):
            user = await db_user_gates.answered(row["step_id"], row["id"])
            if user and user.get("external_id") and _same_chat(user, chat):
                return str(user["external_id"])
        return await db_user_gates.first_post(row["step_id"], chat.channel_id, chat.target.id)


def _key(row: Mapping[str, Any]) -> str:
    """A message's key: its posts' idempotency key, and its ``proactive_deliveries`` row's (decision and receipt)."""
    return f"gate-{row['id']}"


def _same_chat(message: Mapping[str, Any], chat: GateChat) -> bool:
    """Whether the user's ``message`` came from the chat posted to, as ``gate_service.origin_chat`` names it (a
    Lark direct message by its sender's open_id): a reply goes into the chat of the message it replies to."""
    return message.get("channel_id") == chat.channel_id and str(message.get("chat") or "") == chat.target.id
