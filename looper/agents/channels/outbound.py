"""Default-off outbound delivery: rate control and durable, keyed messages."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import math
import random
import threading
import time
from collections import Counter, OrderedDict, deque
from collections.abc import Awaitable, Callable
from contextvars import Context, ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from typing import Any
from uuid import uuid4
from weakref import WeakSet, WeakValueDictionary

import httpx

from ..self_check import is_unreachable_database_error
from ..supervisor import cancel_tasks
from ...db import channel_outbox
from .base import PostOutcome, PostReceipt, transport_receipt
from . import outbound_metrics
from .outbound_metrics import EventKind
from .lark_api import LarkApiError, MAX_RETRY_HINT
from .lark_cli import LarkCliError, MESSAGE_GONE_CODES, TIMEOUT
from .startup_gate import OutboundStartupGate

logger = logging.getLogger(__name__)
BACKOFF = (1, 2, 4, 8, 16)
JITTER = 0.2
MAX_RETRIES = 5
NOTICE_MAX_REOPENS = 3
BREAKER_FAILURES = 5
BREAKER_WINDOW = 30
BREAKER_OPEN = 60
BREAKER_RECHECK_SECONDS = 1
SEND_WAIT_SECONDS = 30
# Lark stores this key as the message uuid. The platform treats one uuid as the
# same send for one hour; recovery retries a stamped Lark row only while its
# timestamp is strictly inside that window.
KEYED_DEDUPE_WINDOW = 3600
MAX_BACKOFF = 60
DELIVERY_DEADLINE = 900
OFF_RECOVERY_TIMEOUT = 30
STATE_WRITE_TIMEOUT = 5
TELEGRAM_STOP_WAIT_SECONDS = 5
# Leave time to cancel workers and close transports before the service backstop.
STOP_CLEANUP_RESERVE_SECONDS = 0.1
# Keep the last edit timestamp per message across completed flushes so edit intervals still apply
# without retaining finished tasks or closures in Gateway._edits.
_EDIT_HISTORY_MAX = 1000


# None for ordinary traffic. A body send can reopen only the part it durably recorded as rejected.
body_post_retry: ContextVar[bool | None] = ContextVar("body_post_retry", default=None)
body_owner: ContextVar[tuple[str, int] | None] = ContextVar("body_owner", default=None)
body_deadline: ContextVar[float | None] = ContextVar("body_deadline", default=None)
_platform_check: ContextVar[Callable[[], Awaitable[None]] | None] = ContextVar("platform_check", default=None)

# In-process send-authorization revocation and per-task transport-entry handover lock.
# Revocation updates acquire only ``_auth_registry_lock`` (microseconds, never across subprocess.Popen)
# so callers on the asyncio event loop never stall if a spawn hangs. Per-task handoff locks live in a
# WeakValueDictionary and bounded revocation sets prevent unbounded memory growth.
_REVOKED_ENTRIES_MAX = 4096
_auth_registry_lock = threading.Lock()


class _HandoffLock:
    __slots__ = ("lock", "__weakref__")

    def __init__(self) -> None:
        self.lock = threading.Lock()


_task_handoff_locks: WeakValueDictionary[str, _HandoffLock] = WeakValueDictionary()
_revoked_runs: OrderedDict[tuple[str, int], None] = OrderedDict()
_stopped_tasks: OrderedDict[str, None] = OrderedDict()
_live_outboxes: WeakSet[Any] = WeakSet()


def _task_handoff_lock(task_id: str) -> _HandoffLock:
    with _auth_registry_lock:
        holder = _task_handoff_locks.get(task_id)
        if holder is None:
            holder = _HandoffLock()
            _task_handoff_locks[task_id] = holder
        return holder


@contextlib.contextmanager
def send_handoff_lock(owner: tuple[str, int] | None):
    """Serialize concurrent worker-thread launches for the same task without blocking the event loop."""
    if owner is None:
        yield
        return
    holder = _task_handoff_lock(owner[0])
    holder.lock.acquire()
    try:
        yield
    finally:
        holder.lock.release()


def _wake_live_outboxes() -> None:
    for box in list(_live_outboxes):
        try:
            loop = getattr(box, "_loop", None)
            if loop is not None and loop.is_running():
                loop.call_soon_threadsafe(box._wake.set)
            else:
                box._wake.set()
        except Exception:
            pass


def revoke_send_authorization(task_id: str, run_no: int | None = None) -> None:
    """Immediately revoke outbound send authorization for ``task_id`` (or its specific ``run_no``).

    Never waits on subprocess.Popen locks so event-loop callers remain non-blocking; any launch
    that has not yet entered transport sees the revocation and aborts, while a launch already
    inside the platform finishes naturally.
    """
    with _auth_registry_lock:
        if run_no is not None:
            key = (task_id, int(run_no))
            _revoked_runs[key] = None
            _revoked_runs.move_to_end(key)
            while len(_revoked_runs) > _REVOKED_ENTRIES_MAX:
                _revoked_runs.popitem(last=False)
        else:
            _stopped_tasks[task_id] = None
            _stopped_tasks.move_to_end(task_id)
            while len(_stopped_tasks) > _REVOKED_ENTRIES_MAX:
                _stopped_tasks.popitem(last=False)
    _wake_live_outboxes()


def clear_task_stop_revocation(task_id: str, *, previous_run_no: int | None = None) -> None:
    """On restart to a new run: keep ``previous_run_no`` revoked and lift task-wide stop revocation."""
    with _auth_registry_lock:
        _stopped_tasks.pop(task_id, None)
        if previous_run_no is not None:
            key = (task_id, int(previous_run_no))
            _revoked_runs[key] = None
            _revoked_runs.move_to_end(key)
            while len(_revoked_runs) > _REVOKED_ENTRIES_MAX:
                _revoked_runs.popitem(last=False)
    _wake_live_outboxes()


def clear_task_revocations(task_id: str) -> None:
    """Clear any in-memory revocations for a freshly created task id."""
    with _auth_registry_lock:
        _stopped_tasks.pop(task_id, None)
        for key in [pair for pair in _revoked_runs if pair[0] == task_id]:
            _revoked_runs.pop(key, None)


def is_send_revoked(task_id: str, run_no: int) -> bool:
    with _auth_registry_lock:
        return task_id in _stopped_tasks or (task_id, int(run_no)) in _revoked_runs


durable_post: ContextVar[bool] = ContextVar("durable_post", default=False)


@contextlib.contextmanager
def require_durable_post():
    token = durable_post.set(True)
    try:
        yield
    finally:
        durable_post.reset(token)


class SupersededDelivery(Exception):
    """The owning task has restarted before platform entry."""


def superseded_receipt():
    return PostReceipt(False, error="task run was superseded", outcome=PostOutcome.SUPERSEDED)


async def authorize_send(
    *,
    owner: tuple[str, int] | None = None,
    conn: Any = None,
) -> None:
    """Authorize a send at its transport's final boundary, raising ``SupersededDelivery`` when stale.

    Every outbound transport calls this single function immediately before leaving the process
    (or inside the same transaction as the chat INSERT, for Web). A send with no bound task run
    and no outbox claim check is an ordinary message and is always authorized.
    """
    check = _platform_check.get()
    bound = owner if owner is not None else body_owner.get()
    if bound is not None and is_send_revoked(*bound):
        raise SupersededDelivery
    if owner is None and check is not None:
        await check()
        return
    if bound is None:
        return
    task_id, run_no = bound
    if conn is not None:
        ok = await conn.fetchval(
            "SELECT 1 FROM tasks WHERE id = $1 AND run_no = $2 "
            "AND status NOT IN ('stopped', 'cancelled') FOR SHARE",
            task_id, run_no,
        ) is not None
    else:
        from ...db.task_delivery import is_current_run

        ok = await is_current_run(task_id, run_no)
    if not ok:
        raise SupersededDelivery


@contextlib.contextmanager
def body_post(*, retry_rejected: bool, owner: tuple[str, int] | None = None, deadline: float | None = None):
    token = body_post_retry.set(retry_rejected)
    binding = body_owner.set(owner)
    budget = body_deadline.set(deadline)
    try:
        yield
    finally:
        body_deadline.reset(budget)
        body_owner.reset(binding)
        body_post_retry.reset(token)


@dataclass
class OutboxShutdownBudget:
    service_deadline: float = math.inf
    settle_until: float = math.inf

    def remaining_grace(self, now: float) -> float:
        # A service can stop several Telegram outboxes in sequence.
        self.settle_until = min(self.settle_until, now + TELEGRAM_STOP_WAIT_SECONDS)
        return min(self.settle_until, self.service_deadline - STOP_CLEANUP_RESERVE_SECONDS) - now


outbox_shutdown_budget: ContextVar[OutboxShutdownBudget | None] = ContextVar('outbox_shutdown_budget', default=None)


class ErrorClass(StrEnum):
    RATE_LIMITED = 'rate_limited'
    REJECTED = 'rejected'
    TRANSIENT = 'transient'
    UNKNOWN = 'unknown'


class WriteKind(StrEnum):
    SEND = 'send'
    REPLY = 'reply'
    EDIT = 'edit'
    DELETE = 'delete'
    REACT = 'react'


class OutboxSource(StrEnum):
    ANSWER = 'answer'
    NOTICE = 'notice'
    PROGRESS = 'progress'
    POST = 'post'
    NOTIFY = 'notify'


class OutboundProtocol(StrEnum):
    LARK = 'lark'
    TELEGRAM = 'telegram'


def classify(exc: Exception) -> tuple[ErrorClass, float | None]:
    from .telegram_request import TelegramWriteError

    if isinstance(exc, TelegramWriteError):
        return exc.error_class, exc.retry_after
    retry_after = getattr(exc, 'retry_after', None)
    if isinstance(exc, LarkApiError):
        status = exc.http_status
        if status == 429:
            return ErrorClass.RATE_LIMITED, retry_after
        if isinstance(exc.__cause__, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
            return ErrorClass.TRANSIENT, None
    if isinstance(exc, LarkCliError):
        if exc.code in {230020, 99991400}:
            return ErrorClass.RATE_LIMITED, retry_after
        if isinstance(exc, LarkApiError) and exc.http_status is not None and 400 <= exc.http_status < 500:
            return (ErrorClass.UNKNOWN if exc.http_status == 408 else ErrorClass.REJECTED), None
        # refused includes not_sent in the legacy transport; a call that never
        # started is safe to retry rather than a permanent platform rejection.
        if exc.refused and not exc.not_sent:
            return ErrorClass.REJECTED, None
        if exc.not_sent:
            return ErrorClass.TRANSIENT, None
        if exc.error_type == TIMEOUT:
            return ErrorClass.UNKNOWN, None
    return ErrorClass.UNKNOWN, None


def derived_key(channel_id: str, envelope_message_id: str, part: int) -> str:
    return hashlib.sha256(f'{channel_id}|{envelope_message_id}|{part}'.encode()).hexdigest()[:32]


def backoff(attempt: int, retry_after: float | None = None) -> float:
    delay = BACKOFF[min(max(attempt - 1, 0), len(BACKOFF) - 1)] * random.uniform(1 - JITTER, 1 + JITTER)
    if (isinstance(retry_after, bool) or not isinstance(retry_after, (int, float))
            or not 0 <= retry_after <= MAX_RETRY_HINT or not math.isfinite(retry_after)):
        retry_after = 0
    return min(MAX_BACKOFF, max(delay, retry_after))


class TokenBucket:
    def __init__(self, rate: float, capacity: float, clock=time.monotonic, *, sleep=asyncio.sleep):
        if rate <= 0 or capacity < 1:
            raise ValueError('rate must be positive and capacity must be at least one')
        self.rate, self.capacity, self.clock, self.sleep = rate, capacity, clock, sleep
        self.tokens, self.updated = capacity, clock()
        self._lock = asyncio.Lock()

    async def acquire(self):
        async with self._lock:
            while True:
                now = self.clock()
                self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
                self.updated = now
                if self.tokens >= 1 - 1e-9:
                    self.tokens = max(0, self.tokens - 1)
                    return
                await self.sleep((1 - self.tokens) / self.rate)


class BreakerState(StrEnum):
    CLOSED = 'closed'
    OPEN = 'open'
    HALF_OPEN = 'half_open'


class Breaker:
    def __init__(self, clock=time.monotonic, *, on_transition: Callable[[BreakerState], None] | None = None):
        self.clock = clock
        self._state = BreakerState.CLOSED
        self._on_transition = on_transition
        self.open_until = 0.0
        self.probe_in_flight = False
        self._failures = deque()

    @property
    def state(self) -> BreakerState:
        return self._state

    @state.setter
    def state(self, state: BreakerState | str):
        state = BreakerState(state)
        previous, self._state = self._state, state
        if state != previous and self._on_transition is not None:
            self._on_transition(state)

    def allow(self) -> bool:
        if self.state == 'closed':
            return True
        if self.state == 'open' and self.clock() < self.open_until:
            return False
        if not self.probe_in_flight:
            self.probe_in_flight = True
            self.state = 'half_open'
            return True
        return False

    def release_probe(self):
        # Cancellation says nothing about platform health; another caller may probe now.
        self.probe_in_flight = False

    def record(self, result: bool | ErrorClass):
        self.probe_in_flight = False
        if result is True:
            if self.state != 'closed':
                logger.info('outbound circuit recovered')
            self.state = 'closed'
            self._failures.clear()
            return
        if result == ErrorClass.REJECTED:
            # A rejection proves the platform is responding.
            if self.state == 'half_open':
                self.state = 'closed'
            self._failures.clear()
            return
        now = self.clock()
        self._failures.append(now)
        while self._failures and self._failures[0] < now - BREAKER_WINDOW:
            self._failures.popleft()
        if self.state == 'half_open' or len(self._failures) >= BREAKER_FAILURES:
            self.state = 'open'
            self.open_until = now + BREAKER_OPEN
            logger.warning('outbound circuit opened for %s seconds', BREAKER_OPEN)


class CircuitOpen(LarkCliError):
    pass


class DeliveryExpired(Exception):
    pass


class StateWriteUnavailable(Exception):
    pass


@dataclass
class Counters:
    backoffs: int = 0
    breaker_opens: int = 0
    db_fallbacks: int = 0
    failures: Counter = field(default_factory=Counter)


@dataclass
class _Edit:
    call: Callable[[], Awaitable[Any]]
    task: asyncio.Task | None = None
    last_at: float = float('-inf')


class _AppLimits:
    def __init__(self, settings, clock, sleep):
        self.loop = asyncio.get_running_loop()
        self.settings, self.clock, self.sleep = settings, clock, sleep
        self.gateways: WeakSet[Gateway] = WeakSet()
        self.breaker = Breaker(clock, on_transition=self._breaker_transition)
        self._limits = {}
        self._in_flight = 0
        self._slots = asyncio.Condition()
        self._configure()

    def _breaker_transition(self, state: BreakerState):
        for gateway in self.gateways:
            gateway._breaker_transition(state)

    def _wake_outboxes(self):
        for gateway in self.gateways:
            for wake in gateway._outbox_wakes:
                wake.set()

    def _configure(self):
        limits = self.settings()
        for name, attr in (('send_qps', 'send_bucket'), ('write_qps', 'bucket')):
            rate = limits[name]
            if self._limits.get(name) != rate:
                setattr(self, attr, TokenBucket(rate, max(1, rate), self.clock, sleep=self.sleep))
        self._limits = dict(limits)

    @contextlib.asynccontextmanager
    async def _slot(self):
        async with self._slots:
            await self._slots.wait_for(lambda: self._in_flight < self.settings()['max_in_flight'])
            self._in_flight += 1
        try:
            yield
        finally:
            async with self._slots:
                self._in_flight -= 1
                self._slots.notify_all()


# Share allowances and circuit state within their owning loop; release with the last gateway.
_APP_LIMITS: WeakValueDictionary[tuple[asyncio.AbstractEventLoop, str], _AppLimits] = WeakValueDictionary()


class Gateway:
    def __init__(self, channel_id: str, clock=time.monotonic, sleep=asyncio.sleep, *, settings=None, app_id: str = ''):
        self.channel_id, self.clock, self.sleep = channel_id, clock, sleep
        if settings is None:
            from ..chat_settings import outbound_limits
            settings = outbound_limits
        self.settings = settings
        # Unknown identities remain private; real adapters pass their verified app_id.
        self._app_id = app_id
        self._app_limits: _AppLimits | None = None
        self.counters = Counters()
        self._edits: dict[str, _Edit] = {}
        self._edit_last_at: OrderedDict[str, float] = OrderedDict()
        self._outbox_wakes: WeakSet[asyncio.Event] = WeakSet()

    @property
    def _app(self) -> _AppLimits:
        # Adapters can be constructed before a loop starts or retained after it closes.
        loop = asyncio.get_running_loop()
        if self._app_limits is None or self._app_limits.loop is not loop:
            key = (loop, self._app_id)
            app = _APP_LIMITS.get(key) if self._app_id else None
            if app is None:
                app = _AppLimits(self.settings, self.clock, self.sleep)
                if self._app_id:
                    _APP_LIMITS[key] = app
            self._app_limits = app
            app.gateways.add(self)
        return self._app_limits

    @property
    def breaker(self) -> Breaker:
        return self._app.breaker

    def _breaker_transition(self, state: BreakerState):
        kind = {"open": EventKind.BREAKER_OPEN, "half_open": EventKind.BREAKER_HALF_OPEN,
                "closed": EventKind.BREAKER_RECOVERED}[state]
        outbound_metrics.events.record(self.channel_id, kind)
        if state == 'open':
            self.counters.breaker_opens += 1
        # A sibling may be waiting for the shared half-open probe to finish.
        for wake in self._outbox_wakes:
            wake.set()

    def record_backoff(self):
        self.counters.backoffs += 1
        outbound_metrics.events.record(self.channel_id, EventKind.BACKOFF)

    @property
    def bucket(self):
        return self._app.bucket

    @property
    def send_bucket(self):
        return self._app.send_bucket

    async def write(self, kind: WriteKind | str, call, *, keyed: bool = False, retry: bool = True):
        kind = WriteKind(kind)  # reject unsupported operations at the boundary
        started = self.clock()
        for attempt in range(MAX_RETRIES + 1):
            remaining = DELIVERY_DEADLINE - (self.clock() - started)
            if remaining <= 0:
                raise DeliveryExpired('delivery deadline expired')
            probe = cancelled = False
            try:
                async with asyncio.timeout(remaining), self._app._slot():
                    self._app._configure()
                    if kind in {WriteKind.SEND, WriteKind.REPLY}:
                        await self.send_bucket.acquire()
                    await self.bucket.acquire()
                    if not self.breaker.allow():
                        raise CircuitOpen('outbound circuit is open')
                    probe = self.breaker.state == 'half_open'
                    result = await call()
            except asyncio.CancelledError:
                cancelled = True
                raise
            except (CircuitOpen, DeliveryExpired, StateWriteUnavailable, SupersededDelivery):
                raise
            except Exception as exc:
                error_class, retry_after = classify(exc)
                self.counters.failures[error_class] += 1
                self.breaker.record(error_class)
                probe = False
                retryable = error_class in {ErrorClass.RATE_LIMITED, ErrorClass.TRANSIENT} or (
                    error_class == ErrorClass.UNKNOWN and keyed)
                if not retry or not retryable or attempt == MAX_RETRIES:
                    raise
                self.record_backoff()
                delay = backoff(attempt + 1, retry_after)
                if self.breaker.state == 'open':
                    delay = max(delay, self.breaker.open_until - self.clock())
                if self.clock() - started + delay >= DELIVERY_DEADLINE:
                    raise DeliveryExpired('delivery deadline expired') from exc
                await self.sleep(delay)
            else:
                self.breaker.record(True)
                probe = False
                return result
            finally:
                if probe:
                    if cancelled:
                        self.breaker.release_probe()
                        self._app._wake_outboxes()
                    else:
                        # Expiry/state errors (and any other unrecorded exit) must not
                        # leave the application waiting forever for a missing probe.
                        self.breaker.record(ErrorClass.TRANSIENT)

    async def stop(self):
        tasks = [item.task for item in self._edits.values() if item.task is not None and not item.task.done()]
        await cancel_tasks(tasks)
        self._edits.clear()
        edit_last_at = getattr(self, "_edit_last_at", None)
        if edit_last_at is not None:
            edit_last_at.clear()

    async def edit(self, message_id: str, call_with_text):
        if self.breaker.probe_in_flight or (self.breaker.state == 'open' and
                                                  self.clock() < self.breaker.open_until):
            raise CircuitOpen('outbound circuit is open')
        item = self._edits.get(message_id)
        if item is None:
            item = self._edits[message_id] = _Edit(
                call_with_text, last_at=self._edit_last_at.get(message_id, float('-inf')))
        item.call = call_with_text
        if item.task is None or item.task.done():
            async def flush():
                try:
                    delay = self.settings()['edit_interval_seconds'] - (self.clock() - item.last_at)
                    if delay > 0:
                        await self.sleep(delay)
                    while True:
                        call = item.call
                        async def transmit():
                            # Rate/slot waits must not shorten the interval between actual edits.
                            remaining = self.settings()['edit_interval_seconds'] - (self.clock() - item.last_at)
                            if remaining > 0:
                                await self.sleep(remaining)
                            item.last_at = self.clock()
                            return await call()
                        result = await self.write(WriteKind.EDIT, transmit)
                        if item.call is call:
                            return result
                        await self.sleep(max(0, self.settings()['edit_interval_seconds'] - (self.clock() - item.last_at)))
                finally:
                    if item.last_at > float('-inf'):
                        self._edit_last_at[message_id] = item.last_at
                        self._edit_last_at.move_to_end(message_id)
                        while len(self._edit_last_at) > _EDIT_HISTORY_MAX:
                            self._edit_last_at.popitem(last=False)
                    if self._edits.get(message_id) is item:
                        del self._edits[message_id]
            item.task = asyncio.create_task(flush())
        return await asyncio.shield(item.task)


class Outbox:
    def __init__(self, channel_id, transport, gateway, db=None, clock=None, *,
                 protocol: OutboundProtocol = OutboundProtocol.LARK, enabled: Callable[[], bool] = lambda: True):
        if db is None:
            db = channel_outbox
        self.channel_id, self.transport, self.gateway, self.db = channel_id, transport, gateway, db
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.protocol = OutboundProtocol(protocol)
        self.enabled = enabled
        self.startup_gate: OutboundStartupGate | None = None
        self._start_lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self.gateway._outbox_wakes.add(self._wake)
        self._task: asyncio.Task | None = None
        self._recovery_task: asyncio.Task | None = None
        self._workers: set[asyncio.Task] = set()
        self._owned_waiters: set[int] = set()
        self._waiters: dict[int, asyncio.Future] = {}
        self._waiter_reopen_max: dict[int, int] = {}
        self._transport_receipts: dict[str, set[Callable[[], None]]] = {}
        # Commits that must wake the scanner even if send() is cancelled after they land.
        self._rejected_updates: set[asyncio.Task] = set()
        # Track claims from worker creation, including cancellations before _deliver starts.
        self._deliveries: dict[asyncio.Task, dict] = {}
        self._shutdown_writes: dict[asyncio.Task, int] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        _live_outboxes.add(self)

    async def start_if_needed(self):
        # Off only gates new inserts; persisted work keeps its delivery promise.
        if self.enabled():
            await self.start()
            return
        if self._task is None and (self._recovery_task is None or self._recovery_task.done()):
            self._recovery_task = asyncio.create_task(self._recover_if_needed(), context=Context())

    async def _recover_if_needed(self):
        try:
            async with asyncio.timeout(OFF_RECOVERY_TIMEOUT):
                if await self.db.has_unfinished(self.channel_id):
                    await self.start()
        except Exception:
            # OFF preserves legacy startup and logging even with an exhausted pool.
            # Persisted work is probed again at the next startup.
            return

    async def start(self):
        async with self._start_lock:
            if self._task is not None:
                return
            await self.db.recover(self.channel_id, self.clock(),
                                  KEYED_DEDUPE_WINDOW if self.protocol == OutboundProtocol.LARK else 0)
            # On-demand startup can run inside a send. The scanner and its workers
            # only receive send context explicitly at the transport boundary.
            self._task = asyncio.create_task(self._run(), context=Context())

    async def stop(self):
        # Join the probe first: it may be about to start the scanner or new workers.
        if self._recovery_task is not None:
            await cancel_tasks([self._recovery_task])
            self._recovery_task = None
        tasks = [*self._workers, *([self._task] if self._task else [])]
        settling = set()
        if self.protocol == OutboundProtocol.TELEGRAM:
            settling = {task for task, row in self._deliveries.items() if row.get('transport_entered')}
            for task in settling:
                self._deliveries[task]['settling_on_stop'] = True
        try:
            if settling:
                # Freeze claims and pre-transport workers before yielding to the workers that can settle.
                for task in tasks:
                    if task not in settling:
                        task.cancel()
                budget = outbox_shutdown_budget.get() or OutboxShutdownBudget()
                loop = asyncio.get_running_loop()
                grace = budget.remaining_grace(loop.time())
                logger.info(
                    'telegram stop: waiting up to %.1f s for %d in-flight send(s) to settle',
                    grace, len(settling))
                started = loop.time()
                timed_out = False
                try:
                    async with asyncio.timeout(grace):
                        await asyncio.wait(settling)
                except TimeoutError:
                    timed_out = True
                elapsed = loop.time() - started
                settled_count = sum(task.done() for task in settling)
                still_in_flight = len(settling) - settled_count
                template = (
                    'telegram stop wait timed out after %.2f s: %d settled, %d still in flight'
                    if timed_out else
                    'telegram stop wait ended after %.2f s: %d settled, %d still in flight')
                logger.info(template, elapsed, settled_count, still_in_flight)
        finally:
            await cancel_tasks(tasks)
        # Drain releases and accepted receipts before a restart can reclaim the rows.
        writes = self._shutdown_writes.copy()
        try:
            async with asyncio.timeout(STATE_WRITE_TIMEOUT):
                await asyncio.gather(*writes, return_exceptions=True)
        except TimeoutError:
            abandoned = [row_id for task, row_id in writes.items() if task.cancelled()]
            logger.warning('outbound shutdown abandoned %d state writes for row ids %s',
                           len(abandoned), abandoned)
        self._task = None
        self._workers.clear()
        for future in self._waiters.values():
            future.cancel()
        self._waiters.clear()
        self._owned_waiters.clear()
        if (reopen_max := getattr(self, '_waiter_reopen_max', None)) is not None:
            reopen_max.clear()

    async def _wake_if_pending(self, call):
        row = await call()
        # send() can be cancelled in the await that follows this commit. The wake has to happen
        # in this task, which send() shields, or an already idle scanner never sees the row.
        if row['state'] not in {'sent', 'failed', 'uncertain', 'superseded'}:
            self._wake.set()
        return row

    def _commit_finished(self, task: asyncio.Task) -> None:
        self._rejected_updates.discard(task)
        if not task.cancelled():
            # A caller that already left still needs the error retrieved.
            task.exception()

    async def _commit_rejected_update(self, call, *, failure_log: str):
        task = asyncio.create_task(self._wake_if_pending(call))
        self._rejected_updates.add(task)
        task.add_done_callback(self._commit_finished)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning(failure_log, exc_info=True)
            return None

    @contextlib.contextmanager
    def track_transport_receipt(self, key: str, receipt: Callable[[], None] | None):
        """Associate the caller's receipt with its keyed send until the caller leaves."""
        if receipt is None:
            yield
            return
        receipts = self._transport_receipts.setdefault(key, set())
        receipts.add(receipt)
        try:
            yield
        finally:
            receipts.discard(receipt)
            if not receipts:
                self._transport_receipts.pop(key)

    async def _call(self, row):
        if self.startup_gate is not None:
            # Insert failures can reach this call without going through the scanner.
            await self.startup_gate.wait(f"{self.channel_id}.outbox.{row['kind']}")
        body = dict(row['body'])
        body.pop('answer_preview', None)
        body.update(idempotency_key=row['idempotency_key'], return_id=True)
        await authorize_send()
        if row.get('task_id') is not None:
            row['transport_entered'] = True
        if row['kind'] == 'reply':
            return await self.transport.reply(row['reply_to'], **body)
        if not ('chat_id' in body or 'user_id' in body):
            body['chat_id'] = row['chat']
        return await self.transport.send(**body)

    @staticmethod
    def _is_reopenable_transient_notice(row, max_reopens: int = NOTICE_MAX_REOPENS) -> bool:
        return (
            row.get('source') == OutboxSource.NOTICE
            and row.get('state') == 'failed'
            and row.get('error_class') == ErrorClass.TRANSIENT
            and row.get('first_possible_at') is None
            and int(row.get('reopen_count') or 0) < max_reopens
        )

    @staticmethod
    def _receipt(row, *, can_reopen: bool = False, max_reopens: int = NOTICE_MAX_REOPENS):
        if row['state'] == 'superseded':
            return superseded_receipt()
        if row['state'] == 'sent':
            body = row.get('body')
            plain_text = isinstance(body, dict) and not body.get('parse_mode')
            return PostReceipt(True, external_ids=(row['external_id'],) if row['external_id'] else (),
                               outcome=PostOutcome.SENT, plain_text=plain_text)
        raw_error = row.get('error')
        try:
            detail = json.loads(raw_error) if raw_error else {}
        except (ValueError, TypeError):
            detail = {}
        if not isinstance(detail, dict):
            detail = {}
        pending = can_reopen and Outbox._is_reopenable_transient_notice(row, max_reopens)
        return PostReceipt(False, error=detail.get('message', raw_error),
                           parent_gone=detail.get('code') in MESSAGE_GONE_CODES,
                           outcome=PostOutcome.REJECTED if row.get('error_class') == ErrorClass.REJECTED
                           else PostOutcome.UNKNOWN,
                           pending=pending)

    async def send(self, kind, chat, body, reply_to, key, source, *, replace_rejected: bool = False,
                   retry_rejected: bool = False, wait_for_terminal: bool = False,
                   require_persistence: bool = False,
                   reopen_transient: bool = False, max_reopens: int = NOTICE_MAX_REOPENS):
        if WriteKind(kind) not in {WriteKind.SEND, WriteKind.REPLY}:
            raise ValueError('outbox only accepts sends and replies')
        source_enum = OutboxSource(source)
        if replace_rejected and self.protocol != OutboundProtocol.TELEGRAM:
            raise ValueError('rejected body replacement is only supported for Telegram')
        if reopen_transient and (self.protocol != OutboundProtocol.TELEGRAM or source_enum != OutboxSource.NOTICE):
            raise ValueError('transient reopen is only supported for Telegram notices')
        if not isinstance(key, str) or not 1 <= len(key) <= 50:
            raise ValueError('idempotency key must contain 1 to 50 characters')
        row = dict(channel_id=self.channel_id, idempotency_key=key, kind=kind,
                   chat=chat, body=body, reply_to=reply_to, source=source)
        owner = body_owner.get()
        if owner is not None:
            if is_send_revoked(*owner):
                return superseded_receipt()
            row["task_id"], row["run_no"] = owner
        # Check the overall delivery budget before persisting a new row so an expired budget
        # never inserts an orphaned pending row or leaks waiters.
        deadline = body_deadline.get()
        if deadline is not None and (deadline - time.monotonic()) <= 0:
            return PostReceipt(False, outcome=PostOutcome.UNKNOWN, error='overall delivery budget exhausted',
                               pending=reopen_transient)
        try:
            row = await self.db.insert_or_get(row)
        except channel_outbox.BindingMismatch:
            return superseded_receipt()
        except Exception:
            if wait_for_terminal:
                logger.exception('could not persist an outbox answer; keeping it in the journal')
                return PostReceipt(False, pending=True)
            if owner is not None or require_persistence or replace_rejected or retry_rejected:
                # Neither path may call the platform without a row this call could read. A replacement needs
                # proof the previous payload was refused. A retry that cannot read the row may be looking at
                # a send that already completed.
                return PostReceipt(False, outcome=PostOutcome.UNKNOWN, error='cannot verify rejected delivery')
            self.gateway.counters.db_fallbacks += 1
            logger.warning('outbound outbox insert failed; sending directly through gateway', exc_info=True)
            try:
                external_id = await self.gateway.write(kind, lambda: self._call(row),
                                                       keyed=self.protocol == OutboundProtocol.LARK)
                return PostReceipt(True, external_ids=(external_id,) if external_id else (), outcome=PostOutcome.SENT)
            except Exception as exc:
                error_class, _ = classify(exc)
                return PostReceipt(False, error=str(exc), parent_gone=getattr(exc, 'code', None) in MESSAGE_GONE_CODES,
                                   outcome=PostOutcome.REJECTED if error_class == ErrorClass.REJECTED
                                   else PostOutcome.UNKNOWN)
        if replace_rejected:
            refused = row
            row = await self._commit_rejected_update(
                lambda: self.db.replace_rejected_body(refused['id'], body),
                failure_log='outbound rejected body replacement failed; delivery remains unknown')
            if row is None:
                return PostReceipt(False, outcome=PostOutcome.UNKNOWN, error='cannot verify rejected delivery',
                                   pending=wait_for_terminal)
        # A replay may try a definitive rejection again. A sent or uncertain row still deduplicates.
        if retry_rejected and row['state'] == 'failed' and row.get('error_class') == ErrorClass.REJECTED:
            refused = row

            async def retry_refused():
                # A different body becomes pending in the same update that starts a new deadline. An unchanged
                # body goes through reopen, which refreshes that deadline itself.
                current = refused
                if current.get('body') != body:
                    current = await self.db.replace_rejected_body(current['id'], body)
                if current['state'] == 'failed' and current.get('error_class') == ErrorClass.REJECTED:
                    current = await self.db.reopen_rejected(current['id'])
                return current

            row = await self._commit_rejected_update(
                retry_refused, failure_log='outbound rejected reopen failed; delivery remains unknown')
            if row is None:
                return PostReceipt(False, outcome=PostOutcome.UNKNOWN, error='cannot verify rejected delivery',
                                   pending=wait_for_terminal)
        if reopen_transient and self._is_reopenable_transient_notice(row, max_reopens):
            failed_row = row
            row = await self._commit_rejected_update(
                lambda: self.db.reopen_transient_notice(failed_row['id'], max_reopens=max_reopens),
                failure_log='outbound transient notice reopen failed; keeping notice pending')
            if row is None:
                return PostReceipt(False, outcome=PostOutcome.UNKNOWN, error='cannot reopen transient notice',
                                   pending=True)
        if row['state'] in {'sent', 'failed', 'uncertain', 'superseded'}:
            return self._receipt(row, can_reopen=reopen_transient, max_reopens=max_reopens)
        # Begin the receipt timeout only once the worker is allowed to attempt delivery.
        if self.startup_gate is not None:
            await self.startup_gate.wait(f"{self.channel_id}.outbox.{source}")
        future = self._waiters.setdefault(row['id'], asyncio.get_running_loop().create_future())
        if owner is not None:
            self._owned_waiters.add(row['id'])
        if reopen_transient:
            self._waiter_reopen_max[row['id']] = max_reopens
        self._wake.set()
        try:
            if self._task is None:
                await self.start()
            # One read closes insert/register and startup-recovery races.
            current = await self.db.get(row['id'])
        except Exception:
            if not wait_for_terminal:
                raise
            logger.exception('could not start or read the answer outbox; keeping it in the journal')
            return PostReceipt(False, pending=True)
        if current['state'] in {'sent', 'failed', 'uncertain', 'superseded'} and not future.done():
            future.set_result(self._receipt(current, can_reopen=reopen_transient, max_reopens=max_reopens))
            self._waiters.pop(row['id'], None)
            self._owned_waiters.discard(row['id'])
            self._waiter_reopen_max.pop(row['id'], None)
        if wait_for_terminal:
            return await asyncio.shield(future)
        wait_seconds: float = SEND_WAIT_SECONDS
        deadline = body_deadline.get()
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return PostReceipt(False, outcome=PostOutcome.UNKNOWN, error='overall delivery budget exhausted',
                                   pending=reopen_transient)
            wait_seconds = min(wait_seconds, remaining)
        try:
            async with asyncio.timeout(wait_seconds):
                return await asyncio.shield(future)
        except TimeoutError:
            return PostReceipt(False, outcome=PostOutcome.UNKNOWN, error='outbound delivery is still pending',
                               pending=reopen_transient)

    async def _run(self):
        self._loop = asyncio.get_running_loop()
        while True:
            self._wake.clear()
            delay = None
            try:
                while True:
                    row = await self.db.next_due(self.channel_id, self.clock(),
                                                 expired_before=self.clock() - timedelta(seconds=DELIVERY_DEADLINE))
                    if self._owned_waiters:
                        for stale in await self.db.superseded_rows(list(self._owned_waiters)):
                            self._owned_waiters.discard(stale)
                            waiter = self._waiters.pop(stale, None)
                            if waiter is not None and not waiter.done():
                                waiter.set_result(superseded_receipt())
                    if row is None:
                        break
                    if self.startup_gate is not None:
                        # A pre-gate crash must leave a recovered Telegram row unclaimed.
                        await self.startup_gate.wait(f"{self.channel_id}.outbox.worker")
                    if reason := self._expiry(row):
                        await self._expire(row, reason)
                        await self._complete(row)
                        continue
                    breaker = self.gateway.breaker
                    if breaker.probe_in_flight:
                        break
                    remaining = breaker.open_until - self.gateway.clock()
                    if breaker.state == 'open' and remaining > 0:
                        await self.db.defer_unsent(row['id'], self.clock() + timedelta(seconds=remaining))
                        continue
                    claim_token = uuid4()
                    if not await self._persist(lambda: self.db.mark_sending(row['id'], claim_token=claim_token)):
                        if row.get('task_id') is not None:
                            await self._complete(row)
                        continue
                    row['attempts'] += 1
                    row['claim_token'] = claim_token
                    task = asyncio.create_task(self._deliver(row))
                    self._workers.add(task)
                    self._deliveries[task] = row
                    task.add_done_callback(self._finished)
                at = await self.db.next_attempt(self.channel_id, delivery_deadline=DELIVERY_DEADLINE)
                if self.gateway.breaker.probe_in_flight:
                    # Notifications normally wake siblings; bound this wait so a
                    # missed wake cannot stall delivery or expiry processing.
                    delay = BREAKER_RECHECK_SECONDS
                elif at is not None:
                    delay = max(.01, (at - self.clock()).total_seconds())
            except Exception:
                logger.exception('outbound outbox scan failed')
                delay = 1
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake.wait(), delay)

    def _finished(self, task):
        self._workers.discard(task)
        row = self._deliveries.pop(task, None)
        if row is not None and not row.get('deliver_entered'):
            # Cancelled before the first line of _deliver. That handler cannot
            # release the claim, and the row would block its chat while this
            # scanner is still running.
            self._start_claim_release(row)
        if not task.cancelled() and task.exception():
            logger.error('outbound delivery state write failed', exc_info=task.exception())
        self._wake.set()

    def _shutdown_write_finished(self, task):
        self._shutdown_writes.pop(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error('outbound shutdown state write failed', exc_info=error)
        self._wake.set()

    def _start_claim_release(self, row):
        # A repeated worker cancel must not interrupt the write that makes this claim safe to retry.
        return self._start_shutdown_write(row, self._release_claim(row))

    def _start_shutdown_write(self, row, write):
        task = asyncio.create_task(write)
        self._shutdown_writes[task] = row['id']
        task.add_done_callback(self._shutdown_write_finished)
        return task

    async def _release_claim(self, row):
        try:
            await self._persist(
                lambda: self.db.release_before_transport(
                    row['id'], self.clock(), claim_token=row['claim_token'],
                    clear_timestamp=bool(row.get('release_clears_timestamp'))),
                retry_if=lambda exc: isinstance(exc, ConnectionError) or is_unreachable_database_error(exc))
        except Exception:
            logger.exception('outbound claim release failed for row id %s', row['id'])

    async def _persist(self, call, *, timeout=None, retry_if=None):
        try:
            # The optional total deadline includes calls and retry sleeps. A known
            # platform result keeps retrying outside the app slot until it is saved.
            async with asyncio.timeout(timeout):
                attempt = 0
                while True:
                    try:
                        async with asyncio.timeout(STATE_WRITE_TIMEOUT):
                            return await call()
                    except Exception as exc:
                        if retry_if is not None and not retry_if(exc):
                            raise
                        attempt += 1
                        logger.warning('outbound state write unavailable; retrying without resending', exc_info=True)
                        await asyncio.sleep(min(MAX_BACKOFF, 2 ** min(attempt - 1, 6)))
        except TimeoutError as exc:
            raise StateWriteUnavailable('outbound state write deadline expired') from exc

    def _expiry(self, row, *, attempting: bool = False):
        now = self.clock()
        first = row.get('first_possible_at')
        if first is not None and ((self.protocol == OutboundProtocol.TELEGRAM and not attempting) or
                                  (self.protocol == OutboundProtocol.LARK and
                                   (now - first).total_seconds() >= KEYED_DEDUPE_WINDOW)):
            return 'platform deduplication window expired'
        created = row.get('created_at', now)
        if (now - created).total_seconds() >= DELIVERY_DEADLINE:
            return 'delivery deadline expired'
        return None

    @staticmethod
    def _claim(row):
        return {'claim_token': row.get('claim_token')} if row.get('task_id') is not None else {}

    async def _expire(self, row, reason):
        claim = self._claim(row)
        if row.get('first_possible_at') is not None:
            await self._persist(lambda: self.db.mark_uncertain(row['id'], reason, **claim))
        else:
            await self._persist(lambda: self.db.mark_failed(row['id'], ErrorClass.TRANSIENT, reason, **claim))

    async def _attempt(self, row):
        # This runs inside the shared slot, after token waits, immediately before I/O.
        if reason := self._expiry(row):
            raise DeliveryExpired(reason)
        attempted_at = self.clock()
        owned = row.get('task_id') is not None
        owner = (row['task_id'], row['run_no']) if owned else None
        if owner is not None and is_send_revoked(*owner):
            raise SupersededDelivery
        claim = self._claim(row)
        row['first_possible_at'] = await self._persist(
            lambda: self.db.mark_attempted(row['id'], attempted_at, **claim),
                                                      timeout=STATE_WRITE_TIMEOUT)
        if row['first_possible_at'] is None:
            raise DeliveryExpired('delivery claim no longer active')
        if reason := self._expiry(row, attempting=True):
            raise DeliveryExpired(reason)
        remaining = DELIVERY_DEADLINE - (self.clock() - row.get('created_at', self.clock())).total_seconds()

        async def call_platform():
            # Set only once the transport coroutine is entered. A cancel before that is not a delivery.
            if not owned:
                row['transport_entered'] = True
            receipts = tuple(self._transport_receipts.get(row['idempotency_key'], ()))

            def accepted():
                for receipt in receipts:
                    receipt()

            def record_external_id(external_id: str | None) -> None:
                row['accepted_external_id'] = external_id

            recorder = record_external_id if self.protocol == OutboundProtocol.LARK else None
            with transport_receipt(accepted, record_external_id=recorder) if receipts or recorder else contextlib.nullcontext():
                return await self._call(row)

        async def check():
            if owner is not None and is_send_revoked(*owner):
                raise SupersededDelivery
            if not await self.db.can_dispatch(row['id'], row['claim_token']):
                raise SupersededDelivery

        token = _platform_check.set(check if owned else None)
        owner_token = body_owner.set(owner) if owned else None
        try:
            async with asyncio.timeout(max(0, remaining)):
                return await call_platform()
        finally:
            if owner_token is not None:
                body_owner.reset(owner_token)
            _platform_check.reset(token)

    async def _deliver(self, row):
        claim = self._claim(row)
        # Set before any await. A task cancelled earlier never runs this line.
        row['deliver_entered'] = True
        # Captured before this attempt's timestamp write. An older timestamp must survive a cancel.
        row['release_clears_timestamp'] = row.get('first_possible_at') is None
        breaker = self.gateway.breaker
        if breaker.state != 'closed' and breaker.open_until > self.gateway.clock():
            await self._persist(lambda: self.db.defer_unsent(row['id'], self.clock() + timedelta(
                seconds=breaker.open_until - self.gateway.clock())))
            return
        try:
            external_id = await self.gateway.write(row['kind'], lambda: self._attempt(row), keyed=True, retry=False)
        except asyncio.CancelledError:
            if 'accepted_external_id' in row:
                await asyncio.shield(self._start_shutdown_write(row, self._persist(
                    lambda: self.db.mark_sent(row['id'], row['accepted_external_id'], **claim),
                    timeout=STATE_WRITE_TIMEOUT)))
            elif not row.get('transport_entered'):
                await asyncio.shield(self._start_claim_release(row))
            raise
        except StateWriteUnavailable:
            # No platform call happened. Defer outside the shared app slot even if
            # the database also remains unavailable for this state write.
            await self._persist(lambda: self.db.defer_unsent(row['id'],
                                self.clock() + timedelta(seconds=backoff(1))))
        except SupersededDelivery:
            clear_possible = bool(row.get('release_clears_timestamp'))
            await self._persist(lambda: self.db.mark_superseded(
                row['id'], **claim, clear_possible=clear_possible))
        except DeliveryExpired as exc:
            await self._expire(row, str(exc))
        except CircuitOpen:
            await self._persist(lambda: self.db.defer_unsent(row['id'], self.clock() + timedelta(
                seconds=max(0.1, breaker.open_until - self.gateway.clock()))))
        except Exception as exc:
            if 'accepted_external_id' in row:
                await self._persist(lambda: self.db.mark_sent(row['id'], row['accepted_external_id'], **claim))
                await self._complete(row)
                return
            if row.get('settling_on_stop'):
                # Preserve interrupted-send recovery if a late error would otherwise schedule a retry.
                return
            error_class, retry_after = classify(exc)
            error = json.dumps({'code': getattr(exc, 'code', None), 'message': str(exc)[:200]},
                               ensure_ascii=False)
            if error_class == ErrorClass.UNKNOWN and (self.protocol != OutboundProtocol.LARK or (
                    row.get('source') == OutboxSource.ANSWER and row['attempts'] > MAX_RETRIES)):
                await self._persist(lambda: self.db.mark_uncertain(row['id'], error, **claim))
            elif error_class == ErrorClass.REJECTED or row['attempts'] > MAX_RETRIES:
                clear_possible = (
                    self.protocol == OutboundProtocol.TELEGRAM
                    and error_class in (ErrorClass.TRANSIENT, ErrorClass.REJECTED, ErrorClass.RATE_LIMITED)
                )
                await self._persist(lambda: self.db.mark_failed(
                    row['id'], error_class, error, **claim,
                    **({'clear_possible': True} if clear_possible else {})))
            else:
                self.gateway.record_backoff()
                delay = backoff(row['attempts'], retry_after)
                if breaker.state == 'open':
                    delay = max(delay, breaker.open_until - self.gateway.clock())
                at = min(self.clock() + timedelta(seconds=delay),
                         row.get('created_at', self.clock()) + timedelta(seconds=DELIVERY_DEADLINE))
                await self._persist(lambda: self.db.retry_later(row['id'], at, error_class, error, **claim,
                    **({'clear_possible': True} if self.protocol == OutboundProtocol.TELEGRAM else {})))
        else:
            await self._persist(lambda: self.db.mark_sent(row['id'], external_id, **claim))
        await self._complete(row)

    async def _complete(self, row):
        current = await self._persist(lambda: self.db.get(row['id']))
        if current['state'] in {'sent', 'failed', 'uncertain', 'superseded'}:
            self._owned_waiters.discard(row['id'])
            max_reopens = getattr(self, '_waiter_reopen_max', {}).pop(row['id'], NOTICE_MAX_REOPENS)
            is_telegram_notice = (
                self.protocol == OutboundProtocol.TELEGRAM
                and current.get('source') == OutboxSource.NOTICE
            )
            if (is_telegram_notice
                    and current['state'] == 'failed'
                    and current.get('error_class') == ErrorClass.TRANSIENT
                    and current.get('first_possible_at') is None
                    and int(current.get('reopen_count') or 0) >= max_reopens):
                logger.warning(
                    '%s: telegram notice outbox row %s (key=%s) exhausted %d reopens and will not be retried: %s',
                    self.channel_id, current['id'], current['idempotency_key'],
                    current['reopen_count'], current.get('error'),
                )
            future = self._waiters.pop(row['id'], None)
            if future is not None and not future.done():
                future.set_result(self._receipt(current, can_reopen=is_telegram_notice, max_reopens=max_reopens))
