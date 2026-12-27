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
        """Run one bounded sweep pass. Returns the list of woken Work Items."""
        if not force and not await work_items_service.enabled(pool=pool):
            return []

        woken = await db_work_items.claim_due_waiting_items(
            limit=self._batch_limit,
            now=now,
            pool=pool,
        )
        for item in woken:
            try:
                await work_items_service.emit_work_item_sse(self._broadcaster, item, pool=pool)
            except Exception:
                logger.warning(
                    "work_items_sweeper: SSE publish failed for %s",
                    item.get("item_id"),
                    exc_info=True,
                )
            try:
                await work_items_service.wake_work_item_owner(
                    item,
                    reason=item.get("wake_reason") or "waiting_wake_due",
                    live_workers=self._live_workers,
                    bus=self._bus,
                )
            except Exception:
                logger.warning(
                    "work_items_sweeper: owner wakeup failed for %s",
                    item.get("item_id"),
                    exc_info=True,
                )
        if woken:
            logger.info("work_items_sweeper: woke %d waiting work item(s)", len(woken))
        return woken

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
