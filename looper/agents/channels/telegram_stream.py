"""Live streaming edits and typing heartbeats for Telegram replies."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Hashable, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from ..supervisor import cancel_tasks

logger = logging.getLogger(__name__)

# Telegram allows ~20 edits/minute/chat; 0.8s cadence feels live without bursting 429s.
DEFAULT_THROTTLE_INTERVAL_SEC = 0.8
# Keep live streaming edits safely below Telegram's 4,096-char editMessageText ceiling.
MAX_STREAM_PREVIEW_CHARS = 3900
MAX_TELEGRAM_MESSAGE_CHARS = 4096
DEFAULT_SPLIT_CHUNK_CHARS = 4000
THINKING_PREVIEW_MAX_CHARS = 120
THINKING_BUFFER_MAX_CHARS = 2000
MAX_OPEN_STREAMS = 200
FINISHED_STREAMS_MAX = 1000
MAX_FINALIZE_RETRY_AFTER_SEC = 5.0

# Telegram's "typing..." chat action expires after 5 seconds.
TYPING_REFRESH_INTERVAL_SEC = 4.5
TYPING_MAX_DURATION_SEC = 600.0
ACTIVE_TURNS_MAX = 1000

_PERMANENT_EDIT_MARKERS = (
    "message to edit not found",
    "message_id_invalid",
    "chat not found",
    "message can't be edited",
    "message is too old",
    "message is too long",
    "forbidden",
    "bot was blocked",
)

# (chat_id, text, formatted, reply_to_message_id) -> external message_id or None
SendStreamFn = Callable[[int, str, bool, int | None], Awaitable[str | None]]
# (chat_id, message_id, text, formatted) -> None
EditStreamFn = Callable[[int, str, str, bool], Awaitable[None]]
# (text, max_len) -> list of chunks
SplitFn = Callable[[str, int], list[str]]
# (final_text) -> (success, message_ids, error)
FallbackSendFn = Callable[[str], Awaitable[tuple[bool, tuple[str, ...], str | None]]]
# (chat_id) -> None
SendTypingFn = Callable[[int], Awaitable[None]]


def default_split_message(text: str, max_len: int = DEFAULT_SPLIT_CHUNK_CHARS) -> list[str]:
    if len(text) <= max_len:
        return [text]
    chunks: list[str] = []
    while text:
        if len(text) <= max_len:
            chunks.append(text)
            break
        cut = text.rfind("\n", 0, max_len)
        if cut < max_len // 2:
            cut = max_len
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    return chunks


def is_merged_ack(payload: Mapping[str, Any]) -> bool:
    """Whether a STATUS_UPDATE only acknowledges a follow-up merged into an in-flight turn."""
    return payload.get("merged_ack") is True or payload.get("steer") == "merged"


def classify_stream_event(payload: Mapping[str, Any]) -> tuple[str, str] | None:
    """Classify a live-streaming STATUS_UPDATE payload without relying on StatusKind extensions.

    Returns ``("thinking_delta" | "tool_start" | "delta", value)`` or ``None``.
    """
    if is_merged_ack(payload):
        return None
    kind = payload.get("kind")

    if kind == "thinking_delta":
        chunk = str(payload.get("thinking_delta") or payload.get("delta") or payload.get("text") or "")
        return ("thinking_delta", chunk) if chunk else None
    raw_thinking = payload.get("thinking_delta")
    if isinstance(raw_thinking, str) and raw_thinking:
        return ("thinking_delta", raw_thinking)

    raw_tool = payload.get("tool_start")
    if kind == "tool_start" or isinstance(raw_tool, dict):
        info = raw_tool if isinstance(raw_tool, dict) else payload
        name = str(
            info.get("name")
            or payload.get("tool")
            or info.get("label")
            or payload.get("text")
            or "tool"
        ).strip()
        return ("tool_start", name or "tool")

    if kind in ("delta", "answer.delta") or payload.get("delta") is True:
        chunk = str(payload.get("text") or "")
        return ("delta", chunk) if chunk else None

    return None


def is_ignored_status_payload(payload: Mapping[str, Any]) -> bool:
    """True when a STATUS_UPDATE will be ignored on Telegram and can be skipped before redact()."""
    if is_merged_ack(payload):
        return True
    if classify_stream_event(payload) is not None:
        return False
    if payload.get("phase"):
        return False
    if (
        payload.get("turn_started") is not None
        or payload.get("tool_record") is not None
        or payload.get("task_event") is not None
    ):
        return True
    if payload.get("delta"):
        return True
    return not str(payload.get("text") or "").strip()


def _retry_after_seconds(exc: Exception) -> float | None:
    """Extract RetryAfter delay in seconds from PTB RetryAfter or TelegramWriteError(RATE_LIMITED)."""
    from .outbound import ErrorClass
    from .telegram_request import TelegramWriteError

    if isinstance(exc, TelegramWriteError):
        if exc.error_class == ErrorClass.RATE_LIMITED:
            raw = exc.retry_after
            if isinstance(raw, timedelta):
                return max(0.0, raw.total_seconds())
            if isinstance(raw, (int, float)):
                return max(0.0, float(raw))
            return 1.0
        return None
    try:
        from telegram.error import RetryAfter
    except ImportError:
        RetryAfter = None  # type: ignore[assignment]
    if RetryAfter is not None and isinstance(exc, RetryAfter):
        raw = getattr(exc, "_retry_after", None)
        if raw is None:
            raw = getattr(exc, "retry_after", 1.0)
        if isinstance(raw, timedelta):
            return max(0.0, raw.total_seconds())
        return max(0.0, float(raw))
    return None


def _is_not_modified_error(exc: Exception) -> bool:
    return "message is not modified" in str(exc).lower()


def _is_rejected_formatting_error(exc: Exception) -> bool:
    """Whether an exception is a recoverable Telegram parse/formatting rejection."""
    from .outbound import ErrorClass
    from .telegram_request import TelegramWriteError

    if _is_not_modified_error(exc):
        return False
    lowered = str(exc).lower()
    if any(marker in lowered for marker in _PERMANENT_EDIT_MARKERS):
        return False
    if isinstance(exc, TelegramWriteError):
        return exc.error_class == ErrorClass.REJECTED
    try:
        from telegram.error import BadRequest
    except ImportError:
        BadRequest = None  # type: ignore[assignment]
    if BadRequest is not None and isinstance(exc, BadRequest):
        return True
    return False


def render_stream_preview(
    *,
    thinking: str,
    active_tool: str | None,
    text: str,
    max_chars: int = MAX_STREAM_PREVIEW_CHARS,
    thinking_max_chars: int = THINKING_PREVIEW_MAX_CHARS,
) -> str:
    """Render a Telegram live preview safely within ``max_chars`` (< 4,000)."""
    if max_chars <= 0:
        return ""
    if text:
        # Once answer tokens start arriving, hide the thinking preview automatically.
        header = f"🔧 {active_tool}\n\n" if active_tool else ""
        if len(header) >= max_chars:
            return header[:max_chars]
        budget = max_chars - len(header)
        if len(text) <= budget:
            return header + text
        if budget <= 2:
            return (header + "…")[:max_chars]
        return header + "…\n" + text[-(budget - 2):]
    if active_tool:
        return f"🔧 {active_tool}"[:max_chars]
    if thinking:
        compact = " ".join(thinking.split())
        if not compact:
            return ""
        if len(compact) > thinking_max_chars:
            preview = "…" + compact[-(thinking_max_chars - 1):]
        else:
            preview = compact
        return f"💭 思考中：{preview}"[:max_chars]
    return ""


@dataclass(frozen=True)
class StreamFinalizeOutcome:
    """Result of finalizing a streamed Telegram reply."""

    handled: bool
    success: bool
    message_ids: tuple[str, ...] = ()
    used_fallback: bool = False
    error: str | None = None


@dataclass
class _StreamSession:
    key: Hashable
    chat_id: int
    reply_to_message_id: int | None = None
    thinking_buf: str = ""
    active_tool: str | None = None
    text_parts: list[str] = field(default_factory=list)
    has_text: bool = False
    message_id: str | None = None
    last_sent_text: str | None = None
    last_write_at: float | None = None
    backoff_until: float = 0.0
    dirty: bool = False
    broken: bool = False
    finalized: bool = False
    edit_count: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    flush_task: asyncio.Task[None] | None = None

    def accumulated_text(self) -> str:
        return "".join(self.text_parts)


class TelegramStreamTracker:
    """Live Telegram message streamer with ~0.8s edit throttle, 429 backoff, and in-place finalization."""

    def __init__(
        self,
        *,
        send: SendStreamFn,
        edit: EditStreamFn,
        split: SplitFn | None = None,
        throttle_seconds: float = DEFAULT_THROTTLE_INTERVAL_SEC,
        max_preview_chars: int = MAX_STREAM_PREVIEW_CHARS,
        max_message_chars: int = MAX_TELEGRAM_MESSAGE_CHARS,
        thinking_max_chars: int = THINKING_PREVIEW_MAX_CHARS,
        stream_formatted: bool = True,
        max_open: int = MAX_OPEN_STREAMS,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        channel: str = "telegram",
    ) -> None:
        self._send = send
        self._edit = edit
        self._split = split or default_split_message
        self._throttle_seconds = max(0.0, throttle_seconds)
        self._max_preview_chars = min(max_preview_chars, MAX_TELEGRAM_MESSAGE_CHARS - 1)
        self._max_message_chars = max_message_chars
        self._thinking_max_chars = thinking_max_chars
        self._stream_formatted = stream_formatted
        self._max_open = max_open
        self._clock = clock
        self._sleep = sleep
        self._channel = channel
        self._open: OrderedDict[Hashable, _StreamSession] = OrderedDict()
        self._finished: OrderedDict[Hashable, None] = OrderedDict()

    def has_active(self, key: Hashable) -> bool:
        return key in self._open

    def has_message(self, key: Hashable) -> bool:
        session = self._open.get(key)
        return session is not None and session.message_id is not None and not session.broken

    def edit_count(self, key: Hashable) -> int:
        session = self._open.get(key)
        return session.edit_count if session is not None else 0

    def adopt_message(
        self,
        key: Hashable,
        chat_id: int,
        message_id: str,
        *,
        reply_to_message_id: int | None = None,
        shown_text: str | None = None,
    ) -> None:
        """Adopt an already-sent status message so streaming continues in place with one bubble."""
        if key in self._finished or key in self._open:
            return
        session = self._get_or_create(key, chat_id, reply_to_message_id=reply_to_message_id)
        session.message_id = message_id
        session.last_sent_text = shown_text
        session.last_write_at = self._clock()

    def _get_or_create(
        self,
        key: Hashable,
        chat_id: int,
        *,
        reply_to_message_id: int | None = None,
    ) -> _StreamSession:
        session = self._open.get(key)
        if session is not None:
            self._open.move_to_end(key)
            if reply_to_message_id is not None and session.reply_to_message_id is None:
                session.reply_to_message_id = reply_to_message_id
            return session
        session = _StreamSession(key=key, chat_id=chat_id, reply_to_message_id=reply_to_message_id)
        self._open[key] = session
        while len(self._open) > self._max_open:
            _, dropped = self._open.popitem(last=False)
            self._close_session_nowait(dropped)
        return session

    @staticmethod
    def _close_session_nowait(session: _StreamSession) -> None:
        session.finalized = True
        session.dirty = False
        task = session.flush_task
        session.flush_task = None
        if task is not None and not task.done():
            task.cancel()

    def _render(self, session: _StreamSession) -> str:
        return render_stream_preview(
            thinking=session.thinking_buf,
            active_tool=session.active_tool,
            text=session.accumulated_text() if session.has_text else "",
            max_chars=self._max_preview_chars,
            thinking_max_chars=self._thinking_max_chars,
        )

    async def handle_status(
        self,
        key: Hashable,
        chat_id: int,
        payload: Mapping[str, Any],
        *,
        reply_to_message_id: int | None = None,
    ) -> bool:
        """Consume a live-streaming STATUS_UPDATE payload; returns True if handled."""
        if is_merged_ack(payload):
            return False
        event = classify_stream_event(payload)
        if event is None:
            return False
        kind, value = event
        if kind == "thinking_delta":
            await self.on_thinking_delta(key, chat_id, value, reply_to_message_id=reply_to_message_id)
        elif kind == "tool_start":
            await self.on_tool_start(key, chat_id, value, reply_to_message_id=reply_to_message_id)
        elif kind == "delta":
            await self.on_text_delta(key, chat_id, value, reply_to_message_id=reply_to_message_id)
        return True

    async def on_thinking_delta(
        self,
        key: Hashable,
        chat_id: int,
        chunk: str,
        *,
        reply_to_message_id: int | None = None,
    ) -> None:
        if not chunk or key in self._finished:
            return
        session = self._get_or_create(key, chat_id, reply_to_message_id=reply_to_message_id)
        if session.finalized or session.broken:
            return
        combined = session.thinking_buf + chunk
        if len(combined) > THINKING_BUFFER_MAX_CHARS:
            combined = combined[-THINKING_BUFFER_MAX_CHARS:]
        session.thinking_buf = combined
        # Once answer text is already streaming, thinking stays hidden so no edit is needed.
        if session.has_text:
            return
        await self._push(session)

    async def on_tool_start(
        self,
        key: Hashable,
        chat_id: int,
        tool_name: str,
        *,
        reply_to_message_id: int | None = None,
    ) -> None:
        name = tool_name.strip()
        if not name or key in self._finished:
            return
        session = self._get_or_create(key, chat_id, reply_to_message_id=reply_to_message_id)
        if session.finalized or session.broken:
            return
        session.active_tool = name
        await self._push(session)

    async def on_text_delta(
        self,
        key: Hashable,
        chat_id: int,
        chunk: str,
        *,
        reply_to_message_id: int | None = None,
    ) -> None:
        if not chunk or key in self._finished:
            return
        session = self._get_or_create(key, chat_id, reply_to_message_id=reply_to_message_id)
        if session.finalized or session.broken:
            return
        session.text_parts.append(chunk)
        if chunk.strip():
            session.has_text = True
            # Clear any active tool banner once answer tokens resume streaming.
            session.active_tool = None
        if not session.has_text:
            return
        await self._push(session)

    async def _push(self, session: _StreamSession) -> None:
        session.dirty = True
        async with session.lock:
            if session.finalized or session.broken:
                return
            now = self._clock()
            if now < session.backoff_until:
                self._schedule_flush_locked(session, session.backoff_until - now)
                return
            if session.message_id is None:
                await self._flush_locked(session)
                return
            elapsed = (now - session.last_write_at) if session.last_write_at is not None else self._throttle_seconds
            if elapsed >= self._throttle_seconds:
                await self._flush_locked(session)
            else:
                self._schedule_flush_locked(session, self._throttle_seconds - elapsed)

    def _schedule_flush_locked(self, session: _StreamSession, delay: float) -> None:
        if session.finalized or session.broken:
            return
        if session.flush_task is not None and not session.flush_task.done():
            return
        session.flush_task = asyncio.create_task(self._delayed_flush(session, max(0.0, delay)))

    async def _delayed_flush(self, session: _StreamSession, delay: float) -> None:
        try:
            if delay > 0:
                await self._sleep(delay)
            if session.finalized or session.broken:
                return
            async with session.lock:
                session.flush_task = None
                if session.finalized or session.broken or not session.dirty:
                    return
                now = self._clock()
                if now < session.backoff_until:
                    self._schedule_flush_locked(session, session.backoff_until - now)
                    return
                await self._flush_locked(session)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("%s: streaming delayed flush failed: %s", self._channel, exc)

    async def _send_with_fallback(
        self,
        chat_id: int,
        text: str,
        *,
        formatted: bool,
        reply_to_message_id: int | None,
    ) -> tuple[str | None, bool]:
        """Send one message, falling back to plain text on Telegram parse rejection.

        Returns ``(message_id, used_formatted)``.
        """
        try:
            mid = await self._send(chat_id, text, formatted, reply_to_message_id)
            return mid, formatted
        except Exception as exc:
            if formatted and _is_rejected_formatting_error(exc):
                mid = await self._send(chat_id, text, False, reply_to_message_id)
                return mid, False
            raise

    async def _edit_with_fallback(
        self,
        chat_id: int,
        message_id: str,
        text: str,
        *,
        formatted: bool,
    ) -> bool:
        """Edit one message, ignoring 'not modified' and falling back to plain text on parse error.

        Returns ``used_formatted``.
        """
        try:
            await self._edit(chat_id, message_id, text, formatted)
            return formatted
        except Exception as exc:
            if _is_not_modified_error(exc):
                return formatted
            if formatted and _is_rejected_formatting_error(exc):
                try:
                    await self._edit(chat_id, message_id, text, False)
                    return False
                except Exception as fallback_exc:
                    if _is_not_modified_error(fallback_exc):
                        return False
                    raise
            raise

    async def _flush_locked(self, session: _StreamSession) -> None:
        if session.finalized or session.broken:
            return
        rendered = self._render(session)
        if not rendered:
            session.dirty = False
            return
        if session.message_id is not None and rendered == session.last_sent_text:
            session.dirty = False
            return
        # Status-only previews (thinking / tool) are plain text; answer text attempts formatted mode
        # with automatic plain-text fallback on incomplete syntax (e.g. unclosed backticks).
        want_formatted = self._stream_formatted and session.has_text
        try:
            if session.message_id is None:
                mid, _ = await self._send_with_fallback(
                    session.chat_id,
                    rendered,
                    formatted=want_formatted,
                    reply_to_message_id=session.reply_to_message_id,
                )
                if not mid:
                    session.broken = True
                    session.dirty = False
                    logger.warning("%s: streaming initial send returned no message_id", self._channel)
                    return
                session.message_id = str(mid)
            else:
                await self._edit_with_fallback(
                    session.chat_id,
                    session.message_id,
                    rendered,
                    formatted=want_formatted,
                )
                session.edit_count += 1
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            retry_after = _retry_after_seconds(exc)
            if retry_after is not None:
                now = self._clock()
                wait = max(retry_after, 0.1)
                session.backoff_until = max(session.backoff_until, now + wait)
                session.dirty = True
                logger.info(
                    "%s: streaming hit Telegram 429; backing off %.2fs without dropping accumulated text",
                    self._channel,
                    wait,
                )
                self._schedule_flush_locked(session, session.backoff_until - now)
                return
            session.broken = True
            session.dirty = False
            logger.warning(
                "%s: streaming write failed (message_id=%s); will fall back on final reply: %s",
                self._channel,
                session.message_id,
                exc,
            )
            return

        session.last_sent_text = rendered
        session.last_write_at = self._clock()
        # If more deltas arrived while the network call was in flight, schedule one trailing edit.
        if self._render(session) != rendered:
            session.dirty = True
            self._schedule_flush_locked(session, self._throttle_seconds)
        else:
            session.dirty = False

    def _retire_key(self, key: Hashable) -> _StreamSession | None:
        session = self._open.pop(key, None)
        self._finished[key] = None
        self._finished.move_to_end(key)
        while len(self._finished) > FINISHED_STREAMS_MAX:
            self._finished.popitem(last=False)
        return session

    async def finalize(
        self,
        key: Hashable,
        final_text: str,
        *,
        formatted: bool = True,
        fallback_send: FallbackSendFn | None = None,
    ) -> StreamFinalizeOutcome:
        """Finalize an active streaming message in place, or fall back cleanly so replies are never lost."""
        session = self._retire_key(key)
        if session is None:
            return StreamFinalizeOutcome(handled=False, success=False)
        session.finalized = True
        session.dirty = False
        flush_task = session.flush_task
        session.flush_task = None
        if flush_task is not None and not flush_task.done():
            await cancel_tasks([flush_task])

        async def _run_fallback() -> StreamFinalizeOutcome:
            if fallback_send is not None:
                ok, mids, err = await fallback_send(final_text)
                return StreamFinalizeOutcome(
                    handled=True, success=ok, message_ids=mids, used_fallback=True, error=err,
                )
            chunks = self._chunks(final_text)
            sent_ids: list[str] = []
            use_fmt = formatted
            for index, chunk in enumerate(chunks):
                try:
                    mid, use_fmt = await self._send_with_fallback(
                        session.chat_id,
                        chunk,
                        formatted=use_fmt,
                        reply_to_message_id=session.reply_to_message_id if index == 0 else None,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    return StreamFinalizeOutcome(
                        handled=True,
                        success=False,
                        message_ids=tuple(sent_ids),
                        used_fallback=True,
                        error=str(exc),
                    )
                if mid:
                    sent_ids.append(str(mid))
            return StreamFinalizeOutcome(
                handled=True, success=True, message_ids=tuple(sent_ids), used_fallback=True,
            )

        async with session.lock:
            if session.message_id is None or session.broken:
                return await _run_fallback()

            chunks = self._chunks(final_text)
            first_chunk = chunks[0]
            used_formatted = formatted
            edited = False
            for attempt in range(2):
                try:
                    used_formatted = await self._edit_with_fallback(
                        session.chat_id,
                        session.message_id,
                        first_chunk,
                        formatted=used_formatted,
                    )
                    edited = True
                    break
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    retry_after = _retry_after_seconds(exc)
                    if retry_after is not None and attempt == 0 and retry_after <= MAX_FINALIZE_RETRY_AFTER_SEC:
                        await self._sleep(max(retry_after, 0.1))
                        continue
                    session.broken = True
                    logger.warning(
                        "%s: final in-place edit failed (message_id=%s); falling back to fresh send: %s",
                        self._channel,
                        session.message_id,
                        exc,
                    )
                    break

            if not edited:
                return await _run_fallback()

            sent_ids = [session.message_id]
            session.last_sent_text = first_chunk
            session.last_write_at = self._clock()
            for chunk in chunks[1:]:
                sent_chunk = False
                last_err: str | None = None
                for attempt in range(2):
                    try:
                        mid, used_formatted = await self._send_with_fallback(
                            session.chat_id,
                            chunk,
                            formatted=used_formatted,
                            reply_to_message_id=None,
                        )
                        if mid:
                            sent_ids.append(str(mid))
                        sent_chunk = True
                        break
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        retry_after = _retry_after_seconds(exc)
                        if retry_after is not None and attempt == 0 and retry_after <= MAX_FINALIZE_RETRY_AFTER_SEC:
                            await self._sleep(max(retry_after, 0.1))
                            continue
                        last_err = str(exc)
                        break
                if not sent_chunk:
                    return StreamFinalizeOutcome(
                        handled=True,
                        success=False,
                        message_ids=tuple(sent_ids),
                        used_fallback=False,
                        error=last_err or "follow-up chunk delivery failed",
                    )
            return StreamFinalizeOutcome(
                handled=True,
                success=True,
                message_ids=tuple(sent_ids),
                used_fallback=False,
            )

    def _chunks(self, text: str) -> list[str]:
        if len(text) <= self._max_message_chars:
            return [text]
        return self._split(text, DEFAULT_SPLIT_CHUNK_CHARS)

    async def dismiss(self, key: Hashable) -> None:
        """Retire a stream session silently without editing or sending."""
        session = self._retire_key(key)
        if session is None:
            return
        session.finalized = True
        session.dirty = False
        flush_task = session.flush_task
        session.flush_task = None
        if flush_task is not None and not flush_task.done():
            await cancel_tasks([flush_task])

    async def stop(self) -> None:
        """Cancel and await all active streaming flush timers."""
        tasks: list[asyncio.Task[None]] = []
        for session in self._open.values():
            session.finalized = True
            session.dirty = False
            task = session.flush_task
            session.flush_task = None
            if task is not None and not task.done():
                tasks.append(task)
        self._open.clear()
        self._finished.clear()
        if tasks:
            await cancel_tasks(tasks)


class TelegramTypingTracker:
    """Non-blocking per-chat Telegram 'typing' action heartbeat and active-turn tracker."""

    def __init__(
        self,
        *,
        send_typing: SendTypingFn,
        interval_seconds: float = TYPING_REFRESH_INTERVAL_SEC,
        max_duration_seconds: float = TYPING_MAX_DURATION_SEC,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        channel: str = "telegram",
    ) -> None:
        self._send_typing = send_typing
        self._interval = max(0.05, interval_seconds)
        self._max_duration = max_duration_seconds
        self._clock = clock
        self._sleep = sleep
        self._channel = channel
        self._chat_turns: dict[int, set[str]] = {}
        self._turn_chat: OrderedDict[str, int] = OrderedDict()
        self._tasks: dict[int, asyncio.Task[None]] = {}
        self._cancelling: set[asyncio.Task[None]] = set()

    def _cancel_task(self, task: asyncio.Task[None] | None) -> None:
        if task is None or task.done():
            return
        self._cancelling.add(task)
        task.add_done_callback(self._cancelling.discard)
        task.cancel()

    def has_active_turn(self, chat_id: int) -> bool:
        return bool(self._chat_turns.get(chat_id))

    def start(self, chat_id: int, correlation_id: str) -> None:
        """Register an active turn and immediately trigger a non-blocking typing heartbeat."""
        turns = self._chat_turns.setdefault(chat_id, set())
        turns.add(correlation_id)
        self._turn_chat[correlation_id] = chat_id
        self._turn_chat.move_to_end(correlation_id)
        while len(self._turn_chat) > ACTIVE_TURNS_MAX:
            old_corr, old_chat = self._turn_chat.popitem(last=False)
            if (old_turns := self._chat_turns.get(old_chat)) is not None:
                old_turns.discard(old_corr)
                if not old_turns:
                    self._chat_turns.pop(old_chat, None)
                    self._cancel_task(self._tasks.pop(old_chat, None))

        existing = self._tasks.get(chat_id)
        if existing is None or existing.done():
            self._tasks[chat_id] = asyncio.create_task(self._heartbeat(chat_id))

    def stop_turn(self, correlation_id: str) -> None:
        """Clear ``correlation_id`` and cancel the chat's typing loop when no turns remain."""
        chat_id = self._turn_chat.pop(correlation_id, None)
        if chat_id is None:
            return
        turns = self._chat_turns.get(chat_id)
        if turns is not None:
            turns.discard(correlation_id)
            if not turns:
                self._chat_turns.pop(chat_id, None)
                self._cancel_task(self._tasks.pop(chat_id, None))

    async def _heartbeat(self, chat_id: int) -> None:
        started = self._clock()
        try:
            while self._chat_turns.get(chat_id):
                try:
                    await self._send_typing(chat_id)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.debug("%s: send_chat_action(typing) failed for chat %s: %s", self._channel, chat_id, exc)
                if self._clock() - started >= self._max_duration:
                    break
                await self._sleep(self._interval)
        except asyncio.CancelledError:
            raise
        finally:
            if self._tasks.get(chat_id) is asyncio.current_task():
                self._tasks.pop(chat_id, None)

    async def stop(self) -> None:
        """Cancel and await all running typing heartbeat tasks."""
        tasks = [task for task in (*self._tasks.values(), *self._cancelling) if not task.done()]
        self._tasks.clear()
        self._chat_turns.clear()
        self._turn_chat.clear()
        if tasks:
            await cancel_tasks(tasks)
        self._cancelling.clear()
