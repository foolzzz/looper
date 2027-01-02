"""Background anti-zombie wake sweeper for ``waiting`` Work Items (RFC M1 §3.5).

Periodically scans ``status = 'waiting' AND wake_at <= now()`` in bounded batches
(50 items, ``FOR UPDATE SKIP LOCKED``), advances due items to ``in_progress`` (or
``needs_you`` when human confirmation is required), emits SSE events, and wakes
the bound Live Worker or Manager session.

Idle no-op when ``work_items.enabled`` is ``false``. Uses ``asyncio.timeout``
exclusively (never ``asyncio.wait_for``). Zero LLM calls (RFC 0001).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import datetime
from typing import Any

from ..db import work_items as db_work_items
from . import work_items as work_items_service

logger = logging.getLogger(__name__)

DEFAULT_SWEEP_INTERVAL_SECONDS = 60.0
DEFAULT_BATCH_LIMIT = 50
SWEEP_TIMEOUT_SECONDS = 25.0


class WorkItemWakeSweeper:
    """Periodic sweeper that prevents ``waiting`` Work Items from stalling indefinitely."""

    def __init__(
        self,
        *,
        broadcaster: Any = None,
        live_workers: Any = None,
        bus: Any = None,
        interval_seconds: float = DEFAULT_SWEEP_INTERVAL_SECONDS,
        batch_limit: int = DEFAULT_BATCH_LIMIT,
    ) -> None:
        self._broadcaster = broadcaster
        self._live_workers = live_workers
        self._bus = bus
        self._interval = max(1.0, float(interval_seconds))
        self._batch_limit = max(1, min(int(batch_limit), 200))
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run_loop(), name="work-items-wake-sweeper")

    async def stop(self) -> None:
        self._stop_event.set()
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def sweep_once(
        self,
        *,
        now: datetime | None = None,
        force: bool = False,
        pool=None,
    ) -> list[dict[str, Any]]:
        """Run one bounded sweep pass. Returns the list of wake-settled Work Items."""
        if not force and not await work_items_service.enabled(pool=pool):
            return []

        newly_claimed = await db_work_items.claim_due_waiting_items(
            limit=self._batch_limit,
            now=now,
            pool=pool,
        )
        newly_ids = {str(item["item_id"]) for item in newly_claimed}
        pending_retries = await db_work_items.list_pending_wake_deliveries(
            limit=self._batch_limit,
            now=now,
            exclude_item_ids=list(newly_ids),
            pool=pool,
        )
        candidates = [*newly_claimed, *pending_retries]

        settled: list[dict[str, Any]] = []
        delivered_count = 0
        unbound_count = 0
        failed_count = 0

        for item in candidates:
            item_id = str(item["item_id"])
            if item_id in newly_ids:
                try:
                    await work_items_service.emit_work_item_sse(self._broadcaster, item, pool=pool)
                except Exception:
                    logger.warning(
                        "work_items_sweeper: SSE publish failed for %s",
                        item_id,
                        exc_info=True,
                    )
            try:
                ok, wake_outcome = await work_items_service.wake_work_item_owner_detailed(
                    item,
                    reason=item.get("wake_reason") or "waiting_wake_due",
                    live_workers=self._live_workers,
                    bus=self._bus,
                    pool=pool,
                )
            except Exception as exc:
                ok = False
                wake_outcome = "failed"
                logger.warning(
                    "work_items_sweeper: owner wakeup failed for %s",
                    item_id,
                    exc_info=True,
                )
                try:
                    await db_work_items.record_wake_delivery_failure(
                        item_id,
                        error=str(exc),
                        pool=pool,
                    )
                except Exception:
                    logger.debug("work_items_sweeper: failed to record wake failure for %s", item_id, exc_info=True)
                failed_count += 1
                continue

            if ok:
                acked = await db_work_items.acknowledge_wake_delivery(
                    item_id,
                    fired_at=now,
                    delivery_status=wake_outcome,
                    pool=pool,
                )
                settled.append(acked or item)
                delivered_count += 1
            elif wake_outcome == "unbound":
                acked = await db_work_items.acknowledge_wake_delivery(
                    item_id,
                    fired_at=now,
                    delivery_status="unbound",
                    pool=pool,
                )
                settled.append(acked or item)
                unbound_count += 1
            else:
                failed_count += 1
                try:
                    await db_work_items.record_wake_delivery_failure(
                        item_id,
                        error="owner_wakeup_unavailable",
                        pool=pool,
                    )
                except Exception:
                    logger.debug("work_items_sweeper: failed to record wake failure for %s", item_id, exc_info=True)

        try:
            await work_items_service.reconcile_closed_user_gate_work_items(
                broadcaster=self._broadcaster,
                pool=pool,
            )
        except Exception:
            logger.debug("work_items_sweeper: user_gate close reconciliation failed", exc_info=True)

        if candidates:
            logger.info(
                "work_items_sweeper: processed=%d newly_claimed=%d retried=%d delivered=%d unbound=%d failed=%d",
                len(candidates),
                len(newly_claimed),
                len(pending_retries),
                delivered_count,
                unbound_count,
                failed_count,
            )
        return settled

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                async with asyncio.timeout(self._interval):
                    await self._stop_event.wait()
            except TimeoutError:
                pass
            except asyncio.CancelledError:
                raise
            if self._stop_event.is_set():
                break
            try:
                async with asyncio.timeout(SWEEP_TIMEOUT_SECONDS):
                    await self.sweep_once()
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                logger.warning("work_items_sweeper: sweep pass timed out after %.1fs", SWEEP_TIMEOUT_SECONDS)
            except Exception:
                logger.exception("work_items_sweeper: sweep pass failed")
