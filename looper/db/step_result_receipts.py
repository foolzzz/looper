"""Transactional step result receipts for zero-downtime hot upgrades (at-least-once persist, at-most-once apply)."""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

import asyncpg

from .connection import get_pool

RECEIPT_ID_PREFIX = "srr_"
VALID_RESULT_KINDS = ("work_result", "verify_result")
VALID_APPLY_STATES = ("persisted", "applied", "rejected")
DEFAULT_RETENTION_DAYS = 14
MIN_RETENTION_DAYS = 1
MAX_RETENTION_DAYS = 90
DEFAULT_PURGE_BATCH_SIZE = 500


class ApplyOutcome(StrEnum):
    APPLIED = "applied"
    ALREADY_APPLIED = "already_applied"
    NOT_FOUND = "not_found"
    REJECTED = "rejected"


@dataclass(frozen=True)
class StepResultReceipt:
    receipt_id: str
    run_id: str
    result_kind: str
    task_id: str
    step_id: str
    attempt_id: str | None
    record_id: int | None
    producer_epoch: int
    payload_json: dict[str, Any]
    payload_sha256: str
    apply_state: str
    applied_epoch: int | None
    applied_at: datetime | None
    reject_reason: str
    persisted_at: datetime
    expires_at: datetime | None
    updated_at: datetime

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "StepResultReceipt":
        raw_payload = row["payload_json"]
        if isinstance(raw_payload, str):
            payload = json.loads(raw_payload)
        elif isinstance(raw_payload, Mapping):
            payload = dict(raw_payload)
        else:
            payload = {}
        return cls(
            receipt_id=str(row["receipt_id"]),
            run_id=str(row["run_id"]),
            result_kind=str(row["result_kind"]),
            task_id=str(row["task_id"]),
            step_id=str(row["step_id"]),
            attempt_id=str(row["attempt_id"]) if row.get("attempt_id") is not None else None,
            record_id=int(row["record_id"]) if row.get("record_id") is not None else None,
            producer_epoch=int(row["producer_epoch"]),
            payload_json=payload,
            payload_sha256=str(row["payload_sha256"]),
            apply_state=str(row["apply_state"]),
            applied_epoch=int(row["applied_epoch"]) if row.get("applied_epoch") is not None else None,
            applied_at=row.get("applied_at"),
            reject_reason=str(row.get("reject_reason") or ""),
            persisted_at=row["persisted_at"],
            expires_at=row.get("expires_at"),
            updated_at=row["updated_at"],
        )


def new_receipt_id() -> str:
    return f"{RECEIPT_ID_PREFIX}{secrets.token_hex(6)}"


def clamp_retention_days(days: int) -> int:
    return max(MIN_RETENTION_DAYS, min(MAX_RETENTION_DAYS, int(days)))


def canonical_payload_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(dict(payload), sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def canonical_payload_sha256(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical_payload_json(payload).encode("utf-8")).hexdigest()


def _validate_nonempty(value: str, field: str) -> str:
    cleaned = str(value or "").strip()
    if not cleaned or len(cleaned) > 128:
        raise ValueError(f"{field} must be 1..128 non-blank characters")
    return cleaned


async def persist_receipt(
    *,
    run_id: str,
    task_id: str,
    step_id: str,
    result_kind: str,
    payload_json: Mapping[str, Any],
    attempt_id: str | int | None = None,
    record_id: int | None = None,
    producer_epoch: int = 0,
    payload_sha256: str | None = None,
    receipt_id: str | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> StepResultReceipt:
    """Idempotently persist a step result receipt keyed by ``(run_id, result_kind)``."""
    clean_run_id = _validate_nonempty(run_id, "run_id")
    clean_task_id = _validate_nonempty(task_id, "task_id")
    clean_step_id = _validate_nonempty(step_id, "step_id")
    if result_kind not in VALID_RESULT_KINDS:
        raise ValueError(f"invalid result_kind: {result_kind!r}")
    if producer_epoch < 0:
        raise ValueError("producer_epoch must be non-negative")
    if not isinstance(payload_json, Mapping):
        raise ValueError("payload_json must be a mapping")

    encoded_payload = canonical_payload_json(payload_json)
    digest = payload_sha256 or hashlib.sha256(encoded_payload.encode("utf-8")).hexdigest()
    if len(digest) != 64:
        raise ValueError("payload_sha256 must be a 64-character hex digest")
    rid = receipt_id or new_receipt_id()
    attempt_str = str(attempt_id) if attempt_id is not None else None
    db = pool or get_pool()

    row = await db.fetchrow(
        """
        INSERT INTO step_result_receipts (
            receipt_id, run_id, result_kind, task_id, step_id,
            attempt_id, record_id, producer_epoch, payload_json, payload_sha256,
            apply_state
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9::jsonb, $10, 'persisted')
        ON CONFLICT (run_id, result_kind) DO NOTHING
        RETURNING *
        """,
        rid,
        clean_run_id,
        result_kind,
        clean_task_id,
        clean_step_id,
        attempt_str,
        int(record_id) if record_id is not None else None,
        int(producer_epoch),
        encoded_payload,
        digest,
    )
    if row is None:
        row = await db.fetchrow(
            """
            SELECT * FROM step_result_receipts
            WHERE run_id = $1 AND result_kind = $2
            """,
            clean_run_id,
            result_kind,
        )
    if row is None:
        raise RuntimeError(f"failed to persist or reload receipt for ({clean_run_id}, {result_kind})")
    return StepResultReceipt.from_row(row)


async def get_receipt(
    receipt_id: str,
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> StepResultReceipt | None:
    db = pool or get_pool()
    row = await db.fetchrow(
        "SELECT * FROM step_result_receipts WHERE receipt_id = $1",
        receipt_id,
    )
    return StepResultReceipt.from_row(row) if row is not None else None


async def get_receipt_by_run(
    run_id: str,
    result_kind: str,
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> StepResultReceipt | None:
    db = pool or get_pool()
    row = await db.fetchrow(
        "SELECT * FROM step_result_receipts WHERE run_id = $1 AND result_kind = $2",
        run_id,
        result_kind,
    )
    return StepResultReceipt.from_row(row) if row is not None else None


async def list_pending_receipts(
    *,
    task_ids: Sequence[str] | None = None,
    limit: int = 500,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> list[StepResultReceipt]:
    """Return unapplied (``apply_state = 'persisted'``) receipts oldest first."""
    db = pool or get_pool()
    bounded = max(1, min(int(limit), 4000))
    if task_ids is not None:
        ids = [str(tid) for tid in task_ids if str(tid).strip()]
        if not ids:
            return []
        rows = await db.fetch(
            """
            SELECT * FROM step_result_receipts
            WHERE apply_state = 'persisted' AND task_id = ANY($1::text[])
            ORDER BY persisted_at ASC, receipt_id ASC
            LIMIT $2
            """,
            ids,
            bounded,
        )
    else:
        rows = await db.fetch(
            """
            SELECT * FROM step_result_receipts
            WHERE apply_state = 'persisted'
            ORDER BY persisted_at ASC, receipt_id ASC
            LIMIT $1
            """,
            bounded,
        )
    return [StepResultReceipt.from_row(row) for row in rows]


async def apply_receipt_in_tx(
    conn: asyncpg.Connection,
    receipt_id: str,
    *,
    epoch: int = 0,
    apply_fn: Callable[[asyncpg.Connection, StepResultReceipt], Awaitable[Any]],
    retention_days: int = DEFAULT_RETENTION_DAYS,
) -> tuple[ApplyOutcome, StepResultReceipt | None]:
    """Atomically apply a persisted receipt inside the caller's open PostgreSQL transaction.

    Locks the receipt row with ``SELECT ... FOR UPDATE``. If it is already ``applied``,
    short-circuits with ``ApplyOutcome.ALREADY_APPLIED`` and zero side effects.
    Any exception raised by ``apply_fn`` propagates so the caller's transaction rolls back.
    """
    if epoch < 0:
        raise ValueError("epoch must be non-negative")
    days = clamp_retention_days(retention_days)
    row = await conn.fetchrow(
        "SELECT * FROM step_result_receipts WHERE receipt_id = $1 FOR UPDATE",
        receipt_id,
    )
    if row is None:
        return ApplyOutcome.NOT_FOUND, None
    receipt = StepResultReceipt.from_row(row)
    if receipt.apply_state == "applied":
        return ApplyOutcome.ALREADY_APPLIED, receipt
    if receipt.apply_state == "rejected":
        return ApplyOutcome.REJECTED, receipt

    await apply_fn(conn, receipt)

    updated = await conn.fetchrow(
        """
        UPDATE step_result_receipts
        SET apply_state = 'applied',
            applied_epoch = $2,
            applied_at = now(),
            expires_at = now() + ($3::int * INTERVAL '1 day'),
            updated_at = now()
        WHERE receipt_id = $1
        RETURNING *
        """,
        receipt_id,
        int(epoch),
        days,
    )
    return ApplyOutcome.APPLIED, StepResultReceipt.from_row(updated)


async def reject_receipt(
    receipt_id: str,
    *,
    reason: str,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> StepResultReceipt | None:
    """Mark a ``persisted`` receipt as ``rejected`` (never auto-purged)."""
    db = pool or get_pool()
    row = await db.fetchrow(
        """
        UPDATE step_result_receipts
        SET apply_state = 'rejected',
            reject_reason = $2,
            updated_at = now()
        WHERE receipt_id = $1 AND apply_state = 'persisted'
        RETURNING *
        """,
        receipt_id,
        str(reason or "")[:500],
    )
    return StepResultReceipt.from_row(row) if row is not None else None


async def purge_expired_applied_receipts(
    *,
    retention_days: int = DEFAULT_RETENTION_DAYS,
    batch_size: int = DEFAULT_PURGE_BATCH_SIZE,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> int:
    """Delete one bounded batch of expired ``applied`` receipts.

    Never deletes ``persisted`` or ``rejected`` receipts.
    """
    db = pool or get_pool()
    days = clamp_retention_days(retention_days)
    bounded_batch = max(1, min(int(batch_size), 4000))
    rows = await db.fetch(
        """
        WITH doomed AS (
            SELECT receipt_id
            FROM step_result_receipts
            WHERE apply_state = 'applied'
              AND (
                  (expires_at IS NOT NULL AND expires_at <= now())
                  OR (expires_at IS NULL AND applied_at <= now() - ($1::int * INTERVAL '1 day'))
              )
            ORDER BY applied_at ASC
            LIMIT $2
        )
        DELETE FROM step_result_receipts target
        USING doomed
        WHERE target.receipt_id = doomed.receipt_id
        RETURNING target.receipt_id
        """,
        days,
        bounded_batch,
    )
    return len(rows)
