"""Database CRUD helpers for the bounded outbound alert retry queue.

Pure DB layer (never imports ``looper.agents``). Caps active ``pending`` rows
at ``MAX_ACTIVE_PENDING_ROWS`` (500) by expiring the oldest pending rows inside
the enqueue transaction.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

import asyncpg

from .connection import get_pool

MAX_ACTIVE_PENDING_ROWS = 500
VALID_ALERT_KINDS = frozenset({"alert", "recovery", "run_notice"})
VALID_STATES = frozenset({"pending", "delivered", "superseded", "expired"})
TERMINAL_STATES = ("delivered", "superseded", "expired")

_COLUMNS = (
    "retry_id, source_kind, source_id, alert_kind, dedupe_key, channel_id, "
    "chat_id, message_text, attempt_count, max_attempts, next_retry_at, "
    "state, last_error, created_at, updated_at"
)


def _utcnow(now: datetime | None = None) -> datetime:
    return now if now is not None else datetime.now(timezone.utc)


@asynccontextmanager
async def _transaction(db: Any) -> AsyncIterator[asyncpg.Connection]:
    if isinstance(db, asyncpg.Connection):
        async with db.transaction():
            yield db
    else:
        async with db.acquire() as conn:
            async with conn.transaction():
                yield conn


def _validate_positive_int(value: int, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{field} must be a positive integer, got {value!r}")
    return value


async def enqueue_or_dedupe(
    *,
    source_kind: str,
    source_id: str,
    alert_kind: str,
    dedupe_key: str,
    channel_id: str,
    chat_id: str,
    message_text: str,
    next_retry_at: datetime,
    max_attempts: int = 5,
    last_error: str = "",
    attempt_count: int = 0,
    retry_id: str | None = None,
    now: datetime | None = None,
    max_pending: int = MAX_ACTIVE_PENDING_ROWS,
    pool: Any = None,
) -> dict[str, Any]:
    """Insert a pending alert retry or update an existing row sharing ``dedupe_key``.

    Enforces the active pending cap (``max_pending``, default 500) by expiring
    the oldest excess pending rows other than the upserted row.
    """
    if alert_kind not in VALID_ALERT_KINDS:
        raise ValueError(f"invalid alert_kind {alert_kind!r}; expected one of {sorted(VALID_ALERT_KINDS)}")
    _validate_positive_int(max_attempts, "max_attempts")
    _validate_positive_int(max_pending, "max_pending")
    if isinstance(attempt_count, bool) or not isinstance(attempt_count, int) or attempt_count < 0:
        raise ValueError(f"attempt_count must be >= 0, got {attempt_count!r}")

    db = pool or get_pool()
    ts = _utcnow(now)
    row_id = retry_id or f"ar_{uuid.uuid4().hex}"
    err = (last_error or "")[:1000]

    async with _transaction(db) as conn:
        row = await conn.fetchrow(
            f"""
            INSERT INTO outbound_alert_retries (
                retry_id, source_kind, source_id, alert_kind, dedupe_key,
                channel_id, chat_id, message_text, attempt_count, max_attempts,
                next_retry_at, state, last_error, created_at, updated_at
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, 'pending', $12, $13, $13)
            ON CONFLICT (dedupe_key) DO UPDATE SET
                channel_id = CASE
                    WHEN outbound_alert_retries.state = 'pending' THEN EXCLUDED.channel_id
                    ELSE outbound_alert_retries.channel_id
                END,
                chat_id = CASE
                    WHEN outbound_alert_retries.state = 'pending' THEN EXCLUDED.chat_id
                    ELSE outbound_alert_retries.chat_id
                END,
                message_text = CASE
                    WHEN outbound_alert_retries.state = 'pending' THEN EXCLUDED.message_text
                    ELSE outbound_alert_retries.message_text
                END,
                last_error = CASE
                    WHEN outbound_alert_retries.state = 'pending' THEN EXCLUDED.last_error
                    ELSE outbound_alert_retries.last_error
                END,
                next_retry_at = CASE
                    WHEN outbound_alert_retries.state = 'pending'
                        THEN LEAST(outbound_alert_retries.next_retry_at, EXCLUDED.next_retry_at)
                    ELSE outbound_alert_retries.next_retry_at
                END,
                updated_at = $13
            RETURNING {_COLUMNS}
            """,
            row_id,
            source_kind,
            source_id,
            alert_kind,
            dedupe_key,
            channel_id,
            chat_id,
            message_text,
            attempt_count,
            max_attempts,
            next_retry_at,
            err,
            ts,
        )
        assert row is not None
        active_count = int(
            await conn.fetchval(
                "SELECT count(*) FROM outbound_alert_retries WHERE state = 'pending'"
            )
            or 0
        )
        overflow = active_count - max_pending
        if overflow > 0:
            await conn.execute(
                """
                WITH victim AS (
                    SELECT retry_id
                    FROM outbound_alert_retries
                    WHERE state = 'pending' AND retry_id <> $1
                    ORDER BY created_at ASC, retry_id ASC
                    LIMIT $2
                )
                UPDATE outbound_alert_retries AS target
                SET state = 'expired',
                    last_error = CASE
                        WHEN target.last_error = '' THEN 'evicted: pending queue cap reached'
                        ELSE target.last_error || '; evicted: pending queue cap reached'
                    END,
                    updated_at = $3
                FROM victim
                WHERE target.retry_id = victim.retry_id
                """,
                row["retry_id"],
                overflow,
                ts,
            )
        return dict(row)


async def list_due(
    *,
    now: datetime | None = None,
    limit: int = 20,
    source_kind: str | None = None,
    pool: Any = None,
) -> list[dict[str, Any]]:
    """Return due ``pending`` retry rows ordered oldest-due first."""
    _validate_positive_int(limit, "limit")
    db = pool or get_pool()
    ts = _utcnow(now)
    rows = await db.fetch(
        f"""
        SELECT {_COLUMNS}
        FROM outbound_alert_retries
        WHERE state = 'pending'
          AND next_retry_at <= $1
          AND ($2::text IS NULL OR source_kind = $2)
        ORDER BY next_retry_at ASC, created_at ASC, retry_id ASC
        LIMIT $3
        """,
        ts,
        source_kind,
        limit,
    )
    return [dict(row) for row in rows]


async def list_pending_alerts(
    *,
    source_kind: str,
    source_id: str,
    pool: Any = None,
) -> list[dict[str, Any]]:
    """Return all ``pending`` ``alert`` rows for ``(source_kind, source_id)``."""
    db = pool or get_pool()
    rows = await db.fetch(
        f"""
        SELECT {_COLUMNS}
        FROM outbound_alert_retries
        WHERE source_kind = $1
          AND source_id = $2
          AND alert_kind = 'alert'
          AND state = 'pending'
        ORDER BY created_at ASC, retry_id ASC
        """,
        source_kind,
        source_id,
    )
    return [dict(row) for row in rows]


async def mark_delivered(
    retry_id: str,
    *,
    now: datetime | None = None,
    pool: Any = None,
) -> dict[str, Any] | None:
    """Mark a ``pending`` retry row as ``delivered``."""
    db = pool or get_pool()
    ts = _utcnow(now)
    row = await db.fetchrow(
        f"""
        UPDATE outbound_alert_retries
        SET state = 'delivered',
            last_error = '',
            updated_at = $2
        WHERE retry_id = $1 AND state = 'pending'
        RETURNING {_COLUMNS}
        """,
        retry_id,
        ts,
    )
    return dict(row) if row is not None else None


async def mark_retry_failed(
    retry_id: str,
    *,
    error: str,
    next_retry_at: datetime | None,
    expire: bool = False,
    now: datetime | None = None,
    pool: Any = None,
) -> dict[str, Any] | None:
    """Increment ``attempt_count`` and either schedule the next retry or expire the row."""
    db = pool or get_pool()
    ts = _utcnow(now)
    err = (error or "")[:1000]
    row = await db.fetchrow(
        f"""
        UPDATE outbound_alert_retries
        SET attempt_count = attempt_count + 1,
            state = CASE
                WHEN $4::boolean OR (attempt_count + 1) >= max_attempts OR $3::timestamptz IS NULL
                    THEN 'expired'
                ELSE 'pending'
            END,
            next_retry_at = COALESCE($3, next_retry_at),
            last_error = $2,
            updated_at = $5
        WHERE retry_id = $1 AND state = 'pending'
        RETURNING {_COLUMNS}
        """,
        retry_id,
        err,
        next_retry_at,
        expire,
        ts,
    )
    return dict(row) if row is not None else None


async def supersede_pending_alerts(
    *,
    source_kind: str,
    source_id: str,
    retry_ids: Sequence[str] | None = None,
    reason: str = "superseded by recovery",
    now: datetime | None = None,
    pool: Any = None,
) -> int:
    """Mark matching ``pending`` ``alert`` rows for ``(source_kind, source_id)`` as ``superseded``."""
    db = pool or get_pool()
    ts = _utcnow(now)
    if retry_ids is not None:
        ids = list(retry_ids)
        if not ids:
            return 0
        rows = await db.fetch(
            """
            UPDATE outbound_alert_retries
            SET state = 'superseded',
                last_error = CASE WHEN last_error = '' THEN $4 ELSE last_error END,
                updated_at = $5
            WHERE source_kind = $1
              AND source_id = $2
              AND alert_kind = 'alert'
              AND state = 'pending'
              AND retry_id = ANY($3::text[])
            RETURNING retry_id
            """,
            source_kind,
            source_id,
            ids,
            reason[:1000],
            ts,
        )
    else:
        rows = await db.fetch(
            """
            UPDATE outbound_alert_retries
            SET state = 'superseded',
                last_error = CASE WHEN last_error = '' THEN $3 ELSE last_error END,
                updated_at = $4
            WHERE source_kind = $1
              AND source_id = $2
              AND alert_kind = 'alert'
              AND state = 'pending'
            RETURNING retry_id
            """,
            source_kind,
            source_id,
            reason[:1000],
            ts,
        )
    return len(rows)


async def prune_old(
    *,
    older_than: datetime,
    states: Sequence[str] = TERMINAL_STATES,
    pool: Any = None,
) -> int:
    """Delete terminal rows whose ``updated_at`` is strictly older than ``older_than``."""
    target_states = [s for s in states if s in VALID_STATES and s != "pending"]
    if not target_states:
        return 0
    db = pool or get_pool()
    rows = await db.fetch(
        """
        DELETE FROM outbound_alert_retries
        WHERE state = ANY($1::text[])
          AND updated_at < $2
        RETURNING retry_id
        """,
        target_states,
        older_than,
    )
    return len(rows)


async def count_pending(*, source_kind: str | None = None, pool: Any = None) -> int:
    """Count active ``pending`` rows (optionally filtered by ``source_kind``)."""
    db = pool or get_pool()
    val = await db.fetchval(
        """
        SELECT count(*)
        FROM outbound_alert_retries
        WHERE state = 'pending'
          AND ($1::text IS NULL OR source_kind = $1)
        """,
        source_kind,
    )
    return int(val or 0)


async def get_by_id(retry_id: str, *, pool: Any = None) -> dict[str, Any] | None:
    db = pool or get_pool()
    row = await db.fetchrow(
        f"SELECT {_COLUMNS} FROM outbound_alert_retries WHERE retry_id = $1",
        retry_id,
    )
    return dict(row) if row is not None else None


async def get_by_dedupe_key(dedupe_key: str, *, pool: Any = None) -> dict[str, Any] | None:
    db = pool or get_pool()
    row = await db.fetchrow(
        f"SELECT {_COLUMNS} FROM outbound_alert_retries WHERE dedupe_key = $1",
        dedupe_key,
    )
    return dict(row) if row is not None else None
