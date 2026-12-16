"""Single-card in-place throttled updates, >4,000-char card folding, and operator DM direct gate resolution for Lark."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from ...db import tasks as db_tasks
from ...db import user_gates as db_user_gates
from .. import card_actions
from ..bus import MessageBus
from ..gate_service import origin_chat, post_message
from ..message import manager_address
from ..operator_identity import is_operator_sender
from ..projects import RequestError
from ..supervisor import cancel_tasks
from .markdown_images import neutralize_images

logger = logging.getLogger(__name__)

# Minimum interval between consecutive in-place card PATCH updates during streaming progress.
DEFAULT_THROTTLE_INTERVAL_SEC = 1.5
# Lark interactive card markdown safety ceiling before folding overflow into a summary footer.
MAX_CARD_MARKDOWN_CHARS = 4000
# Maximum concurrent single-card reply sessions tracked per adapter.
MAX_TRACKED_CARDS = 200
# Timeout for loading active pending UserGates on operator DM shortcut.
_DM_GATE_QUERY_TIMEOUT_SEC = 2.0

_FENCE_OPEN_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})(.*)$")
_FENCE_CLOSE_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})[ \t]*$")

APPROVE_PHRASES: frozenset[str] = frozenset({"通过", "批准", "继续", "同意", "approve"})
REJECT_PHRASES: frozenset[str] = frozenset({"驳回", "拒绝", "取消", "reject"})


class GateDecision(StrEnum):
    """Unambiguous operator DM decision for a single pending UserGate."""

    APPROVE = "approve"
    REJECT = "reject"


@dataclass(frozen=True)
class SingleCardOutcome:
    """Result of finalizing a single-card reply."""

    success: bool
    message_id: str | None = None
    used_fallback: bool = False
    error: str | None = None


@dataclass(frozen=True)
class DMGateResolution:
    """Outcome of checking an operator DM message against active pending UserGates."""

    resolved: bool
    decision: GateDecision | None = None
    reply: str = ""
    task_id: str | None = None
    step_key: str | None = None
    pending_count: int = 0


def _scan_open_fence(text: str) -> tuple[str, int, bool] | None:
    """Return ``(fence_char, fence_len, opened_on_last_line)`` if ``text`` ends inside an unclosed code fence."""
    open_fence: tuple[str, int] | None = None
    opened_line_idx = -1
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        if open_fence is None:
            match = _FENCE_OPEN_RE.match(line)
            if match is None:
                continue
            marker, info = match.group(1), match.group(2)
            # CommonMark: backtick fence info strings cannot contain backticks (inline code spans).
            if marker[0] == "`" and "`" in info:
                continue
            open_fence = (marker[0], len(marker))
            opened_line_idx = idx
        else:
            close_match = _FENCE_CLOSE_RE.match(line)
            if close_match is not None:
                marker = close_match.group(1)
                if marker[0] == open_fence[0] and len(marker) >= open_fence[1]:
                    open_fence = None
                    opened_line_idx = -1
    if open_fence is None:
        return None
    return open_fence[0], open_fence[1], (opened_line_idx == len(lines) - 1)


def _format_fold_footer(total_chars: int, omitted_chars: int, *, hint: str | None = None) -> str:
    if hint:
        return f"\n\n---\n> 📄 {hint}（共 {total_chars:,} 字，已折叠省略 {omitted_chars:,} 字）"
    return f"\n\n---\n> 📄 内容较长（共 {total_chars:,} 字，已折叠省略 {omitted_chars:,} 字），请前往 Web 控制台查看完整内容。"


def fold_card_markdown(
    text: str,
    *,
    max_chars: int = MAX_CARD_MARKDOWN_CHARS,
    footer_hint: str | None = None,
) -> str:
    """Fold Lark card markdown exceeding ``max_chars`` into a valid preview + summary footer.

    Preserves balanced fenced code blocks (```` ``` ```` and ``~~~``) and guarantees ``len(result) <= max_chars``.
    """
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text

    total_chars = len(text)
    worst_footer = _format_fold_footer(total_chars, total_chars, hint=footer_hint)
    if len(worst_footer) >= max_chars:
        compact_footer = f"\n…（已省略 {total_chars} 字）"
        if len(compact_footer) >= max_chars:
            return text[: max(0, max_chars - 1)] + "…" if max_chars > 1 else text[:max_chars]
        worst_footer = compact_footer
        use_compact = True
    else:
        use_compact = False

    def make_footer(omitted: int) -> str:
        if use_compact:
            return f"\n…（已省略 {omitted} 字）"
        return _format_fold_footer(total_chars, omitted, hint=footer_hint)

    # Reserve extra headroom for a possible fence close line (e.g. "\n```").
    budget = max(0, max_chars - len(worst_footer) - 8)
    preview = text[:budget]
    # Prefer breaking cleanly at a newline when one exists in the latter portion of the preview.
    nl = preview.rfind("\n")
    if nl > int(budget * 0.6):
        preview = preview[:nl]

    for _ in range(6):
        preview = preview.rstrip()
        fence = _scan_open_fence(preview)
        closing = ""
        if fence is not None:
            fence_char, fence_len, opened_on_last = fence
            if opened_on_last:
                # Drop an isolated opening fence with no body lines rather than emitting an empty block.
                cut = preview.rfind("\n")
                preview = preview[:cut].rstrip() if cut >= 0 else ""
                fence = _scan_open_fence(preview)
            if fence is not None:
                fence_char, fence_len, _ = fence
                closing = "\n" + (fence_char * fence_len)
        omitted = max(1, total_chars - len(preview))
        footer = make_footer(omitted)
        candidate = f"{preview}{closing}{footer}"
        if len(candidate) <= max_chars:
            return candidate
        overflow = len(candidate) - max_chars
        next_len = max(0, len(preview) - overflow)
        if next_len == len(preview):
            break
        preview = preview[:next_len]

    # Deterministic safety fallback if repeated trimming still hits an edge case.
    fallback_footer = make_footer(total_chars)
    safe_head = text[: max(0, max_chars - len(fallback_footer) - 4)].rstrip()
    fence = _scan_open_fence(safe_head)
    closing = ("\n" + fence[0] * fence[1]) if fence is not None else ""
    max_head = max(0, max_chars - len(fallback_footer) - len(closing))
    safe_head = safe_head[:max_head]
    return f"{safe_head}{closing}{fallback_footer}"[:max_chars]


def build_reply_card(
    text: str,
    *,
    max_chars: int = MAX_CARD_MARKDOWN_CHARS,
    mention: str | None = None,
    buttons: tuple[card_actions.Button, ...] = (),
    footer_hint: str | None = None,
) -> dict[str, Any]:
    """Build a Lark interactive card JSON 2.0 payload with >4,000-char folding and image neutralization."""
    # Neutralize images before folding so expanded link text cannot push rendered markdown over max_chars.
    neutralized = neutralize_images(text)
    folded = fold_card_markdown(neutralized, max_chars=max_chars, footer_hint=footer_hint)
    return card_actions.lark_card(card_actions.Card(text=folded, buttons=buttons, mention=mention))


SendCardFn = Callable[[dict[str, Any]], Awaitable[str | None]]
UpdateCardFn = Callable[[str, dict[str, Any]], Awaitable[None]]
SendFallbackFn = Callable[[str], Awaitable[str | None]]


class SingleCardReply:
    """Throttled in-place single-card reply lifecycle for one turn.

    - First progress update creates the interactive card and remembers its ``message_id``.
    - Intermediate progress updates within ``min_interval`` (default 1.5s) are coalesced into a
      single trailing in-place PATCH call.
    - ``finish(final_text)`` cancels pending trailing edits and ALWAYS flushes the final reply
      immediately; if in-place update fails or no card ``message_id`` exists, falls back cleanly
      to ``send_fallback(final_text)`` so the final message is never lost.
    """

    def __init__(
        self,
        *,
        send_card: SendCardFn,
        update_card: UpdateCardFn,
        send_fallback: SendFallbackFn,
        min_interval: float = DEFAULT_THROTTLE_INTERVAL_SEC,
        max_chars: int = MAX_CARD_MARKDOWN_CHARS,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        channel: str = "lark",
    ) -> None:
        self._send_card = send_card
        self._update_card = update_card
        self._send_fallback = send_fallback
        self._min_interval = max(0.0, min_interval)
        self._max_chars = max_chars
        self._clock = clock
        self._sleep = sleep
        self._channel = channel

        self._lock = asyncio.Lock()
        self._message_id: str | None = None
        self._last_write_at: float | None = None
        self._last_sent_text: str | None = None
        self._pending_text: str | None = None
        self._trailing_task: asyncio.Task[None] | None = None
        self._broken = False
        self._finalized = False

    @property
    def message_id(self) -> str | None:
        return self._message_id

    @property
    def broken(self) -> bool:
        return self._broken

    @property
    def finalized(self) -> bool:
        return self._finalized

    async def push_progress(self, text: str) -> None:
        """Record a progress update, sending or throttling an in-place card PATCH."""
        if self._finalized or self._broken:
            return
        self._pending_text = text
        async with self._lock:
            if self._finalized or self._broken:
                return
            if self._message_id is None:
                latest = self._pending_text
                if latest is None:
                    return
                card = build_reply_card(latest, max_chars=self._max_chars)
                try:
                    mid = await self._send_card(card)
                except Exception as exc:
                    self._broken = True
                    logger.warning("%s: single-card initial send failed; will fall back on final reply: %s",
                                   self._channel, exc)
                    return
                if not mid:
                    self._broken = True
                    logger.warning("%s: single-card initial send returned no message_id; will fall back on final reply",
                                   self._channel)
                    return
                self._message_id = mid
                self._last_sent_text = latest
                self._last_write_at = self._clock()
                if self._pending_text == latest:
                    self._pending_text = None
                return

            now = self._clock()
            elapsed = (now - self._last_write_at) if self._last_write_at is not None else self._min_interval
            if elapsed >= self._min_interval:
                await self._flush_pending_locked()
            else:
                remaining = self._min_interval - elapsed
                if self._trailing_task is None or self._trailing_task.done():
                    self._trailing_task = asyncio.create_task(self._trailing_flush(remaining))

    async def _trailing_flush(self, delay: float) -> None:
        try:
            if delay > 0:
                await self._sleep(delay)
            if self._finalized or self._broken:
                return
            async with self._lock:
                if self._finalized or self._broken:
                    return
                await self._flush_pending_locked()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("%s: single-card trailing flush failed: %s", self._channel, exc)

    async def _flush_pending_locked(self) -> None:
        latest = self._pending_text
        if latest is None or self._message_id is None or self._broken or self._finalized:
            return
        if latest == self._last_sent_text:
            self._pending_text = None
            return
        card = build_reply_card(latest, max_chars=self._max_chars)
        try:
            await self._update_card(self._message_id, card)
        except Exception as exc:
            self._broken = True
            logger.warning("%s: single-card in-place update failed (message_id=%s); will fall back on final reply: %s",
                           self._channel, self._message_id, exc)
            return
        self._last_sent_text = latest
        self._last_write_at = self._clock()
        if self._pending_text == latest:
            self._pending_text = None

    async def finish(
        self,
        final_text: str,
        *,
        send_fallback: SendFallbackFn | None = None,
    ) -> SingleCardOutcome:
        """Flush the final completed reply immediately, falling back to a normal reply if needed."""
        self._finalized = True
        self._pending_text = None
        trailing = self._trailing_task
        self._trailing_task = None
        if trailing is not None and not trailing.done():
            trailing.cancel()
            await asyncio.gather(trailing, return_exceptions=True)

        fallback_fn = send_fallback or self._send_fallback
        async with self._lock:
            if self._message_id is not None and not self._broken:
                card = build_reply_card(final_text, max_chars=self._max_chars)
                try:
                    await self._update_card(self._message_id, card)
                except Exception as exc:
                    self._broken = True
                    logger.warning(
                        "%s: single-card final update failed (message_id=%s); falling back to normal reply: %s",
                        self._channel, self._message_id, exc,
                    )
                else:
                    self._last_sent_text = final_text
                    self._last_write_at = self._clock()
                    return SingleCardOutcome(success=True, message_id=self._message_id, used_fallback=False)

        try:
            fallback_id = await fallback_fn(final_text)
        except Exception as exc:
            logger.warning("%s: single-card fallback reply failed: %s", self._channel, exc)
            return SingleCardOutcome(success=False, message_id=None, used_fallback=True, error=str(exc))
        return SingleCardOutcome(success=True, message_id=fallback_id, used_fallback=True)

    async def close(self) -> None:
        """Cancel any pending trailing task without sending further updates."""
        self._finalized = True
        trailing = self._trailing_task
        self._trailing_task = None
        if trailing is not None and not trailing.done():
            trailing.cancel()
            await asyncio.gather(trailing, return_exceptions=True)


class SingleCardTracker:
    """Bounded per-channel registry of active single-card reply sessions keyed by correlation_id."""

    def __init__(
        self,
        *,
        channel: str = "lark",
        min_interval: float = DEFAULT_THROTTLE_INTERVAL_SEC,
        max_chars: int = MAX_CARD_MARKDOWN_CHARS,
        max_open: int = MAX_TRACKED_CARDS,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._channel = channel
        self._min_interval = min_interval
        self._max_chars = max_chars
        self._max_open = max_open
        self._clock = clock
        self._sleep = sleep
        self._open: OrderedDict[str, SingleCardReply] = OrderedDict()
        self._stream_buffers: dict[str, list[str]] = {}

    def has_active(self, correlation_id: str) -> bool:
        return correlation_id in self._open

    def append_delta(self, correlation_id: str, chunk: str) -> str:
        buf = self._stream_buffers.setdefault(correlation_id, [])
        buf.append(chunk)
        return "".join(buf)

    async def update_progress(
        self,
        correlation_id: str,
        text: str,
        *,
        send_card: SendCardFn,
        update_card: UpdateCardFn,
        send_fallback: SendFallbackFn,
    ) -> SingleCardReply:
        reply = self._open.get(correlation_id)
        if reply is None:
            reply = SingleCardReply(
                send_card=send_card,
                update_card=update_card,
                send_fallback=send_fallback,
                min_interval=self._min_interval,
                max_chars=self._max_chars,
                clock=self._clock,
                sleep=self._sleep,
                channel=self._channel,
            )
            self._open[correlation_id] = reply
            while len(self._open) > self._max_open:
                old_corr, dropped = self._open.popitem(last=False)
                self._stream_buffers.pop(old_corr, None)
                await dropped.close()
        else:
            self._open.move_to_end(correlation_id)
        await reply.push_progress(text)
        return reply

    async def finalize(
        self,
        correlation_id: str,
        final_text: str,
        *,
        send_fallback: SendFallbackFn | None = None,
    ) -> SingleCardOutcome | None:
        self._stream_buffers.pop(correlation_id, None)
        reply = self._open.pop(correlation_id, None)
        if reply is None:
            return None
        return await reply.finish(final_text, send_fallback=send_fallback)

    async def dismiss(
        self,
        correlation_id: str,
        delete_fn: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self._stream_buffers.pop(correlation_id, None)
        reply = self._open.pop(correlation_id, None)
        if reply is None:
            return
        await reply.close()
        if delete_fn is not None and reply.message_id is not None:
            try:
                await delete_fn(reply.message_id)
            except Exception as exc:
                logger.warning("%s: could not retract single-card message %s: %s",
                               self._channel, reply.message_id, exc)

    async def stop(self) -> None:
        replies = list(self._open.values())
        self._open.clear()
        self._stream_buffers.clear()
        tasks = [asyncio.create_task(reply.close()) for reply in replies]
        if tasks:
            await cancel_tasks(tasks)


def parse_dm_gate_decision(text: str) -> GateDecision | None:
    """Parse an unambiguous operator DM approval or rejection phrase; returns None for anything else."""
    if not isinstance(text, str):
        return None
    cleaned = text.strip().rstrip(".。!！").strip()
    if not cleaned:
        return None
    lowered = cleaned.lower()
    if lowered in APPROVE_PHRASES:
        return GateDecision.APPROVE
    if lowered in REJECT_PHRASES:
        return GateDecision.REJECT
    return None


async def try_resolve_operator_dm_gate(
    *,
    text: str,
    group: bool,
    bot: bool,
    sender_id: str | None,
    operator_id: str | None,
    channel_id: str,
    channel_type: str,
    chat_id: str,
    message_id: str,
    bus: MessageBus,
    manager_id: str,
    has_planner: Callable[[str], bool] | None = None,
    open_gates_loader: Callable[[int], Awaitable[list[dict[str, Any]]]] | None = None,
    post_gate_message: Callable[..., Awaitable[dict[str, Any]]] | None = None,
) -> DMGateResolution:
    """Resolve the unique active pending UserGate when an operator sends an unambiguous DM approval/rejection.

    - Strictly DM-only (never group chats, never bots).
    - Requires verified operator identity.
    - Resolves ONLY when there is exactly 1 active pending UserGate; 0 or >=2 gates fall through without guessing.
    """
    if group or bot:
        return DMGateResolution(resolved=False)

    decision = parse_dm_gate_decision(text)
    if decision is None:
        return DMGateResolution(resolved=False)

    if not is_operator_sender(sender_id, operator_id):
        return DMGateResolution(resolved=False)

    loader = open_gates_loader or db_user_gates.open_gates
    try:
        async with asyncio.timeout(_DM_GATE_QUERY_TIMEOUT_SEC):
            gates = list(await loader(2))
    except Exception:
        logger.warning("%s: could not query active pending UserGates for operator DM shortcut",
                       channel_id, exc_info=True)
        return DMGateResolution(resolved=False, decision=decision)

    if len(gates) != 1:
        return DMGateResolution(resolved=False, decision=decision, pending_count=len(gates))

    gate = gates[0]
    task_id = str(gate["task_id"])
    step_key = str(gate["step_key"])
    topic = str(gate.get("topic") or "").strip()
    task_label = db_tasks.task_name(
        title=gate.get("task_title"),
        goal_id=gate.get("task_goal_id"),
        requirement=gate.get("task_requirement"),
        task_id=task_id,
    )

    raw = text.strip()
    if decision is GateDecision.APPROVE:
        decision_text = f"通过（操作员私聊直接批准：{raw}）"
    else:
        decision_text = f"驳回（操作员私聊直接驳回：{raw}）"

    origin = {
        "author": None,
        "channel": channel_type,
        "channel_id": channel_id,
        "chat": origin_chat(channel_type, chat_id, group=False, sender=sender_id or ""),
        "external_id": message_id or None,
    }
    poster = post_gate_message or post_message
    planner_running = has_planner(task_id) if has_planner is not None else True

    try:
        posted = await poster(
            task_id,
            step_key,
            {"text": decision_text},
            has_planner=planner_running,
            bus=bus,
            source=manager_address(manager_id),
            via=f"dm_direct:{channel_type}",
            end=True,
            origin=origin,
            from_operator=True,
        )
    except (RequestError, Exception):
        logger.warning("%s: operator DM direct gate resolution failed for task=%s gate=%s; falling through",
                       channel_id, task_id, step_key, exc_info=True)
        return DMGateResolution(resolved=False, decision=decision, pending_count=1)

    kept = isinstance(posted, dict) and posted.get("delivered") == "kept"
    topic_suffix = f"（{topic}）" if topic else ""
    if decision is GateDecision.APPROVE:
        tail = "任务未运行，决定已保存，恢复后将交给规划者。" if kept else "已通知规划者继续执行。"
        reply = f"✅ 已通过关卡【{task_label}】{step_key}{topic_suffix}，{tail}"
    else:
        tail = "任务未运行，决定已保存，恢复后将交给规划者。" if kept else "已通知规划者处理。"
        reply = f"❌ 已驳回关卡【{task_label}】{step_key}{topic_suffix}，{tail}"

    return DMGateResolution(
        resolved=True,
        decision=decision,
        reply=reply,
        task_id=task_id,
        step_key=step_key,
        pending_count=1,
    )
