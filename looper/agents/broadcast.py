"""In-process SSE broadcaster with monotonic event IDs and bounded replay buffer.

Modeled after ARTEX's broadcast.go: each task gets a set of subscriber queues.
Publishing is non-blocking — if a subscriber's buffer is full the event is
dropped and the client catches up via ``Last-Event-ID`` replay or a resync
snapshot.

Each published event receives a process-unique ``<server_epoch>:<seq>`` event ID
and is kept in a bounded ring buffer (default ``maxlen=500``) so mobile clients
reconnecting after background suspension can replay missed events in order or
receive an explicit ``resync_required`` signal.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

_BUFFER_SIZE = 256
DEFAULT_RING_SIZE = 500
DEFAULT_RING_TTL_SECONDS = 300.0
DEFAULT_MAX_TASK_RINGS = 256


class Broadcaster:
    """Fan-out activity events to SSE subscribers, with bounded replay and device stream tracking."""

    def __init__(
        self,
        *,
        ring_size: int = DEFAULT_RING_SIZE,
        max_task_rings: int = DEFAULT_MAX_TASK_RINGS,
        ttl_seconds: float = DEFAULT_RING_TTL_SECONDS,
        epoch: str | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ring_size = max(1, int(ring_size))
        self._max_task_rings = max(1, int(max_task_rings))
        self._ttl_seconds = max(0.0, float(ttl_seconds))
        self._clock = clock
        self._epoch = epoch or secrets.token_hex(6)
        self._seq = 0
        # Per-task queues carrying event dicts (or None on task close).
        self._subs: dict[str, set[asyncio.Queue[dict[str, Any] | None]]] = {}
        # Subset of queues in ``_subs`` opted into full structured activity rows (zero-PG Activity SSE).
        self._structured_subs: set[asyncio.Queue[Any]] = set()
        # Event-ID-aware subscribers: task_id (or "*" for all tasks) -> queues of (event_id, task_id, event) | None.
        self._id_subs: dict[str, set[asyncio.Queue[tuple[str, str, dict[str, Any]] | None]]] = {}
        # Device-owned queues so revoking a mobile device closes all of its live SSE streams immediately.
        self._device_queues: dict[str, set[asyncio.Queue[Any]]] = {}
        # Bounded ring buffers for Last-Event-ID replay (LRU-capped per-task rings, with monotonic timestamps).
        self._ring: deque[tuple[str, int, float, str, dict[str, Any]]] = deque(maxlen=self._ring_size)
        self._evicted_seq = 0
        self._task_rings: OrderedDict[str, deque[tuple[str, int, float, dict[str, Any]]]] = OrderedDict()
        self._task_evicted_seq: dict[str, int] = {}
        self._task_ring_origin_seq: dict[str, int] = {}
        self._lru_evicted_watermark = 0
        # Queues that dropped at least one event due to backpressure, so consumers know to catch up from DB.
        self._overflowed: set[asyncio.Queue[Any]] = set()

    @property
    def server_epoch(self) -> str:
        return self._epoch

    @property
    def seq(self) -> int:
        return self._seq

    @property
    def current_event_id(self) -> str:
        return f"{self._epoch}:{self._seq}"

    @staticmethod
    def parse_event_id(event_id: str | None) -> tuple[str, int] | None:
        """Parse ``<epoch>:<seq>``; returns ``None`` if not in epoch:seq format."""
        if not isinstance(event_id, str):
            return None
        raw = event_id.strip()
        if ":" not in raw:
            return None
        epoch, _, seq_str = raw.partition(":")
        if not epoch or not seq_str.isdigit():
            return None
        return epoch, int(seq_str)

    def _register_device_queue(self, device_id: str | None, q: asyncio.Queue[Any]) -> None:
        if device_id:
            self._device_queues.setdefault(device_id, set()).add(q)

    def _unregister_device_queue(self, device_id: str | None, q: asyncio.Queue[Any]) -> None:
        if device_id:
            qs = self._device_queues.get(device_id)
            if qs:
                qs.discard(q)
                if not qs:
                    del self._device_queues[device_id]

    def subscribe(self, task_id: str, *, device_id: str | None = None) -> asyncio.Queue[dict[str, Any] | None]:
        q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=_BUFFER_SIZE)
        self._subs.setdefault(task_id, set()).add(q)
        self._register_device_queue(device_id, q)
        return q

    def consume_overflow(self, q: asyncio.Queue[Any]) -> bool:
        """Return True (and clear the flag) if ``q`` dropped any event since the last check."""
        if q in self._overflowed:
            self._overflowed.discard(q)
            return True
        return False

    def unsubscribe(
        self,
        task_id: str,
        q: asyncio.Queue[dict[str, Any] | None],
        *,
        device_id: str | None = None,
    ) -> None:
        subs = self._subs.get(task_id)
        if subs:
            subs.discard(q)
            if not subs:
                del self._subs[task_id]
        self._overflowed.discard(q)
        self._structured_subs.discard(q)
        self._unregister_device_queue(device_id, q)

    def subscribe_events(
        self,
        task_id: str = "*",
        *,
        device_id: str | None = None,
    ) -> asyncio.Queue[tuple[str, str, dict[str, Any]] | None]:
        """Subscribe to ``(event_id, task_id, event)`` tuples (``"*"`` receives all tasks)."""
        q: asyncio.Queue[tuple[str, str, dict[str, Any]] | None] = asyncio.Queue(maxsize=_BUFFER_SIZE)
        self._id_subs.setdefault(task_id, set()).add(q)
        self._register_device_queue(device_id, q)
        return q

    def unsubscribe_events(
        self,
        q: asyncio.Queue[tuple[str, str, dict[str, Any]] | None],
        *,
        task_id: str = "*",
        device_id: str | None = None,
    ) -> None:
        subs = self._id_subs.get(task_id)
        if subs:
            subs.discard(q)
            if not subs:
                del self._id_subs[task_id]
        self._overflowed.discard(q)
        self._unregister_device_queue(device_id, q)

    def subscribe_activity(self, task_id: str, *, device_id: str | None = None) -> asyncio.Queue[dict[str, Any] | None]:
        """Subscribe to structured activity payloads for ``task_id`` (falls back to raw event if no structured row)."""
        q = self.subscribe(task_id, device_id=device_id)
        self._structured_subs.add(q)
        return q

    def unsubscribe_activity(
        self,
        task_id: str,
        q: asyncio.Queue[dict[str, Any] | None],
        *,
        device_id: str | None = None,
    ) -> None:
        self._structured_subs.discard(q)
        self.unsubscribe(task_id, q, device_id=device_id)

    def publish(self, task_id: str, event: dict[str, Any], *, activity_row: dict[str, Any] | None = None) -> str:
        """Record the event in the ring buffer with a monotonic ``<epoch>:<seq>`` ID and fan out."""
        self._seq += 1
        seq = self._seq
        now = self._clock()
        event_id = f"{self._epoch}:{seq}"
        snapshot = dict(activity_row if activity_row is not None else event)

        if len(self._ring) == self._ring_size:
            self._evicted_seq = max(self._evicted_seq, self._ring[0][1])
        self._ring.append((event_id, seq, now, task_id, snapshot))

        if task_id != "*":
            task_ring = self._task_rings.get(task_id)
            if task_ring is None:
                while len(self._task_rings) >= self._max_task_rings:
                    evicted_tid, evicted_ring = self._task_rings.popitem(last=False)
                    self._task_evicted_seq.pop(evicted_tid, None)
                    self._task_ring_origin_seq.pop(evicted_tid, None)
                    if evicted_ring:
                        self._lru_evicted_watermark = max(self._lru_evicted_watermark, evicted_ring[-1][1])
                task_ring = deque(maxlen=self._ring_size)
                self._task_rings[task_id] = task_ring
                self._task_ring_origin_seq[task_id] = seq - 1
            else:
                self._task_rings.move_to_end(task_id)
            if len(task_ring) == self._ring_size:
                self._task_evicted_seq[task_id] = max(self._task_evicted_seq.get(task_id, 0), task_ring[0][1])
            task_ring.append((event_id, seq, now, snapshot))

        subs = self._subs.get(task_id)
        if subs:
            for q in list(subs):
                payload = activity_row if (activity_row is not None and q in self._structured_subs) else event
                try:
                    q.put_nowait(payload)
                except asyncio.QueueFull:
                    self._overflowed.add(q)
                    logger.debug("dropping event for slow subscriber on task %s", task_id)

        envelope = (event_id, task_id, snapshot)
        keys = ("*",) if task_id == "*" else (task_id, "*")
        for key in keys:
            id_subs = self._id_subs.get(key)
            if not id_subs:
                continue
            for q in list(id_subs):
                try:
                    q.put_nowait(envelope)
                except asyncio.QueueFull:
                    self._overflowed.add(q)
                    logger.debug("dropping event %s for slow subscriber on %s", event_id, key)
        if task_id != "*":
            try:
                from . import projects as _projects
                _projects.invalidate_task_detail_cache(task_id)
            except Exception:
                pass
        return event_id

    def publish_topic(self, topic: str, payload: dict[str, Any], *, task_id: str = "*") -> str:
        """Record and fan out a typed topic event (storing ``type: topic``) in the monotonic ring buffer."""
        event = dict(payload)
        event["type"] = topic
        return self.publish(task_id, event)

    def announce_draining(self, *, reason: str = "restart", retry_ms: int = 1500) -> str:
        """Broadcast ``server_draining`` to all online SSE subscribers before graceful drain/restart."""
        return self.publish_topic(
            "server_draining",
            {
                "reason": str(reason or "restart"),
                "retry_ms": max(500, min(int(retry_ms), 10000)),
                "server_epoch": self._epoch,
                "seq": self._seq,
            },
            task_id="*",
        )

    def replay_since_with_reason(
        self,
        last_event_id: str,
        *,
        task_id: str | None = None,
    ) -> tuple[list[tuple[str, str, dict[str, Any]]], bool, str | None]:
        """Replay events strictly after ``last_event_id``, returning ``(events, resync_required, reason)``.

        Reasons when ``resync_required`` is True:
        - ``"epoch_mismatch"``: server restarted with a new epoch.
        - ``"stale_cursor"``: malformed cursor, future seq, or evicted from bounded ring.
        - ``"ttl_expired"``: cursor or missed events exceed ``ttl_seconds`` (default 300s).
        """
        parsed = self.parse_event_id(last_event_id)
        if parsed is None:
            return [], True, "stale_cursor"
        epoch, last_seq = parsed
        if epoch != self._epoch:
            return [], True, "epoch_mismatch"
        if last_seq > self._seq:
            return [], True, "stale_cursor"

        now = self._clock()
        ttl = self._ttl_seconds

        if task_id is not None and task_id != "*":
            evicted = self._task_evicted_seq.get(task_id, 0)
            if last_seq < evicted:
                return [], True, "stale_cursor"
            ring = self._task_rings.get(task_id)
            ring_origin = self._task_ring_origin_seq.get(task_id, 0)
            # When the per-task ring is absent (never seen or LRU-evicted) or was recreated after
            # an LRU eviction that could have dropped events after ``last_seq``, fall back to the
            # global ring to prove completeness or signal ``resync_required``.
            task_ring_incomplete = (
                ring is None
                or (self._lru_evicted_watermark > 0 and last_seq < ring_origin and last_seq < self._lru_evicted_watermark)
            )
            if task_ring_incomplete:
                if last_seq < self._evicted_seq:
                    return [], True, "stale_cursor"
                if ttl > 0 and self._ring:
                    for _, s, ts, _, _ in self._ring:
                        if s == last_seq and (now - ts) > ttl:
                            return [], True, "ttl_expired"
                if last_seq == self._seq:
                    return [], False, None
                missed_global = [
                    (eid, s, ts, ev)
                    for (eid, s, ts, tid, ev) in self._ring
                    if tid == task_id and s > last_seq
                ]
                if ttl > 0 and missed_global and (now - missed_global[0][2]) > ttl:
                    return [], True, "ttl_expired"
                return [(eid, task_id, dict(ev)) for (eid, _, _, ev) in missed_global], False, None
            if ttl > 0:
                for _, s, ts, _ in ring:
                    if s == last_seq and (now - ts) > ttl:
                        return [], True, "ttl_expired"
            missed_task = [(eid, s, ts, ev) for (eid, s, ts, ev) in ring if s > last_seq]
            if ttl > 0 and missed_task and (now - missed_task[0][2]) > ttl:
                return [], True, "ttl_expired"
            return [(eid, task_id, dict(ev)) for (eid, _, _, ev) in missed_task], False, None

        if last_seq < self._evicted_seq:
            return [], True, "stale_cursor"
        if ttl > 0 and self._ring:
            for _, s, ts, _, _ in self._ring:
                if s == last_seq and (now - ts) > ttl:
                    return [], True, "ttl_expired"
        if last_seq == self._seq:
            return [], False, None
        missed = [(eid, s, ts, tid, ev) for (eid, s, ts, tid, ev) in self._ring if s > last_seq]
        if ttl > 0 and missed and (now - missed[0][2]) > ttl:
            return [], True, "ttl_expired"
        return [(eid, tid, dict(ev)) for (eid, _, _, tid, ev) in missed], False, None

    def replay_since(
        self,
        last_event_id: str,
        *,
        task_id: str | None = None,
    ) -> tuple[list[tuple[str, str, dict[str, Any]]], bool]:
        """Replay events strictly after ``last_event_id``.

        Returns ``(events, resync_required)`` where each item is ``(event_id, task_id, payload)``.
        When the epoch mismatches (server restarted), ``seq`` is ahead of the server, events
        after ``seq`` have already been evicted from the ring buffer, or the replay window TTL
        has expired, returns ``([], True)``.
        """
        events, needs_resync, _ = self.replay_since_with_reason(last_event_id, task_id=task_id)
        return events, needs_resync

    def _enqueue_close_sentinel(self, q: asyncio.Queue[Any]) -> None:
        """Reliably deliver the ``None`` close sentinel, making room if ``q`` is full and marking overflow."""
        try:
            q.put_nowait(None)
            return
        except asyncio.QueueFull:
            self._overflowed.add(q)
        try:
            q.get_nowait()
        except asyncio.QueueEmpty:
            pass
        try:
            q.put_nowait(None)
        except asyncio.QueueFull:
            pass

    def close_task(self, task_id: str) -> None:
        """Signal all subscribers for a task that the stream is done."""
        try:
            from . import projects as _projects
            _projects.invalidate_task_detail_cache(task_id)
        except Exception:
            pass
        subs = self._subs.pop(task_id, None)
        if subs:
            for q in subs:
                self._structured_subs.discard(q)
                self._enqueue_close_sentinel(q)
        id_subs = self._id_subs.pop(task_id, None)
        if id_subs:
            for q in id_subs:
                self._enqueue_close_sentinel(q)

    def close_device(self, device_id: str) -> int:
        """Signal all SSE queues registered to ``device_id`` to terminate immediately."""
        queues = self._device_queues.pop(device_id, None)
        if not queues:
            return 0
        closed = 0
        for q in list(queues):
            closed += 1
            self._enqueue_close_sentinel(q)
        return closed
