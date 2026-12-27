"""Control-plane coordination for transactional step result receipts (M4 Track A, #2277)."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

import asyncpg

from ..db import step_result_receipts as db_receipts
from ..db import system_settings
from ..db.connection import PoolNotInitializedError, get_pool
from ..db.step_result_receipts import ApplyOutcome, StepResultReceipt

logger = logging.getLogger(__name__)

SETTING_ENABLED = "hot_upgrade.transactional_receipts.enabled"
SETTING_RETENTION_DAYS = "hot_upgrade.receipt_retention_days"
DB_UNAVAILABLE_HARD_STOP_SEC = 60.0
DEFAULT_PURGE_INTERVAL_SEC = 3600.0

_replay_observer: Callable[[int], None] | None = None


def set_replay_observer(observer: Callable[[int], None] | None) -> None:
    """Register a control-plane callback notified when a persisted receipt is replayed at startup."""
    global _replay_observer
    _replay_observer = observer


def notify_receipt_replayed(count: int = 1) -> None:
    observer = _replay_observer
    if observer is not None and count > 0:
        try:
            observer(count)
        except Exception:
            logger.debug("receipt replay observer failed", exc_info=True)


async def is_enabled(*, pool: asyncpg.Pool | None = None) -> bool:
    """Return whether transactional step result receipts are enabled (default: True)."""
    try:
        raw = await system_settings.get_setting(SETTING_ENABLED, pool=pool)
    except PoolNotInitializedError:
        return True
    except Exception:
        logger.debug("could not read %s; defaulting to enabled", SETTING_ENABLED, exc_info=True)
        return True
    if raw is None:
        return True
    return str(raw).strip().lower() not in ("0", "false", "off", "no")


async def retention_days(*, pool: asyncpg.Pool | None = None) -> int:
    """Return applied-receipt evidence retention in days (default: 14, clamped to 1..90)."""
    try:
        raw = await system_settings.get_setting(SETTING_RETENTION_DAYS, pool=pool)
    except PoolNotInitializedError:
        return db_receipts.DEFAULT_RETENTION_DAYS
    except Exception:
        logger.debug("could not read %s; using default %d days",
                     SETTING_RETENTION_DAYS, db_receipts.DEFAULT_RETENTION_DAYS, exc_info=True)
        return db_receipts.DEFAULT_RETENTION_DAYS
    if raw is None:
        return db_receipts.DEFAULT_RETENTION_DAYS
    try:
        return db_receipts.clamp_retention_days(int(str(raw).strip()))
    except (TypeError, ValueError):
        return db_receipts.DEFAULT_RETENTION_DAYS


async def persist_step_result(
    *,
    run_id: str,
    task_id: str,
    step_id: str,
    result_kind: str,
    payload: Mapping[str, Any],
    attempt_id: str | int | None = None,
    record_id: int | None = None,
    producer_epoch: int = 0,
    pool: asyncpg.Pool | None = None,
) -> StepResultReceipt | None:
    """Persist a step terminal result before releasing its keeper directory or publishing on the bus.

    Returns ``None`` when transactional receipts are disabled via ``system_settings``.
    Propagates database errors so the caller keeps the run directory intact instead of deleting it.
    """
    if not await is_enabled(pool=pool):
        return None
    return await db_receipts.persist_receipt(
        run_id=run_id,
        task_id=task_id,
        step_id=step_id,
        result_kind=result_kind,
        payload_json=payload,
        attempt_id=attempt_id,
        record_id=record_id,
        producer_epoch=producer_epoch,
        pool=pool,
    )


async def apply_receipt_atomically(
    receipt_id: str,
    *,
    epoch: int = 0,
    apply_fn: Callable[[asyncpg.Connection, StepResultReceipt], Awaitable[Any]],
    pool: asyncpg.Pool | None = None,
) -> tuple[ApplyOutcome, StepResultReceipt | None]:
    """Run ``apply_fn`` and transition ``receipt_id`` to ``applied`` in one PostgreSQL transaction."""
    db_pool = pool or get_pool()
    days = await retention_days(pool=db_pool)
    async with db_pool.acquire() as conn, conn.transaction():
        return await db_receipts.apply_receipt_in_tx(
            conn,
            receipt_id,
            epoch=epoch,
            apply_fn=apply_fn,
            retention_days=days,
        )


async def get_receipt_by_run(
    run_id: str,
    result_kind: str,
    *,
    pool: asyncpg.Pool | None = None,
) -> StepResultReceipt | None:
    return await db_receipts.get_receipt_by_run(run_id, result_kind, pool=pool)


async def list_pending_for_startup(
    *,
    task_ids: Sequence[str] | None = None,
    limit: int = 500,
    pool: asyncpg.Pool | None = None,
) -> list[StepResultReceipt]:
    if not await is_enabled(pool=pool):
        return []
    return await db_receipts.list_pending_receipts(task_ids=task_ids, limit=limit, pool=pool)


async def purge_expired(
    *,
    batch_size: int = db_receipts.DEFAULT_PURGE_BATCH_SIZE,
    pool: asyncpg.Pool | None = None,
) -> int:
    days = await retention_days(pool=pool)
    return await db_receipts.purge_expired_applied_receipts(
        retention_days=days,
        batch_size=batch_size,
        pool=pool,
    )
