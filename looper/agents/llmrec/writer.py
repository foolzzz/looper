"""A bounded, retrying writer, independent of the forwarding path."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter
from typing import TYPE_CHECKING

import asyncpg

from looper.db import llm_requests

if TYPE_CHECKING:
    from .capture import Capture

logger = logging.getLogger(__name__)

_TRANSIENT_ERRORS = (
    OSError,
    TimeoutError,
    asyncpg.PostgresConnectionError,
    asyncpg.TransactionRollbackError,
    asyncpg.InsufficientResourcesError,
    asyncpg.OperatorInterventionError,
)
_PERMANENT_SCHEMA_ERRORS = (
    asyncpg.SyntaxOrAccessError,
    asyncpg.InvalidCatalogNameError,
    asyncpg.InvalidSchemaNameError,
    asyncpg.FeatureNotSupportedError,
)
_PERMANENT_ROW_ERRORS = (
    asyncpg.IntegrityConstraintViolationError,
    asyncpg.DataError,
    asyncpg.ProgramLimitExceededError,
)


class DbSink:
    def __init__(
        self,
        pool: asyncpg.Pool | None,
        *,
        max_pending_bytes: int = 256 * 1024 * 1024,
        initial_backoff_s: float = 1.0,
        max_backoff_s: float = 30.0,
        max_permanent_retries: int = 3,
    ):
        self.pool = pool
        self.pool_ready = asyncio.Event()
        if pool is not None:
            self.pool_ready.set()
        self.max_pending_bytes = max_pending_bytes
        self.initial_backoff_s = max(0.01, float(initial_backoff_s))
        self.max_backoff_s = max(self.initial_backoff_s, float(max_backoff_s))
        self.max_permanent_retries = max(1, int(max_permanent_retries))
        self.pending = 0
        self.recorded = 0
        self.gaps = 0
        self.dropped = 0
        self.gap_reasons: Counter[str] = Counter()
        self.write_errors = 0
        self.permanent_write_errors = 0
        self.consecutive_failures = 0
        self.healthy = True
        self.degraded = False
        self._first_failure_monotonic: float | None = None
        self._pending_bytes = 0
        self._queue: asyncio.Queue[tuple[Capture, int, float]] = asyncio.Queue()
        self._active_batch_oldest_monotonic: float | None = None
        self._closing = asyncio.Event()
        self._task: asyncio.Task | None = None

    @property
    def writer_healthy(self) -> bool:
        return self.healthy and not self.degraded

    @property
    def failing_for_s(self) -> float:
        if self._first_failure_monotonic is None:
            return 0.0
        return round(max(0.0, time.monotonic() - self._first_failure_monotonic), 3)

    @property
    def oldest_pending_age_s(self) -> float:
        now = time.monotonic()
        oldest = self._active_batch_oldest_monotonic
        if oldest is None and not self._queue.empty():
            try:
                oldest = self._queue._queue[0][2]  # type: ignore[attr-defined]
            except (AttributeError, IndexError):
                oldest = None
        if oldest is None:
            return 0.0
        return round(max(0.0, now - oldest), 3)

    def offer(self, capture: Capture) -> bool:
        size = capture.size()
        if not self.healthy or self._closing.is_set() or self._pending_bytes + size > self.max_pending_bytes:
            return False
        self._pending_bytes += size
        self.pending += 1
        self._queue.put_nowait((capture, size, time.monotonic()))
        return True

    def _record_success(self, items: list[tuple[Capture, int, float]], outcomes: list[str] | None) -> None:
        any_persisted = False
        for idx, (capture, _, _) in enumerate(items):
            outcome = outcomes[idx] if outcomes is not None and idx < len(outcomes) else None
            if outcome == "dropped":
                self.dropped += 1
                self.write_errors += 1
                self.permanent_write_errors += 1
            elif outcome == "metadata_only":
                any_persisted = True
                reason = getattr(capture, "record_gap", None) or "rejected_by_database"
                self.gaps += 1
                self.gap_reasons[reason] += 1
            elif reason := getattr(capture, "record_gap", None):
                any_persisted = True
                self.gaps += 1
                self.gap_reasons[reason] += 1
            else:
                any_persisted = True
                self.recorded += 1
        if any_persisted:
            self.consecutive_failures = 0
            self._first_failure_monotonic = None
            self.degraded = False
        elif items:
            self._mark_failure(degrade=True)

    def _mark_failure(self, *, degrade: bool = False) -> None:
        self.consecutive_failures += 1
        if self._first_failure_monotonic is None:
            self._first_failure_monotonic = time.monotonic()
        if degrade:
            self.degraded = True

    def _release_items(self, items: list[tuple[Capture, int, float]]) -> None:
        self.pending = max(0, self.pending - len(items))
        self._pending_bytes = max(0, self._pending_bytes - sum(size for _, size, _ in items))

    async def _isolate_and_drain(
        self,
        batch: list[tuple[Capture, int, float]],
    ) -> list[tuple[Capture, int, float]]:
        """Isolate poisoned records one by one so healthy captures in the same batch still persist."""
        remaining: list[tuple[Capture, int, float]] = []
        persisted_any = False
        for idx, item in enumerate(batch):
            capture, _, _ = item
            try:
                if self.pool is None:
                    raise ConnectionError("recording database is not connected")
                outcomes = await llm_requests.write_batch([capture], pool=self.pool)
            except _TRANSIENT_ERRORS:
                self.write_errors += 1
                self._mark_failure(degrade=False)
                remaining = batch[idx:]
                break
            except Exception as item_error:
                self.write_errors += 1
                self.permanent_write_errors += 1
                self.dropped += 1
                route_id = getattr(getattr(capture, "route", None), "id", None)
                seq = getattr(capture, "seq", None)
                logger.error(
                    "model request permanently dropped; error_class=%s route_id=%s seq=%s",
                    type(item_error).__name__,
                    route_id,
                    seq,
                )
                self._release_items([item])
                continue
            self._record_success([item], outcomes)
            self._release_items([item])
            if outcomes is None or (outcomes and outcomes[0] != "dropped"):
                persisted_any = True
        if not persisted_any and not remaining:
            self._mark_failure(degrade=True)
        return remaining

    async def run(self, *, recover: bool = False) -> None:
        self._task = asyncio.current_task()
        batch: list[tuple[Capture, int, float]] = []
        backoff = self.initial_backoff_s
        batch_non_transient_attempts = 0
        try:
            while not self._closing.is_set() or self.pending:
                if not batch:
                    self._active_batch_oldest_monotonic = None
                    batch_non_transient_attempts = 0
                    try:
                        batch.append(await asyncio.wait_for(self._queue.get(), .5))
                    except TimeoutError:
                        continue
                    deadline = asyncio.get_running_loop().time() + .5
                    while len(batch) < 50:
                        remaining = deadline - asyncio.get_running_loop().time()
                        if remaining <= 0:
                            break
                        try:
                            if self._closing.is_set():
                                batch.append(self._queue.get_nowait())
                            else:
                                batch.append(await asyncio.wait_for(self._queue.get(), remaining))
                        except (TimeoutError, asyncio.QueueEmpty):
                            break
                    self._active_batch_oldest_monotonic = batch[0][2]
                try:
                    if self.pool is None:
                        raise ConnectionError("recording database is not connected")
                    outcomes = await llm_requests.write_batch([capture for capture, _, _ in batch], pool=self.pool)
                except _TRANSIENT_ERRORS:
                    self.write_errors += 1
                    self._mark_failure(degrade=False)
                    # Database exceptions can contain DSNs or query parameters. Log metadata only.
                    logger.warning("model request write failed; pending=%d retry_s=%.2f", self.pending, backoff)
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, self.max_backoff_s)
                    continue
                except _PERMANENT_SCHEMA_ERRORS as error:
                    self.write_errors += 1
                    logger.error("model request write schema error; error_class=%s", type(error).__name__)
                    if not recover:
                        raise
                    self.permanent_write_errors += len(batch)
                    self.dropped += len(batch)
                    self._mark_failure(degrade=True)
                    self._release_items(batch)
                    batch.clear()
                    self._active_batch_oldest_monotonic = None
                    backoff = self.initial_backoff_s
                    continue
                except _PERMANENT_ROW_ERRORS as error:
                    self.write_errors += 1
                    logger.error("model request write row error; error_class=%s", type(error).__name__)
                    if not recover:
                        raise
                    if len(batch) > 1:
                        batch = await self._isolate_and_drain(batch)
                        self._active_batch_oldest_monotonic = batch[0][2] if batch else None
                    else:
                        capture = batch[0][0]
                        self.permanent_write_errors += 1
                        self.dropped += 1
                        self._mark_failure(degrade=True)
                        logger.error(
                            "model request permanently dropped; error_class=%s route_id=%s seq=%s",
                            type(error).__name__,
                            getattr(getattr(capture, "route", None), "id", None),
                            getattr(capture, "seq", None),
                        )
                        self._release_items(batch)
                        batch.clear()
                        self._active_batch_oldest_monotonic = None
                    if batch:
                        await asyncio.sleep(backoff)
                        backoff = min(backoff * 2, self.max_backoff_s)
                    else:
                        backoff = self.initial_backoff_s
                    continue
                except Exception as error:
                    self.write_errors += 1
                    logger.error("model request write failed; error_class=%s", type(error).__name__)
                    if not recover:
                        raise
                    batch_non_transient_attempts += 1
                    if batch_non_transient_attempts >= self.max_permanent_retries:
                        if len(batch) > 1:
                            batch = await self._isolate_and_drain(batch)
                            self._active_batch_oldest_monotonic = batch[0][2] if batch else None
                        else:
                            capture = batch[0][0]
                            self.permanent_write_errors += 1
                            self.dropped += 1
                            self._mark_failure(degrade=True)
                            logger.error(
                                "model request permanently dropped after retries; error_class=%s route_id=%s seq=%s",
                                type(error).__name__,
                                getattr(getattr(capture, "route", None), "id", None),
                                getattr(capture, "seq", None),
                            )
                            self._release_items(batch)
                            batch.clear()
                            self._active_batch_oldest_monotonic = None
                        batch_non_transient_attempts = 0
                        if batch:
                            await asyncio.sleep(backoff)
                            backoff = min(backoff * 2, self.max_backoff_s)
                        else:
                            backoff = self.initial_backoff_s
                        continue
                    self._mark_failure(degrade=False)
                    # Retry briefly for transient unexpected failures before quarantining the batch.
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, self.max_backoff_s)
                    continue
                self._record_success(batch, outcomes)
                self._release_items(batch)
                batch.clear()
                self._active_batch_oldest_monotonic = None
                batch_non_transient_attempts = 0
                backoff = self.initial_backoff_s
        finally:
            self.healthy = False
            self._task = None

    async def close(self, timeout: float = 10) -> None:
        self._closing.set()
        task = self._task
        if task is not None and task is not asyncio.current_task():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout)
            except TimeoutError:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
