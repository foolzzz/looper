"""One status message per user message in a chat channel (Lark, Telegram), edited in place.

The Manager reports what it is doing as it answers (``STATUS_UPDATE`` with
``phase``: thinking, or a tool it runs). The web chat shows that as a passing
line; a chat channel used to send each as a message of its own, so one answer
came after a stream of small messages. Instead, the first phase of a message
sends one status message (「⏳ 处理中：思考中 · 0s」), and later phases edit it:
only when the text changed, with a growing gap after the first 30 seconds (a
phase that arrives sooner is shown by one trailing edit), and at most
``MAX_PROGRESS_EDITS`` times; the last says it is still running, with the
elapsed minutes, and is left until the answer. On Lark, a short single-bubble
answer with no intervening chat activity may replace the status message in
place; otherwise (and always on Telegram) the answer goes as a new message so
the user is notified, and the status message is edited a last time:
「✅ 完成 · 用时 Ns · 工具 N 次」, or 「❌ 出错：…」 when the turn failed.
A failed send or edit is logged once and the line is left alone: it never turns
into more messages. A reply the Manager sends on
its own (``autonomous``) has no status message, and a phase that comes after
its message's answer is ignored. What is tracked is bounded.

Only phases go to the status line (``status_kind``). A status that is
neither a phase nor streamed text is the Manager's task progress (「任务已分解为
N 个步骤，开始执行...」, the Planner's progress and its summary): the channel
sends it as a message of its own and leaves the status line alone. Streamed
text and a status without text are not shown.

Before any of that, the channel acknowledges a message it hands to the
Manager with a reaction (``Reactions``: Lark's 「Get」, Telegram's 👀). The
call runs in the background, so it never holds the message up; a failed one
is not retried and never becomes a chat message, and only the first failure
of a run is logged.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .. import chat_settings, turn_metrics
from ..supervisor import cancel_tasks
from enum import Enum
from typing import Any

logger = logging.getLogger(__name__)

EDIT_INTERVAL_SECONDS = 3.0
# Keep ten 3 s edits, then grow by 1.8: 30 * 1.8**8 = 3306 s (~55 min) for 18 edits.
PROGRESS_WARMUP_SECONDS = 30.0
PROGRESS_ELAPSED_RATIO = 0.8
# Feishu edits one message at most 20 times (open.feishu.cn, 编辑消息): 18 progress edits, the closing edit, one spare.
MAX_PROGRESS_EDITS = 18
OPEN_MAX = 200  # status messages being edited
FINISHED_MAX = 1000  # messages answered, whose late phases are ignored
REASON_MAX_CHARS = 80

REACTIONS_PENDING_MAX = 100  # reaction calls still running

# (chat, text) -> the status message's id, or None when it could not be sent.
SendStatus = Callable[[str, str], Awaitable[str | None]]
# (chat, message id, text); raises when the edit fails.
EditStatus = Callable[[str, str, str], Awaitable[None]]
# (chat, message id); raises when the reaction could not be added.
React = Callable[[str, str], Awaitable[None]]

# Claude Code's tools, as a status line names what they do.
_TOOL_WORDS = {
    "Bash": "运行命令", "BashOutput": "查看命令输出", "KillShell": "结束命令",
    "Read": "读文件", "Write": "写文件", "Edit": "改文件", "MultiEdit": "改文件", "NotebookEdit": "改文件",
    "Grep": "搜索", "Glob": "找文件", "LS": "列目录",
    "WebFetch": "查网页", "WebSearch": "搜索网页",
    "Task": "派子任务", "Agent": "派子任务", "TodoWrite": "记待办", "Skill": "使用技能",
}


class StatusKind(Enum):
    """What a chat channel does with a ``STATUS_UPDATE``."""

    PHASE = "phase"  # shown on its message's status line
    PROGRESS = "progress"  # the Manager's task progress: sent as a message of its own
    THINKING = "thinking"  # streamed reasoning/thinking chunk
    TOOL_START = "tool_start"  # immediate tool-call start before tool completion
    IGNORED = "ignored"  # streamed text, merged acks, or no text


_UNSET: Any = object()


def status_kind(payload: Mapping[str, Any]) -> StatusKind:
    if payload.get("merged_ack") is True:
        return StatusKind.IGNORED
    if payload.get("delta"):
        return StatusKind.IGNORED
    if payload.get("kind") == "thinking_delta" or (
        isinstance(payload.get("thinking_delta"), str) and bool(payload["thinking_delta"])
    ):
        return StatusKind.THINKING
    if payload.get("kind") == "tool_start" or isinstance(payload.get("tool_start"), Mapping):
        return StatusKind.TOOL_START
    if payload.get("phase"):
        return StatusKind.PHASE
    return StatusKind.PROGRESS if str(payload.get("text") or "").strip() else StatusKind.IGNORED


def phase_label(payload: Mapping[str, Any]) -> tuple[str, bool] | None:
    """A phase/tool_start/thinking status's short label and whether it is a tool run; None otherwise."""
    kind = status_kind(payload)
    if kind is StatusKind.PHASE:
        if payload.get("activity") == "tool":
            tool = str(payload.get("tool") or "tool")
            word = _TOOL_WORDS.get(tool) or ("调用工具" if tool.startswith("mcp__") else "使用工具")
            return f"{word} ({tool})", True
        if payload.get("activity") == "thinking":
            return "思考中", False
        text = " ".join(str(payload.get("text") or "").split())
        return (text[:40] or "处理中"), False
    if kind is StatusKind.TOOL_START:
        info = payload.get("tool_start")
        if isinstance(info, Mapping):
            tool = str(info.get("name") or info.get("tool") or payload.get("name") or payload.get("tool") or "tool")
            raw_label = str(info.get("label") or payload.get("label") or "").strip()
        else:
            tool = str(payload.get("name") or payload.get("tool") or "tool")
            raw_label = str(payload.get("label") or payload.get("text") or "").strip()
        word = _TOOL_WORDS.get(tool)
        if word:
            return f"🔧 {word} ({tool})", True
        compact_label = " ".join(raw_label.split())
        if compact_label and compact_label != tool and not compact_label.startswith("正在使用工具"):
            return f"🔧 {compact_label[:36]}", True
        return f"🔧 {tool[:36]}", True
    if kind is StatusKind.THINKING:
        raw = payload.get("thinking_delta")
        if not isinstance(raw, str) or not raw.strip():
            raw = str(payload.get("text") or payload.get("delta") or "")
        compact = " ".join(raw.split())
        if not compact:
            return "思考中", False
        if len(compact) > 36:
            compact = "…" + compact[-35:]
        return f"思考中：{compact}", False
    return None


@dataclass
class _Line:
    chat: str
    started: float
    opened_at: float
    label: str
    tools: int
    message_id: str | None = None
    shown: str = ""
    edits: int = 0
    last_edit: float = 0.0
    broken: bool = False  # a send or an edit failed: the line is left alone
    done: bool = False
    has_progress: bool = False  # standalone task progress messages appeared after the status message
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    closed: asyncio.Event = field(default_factory=asyncio.Event)
    trailing: asyncio.Task[None] | None = None


class StatusLines:
    """The status messages of one channel, by correlation id (one per user message)."""

    def __init__(
        self,
        *,
        channel: str,
        send: SendStatus,
        edit: EditStatus,
        clock: Callable[[], float] = time.monotonic,
        interval: float = EDIT_INTERVAL_SECONDS,
        min_edit_interval: float | None = None,
        max_edits: int | None = _UNSET,
    ) -> None:
        self._channel = channel
        self._send = send
        self._edit = edit
        self._clock = clock
        self._interval = interval if min_edit_interval is None else min_edit_interval
        self._max_edits: int | None = MAX_PROGRESS_EDITS if max_edits is _UNSET else max_edits
        self._open: OrderedDict[str, _Line] = OrderedDict()
        self._finished: OrderedDict[str, None] = OrderedDict()

    def _text(self, line: _Line) -> str:
        if (
            self._max_edits is not None
            and line.message_id is not None
            and line.edits == self._max_edits - 1
        ):
            return f"⏳ 仍在处理（已用时 {int((self._clock() - line.started) // 60)} 分钟）"
        return f"⏳ 处理中：{line.label} · {int(self._clock() - line.started)}s"

    async def update(self, correlation_id: str, chat: str, payload: Mapping[str, Any]) -> None:
        """A status for the message ``correlation_id``: send its status message, or edit it when one is due."""
        phase = phase_label(payload)
        if phase is None or correlation_id in self._finished:
            return
        label, tool = phase
        line = self._open.get(correlation_id)
        if line is None:
            now = self._clock()
            line = _Line(chat=chat, started=now, opened_at=now, label=label, tools=int(tool))
            self._open[correlation_id] = line
            while len(self._open) > OPEN_MAX:
                _, dropped = self._open.popitem(last=False)
                self._close(dropped)
            async with line.lock:
                line.shown = self._text(line)
                line.last_edit = self._clock()
                try:
                    line.message_id = await self._send(chat, line.shown)
                except Exception as exc:
                    line.message_id = None
                    logger.warning("%s: could not send the status message: %s", self._channel, exc)
                if line.message_id is None:
                    line.broken = True
            return
        line.label = label
        line.tools += int(tool)
        await self._progress(line)

    async def _progress(self, line: _Line) -> None:
        """Edit the line now if one is allowed and due; else leave one trailing edit for when it is."""
        async with line.lock:
            if line.broken or line.done or (self._max_edits is not None and line.edits >= self._max_edits):
                return
            elapsed = line.last_edit - line.started
            gap = (
                self._interval
                if self._max_edits is None
                else (
                    max(self._interval, PROGRESS_ELAPSED_RATIO * elapsed)
                    if elapsed >= PROGRESS_WARMUP_SECONDS
                    else self._interval
                )
            )
            wait = gap - (self._clock() - line.last_edit)
            if wait > 0:
                if line.trailing is None or line.trailing.done():
                    line.trailing = asyncio.ensure_future(self._trail(line, wait))
                return
            await self._apply(line, self._text(line), progress=True)

    async def _trail(self, line: _Line, wait: float) -> None:
        try:
            await asyncio.wait_for(line.closed.wait(), timeout=wait)
            return  # answered meanwhile: the closing edit shows the end
        except asyncio.TimeoutError:
            pass
        line.trailing = None
        await self._progress(line)

    async def _apply(self, line: _Line, text: str, *, progress: bool) -> None:
        if line.message_id is None or text == line.shown:
            return
        try:
            await self._edit(line.chat, line.message_id, text)
        except Exception as exc:
            line.broken = True
            logger.warning("%s: could not edit the status message; it is left as it is: %s", self._channel, exc)
            return
        line.shown = text
        if progress:
            line.edits += 1
            line.last_edit = self._clock()

    def note_progress(self, correlation_id: str) -> None:
        """Record that a standalone progress message was sent after this turn's status message."""
        line = self._open.get(correlation_id)
        if line is not None:
            line.has_progress = True

    def opened_at(self, correlation_id: str) -> float | None:
        """Monotonic timestamp when ``correlation_id``'s open status message was opened, or None."""
        line = self._open.get(correlation_id)
        if line is None or line.broken or line.message_id is None:
            return None
        return line.opened_at

    def replaceable(self, correlation_id: str, *, max_elapsed: float | None = None) -> bool:
        """Whether this turn has an open, editable status message that can be replaced in place."""
        line = self._open.get(correlation_id)
        if (
            line is None
            or line.broken
            or line.done
            or line.has_progress
            or line.message_id is None
        ):
            return False
        if max_elapsed is not None and (self._clock() - line.opened_at) >= max_elapsed:
            return False
        return True

    def _retire(self, correlation_id: str) -> None:
        self._open.pop(correlation_id, None)
        self._finished[correlation_id] = None
        while len(self._finished) > FINISHED_MAX:
            self._finished.popitem(last=False)

    async def replace(
        self,
        correlation_id: str,
        replace_fn: Callable[[str], Awaitable[None]],
        *,
        max_elapsed: float | None = None,
        mark_broken: Callable[[Exception], bool] | None = None,
    ) -> bool:
        """Replace an open status message in place with the final answer; returns True on success.

        Stops any pending trailing progress edit before running ``replace_fn(message_id)`` under
        ``line.lock`` so a late edit cannot overwrite the final answer. On failure, returns False so
        the caller can cleanly fall back to sending a new message.
        """
        if not self.replaceable(correlation_id, max_elapsed=max_elapsed):
            return False
        line = self._open.get(correlation_id)
        if line is None:
            return False
        self._close(line)
        if line.trailing is not None:
            await asyncio.gather(line.trailing, return_exceptions=True)
        async with line.lock:
            if (
                line.broken
                or line.message_id is None
                or (max_elapsed is not None and (self._clock() - line.opened_at) >= max_elapsed)
            ):
                return False
            try:
                await replace_fn(line.message_id)
            except Exception as exc:
                if mark_broken is not None and mark_broken(exc):
                    line.broken = True
                logger.warning(
                    "%s: could not replace status message %s in place; falling back to new message: %s",
                    self._channel, line.message_id, exc,
                )
                return False
            self._retire(correlation_id)
            return True

    async def dismiss(
        self,
        correlation_id: str,
        delete: Callable[[str, str], Awaitable[None]] | None = None,
    ) -> None:
        """Retire a turn's status line silently, retracting the open status message when possible."""
        self._finished[correlation_id] = None
        while len(self._finished) > FINISHED_MAX:
            self._finished.popitem(last=False)
        line = self._open.pop(correlation_id, None)
        if line is None:
            return
        self._close(line)
        if line.trailing is not None:
            await asyncio.gather(line.trailing, return_exceptions=True)
        async with line.lock:
            if line.broken or line.message_id is None:
                return
            if delete is not None:
                try:
                    await delete(line.chat, line.message_id)
                    line.broken = True
                    return
                except Exception as exc:
                    logger.warning(
                        "%s: could not retract status message %s; closing in place: %s",
                        self._channel, line.message_id, exc,
                    )
            elapsed = int(self._clock() - line.started)
            await self._apply(line, f"✅ 完成 · 用时 {elapsed}s · 工具 {line.tools} 次", progress=False)

    async def finish(self, correlation_id: str, *, error: str | None = None, stopped: bool = False,
                     send_failed: bool = False) -> None:
        """The message ``correlation_id`` was answered: close its status message (done, stopped, or the error)."""
        self._finished[correlation_id] = None
        while len(self._finished) > FINISHED_MAX:
            self._finished.popitem(last=False)
        line = self._open.pop(correlation_id, None)
        if line is None:
            return
        self._close(line)
        if line.trailing is not None:
            await asyncio.gather(line.trailing, return_exceptions=True)
        elapsed = int(self._clock() - line.started)
        text = ("❌ 发送失败" if send_failed else "已停止" if stopped else f"❌ 出错：{' '.join(error.split())[:REASON_MAX_CHARS]}" if error
                else f"✅ 完成 · 用时 {elapsed}s · 工具 {line.tools} 次")
        async with line.lock:
            if not line.broken:
                await self._apply(line, text, progress=False)

    @staticmethod
    def _close(line: _Line) -> None:
        line.done = True
        line.closed.set()

    async def stop(self) -> None:
        """Close tracked status lines and cancel any lingering trailing edit tasks."""
        trailing: list[asyncio.Task[None]] = []
        for line in self._open.values():
            self._close(line)
            if line.trailing is not None and not line.trailing.done():
                trailing.append(line.trailing)
        self._open.clear()
        self._finished.clear()
        await cancel_tasks(trailing)

    def tracked(self) -> int:
        return len(self._open)


class Reactions:
    """The reaction a channel adds to each message it hands to the Manager, as soon as it sees the message."""

    def __init__(self, *, channel: str, react: React) -> None:
        self._channel = channel
        self._react = react
        self._pending: set[asyncio.Task[None]] = set()
        self._failed = False  # a failure was logged in this run

    def add(self, chat: str, message_id: str) -> None:
        """React to the message in the background; this returns at once."""
        if not message_id or len(self._pending) >= REACTIONS_PENDING_MAX:
            if message_id and chat_settings.metrics_enabled():
                turn_metrics.ack(self._channel, message_id, None)
            return
        task = asyncio.ensure_future(self._call(chat, message_id))
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    async def _call(self, chat: str, message_id: str) -> None:
        try:
            await self._react(chat, message_id)
            if chat_settings.metrics_enabled():
                turn_metrics.ack(self._channel, message_id, datetime.now(timezone.utc))
        except Exception as exc:
            if chat_settings.metrics_enabled():
                turn_metrics.ack(self._channel, message_id, None)
            if self._failed:
                logger.debug("%s: could not react to message %s: %s", self._channel, message_id, exc)
                return
            self._failed = True
            logger.warning("%s: could not react to a message (later failures of this run are not logged): %s",
                           self._channel, exc)

    async def stop(self) -> None:
        """Cancel the calls still running; the next run logs its first failure again."""
        pending = list(self._pending)
        await cancel_tasks(pending)
        self._pending.clear()
        self._failed = False
