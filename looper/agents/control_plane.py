"""A dedicated database session owns the control plane until release or terminal loss."""
from __future__ import annotations

import asyncio
import logging
import os
import socket
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

import asyncpg

from ..db import connection
from . import output_gate, proc_tree
from .loop_watch import LoopWatch
from .supervisor import cancel_tasks

logger = logging.getLogger(__name__)

# Two-int advisory keys occupy a different space from the one-int schema lock.
LOCK_KEY = (0x6C6F6F70, 0x63706C6B)
HEALTH_INTERVAL_SECONDS = 5.0
HEALTH_TIMEOUT_SECONDS = 5.0
RECHECK_TIMEOUT_SECONDS = 15.0
RECHECK_WINDOW_SECONDS = 30.0
# The window is extended by the stall time measured while uncertain, never past this cap. The lock is
# session-scoped: a second server can take it only after the database ended our backend, and then our connection
# is closed or errors, which is proof and exits at once. The cap bounds only how long "cannot confirm" (timeouts)
# goes before a fresh connection is asked.
MAX_UNCERTAIN_SECONDS = 120.0
RECHECK_INTERVAL_SECONDS = 1.0
HOLDER_CHECK_TIMEOUT_SECONDS = 30.0
HOLDER_RECHECK_SECONDS = 30.0
# A fresh-connection check that got no answer is retried after this, doubling up to HOLDER_RECHECK_SECONDS, so a
# starved database is not sent a new connection every second.
HOLDER_RETRY_SECONDS = 5.0
# Degraded this long with the latest fresh-connection check unanswered, the server logs an ERROR (again every
# period) and stays degraded: without an answer it cannot know the lock is gone, and a restart would need the same
# database to take the lock again.
UNKNOWN_ALERT_SECONDS = 600.0
# Degraded this long although a fresh connection still shows this server as the holder, the server restarts the
# planned way (``on_restart``): it hands its clean kept runs over while the lock is still its own, then releases it.
# Every write and spawn is refused while degraded, and only a new lock connection ends that state.
DEGRADED_RESTART_SECONDS = 600.0
EXIT_LOCK_LOST = 75
EPOCH_KEY = "control_plane_epoch"

_HOLDER = """
SELECT a.pid, a.application_name, host(a.client_addr) AS client_addr, a.backend_start
FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid
WHERE l.locktype = 'advisory'
  AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database())
  AND l.classid = $1::oid AND l.objid = $2::oid AND l.objsubid = 2 AND l.granted
"""
_HEALTH = """
SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory'
  AND pid = pg_backend_pid() AND classid = $1::oid AND objid = $2::oid
  AND objsubid = 2 AND granted)
"""


class LossKind(StrEnum):
    """Why the lease ended: ``PROVEN`` (the database said the lock is gone or the connection died) or
    ``UNCONFIRMED`` (the lock connection only timed out, and a fresh connection read that another backend or no
    backend holds the lock)."""

    PROVEN = "proven"
    UNCONFIRMED = "unconfirmed"


class LeaseState(StrEnum):
    HELD = "held"
    UNCERTAIN = "uncertain"
    RELEASED = "released"
    LOST = "lost"


class HolderRead(StrEnum):
    """What one fresh-connection check read about the lock. ``OTHER`` and ``NONE`` are answers that the lock is not
    this server's; ``UNKNOWN`` (a timeout, a connection or query error) is no answer and never counts as one."""

    OURS = "ours"
    OTHER = "other"
    NONE = "none"
    UNKNOWN = "unknown"


def holder_retry_seconds(unanswered: int) -> float:
    """The wait before the next fresh-connection check after ``unanswered`` checks in a row got no answer."""
    return min(HOLDER_RETRY_SECONDS * 2 ** min(unanswered - 1, 16), HOLDER_RECHECK_SECONDS)  # no float overflow


@dataclass(frozen=True)
class LockHolder:
    pid: int | None
    application_name: str | None
    client_addr: str | None
    backend_start: datetime | None

    def describe(self) -> str:
        return ", ".join(f"{'backend_pid' if name == 'pid' else name}={value or 'unknown'}"
                         for name, value in vars(self).items())


class LockHeld(RuntimeError):
    def __init__(self, holder: LockHolder):
        self.holder = holder
        super().__init__(holder.describe())


async def _fresh_holder_pid(dsn: str) -> int | None:
    """The backend pid holding the lock, asked over a new connection (None: nobody holds it)."""
    conn = await asyncpg.connect(dsn, timeout=HOLDER_CHECK_TIMEOUT_SECONDS,
                                 server_settings={"application_name": "looper serve lock check"})
    try:
        row = await conn.fetchrow(_HOLDER, *LOCK_KEY)
        return row["pid"] if row else None
    finally:
        conn.terminate()


class ControlPlaneLease:
    def __init__(self, conn: asyncpg.Connection, on_lost: Callable[[str], None],
                 *, loop_watch: LoopWatch | None = None,
                 holder_check: Callable[[], Awaitable[int | None]] | None = None):
        self._loop_watch = loop_watch
        self._holder_check = holder_check
        self._server_pid: int | None = conn.get_server_pid()
        self.loss_kind: LossKind | None = None
        self.uncertain_windows = 0
        self.uncertain_seconds = 0.0
        # Called with (seconds uncertain, seconds run output was paused) when a degraded episode ends in
        # confirmation: the database was read-only during it, so whatever tells the operator runs now.
        self.on_recovered: Callable[[float, float], None] | None = None
        # Called once when the lease has been degraded for DEGRADED_RESTART_SECONDS with a fresh connection still
        # showing this server as the holder; the health checks stop and the lease stays degraded until released.
        self.on_restart: Callable[[], None] | None = None
        self._paused_at_entry = 0.0
        self._conn = conn
        self._on_lost = on_lost
        self.state = LeaseState.HELD
        self.epoch: int | None = None
        self._query_lock = asyncio.Lock()
        self._health_task: asyncio.Task | None = None

    @classmethod
    async def acquire(cls, dsn: str, *, on_lost: Callable[[str], None],
                      loop_watch: LoopWatch | None = None) -> ControlPlaneLease:
        name = f"looper serve {os.getpid()}@{socket.gethostname()}"[:63]
        conn = await asyncpg.connect(dsn, server_settings={"application_name": name})
        try:
            if not await conn.fetchval("SELECT pg_try_advisory_lock($1, $2)", *LOCK_KEY):
                row = await conn.fetchrow(_HOLDER, *LOCK_KEY)
                raise LockHeld(LockHolder(**dict(row)) if row else LockHolder(None, None, None, None))
            lease = cls(conn, on_lost, loop_watch=loop_watch, holder_check=lambda: _fresh_holder_pid(dsn))
            conn.add_termination_listener(lambda c: lease._lock_connection_closed())
            lease._health_task = asyncio.create_task(lease._health())
            lease._health_task.add_done_callback(lease._health_task_ended)
            return lease
        except BaseException:
            await conn.close()
            raise

    async def _query_health(self, timeout: float, *, bound_lock_wait: bool) -> bool:
        """One health query on the lock connection. A degraded lease also bounds the wait for the query lock
        (it must not wait behind epoch setup); while held, lock contention is not database time."""
        async with asyncio.timeout(2 * timeout if bound_lock_wait else None):
            async with self._query_lock:
                if self.state not in (LeaseState.HELD, LeaseState.UNCERTAIN):
                    return True
                async with asyncio.timeout(timeout):
                    return await self._conn.fetchval(_HEALTH, *LOCK_KEY)

    def _health_task_ended(self, task: asyncio.Task) -> None:
        """Nothing else watches the lock: a health task that ends with an error while the lease is held or
        unconfirmed would leave the server writing unwatched, so it fails closed (a defect, not a lock reading)."""
        if task.cancelled() or task.exception() is None or self.state not in (LeaseState.HELD, LeaseState.UNCERTAIN):
            return
        self.lose(f"lock health task failed: {type(task.exception()).__name__}")

    def _lock_connection_closed(self) -> None:
        """While held, a closed lock connection is proof of loss. Once the lock is unconfirmed it is not: the client
        closes the connection itself when it cannot send the cancel request for a query that timed out (the
        database may be unreachable, not done with this session), so a fresh-connection read decides."""
        if self.state is LeaseState.UNCERTAIN:
            logger.error("control plane lock connection closed while the lock is unconfirmed; staying degraded until "
                         "a fresh connection reads who holds it")
            return
        self.lose("lock connection closed")

    def _enter_degraded(self) -> None:
        self.state = LeaseState.UNCERTAIN
        self.uncertain_windows += 1
        proc_tree.set_lease_uncertain(True)
        # Stop consuming run output first: every persist after the next line is refused and would drop its event.
        self._paused_at_entry = output_gate.paused_seconds()
        output_gate.pause()
        connection.set_read_only(True)

    def _leave_degraded(self, entered: float) -> None:
        self.state = LeaseState.HELD
        proc_tree.set_lease_uncertain(False)
        connection.set_read_only(False)
        output_gate.resume()  # after writes work again, so the backlog is persisted
        seconds = time.monotonic() - entered
        self.uncertain_seconds += seconds
        if self.on_recovered is not None:
            try:
                self.on_recovered(seconds, output_gate.paused_seconds() - self._paused_at_entry)
            except Exception:
                logger.exception("lease recovery notice failed")

    def _extended_deadline(self, entered: float, now: float) -> float:
        """The base window plus the stall time measured since the uncertainty began, never past the cap."""
        stall = self._loop_watch.stall_seconds_between(entered, now) if self._loop_watch is not None else 0.0
        return entered + min(RECHECK_WINDOW_SECONDS + stall, MAX_UNCERTAIN_SECONDS)

    async def _read_holder(self) -> HolderRead:
        """Ask over a fresh connection who holds the lock. Failing to get an answer is ``UNKNOWN``, never a reading
        that another server holds it."""
        if self._holder_check is None:
            return HolderRead.UNKNOWN
        try:
            async with asyncio.timeout(HOLDER_CHECK_TIMEOUT_SECONDS):
                holder = await self._holder_check()
        except Exception as exc:
            logger.warning("lease holder check on a fresh connection got no answer: %s", type(exc).__name__)
            return HolderRead.UNKNOWN
        if holder is None:
            read = HolderRead.NONE
        else:
            read = HolderRead.OURS if holder == self._server_pid else HolderRead.OTHER
        if read is not HolderRead.OURS:
            logger.error("lease holder check found backend_pid=%s, ours is %s", holder, self._server_pid)
        return read

    async def _health(self) -> None:
        # While HELD a positive answer confirms the lock whatever the loop lag was: the lock is session-scoped,
        # so a reply of held=True on an open connection is proof, and a stall can only delay its arrival.
        # While UNCERTAIN (no proof of loss: timeouts and any other error that is not a positive read) spawns and database writes are refused; the lease is
        # given up only on proof of loss, or when, after the extended window, a fresh connection reads that another
        # backend or none holds the lock. A fresh check without an answer keeps it degraded and is retried.
        entered: float | None = None
        verify_at, verified = 0.0, False  # verified: a fresh-connection check already ran in this window
        unanswered = alerts = 0  # fresh checks in a row without an answer; ERRORs logged for the bound
        lock_conn_failed = False  # the lock connection closed or failed while unconfirmed: it cannot confirm
        while self.state in (LeaseState.HELD, LeaseState.UNCERTAIN):
            await asyncio.sleep(HEALTH_INTERVAL_SECONDS if entered is None
                                else min(HEALTH_INTERVAL_SECONDS, RECHECK_INTERVAL_SECONDS))
            if self.state not in (LeaseState.HELD, LeaseState.UNCERTAIN):
                return
            timeout = HEALTH_TIMEOUT_SECONDS if entered is None else RECHECK_TIMEOUT_SECONDS
            started = ended = time.monotonic()
            lag = 0.0
            try:
                try:
                    held = await self._query_health(timeout, bound_lock_wait=entered is not None)
                finally:
                    ended = time.monotonic()
                    lag = (self._loop_watch.stall_seconds_between(started, ended)
                           if self._loop_watch is not None else 0.0)
                if self.state not in (LeaseState.HELD, LeaseState.UNCERTAIN):
                    return
                if held is False:
                    self.lose("health check found no lock")
                    return
                if self._conn.is_closed():
                    self.lose("lock connection closed")
                    return
                if entered is not None:
                    self._leave_degraded(entered)
                    entered = None
                    logger.info("control plane lock confirmed held; resumed agent spawns and writes")
                continue
            except Exception as exc:
                if self.state not in (LeaseState.HELD, LeaseState.UNCERTAIN):
                    return
                connection_error = isinstance(exc, (asyncpg.PostgresConnectionError, OSError))
                if self._conn.is_closed() or (connection_error and not isinstance(exc, TimeoutError)):
                    if entered is None:
                        self.lose(f"lock health check failed: {type(exc).__name__}")
                        return
                    # Unconfirmed already: not proof (see _lock_connection_closed), and this connection cannot
                    # confirm the lock any more, so fresh-connection reads decide, the first one at once.
                    if not lock_conn_failed:
                        lock_conn_failed, verified, verify_at = True, True, time.monotonic()
                        logger.error("control plane lock connection failed while the lock is unconfirmed (%s); "
                                     "a fresh connection decides", type(exc).__name__)
                else:
                    # Not proof: a timeout, a statement cancelled by the server's own timeout, any other error.
                    # Only the checks above (a lock read of False, a closed or failed connection while held) and a
                    # fresh connection's positive read of another holder end the lease.
                    now = time.monotonic()
                    if entered is None:
                        entered = now
                        verified, lock_conn_failed = False, False
                        unanswered = alerts = 0
                        self._enter_degraded()
                        logger.error("control plane lock cannot be confirmed: agent spawns and database writes are "
                                     "refused until it is (windows=%d)", self.uncertain_windows)
                    logger.warning("lease health check timed out after %.1f s (loop lag %.1f s); rechecking",
                                   now - started, lag)
            if entered is not None and self.state is LeaseState.UNCERTAIN:
                now = time.monotonic()
                if not verified:
                    verify_at = self._extended_deadline(entered, now)
                if now >= verify_at:
                    read = await self._read_holder()
                    if self.state is not LeaseState.UNCERTAIN:
                        return
                    if read is HolderRead.OTHER or read is HolderRead.NONE:
                        self.lose("lock could not be confirmed and a fresh connection reads that "
                                  + ("another backend holds it" if read is HolderRead.OTHER
                                     else "no backend holds it"), LossKind.UNCONFIRMED)
                        return
                    uncertain = time.monotonic() - entered
                    if read is HolderRead.UNKNOWN:
                        unanswered += 1
                        wait = holder_retry_seconds(unanswered)
                        verified, verify_at = True, time.monotonic() + wait
                        if uncertain >= UNKNOWN_ALERT_SECONDS * (alerts + 1):
                            alerts = int(uncertain // UNKNOWN_ALERT_SECONDS)
                            logger.error("control plane lock is still unknown after %.0f s: neither the lock "
                                         "connection nor a fresh connection answers. Staying degraded (writes and "
                                         "spawns refused, runs kept); the server exits only when a fresh connection "
                                         "reads that the lock is not this server's", uncertain)
                        else:
                            logger.warning("control plane lock ownership unknown (%.0f s uncertain, %d fresh check(s) "
                                           "without an answer); staying degraded, next check in %.0f s",
                                           uncertain, unanswered, wait)
                        continue
                    unanswered = 0
                    verified, verify_at = True, time.monotonic() + HOLDER_RECHECK_SECONDS
                    if self.on_restart is not None and uncertain >= DEGRADED_RESTART_SECONDS:
                        logger.error("control plane lock is unconfirmed on the lock connection for %.0f s while a "
                                     "fresh connection shows this server as the holder; restarting the planned way",
                                     uncertain)
                        self.on_restart()
                        return
                    logger.error("control plane lock is unconfirmed on the lock connection but a fresh connection "
                                 "shows this server as the holder; staying degraded (%.0f s uncertain)", uncertain)

    async def bump_epoch(self) -> int:
        async with self._query_lock:
            if self.state is not LeaseState.HELD:
                raise RuntimeError("the control plane lock is not held")
            self.epoch = await self._conn.fetchval("""
                INSERT INTO system_settings (key, value) VALUES ($1, '1')
                ON CONFLICT (key) DO UPDATE
                SET value = (system_settings.value::bigint + 1)::text, updated_at = now()
                RETURNING value::bigint
            """, EPOCH_KEY)
            return self.epoch

    def lose(self, reason: str, kind: LossKind = LossKind.PROVEN) -> None:
        if self.state not in (LeaseState.HELD, LeaseState.UNCERTAIN):
            return
        self.state = LeaseState.LOST
        self.loss_kind = kind
        logger.error("control plane lock lost reason=%s kind=%s; exiting", reason, kind.value)
        self._on_lost(reason)

    async def release(self) -> None:
        if self.state in (LeaseState.HELD, LeaseState.UNCERTAIN):
            self.state = LeaseState.RELEASED
        if self._health_task is not None:
            await cancel_tasks([self._health_task], raise_errors=True)
        try:
            await asyncio.wait_for(self._conn.close(), HEALTH_TIMEOUT_SECONDS)
        except TimeoutError:
            self._conn.terminate()
            logger.warning("control plane lock connection close timed out; terminated")
