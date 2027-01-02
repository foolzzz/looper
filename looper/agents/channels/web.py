"""Web UI Channel Adapter.

Bridges the HTTP frontend with the agent Bus via async message queues.
Inbound: HTTP POST → MessageEnvelope → Bus
Outbound: Bus → SSE stream events
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any, AsyncGenerator, AsyncIterator

from ..broadcast import Broadcaster
from ..supervisor import cancel_tasks
from .. import chat_attachments
from ..bus import MessageBus
from ..message import (
    MANAGER_ADDRESS,
    AgentAddress,
    MessageEnvelope,
    MessageType,
    channel_address,
)
from ..task_notice import NotifyTarget, TargetKind
from .base import ChannelAdapter, DeliveryReceipt, PostOutcome, PostReceipt, settle_sent
from .proactive import record_delivery, store_envelope_body

logger = logging.getLogger(__name__)


# The messages that end a message's stream with its answer (``_envelope_to_sse_event``'s ``answer.final``).
_ANSWERS = (MessageType.AGENT_REPLY, MessageType.CLARIFICATION_REQUEST)
# SSE event kinds that terminate one reply stream; never dropped when the per-stream queue is full.
_TERMINAL_SSE_KINDS = frozenset({"answer.final", "turn.completed", "turn.failed"})
# At most this many messages wait for their answer to be saved; the oldest is forgotten past it.
AWAITING_MAX = 1000
# Coalesce high-frequency answer.delta / answer.thinking tokens before redacting and enqueuing.
DELTA_COALESCE_SECONDS = 0.030
DELTA_COALESCE_MAX_CHARS = 256
# Bounded producer-owned reply replay ring defaults.
REPLY_STREAM_RING_SIZE = 200
REPLY_STREAM_TTL_SECONDS = 180.0
REPLY_STREAM_MAX_CORRELATIONS = 512


@dataclass
class _DeltaBuffer:
    kind: str
    field: str
    chunks: list[str]
    length: int
    paths: list[str]
    timer: asyncio.TimerHandle | None = None


@dataclass
class _ReplyStream:
    """Producer-owned reply event log with independent per-subscriber fan-out queues."""

    correlation_id: str
    ring_size: int = REPLY_STREAM_RING_SIZE
    seq: int = 0
    evicted_seq: int = 0
    terminal: bool = False
    updated_at: float = field(default_factory=time.monotonic)
    events: deque[tuple[str, int, float, dict[str, Any]]] = field(default_factory=deque)
    subscribers: set[asyncio.Queue[tuple[str, int, dict[str, Any]]]] = field(default_factory=set)

    def record(self, event: dict[str, Any], *, now: float) -> tuple[str, int]:
        self.seq += 1
        seq = self.seq
        event_id = f"{self.correlation_id}:{seq}"
        self.updated_at = now
        if len(self.events) >= self.ring_size:
            oldest = self.events.popleft()
            self.evicted_seq = max(self.evicted_seq, oldest[1])
        snapshot = dict(event)
        self.events.append((event_id, seq, now, snapshot))
        if snapshot.get("kind") in _TERMINAL_SSE_KINDS:
            self.terminal = True
        for sub_q in list(self.subscribers):
            _enqueue_subscriber_tuple(sub_q, (event_id, seq, snapshot))
        return event_id, seq


def _enqueue_subscriber_tuple(
    sub_q: asyncio.Queue[tuple[str, int, dict[str, Any]]],
    item: tuple[str, int, dict[str, Any]],
) -> bool:
    """Enqueue ``(event_id, seq, event)`` into one subscriber's queue; preserve terminal events if full."""
    try:
        sub_q.put_nowait(item)
        return True
    except asyncio.QueueFull:
        if item[2].get("kind") not in _TERMINAL_SSE_KINDS:
            return False

    kept_front: list[tuple[str, int, dict[str, Any]]] = []
    evicted = False
    while True:
        try:
            existing = sub_q.get_nowait()
        except asyncio.QueueEmpty:
            break
        if existing[2].get("kind") not in _TERMINAL_SSE_KINDS:
            evicted = True
            break
        kept_front.append(existing)

    if kept_front:
        rest: list[tuple[str, int, dict[str, Any]]] = []
        while True:
            try:
                rest.append(sub_q.get_nowait())
            except asyncio.QueueEmpty:
                break
        for old in kept_front:
            sub_q.put_nowait(old)
        for old in rest:
            sub_q.put_nowait(old)

    if not evicted:
        return False

    try:
        sub_q.put_nowait(item)
        return True
    except asyncio.QueueFull:
        return False


class _ReplyBridgeQueue(asyncio.Queue[dict[str, Any]]):
    """Per-correlation queue that mirrors enqueued events into its producer-owned ``_ReplyStream``."""

    def __init__(self, *, maxsize: int, on_publish: Callable[[dict[str, Any]], None]) -> None:
        super().__init__(maxsize=maxsize)
        self._on_publish = on_publish

    def put_nowait_raw(self, item: dict[str, Any]) -> None:
        super().put_nowait(item)

    def put_nowait(self, item: dict[str, Any]) -> None:
        super().put_nowait(item)
        self._on_publish(item)


def _enqueue_sse_event(sse_q: asyncio.Queue[dict[str, Any]], event: dict[str, Any]) -> bool:
    """Enqueue an SSE event; if full and ``event`` is terminal, evict the oldest non-terminal event."""
    try:
        sse_q.put_nowait(event)
        return True
    except asyncio.QueueFull:
        if event.get("kind") not in _TERMINAL_SSE_KINDS:
            return False

    put_raw = getattr(sse_q, "put_nowait_raw", sse_q.put_nowait)
    kept_front: list[dict[str, Any]] = []
    evicted = False
    while True:
        try:
            item = sse_q.get_nowait()
        except asyncio.QueueEmpty:
            break
        if item.get("kind") not in _TERMINAL_SSE_KINDS:
            evicted = True
            break
        kept_front.append(item)

    if kept_front:
        rest: list[dict[str, Any]] = []
        while True:
            try:
                rest.append(sse_q.get_nowait())
            except asyncio.QueueEmpty:
                break
        for item in kept_front:
            put_raw(item)
        for item in rest:
            put_raw(item)

    if not evicted:
        return False

    try:
        sse_q.put_nowait(event)
        return True
    except asyncio.QueueFull:
        return False


def reply_message_id(message_id: str) -> str:
    """The chat id of the answer to the chat message ``message_id``; the Chat page streams it under the same id."""
    return f"{message_id}:reply"


def _ephemeral_chat(envelope: MessageEnvelope) -> bool:
    """An enabled ``/status`` reply is streamed and then dropped, including when the journal replays it."""
    from ..status_card import EPHEMERAL_CHAT

    return envelope.metadata.get(EPHEMERAL_CHAT) is True


class WebChannelAdapter(ChannelAdapter):
    """Bridges Web UI HTTP/SSE with the agent message bus."""

    def __init__(self, *, host: str = "127.0.0.1", port: int = 8767) -> None:
        self._host = host
        self._port = port
        self._bus: MessageBus | None = None
        self._address = channel_address("web", "channel-web")
        self._sse_queues: OrderedDict[str, asyncio.Queue[dict[str, Any]]] = OrderedDict()
        # Producer-owned reply streams (survive client disconnect until terminal + TTL or eviction).
        self._reply_streams: OrderedDict[str, _ReplyStream] = OrderedDict()
        self._reply_stream_ttl: float = REPLY_STREAM_TTL_SECONDS
        self._reply_stream_ring_size: int = REPLY_STREAM_RING_SIZE
        self._reply_stream_max: int = REPLY_STREAM_MAX_CORRELATIONS
        self._reply_clock: Callable[[], float] = time.monotonic
        # Monotonic sequence & eviction watermarks retained across ring evictions.
        self._reply_seqs: OrderedDict[str, int] = OrderedDict()
        self._reply_evicted: OrderedDict[str, int] = OrderedDict()
        # Number of live iter_sse_events consumers per correlation id; active streams are never evicted.
        self._active_sse_consumers: dict[str, int] = {}
        self._sse_close_callbacks: dict[str, list[Callable[[], None]]] = {}
        # The chat of each message still waiting for its answer, by correlation id: (chat session, message id). The
        # answer is saved to that chat whether or not a page still reads the message's stream (``deliver``).
        self._awaiting: OrderedDict[str, tuple[str, str]] = OrderedDict()
        self._attachment_paths: OrderedDict[str, list[str]] = OrderedDict()
        # Open chat pages, keyed by chat session: what reaches a chat outside any message's stream.
        self._chats = Broadcaster()
        self._delta_buffers: dict[str, _DeltaBuffer] = {}
        self._delta_coalesce_seconds: float = DELTA_COALESCE_SECONDS
        self._delta_coalesce_max_chars: int = DELTA_COALESCE_MAX_CHARS
        self._outbound_task: asyncio.Task[Any] | None = None
        self._running = False

    @property
    def channel_type(self) -> str:
        return "web"

    @property
    def channel_id(self) -> str:
        return "channel-web"

    async def start(self, bus: MessageBus) -> None:
        self._bus = bus
        self._running = True
        self._outbound_task = asyncio.create_task(self._outbound_loop())
        logger.info("web channel adapter started")

    async def stop(self) -> None:
        self._running = False
        for corr_id in list(getattr(self, "_delta_buffers", {})):
            self._cancel_delta(corr_id)
        if self._outbound_task:
            await cancel_tasks([self._outbound_task], raise_errors=True)
        logger.info("web channel adapter stopped")

    def _flush_delta(self, corr_id: str) -> None:
        """Redact once and enqueue any buffered delta chunks for ``corr_id``."""
        buf = self._delta_buffers.pop(corr_id, None)
        if buf is None:
            return
        if buf.timer is not None:
            buf.timer.cancel()
            buf.timer = None
        if corr_id not in self._sse_queues and corr_id not in self._reply_streams:
            return
        joined = "".join(buf.chunks)
        if self._bus is not None:
            joined = chat_attachments.redact(joined, self._bus.runtime_root, paths=buf.paths)
        self.publish_sse_event(corr_id, {"kind": buf.kind, "payload": {buf.field: joined}})

    def _cancel_delta(self, corr_id: str) -> None:
        buf = self._delta_buffers.pop(corr_id, None)
        if buf is not None and buf.timer is not None:
            buf.timer.cancel()
            buf.timer = None

    @staticmethod
    def _coalescible_delta(envelope: MessageEnvelope) -> tuple[str, str, str] | None:
        if envelope.message_type is not MessageType.STATUS_UPDATE:
            return None
        payload = envelope.payload
        if payload.get("turn_started") is not None or payload.get("tool_start") is not None or payload.get("tool_record") is not None or payload.get("task_event") is not None:
            return None
        thinking = payload.get("thinking_delta")
        if isinstance(thinking, str) and thinking:
            return ("answer.thinking", "delta", thinking)
        if payload.get("delta"):
            return ("answer.delta", "text", str(payload.get("text") or ""))
        return None

    async def post(self, target: NotifyTarget, text: str, *, reply_to: str | None = None,
                   idempotency_key: str | None = None) -> PostReceipt:
        if target.kind is not TargetKind.WEB_SESSION:
            return await super().post(target, text, reply_to=reply_to, idempotency_key=idempotency_key)
        message_id = idempotency_key or uuid.uuid4().hex
        envelope = MessageEnvelope.create(
            source=MANAGER_ADDRESS, target=self._address, message_type=MessageType.AGENT_REPLY,
            payload={"text": text, "chat_session_id": target.id})
        receipt = await self.deliver(replace(envelope, message_id=message_id))
        return PostReceipt(receipt.success, (message_id,) if receipt.success else (),
                           error=receipt.error, outcome=receipt.outcome)

    async def deliver(self, envelope: MessageEnvelope) -> DeliveryReceipt:
        paths = envelope.metadata.get("attachment_paths", self._attachment_paths.get(envelope.correlation_id, []))
        if paths and envelope.message_type is MessageType.STATUS_UPDATE and envelope.payload.get("delta"):
            # A path split across deltas cannot be safely matched; send only the complete answer for these turns.
            return DeliveryReceipt(channel="web", success=True)
        if self.outbound_gate is not None:
            await self.outbound_gate.wait("channel-web.deliver")
        corr_id = envelope.correlation_id
        delta_info = self._coalescible_delta(envelope)
        if delta_info is not None:
            sse_q = self._sse_queues.get(corr_id)
            stream = self._reply_streams.get(corr_id)
            if sse_q is None and stream is None:
                return DeliveryReceipt(
                    channel="web",
                    success=False,
                    error=f"no active SSE stream for correlation {corr_id}",
                )
            if sse_q is not None and sse_q.full():
                return DeliveryReceipt(channel="web", success=False, error="SSE queue full")
            kind, field_name, chunk = delta_info
            buf = self._delta_buffers.get(corr_id)
            if buf is not None and buf.kind != kind:
                self._flush_delta(corr_id)
                buf = None
            if buf is None:
                buf = _DeltaBuffer(kind=kind, field=field_name, chunks=[chunk], length=len(chunk), paths=list(paths))
                self._delta_buffers[corr_id] = buf
            else:
                buf.chunks.append(chunk)
                buf.length += len(chunk)
            if self._delta_coalesce_seconds <= 0 or buf.length >= self._delta_coalesce_max_chars:
                self._flush_delta(corr_id)
            elif buf.timer is None:
                buf.timer = asyncio.get_running_loop().call_later(
                    self._delta_coalesce_seconds, self._flush_delta, corr_id
                )
            return DeliveryReceipt(channel="web", success=True)

        # Non-delta barrier event: flush any pending delta chunks first to preserve strict ordering.
        self._flush_delta(corr_id)
        if self._bus:
            envelope = replace(envelope, payload={
                key: chat_attachments.redact(value, self._bus.runtime_root, paths=paths)
                if isinstance(value, str) else value for key, value in envelope.payload.items()})
        saved: DeliveryReceipt | None = None
        if _ephemeral_chat(envelope):
            # Shown on the live stream only. A journal replay after restart has no awaiting entry and would
            # otherwise store the card through reply_route.
            self._awaiting.pop(corr_id, None)
        else:
            chat_session = envelope.payload.get("chat_session_id")
            if envelope.message_type == MessageType.AGENT_REPLY and isinstance(chat_session, str) and chat_session:
                return await self._add_to_chat(chat_session, envelope)
            if envelope.message_type in _ANSWERS and (awaiting := self._awaiting.pop(corr_id, None)):
                # Saved here, not by the page: a page left before the answer came would lose it.
                session_id, message_id = awaiting
                saved = await self._add_to_chat(session_id, envelope, message_id=reply_message_id(message_id))
            elif envelope.message_type in _ANSWERS and envelope.source.agent_type == "manager":
                # A replayed request has no in-memory awaiting entry after restart.
                route = envelope.metadata.get("reply_route")
                if isinstance(route, dict):
                    session_id, message_id = route.get("session_id"), route.get("message_id")
                    if isinstance(session_id, str) and session_id and isinstance(message_id, str) and message_id:
                        saved = await self._add_to_chat(session_id, envelope, message_id=message_id)
        if corr_id not in self._sse_queues and corr_id not in self._reply_streams:
            return saved or DeliveryReceipt(
                channel="web",
                success=False,
                error=f"no active SSE stream for correlation {corr_id}",
            )

        event = self._envelope_to_sse_event(envelope)
        if saved is None:
            route = envelope.metadata.get("reply_route")
            route = route if isinstance(route, dict) else {}
            await store_envelope_body("web", envelope, str(envelope.payload.get("text") or ""),
                                      chat=str(route.get("session_id") or corr_id))
        if self.publish_sse_event(corr_id, event):
            receipt = DeliveryReceipt(channel="web", success=True)
            if saved is None:
                route = envelope.metadata.get("reply_route")
                route = route if isinstance(route, dict) else {}
                record_delivery("web", envelope, receipt, chat=str(route.get("session_id") or corr_id))
            return receipt
        return DeliveryReceipt(
            channel="web", success=False, error="SSE queue full"
        )

    async def _add_to_chat(self, session_id: str, envelope: MessageEnvelope, *,
                           message_id: str | None = None) -> DeliveryReceipt:
        """Add a reply to its chat: one that answers no message (what the Manager's Claude said on its own), or a
        message's answer (``message_id`` its ``reply_message_id``).

        A message's stream ends at its answer, so a reply of Claude's own never
        goes to one. Either is saved with the chat's other messages, then pushed
        as a ``chat.message`` event to every page that has the chat open
        (``iter_chat_events``), even when saving failed; a page that streams the
        answer already shows it under the same id.
        """
        from ...db.chat import save_message

        text = str(envelope.payload.get("text") or "")
        await store_envelope_body("web", envelope, text, chat=session_id)
        message_id = message_id or envelope.message_id
        entry_kind = envelope.payload.get("entry_kind")
        saved = {"session_id": session_id, "message_id": message_id, "role": "assistant", "content": text}
        if isinstance(entry_kind, str):
            saved["entry_kind"] = entry_kind
        receipt = DeliveryReceipt(channel="web", success=True)
        from .outbound import SupersededDelivery, body_owner

        owner = body_owner.get()
        if owner is not None:
            saved["task_run"] = owner
        try:
            await save_message(**saved)
        except SupersededDelivery:
            return DeliveryReceipt(channel="web", success=False, outcome=PostOutcome.SUPERSEDED)
        except Exception as exc:
            logger.warning("web: could not add a reply to chat %s", session_id, exc_info=True)
            receipt = DeliveryReceipt(channel="web", success=False, error=f"could not save to chat: {exc}")
            if owner is not None:
                return receipt
        self._chats.publish(session_id, {
            "kind": "chat.message",
            "payload": {"message_id": message_id, "role": "assistant", "content": text,
                        "created_at": envelope.timestamp},
        })
        record_delivery("web", envelope, DeliveryReceipt(channel="web", success=True), chat=session_id)
        return receipt

    async def publish_task_event(self, task_id: str, payload: Mapping[str, Any]) -> None:
        """Fan out an already-persisted task conversation event to open thread subscribers."""
        from ...db.chat import task_thread

        if self.outbound_gate is not None:
            await self.outbound_gate.wait("channel-web.publish_task_event")
        self._chats.publish(task_thread(task_id), {"kind": "task.event", "payload": dict(payload)})

    def iter_chat_events(self, session_id: str, *, heartbeat: float = 15.0) -> AsyncGenerator[dict[str, Any], None]:
        """The events of the chat ``session_id`` that belong to no message's stream, for as long as it is read.

        Subscribes at the call, so nothing added after it is missed; the
        stream yields a ``heartbeat`` when nothing came for ``heartbeat``
        seconds and unsubscribes once it is closed.
        """
        queue = self._chats.subscribe(session_id)

        async def events() -> AsyncGenerator[dict[str, Any], None]:
            try:
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=heartbeat)
                    except asyncio.TimeoutError:
                        yield {"kind": "heartbeat", "payload": {}}
                        continue
                    if event is None:
                        return
                    yield event
            finally:
                self._chats.unsubscribe(session_id, queue)

        return events()

    def healthcheck(self) -> dict[str, Any]:
        return {
            "channel": "web",
            "healthy": self._running,
            "active_sse_streams": len(self._sse_queues),
        }

    def has_sse_stream(self, correlation_id: str) -> bool:
        """Whether ``correlation_id`` still has a live SSE queue or active producer stream."""
        if correlation_id in self._sse_queues:
            return True
        stream = self._reply_streams.get(correlation_id)
        return stream is not None and not stream.terminal

    def has_reply_stream(self, correlation_id: str) -> bool:
        """Whether ``correlation_id`` has a producer-owned reply stream (active or within replay TTL)."""
        self._prune_expired_reply_streams()
        return correlation_id in self._reply_streams

    def _prune_expired_reply_streams(self) -> None:
        now = self._reply_clock()
        ttl = self._reply_stream_ttl
        if ttl > 0:
            for cid in list(self._reply_streams):
                st = self._reply_streams[cid]
                if st.subscribers or self._active_sse_consumers.get(cid, 0) > 0:
                    continue
                if (now - st.updated_at) > ttl:
                    self._reply_streams.pop(cid, None)
                    self._reply_evicted[cid] = max(self._reply_evicted.get(cid, 0), st.seq)
                    self._reply_seqs[cid] = max(self._reply_seqs.get(cid, 0), st.seq)
                    self._cap_reply_watermarks()

    def _cap_reply_watermarks(self) -> None:
        cap = max(self._reply_stream_max * 16, 4096)
        while len(self._reply_seqs) > cap:
            self._reply_seqs.popitem(last=False)
        while len(self._reply_evicted) > cap:
            self._reply_evicted.popitem(last=False)

    def _record_stream_event(self, correlation_id: str, event: dict[str, Any]) -> None:
        stream = self._reply_streams.get(correlation_id)
        if stream is None:
            return
        now = self._reply_clock()
        stream.record(event, now=now)
        self._reply_streams.move_to_end(correlation_id)
        self._reply_seqs[correlation_id] = stream.seq
        self._reply_seqs.move_to_end(correlation_id)
        if stream.evicted_seq > 0:
            self._reply_evicted[correlation_id] = max(self._reply_evicted.get(correlation_id, 0), stream.evicted_seq)
            self._reply_evicted.move_to_end(correlation_id)
        self._cap_reply_watermarks()

    def publish_sse_event(self, correlation_id: str, event: dict[str, Any]) -> bool:
        """Publish an event to ``correlation_id``'s producer-owned reply stream and legacy queue."""
        sse_q = self._sse_queues.get(correlation_id)
        if sse_q is not None:
            ok = _enqueue_sse_event(sse_q, event)
            if ok and not isinstance(sse_q, _ReplyBridgeQueue):
                self._record_stream_event(correlation_id, event)
            return ok
        stream = self._reply_streams.get(correlation_id)
        if stream is not None:
            self._record_stream_event(correlation_id, event)
            return True
        return False

    def replay_reply_stream(
        self,
        correlation_id: str,
        last_event_id: str,
    ) -> tuple[list[tuple[str, int, dict[str, Any]]], bool, str | None]:
        """Replay events strictly after ``last_event_id`` from ``correlation_id``'s producer stream."""
        self._prune_expired_reply_streams()
        raw = last_event_id.strip() if isinstance(last_event_id, str) else ""
        prefix = f"{correlation_id}:"
        if not raw.startswith(prefix) or not raw[len(prefix):].isdigit():
            return [], True, "stale_cursor"
        last_seq = int(raw[len(prefix):])
        stream = self._reply_streams.get(correlation_id)
        if stream is None:
            return [], True, "stream_unavailable"
        if last_seq > stream.seq:
            return [], True, "stale_cursor"
        evicted = max(stream.evicted_seq, self._reply_evicted.get(correlation_id, 0))
        if last_seq < evicted:
            return [], True, "stale_cursor"
        now = self._reply_clock()
        ttl = self._reply_stream_ttl
        if ttl > 0:
            for _, s, ts, _ in stream.events:
                if s == last_seq and (now - ts) > ttl:
                    return [], True, "ttl_expired"
        missed = [(eid, s, ts, ev) for (eid, s, ts, ev) in stream.events if s > last_seq]
        if ttl > 0 and missed and (now - missed[0][2]) > ttl:
            return [], True, "ttl_expired"
        return [(eid, s, dict(ev)) for (eid, s, _, ev) in missed], False, None

    def current_reply_event_id(self, correlation_id: str) -> str | None:
        stream = self._reply_streams.get(correlation_id)
        if stream is not None and stream.seq > 0:
            return f"{correlation_id}:{stream.seq}"
        seq = self._reply_seqs.get(correlation_id)
        return f"{correlation_id}:{seq}" if seq else None

    def on_sse_stream_closed(self, correlation_id: str, callback: Callable[[], None]) -> None:
        """Invoke ``callback`` once ``correlation_id``'s SSE queue is removed (or immediately if already gone)."""
        if correlation_id not in self._sse_queues:
            callback()
            return
        self._sse_close_callbacks.setdefault(correlation_id, []).append(callback)

    def _remove_sse_queue(self, correlation_id: str) -> None:
        self._sse_queues.pop(correlation_id, None)
        callbacks = self._sse_close_callbacks.pop(correlation_id, ())
        for callback in callbacks:
            try:
                callback()
            except Exception:
                logger.warning("web: SSE stream close callback failed for %s", correlation_id, exc_info=True)

    def _evict_idle_sse_queues(self, *, keep: str) -> None:
        """Evict oldest unattached SSE queues when past ``AWAITING_MAX``; never evict a connected consumer."""
        for cid in list(self._sse_queues):
            if len(self._sse_queues) <= AWAITING_MAX:
                break
            if cid == keep or self._active_sse_consumers.get(cid, 0) > 0:
                continue
            self._remove_sse_queue(cid)
        if len(self._sse_queues) > AWAITING_MAX:
            logger.warning(
                "web: %d SSE queues active (limit %d); preserving connected streams",
                len(self._sse_queues),
                AWAITING_MAX,
            )

    async def begin_reply(self, session_id: str | None, message_id: str | None, *, persist: bool = True) -> str:
        """Open one reply's SSE queue and, when it is stored, the awaiting entry. Publishes nothing."""
        self._prune_expired_reply_streams()
        correlation_id = str(uuid.uuid4())
        start_seq = self._reply_seqs.get(correlation_id, 0)
        stream = _ReplyStream(
            correlation_id=correlation_id,
            ring_size=self._reply_stream_ring_size,
            seq=start_seq,
            evicted_seq=self._reply_evicted.get(correlation_id, 0),
            updated_at=self._reply_clock(),
        )
        while len(self._reply_streams) >= self._reply_stream_max:
            evicted_cid = next(
                (
                    cid
                    for cid, st in self._reply_streams.items()
                    if not st.subscribers and self._active_sse_consumers.get(cid, 0) <= 0
                ),
                None,
            )
            if evicted_cid is None:
                break
            old_st = self._reply_streams.pop(evicted_cid)
            self._reply_evicted[evicted_cid] = max(self._reply_evicted.get(evicted_cid, 0), old_st.seq)
            self._reply_seqs[evicted_cid] = max(self._reply_seqs.get(evicted_cid, 0), old_st.seq)
            self._cap_reply_watermarks()
        self._reply_streams[correlation_id] = stream
        self._sse_queues[correlation_id] = _ReplyBridgeQueue(
            maxsize=1000,
            on_publish=lambda ev, cid=correlation_id: self._record_stream_event(cid, ev),
        )
        if len(self._sse_queues) > AWAITING_MAX:  # prefer evicting streams that never connected
            self._evict_idle_sse_queues(keep=correlation_id)
        if session_id and message_id and persist:
            self._awaiting[correlation_id] = (session_id, message_id)
            while len(self._awaiting) > AWAITING_MAX:  # answers that never came
                self._awaiting.popitem(last=False)
        return correlation_id

    # --- Inbound: HTTP → Bus ---

    async def handle_user_message(
        self,
        *,
        text: str,
        session_id: str | None = None,
        goal_id: str | None = None,
        language: str = "zh",
        attachments: list[dict[str, Any]] | None = None,
        target: AgentAddress = MANAGER_ADDRESS,
        message_id: str | None = None,
        supplement_id: int | None = None,
        new_session_profile_id: str | None = None,
        client: Mapping[str, str] | None = None,
        persist: bool = True,
        delivery: str | None = None,
    ) -> dict[str, str]:
        """Send a chat message (``message_id``, in the chat ``session_id``) to its agent; its answer is saved to
        that chat under ``reply_message_id(message_id)``. ``supplement_id``: a message to a task's Planner, stored
        as that supplement of the task. ``client`` (``id``, ``name``): the API client it comes from."""
        assert self._bus is not None
        correlation_id = await self.begin_reply(session_id, message_id, persist=persist)
        paths = [item["path"] for item in attachments or []
                 if isinstance(item, dict) and isinstance(item.get("path"), str)]
        if paths:
            self._attachment_paths[correlation_id] = paths
            while len(self._attachment_paths) > AWAITING_MAX:
                self._attachment_paths.popitem(last=False)

        envelope = MessageEnvelope.create(
            source=self._address,
            target=target,
            message_type=MessageType.USER_MESSAGE,
            payload={
                "text": text,
                "language": language,
                "attachments": attachments or [],
                "channel_context": {
                    "session_id": session_id,
                    "goal_id": goal_id,
                    "client_message_id": message_id,  # what the page's Stop button names (POST /api/chat/stop)
                    **({"client": {"id": client["id"], "name": client["name"]}} if client is not None else {}),
                },
                **({"supplement_id": supplement_id} if supplement_id is not None else {}),
                **({"delivery": delivery} if delivery is not None else {}),
                **({"new_session_profile_id": new_session_profile_id} if new_session_profile_id else {}),
            },
            correlation_id=correlation_id,
            metadata={"origin_channel_id": self.channel_id},
        )
        await self._bus.publish(envelope)

        return {
            "correlation_id": correlation_id,
        }

    async def iter_sse_events(
        self,
        correlation_id: str,
        timeout: float = 300.0,
        *,
        heartbeat: float = 15.0,
        after_seq: int = 0,
        preserve_on_disconnect: bool = False,
        include_event_id: bool = False,
    ) -> AsyncIterator[dict[str, Any]]:
        self._prune_expired_reply_streams()
        sse_q = self._sse_queues.get(correlation_id)
        stream = self._reply_streams.get(correlation_id)
        use_producer_stream = stream is not None and (sse_q is None or isinstance(sse_q, _ReplyBridgeQueue))

        if not use_producer_stream:
            if sse_q is None:
                return
            self._active_sse_consumers[correlation_id] = self._active_sse_consumers.get(correlation_id, 0) + 1
            loop = asyncio.get_running_loop()
            deadline = loop.time() + timeout
            heartbeat_interval = heartbeat
            last_heartbeat = loop.time()
            try:
                while loop.time() < deadline:
                    remaining = deadline - loop.time()
                    try:
                        event = await asyncio.wait_for(
                            sse_q.get(), timeout=min(1.0, heartbeat_interval, remaining)
                        )
                        deadline = loop.time() + timeout
                        yield event
                        if event.get("kind") in _TERMINAL_SSE_KINDS:
                            break
                    except asyncio.TimeoutError:
                        now = loop.time()
                        if now < deadline and now - last_heartbeat >= heartbeat_interval:
                            yield {"kind": "heartbeat", "payload": {}}
                            last_heartbeat = now
            finally:
                remaining_consumers = self._active_sse_consumers.get(correlation_id, 0) - 1
                if remaining_consumers > 0:
                    self._active_sse_consumers[correlation_id] = remaining_consumers
                else:
                    self._active_sse_consumers.pop(correlation_id, None)
                if remaining_consumers <= 0 and self._sse_queues.get(correlation_id) is sse_q:
                    self._cancel_delta(correlation_id)
                    self._remove_sse_queue(correlation_id)
            return

        assert stream is not None
        sub_q: asyncio.Queue[tuple[str, int, dict[str, Any]]] = asyncio.Queue(maxsize=1000)
        stream.subscribers.add(sub_q)
        self._active_sse_consumers[correlation_id] = self._active_sse_consumers.get(correlation_id, 0) + 1
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        heartbeat_interval = heartbeat
        last_heartbeat = loop.time()
        saw_terminal = False
        timed_out = False
        last_yielded_seq = max(0, int(after_seq))

        def _format_ev(eid: str, ev: dict[str, Any]) -> dict[str, Any]:
            if include_event_id:
                return {**ev, "_event_id": eid}
            return ev

        try:
            # Snapshot buffered events already produced before attaching this subscriber.
            initial_snapshot = [
                (eid, s, dict(ev)) for (eid, s, _, ev) in stream.events if s > last_yielded_seq
            ]
            for eid, s, ev in initial_snapshot:
                last_yielded_seq = max(last_yielded_seq, s)
                yield _format_ev(eid, ev)
                if ev.get("kind") in _TERMINAL_SSE_KINDS:
                    saw_terminal = True
                    return
            if stream.terminal:
                saw_terminal = True
                return

            while loop.time() < deadline:
                remaining = deadline - loop.time()
                try:
                    eid, s, event = await asyncio.wait_for(
                        sub_q.get(), timeout=min(1.0, heartbeat_interval, remaining)
                    )
                    if s <= last_yielded_seq:
                        continue
                    last_yielded_seq = s
                    deadline = loop.time() + timeout
                    yield _format_ev(eid, event)
                    if event.get("kind") in _TERMINAL_SSE_KINDS:
                        saw_terminal = True
                        break
                except asyncio.TimeoutError:
                    now = loop.time()
                    if now < deadline and now - last_heartbeat >= heartbeat_interval:
                        yield {"kind": "heartbeat", "payload": {}}
                        last_heartbeat = now
            else:
                timed_out = not saw_terminal
        finally:
            stream.subscribers.discard(sub_q)
            remaining_consumers = self._active_sse_consumers.get(correlation_id, 0) - 1
            if remaining_consumers > 0:
                self._active_sse_consumers[correlation_id] = remaining_consumers
            else:
                self._active_sse_consumers.pop(correlation_id, None)
            should_cleanup_queue = saw_terminal or timed_out or not preserve_on_disconnect
            if should_cleanup_queue and remaining_consumers <= 0 and sse_q is not None and self._sse_queues.get(correlation_id) is sse_q:
                self._cancel_delta(correlation_id)
                self._remove_sse_queue(correlation_id)

    def close_sse_stream(self, correlation_id: str, *, force: bool = False) -> None:
        if self._active_sse_consumers.get(correlation_id, 0) > 0:
            return
        stream = self._reply_streams.get(correlation_id)
        if not force and stream is not None and not stream.terminal:
            return
        self._cancel_delta(correlation_id)
        self._remove_sse_queue(correlation_id)

    # --- Outbound: Bus → SSE ---

    async def _outbound_loop(self) -> None:
        assert self._bus is not None
        try:
            # settle=False: a message is marked delivered only after it was handed to the SSE stream, not when
            # the loop is cancelled mid-body, so a stop never replays an answer after a restart.
            async for envelope in self._bus.subscribe(self.channel_id, settle=False):
                if not self._running:
                    break
                await self.deliver(envelope)
                # Register without yielding so a stop cannot drop the mark, then wait for delivered.txt to flush
                # before taking the next envelope.
                if (settlement := settle_sent(self._bus, envelope)) is not None:
                    await settlement
        except asyncio.CancelledError:
            pass

    @staticmethod
    def _envelope_to_sse_event(envelope: MessageEnvelope) -> dict[str, Any]:
        match envelope.message_type:
            case MessageType.AGENT_REPLY:
                return {
                    "kind": "answer.final",
                    "payload": {
                        "text": envelope.payload.get("text", ""),
                        "response": {"message": envelope.payload.get("text", "")},
                        "outcome": envelope.payload.get("outcome", "answered"),
                    },
                }
            case MessageType.STATUS_UPDATE:
                turn_started = envelope.payload.get("turn_started")
                if isinstance(turn_started, dict):
                    return {
                        "kind": "turn.started",
                        "payload": {
                            "can_stop": bool(turn_started.get("can_stop", False)),
                            "can_steer": bool(turn_started.get("can_steer", False)),
                        },
                    }
                thinking_delta = envelope.payload.get("thinking_delta")
                if isinstance(thinking_delta, str) and thinking_delta:
                    return {
                        "kind": "answer.thinking",
                        "payload": {"delta": thinking_delta},
                    }
                tool_start = envelope.payload.get("tool_start")
                if isinstance(tool_start, dict):
                    return {
                        "kind": "agent.tool.start",
                        "payload": {
                            "tool_use_id": str(tool_start.get("tool_use_id") or ""),
                            "name": str(tool_start.get("name") or ""),
                            "label": str(tool_start.get("label") or ""),
                        },
                    }
                record = envelope.payload.get("tool_record")
                if isinstance(record, dict):
                    return {"kind": "agent.tool", "payload": {
                        "tool_use_id": record.get("tool_use_id", ""), "name": record.get("name", ""),
                        "args": record.get("args", ""), "result": record.get("result", ""),
                        "is_error": bool(record.get("is_error", False))}}
                task_event = envelope.payload.get("task_event")
                if isinstance(task_event, dict):
                    return {"kind": "task.event", "payload": task_event}
                if envelope.payload.get("delta"):
                    return {
                        "kind": "answer.delta",
                        "payload": {"text": envelope.payload.get("text", "")},
                    }
                return {
                    "kind": "agent.phase",
                    # What the agent is doing (``activity``: thinking or tool, with the tool's name), when it says.
                    "payload": {"label": envelope.payload.get("text", ""),
                                **{key: envelope.payload[key] for key in ("activity", "tool", "steer")
                                   if envelope.payload.get(key)}},
                }
            case MessageType.CLARIFICATION_REQUEST:
                return {
                    "kind": "answer.final",
                    "payload": {
                        "text": envelope.payload.get("text", ""),
                        "response": {"message": envelope.payload.get("text", "")},
                        "outcome": envelope.payload.get("outcome", "answered"),
                    },
                }
            case _:
                return {
                    "kind": "system.event",
                    "payload": {
                        "type": envelope.message_type.value,
                        **envelope.payload,
                    },
                }
