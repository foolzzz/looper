"""The user's side of user gates (``user_gates``): the gates a task page shows, the messages the user writes in
them (from the dashboard, a channel reply or the Manager), the reminders of the gates that wait for the user, and
the chat a gate's messages go to (``gate_chat``: its schedule's notify target, or for an attended task the Lark or
Telegram chat it came from, else the system setting ``user_gates.dashboard_target``, which ``gate_settings`` shows
and changes).

A message is stored first (``db.user_gates.add_user_message``, only while the
gate waits for the user) and its task's Planner is woken (``GATE_MESSAGE``),
which gives it to Claude in a [GATE] turn after the event it is in. A stopped
task's gate keeps its messages for the restart, which gives them. Ending the
discussion is a message too (kind ``end``): the next [GATE] turn must close
the gate. ``GateReminders`` notes, at its project's interval
(``gate_reminder_hours``), each gate that waits for the user, in its
discussion and the task's activity.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timezone
from typing import Any, Literal

import json
from dataclasses import dataclass

from ..db import activity as db_activity, schedules as db_schedules, system_settings as db_settings, tasks as db_tasks
from ..db import user_gates as db_user_gates
from .bus import MessageBus
from .supervisor import cancel_tasks
from .message import (AgentAddress, MessageEnvelope, MessageType, builtin_channel_id, is_lark, parse_channel_id,
                      planner_address)
from .projects import RequestError
from .task_notice import NotifyChannel, NotifyTarget, TargetKind, notify_channel
from .user_gates import MESSAGE_MAX_CHARS, GateState, MessageKind, retry_at

logger = logging.getLogger(__name__)

HTTP_400 = "400 Bad Request"
HTTP_404 = "404 Not Found"
HTTP_409 = "409 Conflict"
VIA_DASHBOARD = "dashboard"
# How often the reminders look for gates that have waited long enough.
REMINDER_CHECK_SEC = 300
# The system setting naming the chat the gates of a task asked for on the dashboard go to: {"channel", "chat"}.
DASHBOARD_TARGET_KEY = "user_gates.dashboard_target"
_CHANNEL_WORDS = {"web": "Dashboard", NotifyChannel.LARK: "Lark",
                  NotifyChannel.LARK_BOT: "Lark (bot token)", NotifyChannel.TELEGRAM: "Telegram"}


@dataclass(frozen=True)
class GateChat:
    """The chat a gate's messages go to: a channel and who in it (a Lark group @-mentions the requester)."""

    channel: NotifyChannel | Literal["web"]
    target: NotifyTarget
    channel_id: str = ""  # the bot's channel id; empty means the built-in row of ``channel``

    def __post_init__(self) -> None:
        if self.channel == "web":
            object.__setattr__(self, "channel_id", "channel-web")
            return
        if not self.channel_id:
            object.__setattr__(self, "channel_id", builtin_channel_id(self.channel.value))
            return
        parsed = parse_channel_id(self.channel_id)
        if parsed is None or parsed.channel_type != self.channel.value:
            raise ValueError(f"channel id {self.channel_id!r} is not a {self.channel.value} bot")

    @property
    def channel_type(self) -> str:
        return self.channel if self.channel == "web" else self.channel.value

    @property
    def lark_group(self) -> bool:
        """A Lark group: a reply there reaches the bot only when it @-mentions it, which the messages say."""
        return is_lark(self.channel_type) and self.target.kind is TargetKind.CHAT

    @property
    def in_group(self) -> bool:
        """A group chat, of either channel: the people there cannot open the server's own address."""
        return self.lark_group or self.target.group

    def label(self) -> str:
        """The chat in words: "Lark group oc_...", "Lark ou_..." (a direct message), "Telegram 123"."""
        group = " group" if self.lark_group else ""
        return f"{_CHANNEL_WORDS[self.channel]}{group} {self.target.id}"


def origin_chat(channel: str, chat: str, *, group: bool, sender: str) -> str:
    """The chat a user's Lark or Telegram message is in, as a gate's chat names it (``GateChat.target.id``): a Lark
    direct message is its sender's open_id (Looper posts to the open_id; the message comes from their chat with the
    bot), anything else its chat id. A gate's Planner replies under the user's message only in the gate's chat."""
    return sender if is_lark(channel) and not group and sender else chat


def gate_chat(task: Mapping[str, Any], dashboard: GateChat | None) -> GateChat | None:
    """Where a gate posts: its schedule's notify target, or its originating chat for an attended task,
    else the dashboard setting. A scheduled row includes ``schedule_notify_channel`` and ``schedule_notify_chat``."""
    if task.get("schedule_id"):
        channel, chat = task.get("schedule_notify_channel"), task.get("schedule_notify_chat")
        if channel and chat:
            try:
                channel = NotifyChannel(channel)
            except ValueError:
                return None
            kind = TargetKind.USER if channel.is_lark and not chat.startswith("oc_") else TargetKind.CHAT
            group = chat.startswith("oc_") if channel.is_lark else chat.startswith("-")
            return GateChat(channel, NotifyTarget(kind, chat, group=group))
        return dashboard
    channel = notify_channel(task.get("origin_channel_id"))
    if channel is not None:
        target = NotifyTarget.from_columns(task)
        return GateChat(channel, target, channel_id=task["origin_channel_id"]) if target is not None else None
    return dashboard


async def task_dashboard_chat(task_id: str, *, pool=None) -> GateChat | None:
    from ..db import operator_sessions

    thread = await operator_sessions.task_thread(task_id, pool=pool)
    return GateChat("web", NotifyTarget(TargetKind.WEB_SESSION, thread)) if thread else None


async def main_dashboard_chat(*, pool=None) -> GateChat | None:
    from ..db import chat, operator_sessions
    from ..db.connection import get_pool

    db = pool or get_pool()
    if not await operator_sessions.in_use(pool=db):
        return None
    thread = await chat.latest_main_web_thread(db)
    return GateChat("web", NotifyTarget(TargetKind.WEB_SESSION, thread)) if thread else None


def _dashboard_chat(raw: Any) -> GateChat | None:
    """The stored setting as a chat: a Lark open_id gets a direct message; native chat ids get their chat."""
    try:
        value = json.loads(raw) if isinstance(raw, str) else None
        channel = NotifyChannel(value.get("channel"))
        chat = value.get("chat")
    except (ValueError, AttributeError, TypeError):
        return None
    if not (isinstance(chat, str) and chat):
        return None
    kind = TargetKind.USER if channel.is_lark and not chat.startswith("oc_") else TargetKind.CHAT
    group = value["group"] if isinstance(value.get("group"), bool) else (
        chat.startswith("oc_") if channel.is_lark else chat.startswith("-")
    )
    return GateChat(channel, NotifyTarget(kind, chat, group=group))


async def _stored_dashboard_chat() -> GateChat | None:
    stored = await db_settings.get_settings([DASHBOARD_TARGET_KEY])
    return _dashboard_chat(stored.get(DASHBOARD_TARGET_KEY))


def _offered(chat: GateChat, targets: list[dict[str, Any]]) -> bool:
    return any((t["channel"], t["chat"]) == (chat.channel_type, chat.target.id) for t in targets)


async def dashboard_target() -> GateChat | None:
    """Where the gates of the tasks asked for on the dashboard (or the web chat) post, besides the task page: the
    system setting, while a channel's sender allowlist still lets that chat in; None when unset, unreadable, or
    no longer let in (its replies would be dropped)."""
    from .schedules import notify_targets

    chat = await _stored_dashboard_chat()
    return chat if chat is not None and _offered(chat, await notify_targets()) else None


async def gate_settings() -> dict[str, Any]:
    """The setting, the chats it may name (those a channel's sender allowlist already lets in, as a schedule's
    notify target; one on a channel that is off cannot be chosen), and ``dashboard_target_problem`` when the saved
    chat is no longer let in, so the gates go to the task page only."""
    from .schedules import notify_targets

    chat, targets = await _stored_dashboard_chat(), await notify_targets()
    problem = None
    if chat is not None and not _offered(chat, targets):
        problem = (f"{chat.label()} is no longer on the {_CHANNEL_WORDS[chat.channel]} channel's sender allowlist: "
                   "the gates of dashboard tasks go to the task page only")
    return {"dashboard_target": {"channel": chat.channel_type, "chat": chat.target.id} if chat else None,
            "dashboard_target_problem": problem, "targets": targets}


async def update_gate_settings(body: Mapping[str, Any]) -> dict[str, Any]:
    """Change ``dashboard_target``: null for the task page only, or ``{channel, chat}``, one of the chats
    ``gate_settings`` offers; 400 for anything else."""
    from .schedules import notify_targets

    if set(body) != {"dashboard_target"}:
        raise RequestError(HTTP_400, "the body is {\"dashboard_target\": null or {\"channel\", \"chat\"}}")
    raw = body["dashboard_target"]
    if raw is None:
        await db_settings.put_settings({DASHBOARD_TARGET_KEY: None})
        return await gate_settings()
    if not isinstance(raw, Mapping) or set(raw) != {"channel", "chat"}:
        raise RequestError(HTTP_400, "dashboard_target is null or {\"channel\", \"chat\"}")
    offered = next((t for t in await notify_targets() if (t["channel"], t["chat"]) == (raw.get("channel"),
                                                                                       raw.get("chat"))), None)
    if offered is None:
        raise RequestError(HTTP_400, "dashboard_target must be a chat a channel's sender allowlist lets in (Settings "
                                     "→ Channels)")
    if not offered["channel_enabled"]:
        raise RequestError(HTTP_400, f"the {_CHANNEL_WORDS[NotifyChannel(offered['channel'])]} channel is off: turn "
                                     "it on in Settings → Channels first")
    await db_settings.put_settings({DASHBOARD_TARGET_KEY: json.dumps(
        {"channel": raw["channel"], "chat": raw["chat"]})})
    return await gate_settings()


async def task_gate_chat(task: Mapping[str, Any] | None) -> GateChat | None:
    """``gate_chat`` of a task's row, with the dashboard setting read now."""
    if task is None:
        return None
    if task.get("origin_channel_id") == "channel-web":
        if dashboard_thread := await task_dashboard_chat(task["id"]):
            return dashboard_thread
    if task.get("schedule_id"):
        from .schedules import notify_targets

        schedule = await db_schedules.get_schedule(task["schedule_id"])
        task = {**task, "schedule_notify_channel": schedule.get("notify_channel") if schedule else None,
                "schedule_notify_chat": schedule.get("notify_chat") if schedule else None}
        chat = gate_chat(task, await dashboard_target())
        return chat if chat is None or _offered(chat, await notify_targets()) else None
    return gate_chat(task, await dashboard_target() if notify_channel(task.get("origin_channel_id")) is None
                     else None)


def gate_view(row: Mapping[str, Any], chat: GateChat | None = None) -> dict[str, Any]:
    """A gate as the API shows it: its step's label, state, agenda and how it closed, whom it waits for
    (``waiting_on``: ``user``, ``planner`` while one of the user's messages is undelivered and no turn failed on it,
    or the automatic retry of a failed turn is due; None once closed or before it opens), and how many of the user's
    messages a turn failed on and none has taken since (``not_delivered``: the user's next message sends them
    again), with when the Planner tries them again on its own (``retry_at``, None when no retry is left); and, when
    ``chat`` is the chat its messages go to, how many of them were sent there and failed (``channel_posts``, None
    without a chat)."""
    state = GateState(row["state"])
    waiting_on = None
    retry = retry_at(int(row.get("failures") or 0), row.get("failed_at")) if state.waiting else None
    if state.waiting:
        # Past its retry_at, the Planner's automatic retry of a failed turn is due or under way.
        retrying = retry is not None and retry <= datetime.now(timezone.utc)
        waiting_on = "planner" if row.get("waiting_for_planner") or retrying else "user"
    return {
        "step": row.get("step_key"), "step_id": row["step_id"], "state": state.value, "topic": row["topic"],
        "agenda": list(row.get("agenda") or []), "findings": row.get("findings") or "",
        "summary": row.get("summary"), "resolution": row.get("resolution") or "",
        "ended_by_user": bool(row.get("ended_by_user")), "plan_change": row.get("plan_change"),
        "depends_on": list(row.get("depends_on") or []), "waiting_on": waiting_on, "turns": row.get("turns") or 0,
        "not_delivered": int(row.get("not_delivered") or 0) if state.waiting else 0,
        "retry_at": retry,
        "reminders": row.get("reminders") or 0, "opened_at": row.get("opened_at"),
        "first_reply_at": row.get("first_reply_at"), "closed_at": row.get("closed_at"),
        "channel_posts": None if chat is None else {
            "channel": chat.channel_type, "target": chat.label(), "sent": int(row.get("posts_sent") or 0),
            "failed": int(row.get("posts_failed") or 0), "last_error": row.get("post_last_error")},
    }


async def gates_view(task_id: str) -> list[dict[str, Any]]:
    """The task's gates in plan order (``gate_view``)."""
    rows = await db_user_gates.list_for_task(task_id)
    chat = await task_gate_chat(await db_tasks.get_task(task_id)) if rows else None
    return [gate_view(row, chat) for row in rows]


GATES_PAGE = 50
GATES_PAGE_MAX = 200
_GATE_LIST_STATES = ("open", "closed", "all")


def _list_query(query: Mapping[str, str]) -> tuple[str, str | None, str | None, int, int]:
    """The ``state``, ``waiting_on``, ``project_id``, ``limit`` and ``offset`` of a gates list request."""
    state = query.get("state") or "open"
    if state not in _GATE_LIST_STATES:
        raise RequestError(HTTP_400, f"state must be one of {', '.join(_GATE_LIST_STATES)}")
    waiting_on = query.get("waiting_on") or None
    if waiting_on is not None:
        if waiting_on not in ("user", "planner"):
            raise RequestError(HTTP_400, "waiting_on must be user or planner")
        if state != "open":
            raise RequestError(HTTP_400, "waiting_on applies to state=open only")
    raw = query.get("limit") or str(GATES_PAGE)
    if not (raw.isascii() and raw.isdigit()) or not 1 <= int(raw) <= GATES_PAGE_MAX:
        raise RequestError(HTTP_400, f"limit must be a whole number from 1 to {GATES_PAGE_MAX}")
    offset = query.get("offset") or "0"
    if not (offset.isascii() and offset.isdigit()):
        raise RequestError(HTTP_400, "offset must be a whole number from 0")
    return state, waiting_on, query.get("project_id") or None, int(raw), int(offset)


def _listed_view(row: Mapping[str, Any]) -> dict[str, Any]:
    """A gate of the list: its task, the gate (``gate_view``) with the ``waiting_on`` the task page shows, how many
    agenda items are open and the last message of the user's or the Planner's."""
    task_id = str(row["task_id"])
    group = db_tasks.task_group(row.get("task_status"))
    gate = gate_view(row)
    # As web/src/lib/gates.ts gateWaitsOn: the Planner answers only while its task runs; else it is the user's turn.
    if gate["waiting_on"] == "planner" and group not in (db_tasks.TaskGroup.NEEDS_YOU, db_tasks.TaskGroup.IN_PROGRESS):
        gate["waiting_on"] = "user"
    last = row.get("last_message")
    return {
        "task": {"task_id": task_id,
                 "name": db_tasks.task_name(title=row.get("title"), goal_id=row.get("goal_id"),
                                            requirement=row.get("requirement"), task_id=task_id),
                 "status": row.get("task_status"), "group": group.value, "project_id": row.get("project_id"),
                 "project_name": row.get("project_name")},
        "gate": gate,
        "agenda_open": sum(1 for item in gate["agenda"] if isinstance(item, Mapping) and item.get("status") == "open"),
        "last_message": None if not last else {key: last.get(key) for key in ("role", "author", "via", "created_at")},
    }


def _read_gate_cursor(query: Mapping[str, str], name: str) -> tuple[datetime, str] | None:
    if name not in query:
        return None
    try:
        value = json.loads(query[name])
        if not isinstance(value, list) or len(value) != 2 or not isinstance(value[1], str) or not value[1]:
            raise ValueError
        timestamp = datetime.fromisoformat(value[0])
        if timestamp.tzinfo is None:
            raise ValueError
        return timestamp, value[1]
    except (TypeError, ValueError):
        raise RequestError(HTTP_400, f"{name} must be a gate list cursor") from None


def _gate_order(row: Mapping[str, Any]) -> tuple[datetime, str]:
    return row["opened_at"] or row["created_at"], row["step_id"]


async def list_gates(query: Mapping[str, str]) -> dict[str, Any]:
    """The user gates of all tasks (``GET /api/gates``): ``state`` ``open`` (default: waiting, in a task not completed
    or cancelled), ``closed`` or ``all``; with ``state=open``, ``waiting_on`` ``user`` or ``planner``; ``project_id``;
    ``limit`` and ``offset``, or ``cursor`` after a previous page; ``through`` bounds a refresh to its loaded prefix.
    Newest opened first. ``counts`` apply ``project_id`` only."""
    state, waiting_on, project_id, limit, offset = _list_query(query)
    cursor, through = _read_gate_cursor(query, "cursor"), _read_gate_cursor(query, "through")
    if cursor is not None and offset:
        raise RequestError(HTTP_400, "cursor and offset cannot be combined")
    open_rows = await db_user_gates.list_gates(state="open", project_id=project_id)
    open_views = [_listed_view(row) for row in open_rows]
    totals = await db_user_gates.count_gates(project_id=project_id)
    counts = {"open": len(open_rows),
              "waiting_user": sum(1 for r in open_views if r["gate"]["waiting_on"] == "user"),
              "waiting_planner": sum(1 for r in open_views if r["gate"]["waiting_on"] == "planner"),
              **totals}
    if state == "open":
        # Compare keys in PostgreSQL so step-id ties use the same collation as the list's ORDER BY.
        shown = open_rows
        if cursor is not None or through is not None:
            shown = await db_user_gates.list_gates(state=state, project_id=project_id, cursor=cursor, through=through)
        shown = [r for r in shown if waiting_on is None or _listed_view(r)["gate"]["waiting_on"] == waiting_on]
        total = counts["open"] if waiting_on is None else counts[f"waiting_{waiting_on}"]
        rows = shown[offset:offset + limit + 1]
    else:
        rows = await db_user_gates.list_gates(
            state=state, project_id=project_id, limit=limit + 1, offset=offset, cursor=cursor, through=through)
        total = totals[state]
    has_more, rows = len(rows) > limit, rows[:limit]
    last = _gate_order(rows[-1]) if rows else None
    next_cursor = json.dumps([last[0].isoformat(), last[1]]) if last else None
    return {"gates": [_listed_view(row) for row in rows], "total": total, "counts": counts, "limit": limit,
            "offset": offset, "next_cursor": next_cursor, "has_more": has_more}


def _message_view(row: Mapping[str, Any]) -> dict[str, Any]:
    return {key: row.get(key) for key in ("id", "role", "kind", "text", "author", "via", "agenda_item", "option",
                                          "created_at")}


async def thread(task_id: str, label: str) -> dict[str, Any]:
    """The discussion of the task's gate ``label``, oldest first; 404 for no such gate."""
    gate = await db_user_gates.get(task_id, label)
    if gate is None:
        raise RequestError(HTTP_404, f"task {task_id} has no gate {label}")
    chat = await task_gate_chat(await db_tasks.get_task(task_id))
    return {"task_id": task_id, "gate": gate_view(gate, chat),
            "messages": [_message_view(row) for row in await db_user_gates.thread(gate["step_id"])]}


def _message(data: Mapping[str, Any], gate: Mapping[str, Any] | None, *, end: bool) -> dict[str, Any]:
    """The message ``data`` asks for, checked: ``text`` (a non-empty string, at most ``MESSAGE_MAX_CHARS``; optional
    when ending), and an option the user chose (``agenda_item``, an item of the gate's agenda, and ``option``,
    one of its options)."""
    text = data.get("text", "" if end else None)
    if not isinstance(text, str) or (not end and not text.strip()):
        raise RequestError(HTTP_400, "text must be a non-empty string")
    text = text.strip()
    if len(text) > MESSAGE_MAX_CHARS:
        raise RequestError(HTTP_400, f"text has {len(text)} characters; at most {MESSAGE_MAX_CHARS}")
    item_id, option = data.get("agenda_item"), data.get("option")
    if (item_id is None) != (option is None) or end and item_id is not None:
        raise RequestError(HTTP_400, "agenda_item and option go together, on a message that is not the end")
    if item_id is not None:
        item = next((i for i in (gate or {}).get("agenda") or [] if i.get("id") == item_id), None)
        if item is None:
            raise RequestError(HTTP_400, f"agenda_item {item_id!r} is not an item of this gate's agenda")
        if option not in (item.get("options") or []):
            raise RequestError(HTTP_400, f"option {option!r} is not one of {item_id}'s options")
    return {"kind": (MessageKind.END if end else MessageKind.MESSAGE).value, "text": text,
            "agenda_item": item_id, "option": option}


async def sender_is_operator(channel_id: str | None, channel: str, *, group: bool, sender: str | None,
                             principal_kind: object = None, bound: bool = False) -> bool:
    """Whether a Lark or Telegram user wrote as the operator.

    A group text answer needs an explicit binding and the operator's person identity. A group gate button can
    submit an answer under the card's own authorization, and its answer is stored as outside content. An
    unavailable operator id also leaves the answer fenced."""
    from .message import builtin_channel_id
    from .operator_identity import is_operator, may_act_in_bound_group, operator_sender_id

    if not sender:
        return False
    try:
        operator = await operator_sender_id(channel_id or builtin_channel_id(channel))
    except Exception:
        logger.warning("could not read the operator's sender id of %s; the message counts as someone else's",
                       channel_id or channel, exc_info=True)
        return False
    if group:
        return may_act_in_bound_group(
            bound=bound, sender=sender, operator_id=operator, principal_kind=principal_kind)
    return is_operator(channel=channel, group=group, sender=sender, client_id=None, operator_id=operator)


async def post_message(
    task_id: str, label: str, data: Mapping[str, Any], *, has_planner: bool, bus: MessageBus, source: AgentAddress,
    via: str = VIA_DASHBOARD, end: bool = False, origin: Mapping[str, Any] | None = None,
    from_operator: bool | None = None,
    claim_card: Callable[[Any], Awaitable[Any]] | None = None,
) -> dict[str, Any]:
    """Add the user's message (``end``: their end of the discussion) to the task's gate ``label``, and wake its
    Planner when it runs (``has_planner``). ``origin`` is the channel message it is, when it came from one
    (``author`` in a group chat, ``channel``, ``channel_id``, ``chat``, ``external_id``: the Planner's reply goes under it).
    ``from_operator`` is whether the operator wrote it in their own turn, as its caller's code decides (None: not
    known; the untrusted fence takes any but True as outside content). 404 for
    no such task or gate, 409 for a gate that does not wait for the user or a task that completed, 400 for a
    message that is not right. ``delivered`` says what happens to it: ``queued`` (the Planner takes it next), or
    ``kept`` (the task is not running: its restart gives it)."""
    task = await db_tasks.get_task(task_id)
    if task is None:
        raise RequestError(HTTP_404, "task not found")
    if db_tasks.task_group(task.get("status")) is db_tasks.TaskGroup.COMPLETED:
        raise RequestError(HTTP_409, "the task has completed: its gates no longer take messages")
    current = await db_user_gates.get(task_id, label)
    if current is None:
        raise RequestError(HTTP_404, f"task {task_id} has no gate {label}")
    message = {**_message(data, current, end=end), "via": via, "from_operator": from_operator,
               **{key: origin.get(key) for key in ("author", "channel", "channel_id", "chat", "external_id") if origin}}
    write_kwargs = {"claim_card": claim_card} if claim_card is not None else {}
    gate, added = await db_user_gates.add_user_message(task_id, label, message, **write_kwargs)
    if gate is None:
        raise RequestError(HTTP_404, f"task {task_id} has no gate {label}")
    if added is None:
        raise RequestError(HTTP_409, f"gate {label} is {gate['state']}: it does not wait for the user")
    if has_planner:
        await bus.publish(MessageEnvelope.create(
            source=source, target=planner_address(task_id), message_type=MessageType.GATE_MESSAGE,
            payload={"task_id": task_id, "gate": label}))
    from . import mobile_push
    dismiss_id = str(gate.get("gate_id") or gate["step_id"])
    mobile_push.schedule_dismiss(
        dismiss_id,
        event_kind="gate_opened",
        collapse_id=mobile_push.collapse_id_for_event(
            "gate_opened", dismiss_id, task_id=task_id, step_key=label
        ),
    )
    return {"task_id": task_id, "gate": gate_view(gate, await task_gate_chat(task)), "message": _message_view(added),
            "delivered": "queued" if has_planner else "kept"}


async def task_name(task_id: str) -> str:
    """What the user's receipts call the task (``db.tasks.task_name``); its id when it cannot be read."""
    try:
        task = await db_tasks.get_task(task_id)
    except Exception:
        logger.warning("could not read the name of task %s", task_id, exc_info=True)
        return task_id
    return str(task["name"]) if task and task.get("name") else task_id


def receipt(name: str, label: str, *, end: bool, kept: bool = False) -> str:
    """What code tells the user after their answer (or end) went into a gate; ``kept``: the task is not running,
    so nothing reached the Planner yet and the receipt must not say it did."""
    if kept:
        what = "结束的请求" if end else "回答"
        return f"任务已停止，你对 {name} {label} 的{what}已保存，任务继续后交给规划者。"
    return f"已请规划者按现在的结论结束 {name} 的 {label}" if end else f"已交给 {name} 的 {label}"


def _hours(since: datetime | None) -> int:
    if since is None:
        return 0
    return int((datetime.now(timezone.utc) - since).total_seconds() // 3600)


class GateReminders:
    """Every ``interval`` seconds, note each gate whose next backoff point since it opened has passed: one reminder
    in its discussion and a line in its task's activity, at one, two and four times the project's
    ``gate_reminder_hours``, then no more (the gate stays in Needs you and the morning brief until answered)."""

    def __init__(self, *, interval: float = REMINDER_CHECK_SEC) -> None:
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
                logger.exception("the gate reminders failed; trying again later")
            await asyncio.sleep(self._interval)

    async def run_once(self) -> int:
        """Note every reminder due now; how many were actually recorded."""
        due = await db_user_gates.due_reminders()
        recorded_count = 0
        for gate in due:
            waited = _hours(gate.get("opened_at"))
            text = f"Still waiting for you ({waited} h): {gate['topic']}"
            recorded = await db_user_gates.record_reminder(
                gate["step_id"],
                gate["task_id"],
                text,
                expected_reminders=int(gate.get("reminders") or 0),
            )
            if not recorded:
                continue
            recorded_count += 1
            await db_activity.insert_activity(task_id=gate["task_id"], worker="planner", kind="phase", category=db_activity.ActivityCategory.PROGRESS,
                                              summary=f"Gate {gate['step_key']} still waits for the user "
                                                      f"(waited {waited} h); reminder noted"[:500])
        return recorded_count
