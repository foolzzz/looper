"""Single-card in-place streaming (CardKit v1 + PATCH fallback), >28KB overflow chunking, >4,000-char card folding, and operator DM direct gate resolution for Lark."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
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
# Native CardKit v1 streaming throttle cadence (fast typewriter updates).
CARDKIT_THROTTLE_INTERVAL_SEC = 0.25
# Interactive card PATCH fallback throttle cadence.
PATCH_THROTTLE_INTERVAL_SEC = 1.2
# Lark caps interactive card PATCH edits at 20 per message; leave headroom for finalization.
MAX_PATCH_PROGRESS_EDITS = 18
# Lark interactive card markdown safety ceiling before folding overflow into a summary footer.
MAX_CARD_MARKDOWN_CHARS = 4000
# Lark card payload safe byte ceiling before splitting into follow-up messages (~30KB platform cap).
MAX_CARD_PAYLOAD_BYTES = 28_000
# Dedicated markdown element ID inside CardKit v1 schema 2.0 streaming cards.
STREAM_ELEMENT_ID = "content"
# Maximum trailing characters shown in the live thinking preview before answer text arrives.
THINKING_TAIL_CHARS = 120
_THINKING_BUFFER_MAX_CHARS = 2000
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
    used_cardkit: bool = False
    overflow_ids: tuple[str, ...] = ()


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


def _summary_line(text: str, *, max_chars: int = 120) -> str:
    """Return a clean single-line card summary preview."""
    for line in text.splitlines():
        compact = " ".join(line.split())
        if compact:
            return compact[:max_chars]
    return "回复中…"


def build_streaming_card_json(
    initial_content: str,
    *,
    element_id: str = STREAM_ELEMENT_ID,
    summary: str = "思考中…",
) -> dict[str, Any]:
    """Build a Lark CardKit v1 schema 2.0 streaming card JSON payload with image neutralization."""
    safe_content = neutralize_images(initial_content)
    return {
        "schema": "2.0",
        "config": {
            "streaming_mode": True,
            "summary": {"content": _summary_line(summary or safe_content)},
            "streaming_config": {
                "print_frequency_ms": {"default": 30},
                "print_step": {"default": 4},
                "print_strategy": "fast",
            },
        },
        "body": {
            "elements": [
                {
                    "tag": "markdown",
                    "element_id": element_id,
                    "content": safe_content,
                }
            ]
        },
    }


def card_entity_message(card_id: str) -> dict[str, Any]:
    """Build the interactive message payload referencing a CardKit v1 card entity."""
    return {"type": "card", "data": {"card_id": card_id}}


def build_streaming_close_settings(*, summary: str = "") -> dict[str, Any]:
    """Build the CardKit v1 settings payload that closes streaming mode."""
    config: dict[str, Any] = {"streaming_mode": False}
    if summary:
        config["summary"] = {"content": _summary_line(summary)}
    return {"config": config}


def _json_utf8_bytes(text: str) -> int:
    return len(json.dumps(text, ensure_ascii=False).encode("utf-8"))


def _take_chunk_within_budget(
    text: str,
    *,
    max_bytes: int,
    max_chars: int | None = None,
) -> tuple[str, str]:
    """Split ``text`` into ``(chunk, remainder)`` fitting within ``max_bytes`` (and optional ``max_chars``)."""
    if not text:
        return "", ""
    # Reserve small headroom for balanced code-fence closing/reopening markers.
    byte_budget = max(64, max_bytes - 64)
    hi = len(text)
    if max_chars is not None:
        hi = min(hi, max(1, max_chars - 16))
    if _json_utf8_bytes(text[:hi]) > byte_budget:
        lo = 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if _json_utf8_bytes(text[:mid]) <= byte_budget:
                lo = mid
            else:
                hi = mid - 1
    cut = hi
    if cut < len(text):
        nl = text.rfind("\n", int(cut * 0.6), cut)
        if nl > 0:
            cut = nl
    head = text[:cut].rstrip()
    tail = text[cut:].lstrip("\n")
    if not head:
        head = text[:max(1, hi)]
        tail = text[len(head):]
    fence = _scan_open_fence(head)
    if fence is not None and tail:
        fence_char, fence_len, opened_on_last = fence
        marker = fence_char * fence_len
        if opened_on_last:
            last_nl = head.rfind("\n")
            if last_nl > 0:
                reopen_line = head[last_nl + 1:]
                head = head[:last_nl].rstrip()
                tail = f"{reopen_line}\n{tail}"
            else:
                head = f"{head}\n{marker}"
                tail = f"{marker}\n{tail}"
        else:
            head = f"{head}\n{marker}"
            tail = f"{marker}\n{tail}"
    return head, tail


def split_card_overflow(
    text: str,
    *,
    max_bytes: int = MAX_CARD_PAYLOAD_BYTES,
    first_max_chars: int | None = None,
) -> tuple[str, list[str]]:
    """Split ``text`` into ``(card_chunk, overflow_chunks)`` only when ``text`` exceeds ``max_bytes``.

    When ``text`` fits within ``max_bytes``, returns ``(text, [])`` untouched so normal short/folded
    card behavior is preserved.
    """
    neutralized = neutralize_images(text)
    if _json_utf8_bytes(neutralized) <= max_bytes:
        return text, []
    first, rest = _take_chunk_within_budget(neutralized, max_bytes=max_bytes, max_chars=first_max_chars)
    overflow: list[str] = []
    while rest:
        if _json_utf8_bytes(rest) <= max_bytes:
            overflow.append(rest)
            break
        part, rest = _take_chunk_within_budget(rest, max_bytes=max_bytes)
        overflow.append(part)
    return first, overflow


def _cap_streaming_preview(text: str, *, max_bytes: int = MAX_CARD_PAYLOAD_BYTES) -> str:
    """Keep an in-flight CardKit streaming payload safely under Lark's payload limit."""
    neutralized = neutralize_images(text)
    if _json_utf8_bytes(neutralized) <= max_bytes:
        return neutralized
    head, _ = _take_chunk_within_budget(neutralized, max_bytes=max_bytes - 32)
    return f"{head}\n\n…"


SendCardFn = Callable[[dict[str, Any]], Awaitable[str | None]]
UpdateCardFn = Callable[[str, dict[str, Any]], Awaitable[None]]
SendFallbackFn = Callable[[str], Awaitable[str | None]]
CreateStreamingCardFn = Callable[[dict[str, Any]], Awaitable[str]]
StreamElementContentFn = Callable[[str, str, str, int], Awaitable[None]]
CloseStreamingCardFn = Callable[[str, dict[str, Any], int], Awaitable[None]]


@dataclass
class _LiveStreamState:
    """Per-turn live stream state combining phase, thinking_delta, tool_start, and answer.delta."""

    phase_text: str = ""
    thinking_text: str = ""
    active_tool: str = ""
    answer_parts: list[str] = field(default_factory=list)
    has_answer: bool = False

    def set_phase(self, phase_text: str) -> str:
        self.phase_text = phase_text
        return self.render()

    def append_thinking(self, chunk: str) -> str:
        if chunk:
            combined = self.thinking_text + chunk
            if len(combined) > _THINKING_BUFFER_MAX_CHARS:
                combined = combined[-_THINKING_BUFFER_MAX_CHARS:]
            self.thinking_text = combined
        return self.render()

    def set_tool(self, tool_name: str) -> str:
        self.active_tool = " ".join(tool_name.split())[:80]
        return self.render()

    def append_answer(self, chunk: str) -> str:
        if chunk:
            self.answer_parts.append(chunk)
            self.has_answer = True
            self.active_tool = ""
        return self.render()

    def render(self) -> str:
        if self.has_answer:
            body = "".join(self.answer_parts)
            if self.active_tool:
                return f"{body}\n\n---\n🔧 {self.active_tool}"
            return body
        sections: list[str] = []
        if self.active_tool:
            sections.append(f"🔧 {self.active_tool}")
        thinking_compact = " ".join(self.thinking_text.split())
        if thinking_compact:
            if len(thinking_compact) > THINKING_TAIL_CHARS:
                tail = "…" + thinking_compact[-(THINKING_TAIL_CHARS - 1):]
            else:
                tail = thinking_compact
            sections.append(f"*💭 思考中… {tail}*")
        if sections:
            return "\n\n".join(sections)
        return self.phase_text or "⏳ 处理中…"


class SingleCardReply:
    """Throttled in-place single-card reply lifecycle for one turn.

    Supports two streaming backends:
    - **CardKit v1 native streaming** (default when supported by the transport): creates a schema 2.0
      streaming card entity, pushes incremental element updates at 250ms cadence with monotonically
      increasing ``sequence`` numbers, and closes ``streaming_mode=False`` in place on ``finish()``.
    - **Interactive card PATCH fallback**: activates automatically (zero wasted calls on subsequent
      turns once the app reports CardKit unsupported) at 1.2s cadence, capping intermediate edits at
      18 to respect Lark's 20-edit limit and reserving headroom for the finalization edit.

    ``finish(final_text)`` cancels pending trailing edits deterministically and ALWAYS flushes the
    final reply immediately; >28KB replies finalize chunk 1 on the card and send remaining chunks as
    follow-up messages; if in-place update fails or no card ``message_id`` exists, falls back cleanly
    to ``send_fallback(final_text)`` so the final message is never lost.
    """

    def __init__(
        self,
        *,
        send_card: SendCardFn,
        update_card: UpdateCardFn,
        send_fallback: SendFallbackFn,
        create_streaming_card: CreateStreamingCardFn | None = None,
        stream_element_content: StreamElementContentFn | None = None,
        close_streaming_card: CloseStreamingCardFn | None = None,
        cardkit_supported: Callable[[], bool] | None = None,
        send_overflow: SendFallbackFn | None = None,
        min_interval: float | None = None,
        max_chars: int = MAX_CARD_MARKDOWN_CHARS,
        max_patch_edits: int = MAX_PATCH_PROGRESS_EDITS,
        max_payload_bytes: int = MAX_CARD_PAYLOAD_BYTES,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        channel: str = "lark",
    ) -> None:
        self._send_card = send_card
        self._update_card = update_card
        self._send_fallback = send_fallback
        self._create_streaming_card = create_streaming_card
        self._stream_element_content = stream_element_content
        self._close_streaming_card = close_streaming_card
        self._cardkit_supported = cardkit_supported
        self._send_overflow = send_overflow
        self._explicit_min_interval = max(0.0, min_interval) if min_interval is not None else None
        self._max_chars = max_chars
        self._max_patch_edits = max(0, max_patch_edits)
        self._max_payload_bytes = max_payload_bytes
        self._clock = clock
        self._sleep = sleep
        self._channel = channel

        self._lock = asyncio.Lock()
        self._message_id: str | None = None
        self._card_id: str | None = None
        self._cardkit_active = False
        self._cardkit_seq = 0
        self._patch_edits = 0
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
    def card_id(self) -> str | None:
        return self._card_id

    @property
    def cardkit_active(self) -> bool:
        return self._cardkit_active

    @property
    def cardkit_sequence(self) -> int:
        return self._cardkit_seq

    @property
    def patch_edits(self) -> int:
        return self._patch_edits

    @property
    def broken(self) -> bool:
        return self._broken

    @property
    def finalized(self) -> bool:
        return self._finalized

    def _active_min_interval(self) -> float:
        if self._explicit_min_interval is not None:
            return self._explicit_min_interval
        return CARDKIT_THROTTLE_INTERVAL_SEC if self._cardkit_active else PATCH_THROTTLE_INTERVAL_SEC

    def _can_use_cardkit(self) -> bool:
        if (
            self._create_streaming_card is None
            or self._stream_element_content is None
            or self._close_streaming_card is None
        ):
            return False
        if self._cardkit_supported is not None and not self._cardkit_supported():
            return False
        return True

    async def _open_card_locked(self, latest: str) -> None:
        if self._can_use_cardkit():
            assert self._create_streaming_card is not None
            initial = _cap_streaming_preview(latest, max_bytes=self._max_payload_bytes)
            card_json = build_streaming_card_json(initial, element_id=STREAM_ELEMENT_ID, summary=initial)
            try:
                card_id = await self._create_streaming_card(card_json)
            except Exception as exc:
                logger.warning(
                    "%s: CardKit streaming create failed; falling back to interactive card PATCH: %s",
                    self._channel, exc,
                )
            else:
                try:
                    mid = await self._send_card(card_entity_message(card_id))
                except Exception as exc:
                    logger.warning(
                        "%s: CardKit card entity send failed; falling back to interactive card PATCH: %s",
                        self._channel, exc,
                    )
                else:
                    if mid:
                        self._card_id = card_id
                        self._cardkit_active = True
                        self._cardkit_seq = 0
                        self._message_id = mid
                        self._last_sent_text = latest
                        self._last_write_at = self._clock()
                        if self._pending_text == latest:
                            self._pending_text = None
                        return
                    logger.warning(
                        "%s: CardKit card entity send returned no message_id; falling back to PATCH",
                        self._channel,
                    )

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
        self._cardkit_active = False
        self._last_sent_text = latest
        self._last_write_at = self._clock()
        if self._pending_text == latest:
            self._pending_text = None

    async def push_progress(self, text: str) -> None:
        """Record a progress update, opening or throttling an in-place CardKit/PATCH update."""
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
                await self._open_card_locked(latest)
                return

            interval = self._active_min_interval()
            now = self._clock()
            elapsed = (now - self._last_write_at) if self._last_write_at is not None else interval
            if elapsed >= interval:
                await self._flush_pending_locked()
            else:
                remaining = interval - elapsed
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

        if self._cardkit_active and self._card_id is not None and self._stream_element_content is not None:
            preview = _cap_streaming_preview(latest, max_bytes=self._max_payload_bytes)
            self._cardkit_seq += 1
            try:
                await self._stream_element_content(self._card_id, STREAM_ELEMENT_ID, preview, self._cardkit_seq)
            except Exception as exc:
                self._cardkit_active = False
                logger.warning(
                    "%s: CardKit stream update failed (card_id=%s, seq=%d); attempting PATCH fallback: %s",
                    self._channel, self._card_id, self._cardkit_seq, exc,
                )
            else:
                self._last_sent_text = latest
                self._last_write_at = self._clock()
                if self._pending_text == latest:
                    self._pending_text = None
                return

        if self._patch_edits >= self._max_patch_edits:
            if self._pending_text == latest:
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
        self._patch_edits += 1
        self._last_sent_text = latest
        self._last_write_at = self._clock()
        if self._pending_text == latest:
            self._pending_text = None

    async def _send_overflow_chunks(
        self,
        overflow_chunks: list[str],
        sender: SendFallbackFn,
    ) -> tuple[bool, tuple[str, ...], str | None]:
        sent_ids: list[str] = []
        for idx, chunk in enumerate(overflow_chunks):
            try:
                mid = await sender(chunk)
            except Exception as exc:
                logger.warning(
                    "%s: single-card overflow chunk %d/%d failed: %s",
                    self._channel, idx + 1, len(overflow_chunks), exc,
                )
                return False, tuple(sent_ids), str(exc)
            if mid:
                sent_ids.append(mid)
        return True, tuple(sent_ids), None

    async def finish(
        self,
        final_text: str,
        *,
        send_fallback: SendFallbackFn | None = None,
        send_overflow: SendFallbackFn | None = None,
    ) -> SingleCardOutcome:
        """Flush the final completed reply immediately, chunking >28KB overflow or falling back if needed."""
        self._finalized = True
        self._pending_text = None
        trailing = self._trailing_task
        self._trailing_task = None
        if trailing is not None and not trailing.done():
            trailing.cancel()
            await asyncio.gather(trailing, return_exceptions=True)

        fallback_fn = send_fallback or self._send_fallback
        overflow_fn = send_overflow or self._send_overflow or fallback_fn
        in_place_ok = False
        used_cardkit = False
        overflow_chunks: list[str] = []

        async with self._lock:
            if self._message_id is not None and not self._broken:
                card_part, overflow_chunks = split_card_overflow(
                    final_text,
                    max_bytes=self._max_payload_bytes,
                    first_max_chars=(None if self._cardkit_active else self._max_chars),
                )
                if (
                    self._cardkit_active
                    and self._card_id is not None
                    and self._stream_element_content is not None
                    and self._close_streaming_card is not None
                ):
                    try:
                        self._cardkit_seq += 1
                        await self._stream_element_content(
                            self._card_id, STREAM_ELEMENT_ID, card_part, self._cardkit_seq,
                        )
                        self._cardkit_seq += 1
                        await self._close_streaming_card(
                            self._card_id,
                            build_streaming_close_settings(summary=card_part),
                            self._cardkit_seq,
                        )
                    except Exception as exc:
                        self._cardkit_active = False
                        logger.warning(
                            "%s: CardKit finalization failed (card_id=%s); trying PATCH/fallback: %s",
                            self._channel, self._card_id, exc,
                        )
                    else:
                        self._last_sent_text = card_part
                        self._last_write_at = self._clock()
                        in_place_ok = True
                        used_cardkit = True

                if not in_place_ok:
                    # Re-split with PATCH char ceiling if CardKit failed mid-finalize on an >28KB message.
                    patch_part, overflow_chunks = split_card_overflow(
                        final_text,
                        max_bytes=self._max_payload_bytes,
                        first_max_chars=self._max_chars,
                    )
                    card = build_reply_card(patch_part, max_chars=self._max_chars)
                    try:
                        await self._update_card(self._message_id, card)
                    except Exception as exc:
                        self._broken = True
                        logger.warning(
                            "%s: single-card final update failed (message_id=%s); falling back to normal reply: %s",
                            self._channel, self._message_id, exc,
                        )
                    else:
                        self._last_sent_text = patch_part
                        self._last_write_at = self._clock()
                        in_place_ok = True

        if in_place_ok:
            if overflow_chunks:
                ok, overflow_ids, err = await self._send_overflow_chunks(overflow_chunks, overflow_fn)
                return SingleCardOutcome(
                    success=ok,
                    message_id=self._message_id,
                    used_fallback=False,
                    error=err,
                    used_cardkit=used_cardkit,
                    overflow_ids=overflow_ids,
                )
            return SingleCardOutcome(
                success=True,
                message_id=self._message_id,
                used_fallback=False,
                used_cardkit=used_cardkit,
            )

        try:
            fallback_id = await fallback_fn(final_text)
        except Exception as exc:
            logger.warning("%s: single-card fallback reply failed: %s", self._channel, exc)
            return SingleCardOutcome(success=False, message_id=None, used_fallback=True, error=str(exc))
        return SingleCardOutcome(success=True, message_id=fallback_id, used_fallback=True)

    async def close(self) -> None:
        """Cancel any pending trailing task without sending further updates."""
        self._finalized = True
        self._pending_text = None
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
        min_interval: float | None = None,
        max_chars: int = MAX_CARD_MARKDOWN_CHARS,
        max_patch_edits: int = MAX_PATCH_PROGRESS_EDITS,
        max_payload_bytes: int = MAX_CARD_PAYLOAD_BYTES,
        max_open: int = MAX_TRACKED_CARDS,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._channel = channel
        self._min_interval = min_interval
        self._max_chars = max_chars
        self._max_patch_edits = max_patch_edits
        self._max_payload_bytes = max_payload_bytes
        self._max_open = max_open
        self._clock = clock
        self._sleep = sleep
        self._open: OrderedDict[str, SingleCardReply] = OrderedDict()
        self._states: dict[str, _LiveStreamState] = {}

    def has_active(self, correlation_id: str) -> bool:
        return correlation_id in self._open

    def _state(self, correlation_id: str) -> _LiveStreamState:
        state = self._states.get(correlation_id)
        if state is None:
            state = _LiveStreamState()
            self._states[correlation_id] = state
        return state

    def set_phase(self, correlation_id: str, phase_text: str) -> str:
        return self._state(correlation_id).set_phase(phase_text)

    def append_thinking(self, correlation_id: str, chunk: str) -> str:
        return self._state(correlation_id).append_thinking(chunk)

    def set_tool(self, correlation_id: str, tool_name: str) -> str:
        return self._state(correlation_id).set_tool(tool_name)

    def append_delta(self, correlation_id: str, chunk: str) -> str:
        return self._state(correlation_id).append_answer(chunk)

    async def update_progress(
        self,
        correlation_id: str,
        text: str,
        *,
        send_card: SendCardFn,
        update_card: UpdateCardFn,
        send_fallback: SendFallbackFn,
        create_streaming_card: CreateStreamingCardFn | None = None,
        stream_element_content: StreamElementContentFn | None = None,
        close_streaming_card: CloseStreamingCardFn | None = None,
        cardkit_supported: Callable[[], bool] | None = None,
        send_overflow: SendFallbackFn | None = None,
    ) -> SingleCardReply:
        reply = self._open.get(correlation_id)
        if reply is None:
            reply = SingleCardReply(
                send_card=send_card,
                update_card=update_card,
                send_fallback=send_fallback,
                create_streaming_card=create_streaming_card,
                stream_element_content=stream_element_content,
                close_streaming_card=close_streaming_card,
                cardkit_supported=cardkit_supported,
                send_overflow=send_overflow,
                min_interval=self._min_interval,
                max_chars=self._max_chars,
                max_patch_edits=self._max_patch_edits,
                max_payload_bytes=self._max_payload_bytes,
                clock=self._clock,
                sleep=self._sleep,
                channel=self._channel,
            )
            self._open[correlation_id] = reply
            while len(self._open) > self._max_open:
                old_corr, dropped = self._open.popitem(last=False)
                self._states.pop(old_corr, None)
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
        send_overflow: SendFallbackFn | None = None,
    ) -> SingleCardOutcome | None:
        self._states.pop(correlation_id, None)
        reply = self._open.pop(correlation_id, None)
        if reply is None:
            return None
        return await reply.finish(final_text, send_fallback=send_fallback, send_overflow=send_overflow)

    async def dismiss(
        self,
        correlation_id: str,
        delete_fn: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self._states.pop(correlation_id, None)
        reply = self._open.pop(correlation_id, None)
        if reply is None:
            return
        await reply.close()
        deleted = False
        if delete_fn is not None and reply.message_id is not None:
            try:
                await delete_fn(reply.message_id)
                deleted = True
            except Exception as exc:
                logger.warning("%s: could not retract single-card message %s: %s",
                               self._channel, reply.message_id, exc)
        if (
            not deleted
            and reply.cardkit_active
            and reply.card_id is not None
            and reply._close_streaming_card is not None
        ):
            try:
                reply._cardkit_seq += 1
                await reply._close_streaming_card(
                    reply.card_id,
                    build_streaming_close_settings(summary="已完成"),
                    reply._cardkit_seq,
                )
            except Exception as exc:
                logger.warning("%s: could not close dismissed CardKit card %s: %s",
                               self._channel, reply.card_id, exc)

    async def stop(self) -> None:
        replies = list(self._open.values())
        self._open.clear()
        self._states.clear()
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
