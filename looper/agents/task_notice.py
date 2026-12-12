"""Telling the chat a task came from that the task ended (or that its Planner changed a concurrency limit,
``ops.planner``).

Telegram and Lark can send a message unprompted (``ChannelAdapter.notify``),
so a task asked for in one of them is told of its end there, once: when it
completes or fails, the TaskRouter adds a ``Notice`` to the final status it
passes to the Manager, for the ``NotifyTarget`` the task recorded when the
Manager created it (``tasks.chat_id``, ``chat_kind``, ``chat_mention`` and
``chat_group``): a Telegram chat, a Lark user (a direct message), or a Lark
group with the requester to @-mention. The Manager sends the notice to the
channel instead of the final summary, on the same path as the task's progress,
so it is the task's last message in that chat. A group chat (``group``) gets
only the notice: its members asked a question, and the task's breakdown,
progress and phase reports are the operator's (the dashboard shows them). A
task without a notice (the web chat, or one that recorded no chat) gets its
final status from the Manager as before; the dashboard shows the task.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any
from urllib.parse import urlsplit

from ..db import tasks as db_tasks
from .acceptance_result import ResultEvidence
from .delivery_state import DeliveryRecord, DeliveryState, TRIGGER_CHARS, body_digest, fact_line
from .links import is_public, task_link
from .message import builtin_channel_id, is_lark, parse_channel_id
from .result_file_delivery import ResultFileSpec

NAME_CHARS = 40
LEAD_CHARS = 300
# A stored step summary longer than this is not sent inline with the end notice; the notice states its length.
LONG_RESULT_CHARS = 4000
# Reading that summary must not hold the completion. Past this, the notice is the one with no stored result.
LONG_RESULT_READ_SECONDS = 2
LONG_RESULT_TURN_SECONDS = 5
PLANNER_NOTE_LEAD = "规划者的说明："
# A group notice is sent in messages of at most this many characters (Telegram's own limit is 4,096).
GROUP_MESSAGE_CHARS = 4000

logger = logging.getLogger(__name__)
# The start of the second section of a Markdown summary: a heading line after the first line.
_NEXT_SECTION = re.compile(r"\n(?=#{1,6} )")


class NotifyChannel(str, Enum):
    """A channel whose adapter implements ``ChannelAdapter.notify``, and so is told when a task asked for in it
    ends."""

    TELEGRAM = "telegram"
    LARK = "lark"
    LARK_BOT = "lark_bot"

    @property
    def is_lark(self) -> bool:
        return is_lark(self.value)


class TargetKind(str, Enum):
    """What a notice or channel post is sent to."""

    USER = "user"  # a person, by the id the channel sends to (a Lark open_id): a direct message
    CHAT = "chat"  # a chat, by its id: a Telegram chat, a Lark group (oc_...)
    WEB_SESSION = "web_session"  # a dashboard chat session, by its thread id


@dataclass(frozen=True)
class NotifyTarget:
    """Who is told of a task's end: a user or a chat, and in a Lark group the requester the notice @-mentions."""

    kind: TargetKind
    id: str
    mention: str | None = None  # an open_id
    group: bool = False  # the chat is a group chat (people besides the requester read it)

    def columns(self) -> dict[str, str | bool | None]:
        """The target as the tasks table keeps it."""
        return {"chat_id": self.id, "chat_kind": self.kind.value, "chat_mention": self.mention,
                "chat_group": self.group}

    @classmethod
    def from_columns(cls, row: Mapping[str, Any]) -> NotifyTarget | None:
        """The target a task recorded; None for none (or a malformed one)."""
        return cls._read(row.get("chat_kind"), row.get("chat_id"), row.get("chat_mention"), row.get("chat_group"))

    @classmethod
    def _read(cls, kind: Any, chat: Any, mention: Any, group: Any = False) -> NotifyTarget | None:
        try:
            kind = TargetKind(kind)
        except ValueError:
            return None
        if not (isinstance(chat, str) and chat):
            return None
        return cls(kind, chat, mention if isinstance(mention, str) and mention else None, group is True)


@dataclass(frozen=True)
class Notice:
    """A task's end for the chat it came from: the channel, who to tell there, and the Markdown text."""

    channel: NotifyChannel
    target: NotifyTarget
    text: str
    channel_id: str  # the bot's explicit channel id
    result_file: ResultFileSpec | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.channel, NotifyChannel):
            raise ValueError("notice channel must be a NotifyChannel")
        if not isinstance(self.channel_id, str) or not self.channel_id:
            raise ValueError("notice channel_id must be a nonempty string")
        parsed = parse_channel_id(self.channel_id)
        if parsed is None or parsed.channel_type != self.channel.value:
            raise ValueError(f"channel id {self.channel_id!r} is not a {self.channel.value} bot")
        if self.result_file is not None and not isinstance(self.result_file, ResultFileSpec):
            raise ValueError("notice result_file must be a ResultFileSpec or None")

    def payload(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "channel": self.channel.value, "channel_id": self.channel_id, "chat": self.target.id,
            "kind": self.target.kind.value, "mention": self.target.mention, "group": self.target.group,
            "text": self.text,
        }
        if self.result_file is not None:
            data["result_file"] = self.result_file.to_payload()
        return data

    @classmethod
    def from_payload(cls, raw: Any) -> Notice | None:
        """The notice a message carries, or None for none or a malformed one."""
        if not isinstance(raw, Mapping):
            return None
        try:
            channel = NotifyChannel(raw.get("channel"))
        except ValueError:
            return None
        target, text = NotifyTarget._read(raw.get("kind"), raw.get("chat"), raw.get("mention"), raw.get("group")), raw.get("text")
        if target is None or not (isinstance(text, str) and text):
            return None
        channel_id = raw.get("channel_id", builtin_channel_id(channel.value))
        parsed = parse_channel_id(channel_id) if isinstance(channel_id, str) else None
        if parsed is None or parsed.channel_type != channel.value:
            return None
        result_file = ResultFileSpec.from_payload(raw.get("result_file")) if raw.get("result_file") is not None else None
        return cls(channel, target, text, channel_id=channel_id, result_file=result_file)


def notify_channel(origin_channel_id: str | None) -> NotifyChannel | None:
    """The channel a task's ``origin_channel_id`` names, when it is one that is told of the task's end."""
    parsed = parse_channel_id(origin_channel_id)
    return NotifyChannel(parsed.channel_type) if parsed is not None else None


def notify_target(origin_channel_id: str | None, *, sender: str | None, chat: str | None,
                  group: bool) -> NotifyTarget | None:
    """Who is told of the end of a task asked for by ``sender`` in ``chat`` (a group chat when ``group``): in
    Telegram the chat; in Lark the sender in a direct message, else the group, @-mentioning the sender. None for a
    channel that cannot be told."""
    match notify_channel(origin_channel_id):
        case channel if channel is not None and channel.is_lark and group:
            return NotifyTarget(TargetKind.CHAT, chat, mention=sender or None, group=True) if chat else None
        case channel if channel is not None and channel.is_lark:
            return NotifyTarget(TargetKind.USER, sender) if sender else None
        case NotifyChannel.TELEGRAM:
            return NotifyTarget(TargetKind.CHAT, chat, group=group) if chat else None
    return None


def ends_task(status: str | None) -> bool:
    """Whether a Planner's status is its task's end: completed, or failed (``db.tasks.PLANNER_END_STATUSES``)."""
    return isinstance(status, str) and status in db_tasks.PLANNER_END_STATUSES


def _full(count, record, link, task_id, english):
    if english:
        return f"The result contains {count} characters. The full body was delivered."
    return f"结果共 {count} 个字符，正文已完整送达。"


def _partial(count, record, link, task_id, english):
    sent = f"{record.parts_sent}/{record.parts_total}"
    if english:
        page = f"the task page: {link}" if link else f"the Looper task page ({task_id})."
        return f"The result contains {count} characters. Part {sent} was delivered. The rest is on {page}"
    page = f"任务页：{link}" if link else f" Looper 任务页（{task_id}）。"
    return f"结果共 {count} 个字符，正文已送达第 {sent} 部分，其余见{page}"


def _failed(count, record, link, task_id, english):
    if english:
        page = f"the task page: {link}" if link else f"the Looper task page ({task_id})."
        return f"The result contains {count} characters. The body could not be delivered. Read it on {page}"
    page = f"任务页：{link}" if link else f" Looper 任务页（{task_id}）。"
    return f"结果共 {count} 个字符，正文未能送达，全文见{page}"


def _unattempted(count, record, link, task_id, english):
    if link:
        return f"结果共 {count} 个字符，没有随这条消息发送，完整文本在任务页：{link}"
    return f"结果共 {count} 个字符，没有随这条消息发送，完整文本在 Looper 任务页（{task_id}）。"


_DELIVERY_SENTENCES = {
    DeliveryState.DELIVERED_FULL: _full,
    DeliveryState.DELIVERED_PARTIAL: _partial,
    DeliveryState.DELIVERY_FAILED: _failed,
    DeliveryState.NOT_APPLICABLE: _unattempted,
}
if missing := set(DeliveryState).difference(_DELIVERY_SENTENCES):
    raise RuntimeError(f"Missing long-result notice sentences for delivery states: {sorted(missing)}")


def long_result_fact(count: int, *, link: str | None, task_id: str,
                     record: DeliveryRecord | None = None, english: bool = False) -> str:
    """Choose the long-result line from the delivery outcome and the stored length."""
    state = record.state if record is not None else DeliveryState.NOT_APPLICABLE
    return _DELIVERY_SENTENCES[state](count, record, link, task_id, english)


def with_long_result_fact(text: str, stored: str | None, *, link: str | None, task_id: str,
                          record: DeliveryRecord | None = None, lead: str | None = PLANNER_NOTE_LEAD) -> str:
    if not isinstance(stored, str) or len(stored) <= TRIGGER_CHARS:
        return text
    lines = text.split("\n")
    if (
        record is not None
        and record.state is DeliveryState.DELIVERED_FULL
        and (receipt := fact_line(record))
        and receipt in lines
    ):
        return text
    if record is not None and (previous := fact_line(record)):
        lines = [line for line in lines if line != previous]
    inserted = [long_result_fact(len(stored), link=link, task_id=task_id, record=record)]
    if lead is not None:
        inserted.append(lead)
    position = next((i + 1 for i, line in enumerate(lines) if line == "## Delivered"), 1)
    lines[position:position] = inserted
    return "\n".join(lines)


def chat_fact_link(base: str, task_id: str, channel: NotifyChannel, *, group: bool) -> str | None:
    """The address a chat fact line may carry: ``task_link_line`` only when ``base`` is absolute ``http`` or ``https``.

    A group chat still gets an address only from a public dashboard base. Any other base yields None, and the fact
    line names the task page with the task id instead of an address a chat client cannot open.
    """
    if not isinstance(base, str) or not (base.startswith("http://") or base.startswith("https://")):
        return None
    return task_link_line(base, task_id, channel, group=group)


def web_fact_link(base: str, task_id: str) -> str:
    """The task page a web fact line names. A site-relative address is usable there."""
    return task_link(base, task_id)


async def annotate_long_result_with_stored(
    text: str,
    task_id: str,
    *,
    link: str | None,
    expected_run_no: int | None = None,
    lead: str | None = PLANNER_NOTE_LEAD,
) -> tuple[str, str | None]:
    """Read the run, stored body and delivery together; return ``(annotated_text, stored_step_summary)``."""
    from ..db.connection import PoolNotInitializedError
    from ..db.task_delivery import load_delivery_inputs

    if not task_id:
        return text, None
    try:
        async with asyncio.timeout(LONG_RESULT_READ_SECONDS):
            row = await load_delivery_inputs(task_id)
    except (PoolNotInitializedError, TimeoutError):
        return text, None
    except Exception:
        logger.warning("task %s: cannot read long-result facts", task_id, exc_info=True)
        return text, None
    if row is None or (expected_run_no is not None and row["run_no"] != expected_run_no):
        return text, None
    body = row["summary"]
    stored = body if isinstance(body, str) else None
    if stored is None or len(stored) <= TRIGGER_CHARS:
        return text, stored
    record = DeliveryRecord.from_json(row["delivery"])
    if record is not None and (record.run_no, record.body_sha256) != (row["run_no"], body_digest(stored)):
        record = None
    return with_long_result_fact(text, stored, link=link, task_id=task_id, record=record, lead=lead), stored


async def annotate_long_result(text: str, task_id: str, *, link: str | None, expected_run_no: int | None = None,
                               lead: str | None = PLANNER_NOTE_LEAD) -> str:
    """Read the run, stored body and delivery together before rendering its fact."""
    annotated, _ = await annotate_long_result_with_stored(
        text, task_id, link=link, expected_run_no=expected_run_no, lead=lead)
    return annotated


def web_end_text(status: str, title: str, summary: str, delivery_summary: str = "") -> str:
    """What a web chat session is told when its task ended: the summary (clipped to 2,000 characters around a
    marker that keeps its tail, the delivery summary appended once after it), or that the task was cancelled."""
    if delivery_summary:
        # The persisted result includes the appendix; append it once, outside the chat's result clip.
        summary = summary.removesuffix("\n\n" + delivery_summary)
    if len(summary) > 2000:
        # Reserve marker space inside the existing budget, retaining the report's tail.
        tail = summary[-600:]
        marker = f'\n… ({len(summary)} characters omitted; full result on the task page)\n'
        head_size = 2000 - len(tail) - len(marker)
        omitted = len(summary) - head_size - len(tail)
        marker = f'\n… ({omitted} characters omitted; full result on the task page)\n'
        summary = summary[:head_size] + marker + tail
    if delivery_summary:
        summary += "\n\n" + delivery_summary
    if status == "completed":
        return f"任务「{title}」已完成：{summary}"
    if status == "failed":
        return f"任务「{title}」失败：{summary}"
    return f"任务「{title}」已取消。"


def lead(summary: str | None) -> str:
    """The start of a summary or closing note for a chat: its first section (up to the next heading: what was
    delivered, or why the task ended), its line breaks kept, at most ``LEAD_CHARS`` characters."""
    text = _NEXT_SECTION.split((summary or "").strip(), maxsplit=1)[0].rstrip()
    return text if len(text) <= LEAD_CHARS else f"{text[:LEAD_CHARS].rstrip()}…"


def notice_text(task_id: str, name: str, status: str, summary: str | None, *, channel: NotifyChannel,
                dashboard_url: str = "", extra: str | None = None, delivery_summary: str | None = None,
                group: bool = False, evidence: ResultEvidence | None = None) -> str:
    """What ended and how, its summary (or closing note), ``extra`` (where a worktree task's work is), and the
    link to the task, as Markdown for ``channel``. ``name`` is what the user asked for, else the requirement; the
    task id when both are empty. Group chats and direct chats at or below ``LONG_RESULT_CHARS`` carry the whole
    summary; longer direct summaries clip to ``lead(summary)``. Links are omitted for loopback addresses and for
    non-public dashboards in group chats (``task_link_line``)."""
    flat = " ".join(name.split())
    shown = (flat if len(flat) <= NAME_CHARS else f"{flat[:NAME_CHARS]}…") or task_id
    head = "✅ 任务完成" if db_tasks.task_group(status) is db_tasks.TaskGroup.COMPLETED else "❌ 任务失败"
    lines = [f"{head} · {shown}"]
    whole = (summary or "").strip()
    if evidence is not None:
        whole = whole.replace("\n\n" + evidence.section, "")
    if delivery_summary:
        whole = whole.removesuffix(delivery_summary).rstrip()
    if group or len(whole) <= LONG_RESULT_CHARS:
        text = whole
    else:
        text = lead(summary)
    if text:
        lines.append(text)
    if delivery_summary:
        lines.append(delivery_summary)
    if evidence is not None and (count_line := evidence.counts.line()):
        lines.append(count_line)
    if extra:
        lines.append(extra)
    if link := task_link_line(dashboard_url, task_id, channel, group=group):
        lines.append(link)
    return "\n".join(lines)


def _is_loopback(base: str) -> bool:
    """Whether ``base`` points at a loopback or local-only address a remote/mobile chat client cannot open."""
    if not isinstance(base, str) or not base:
        return False
    try:
        host = (urlsplit(base).hostname or "").strip().rstrip(".").lower()
    except ValueError:
        return False
    if not host:
        return False
    if host in {"localhost", "0.0.0.0", "::"} or host.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or (isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None and ip.ipv4_mapped.is_loopback)


def task_link_line(base: str, task_id: str, channel: NotifyChannel, *, group: bool) -> str | None:
    """The line linking ``task_id``'s page in a message to ``channel``; None in a group chat when ``base`` is not a
    public address, or in any remote chat when ``base`` is a loopback address."""
    if group and not is_public(base):
        return None
    if _is_loopback(base):
        return None
    return link_line(task_link(base, task_id), channel)


_OPEN_FENCE_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})(.*)$")


def _open_fence(line: str) -> tuple[str, str, int] | None:
    """If ``line`` opens a fenced code block, return ``(open_line, char, length)``."""
    match = _OPEN_FENCE_RE.match(line)
    if not match:
        return None
    marker, info = match.group(1), match.group(2)
    if marker[0] == "`" and "`" in info:
        return None
    return line.strip(), marker[0], len(marker)


def _closes_fence(line: str, char: str, length: int) -> bool:
    """Whether ``line`` is a valid closing fence for ``(char, length)``."""
    match = _OPEN_FENCE_RE.match(line)
    if not match:
        return False
    marker, rest = match.group(1), match.group(2)
    return marker[0] == char and len(marker) >= length and rest.strip() == ""


def split_message(text: str, limit: int = GROUP_MESSAGE_CHARS) -> list[str]:
    """``text`` as messages of at most ``limit`` characters, in order, cut between lines (a single line longer than
    ``limit`` is cut where it must be). A cut inside a code fence closes the fence with its matching delimiter and
    reopens it in the next message, so each renders on its own without exceeding ``limit``."""
    if len(text) <= limit:
        return [text]
    parts: list[str] = []
    current: list[str] = []
    size = 0
    fence: tuple[str, str, int] | None = None  # (open_line, char, length)
    fence_has_body = False

    def closing_of(active: tuple[str, str, int]) -> str:
        return active[1] * active[2]

    def reopen_line(active: tuple[str, str, int]) -> str:
        open_line, char, length = active
        closing = char * length
        if len(open_line) + 1 + 1 + 1 + len(closing) <= limit:
            return open_line
        if len(closing) + 1 + 1 + 1 + len(closing) <= limit:
            return closing
        return ""

    def flush() -> None:
        nonlocal current, size, fence_has_body
        if not current:
            return
        if fence is not None:
            reopened = reopen_line(fence)
            if not fence_has_body:
                if len(current) == 1:
                    return
                # Drop the empty opening fence from the end of this part and start the next part with it.
                opening = current.pop()
                parts.append("\n".join(current))
                current, size = [opening], len(opening)
                return
            current.append(closing_of(fence))
            parts.append("\n".join(current))
            current, size = ([reopened], len(reopened)) if reopened else ([], 0)
            fence_has_body = False
            return
        parts.append("\n".join(current))
        current, size = [], 0

    for line in text.split("\n"):
        if fence is None:
            opened = _open_fence(line)
            if opened is not None:
                closing = closing_of(opened)
                if current and size + 1 + len(line) + 1 + 1 + 1 + len(closing) > limit:
                    flush()
                if len(line) + 1 + 1 + 1 + len(closing) <= limit:
                    size += len(line) + (1 if current else 0)
                    current.append(line)
                    fence = opened
                    fence_has_body = False
                    continue
            remaining = line
            while True:
                if current and size + 1 + len(remaining) > limit:
                    flush()
                if len(remaining) <= limit:
                    size += len(remaining) + (1 if current else 0)
                    current.append(remaining)
                    break
                piece, remaining = remaining[:limit], remaining[limit:]
                size += len(piece) + (1 if current else 0)
                current.append(piece)
                flush()
            continue

        _open_line, char, length = fence
        closing = closing_of(fence)
        if _closes_fence(line, char, length):
            if current and size + 1 + len(line) > limit:
                if fence_has_body:
                    current.append(closing)
                    parts.append("\n".join(current))
                elif len(current) > 1:
                    current.pop()
                    parts.append("\n".join(current))
                current, size = [], 0
            else:
                size += len(line) + (1 if current else 0)
                current.append(line)
            fence = None
            fence_has_body = False
            continue

        max_body = limit - (1 + len(closing))
        reopened = reopen_line(fence)
        piece_limit = max(1, max_body - (len(reopened) + 1 if reopened else 0))
        remaining = line
        while True:
            if not remaining:
                if current and size + 1 > max_body:
                    flush()
                size += 1 if current else 0
                current.append("")
                fence_has_body = True
                break
            avail = (max_body - size - 1) if current else max_body
            if len(remaining) <= avail:
                size += len(remaining) + (1 if current else 0)
                current.append(remaining)
                fence_has_body = True
                break
            if current and len(remaining) <= piece_limit and (fence_has_body or len(current) > 1):
                flush()
                continue
            take = avail if avail > 0 else 0
            if take == 0:
                flush()
                avail = (max_body - size - 1) if current else max_body
                take = max(1, min(len(remaining), avail))
            piece, remaining = remaining[:take], remaining[take:]
            size += len(piece) + (1 if current else 0)
            current.append(piece)
            fence_has_body = True
            if remaining:
                flush()

    if current:
        if fence is not None:
            if fence_has_body:
                current.append(closing_of(fence))
                parts.append("\n".join(current))
            elif len(current) > 1:
                current.pop()
                parts.append("\n".join(current))
        else:
            parts.append("\n".join(current))
    return parts


def link_line(link: str, channel: NotifyChannel) -> str:
    """``link`` as a line of a message to ``channel``: Lark's Markdown links only a link written as one; a Telegram
    client links a bare URL."""
    return f"[{link}]({link})" if channel.is_lark else link
