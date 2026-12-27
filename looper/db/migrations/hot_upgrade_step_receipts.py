"""Add transactional step result receipts table for zero-downtime hot upgrades (migration 2900)."""

from __future__ import annotations

import asyncpg

name = "hot_upgrade_step_receipts"
order = pending_order = 2900

_TABLES = ("step_result_receipts",)

fresh_ddl = """\
CREATE TABLE IF NOT EXISTS step_result_receipts (
    receipt_id          TEXT PRIMARY KEY,
    run_id              TEXT NOT NULL
                        CHECK (char_length(btrim(run_id)) BETWEEN 1 AND 128),
    result_kind         TEXT NOT NULL
                        CHECK (result_kind IN ('work_result', 'verify_result')),
    task_id             TEXT NOT NULL
                        CHECK (char_length(btrim(task_id)) BETWEEN 1 AND 128),
    step_id             TEXT NOT NULL
                        CHECK (char_length(btrim(step_id)) BETWEEN 1 AND 128),
    attempt_id          TEXT NULL,
    record_id           BIGINT NULL,
    producer_epoch      BIGINT NOT NULL DEFAULT 0 CHECK (producer_epoch >= 0),
    payload_json        JSONB NOT NULL DEFAULT '{}'::jsonb
                        CHECK (jsonb_typeof(payload_json) = 'object'),
    payload_sha256      TEXT NOT NULL
                        CHECK (char_length(payload_sha256) = 64),
    apply_state         TEXT NOT NULL DEFAULT 'persisted'
                        CHECK (apply_state IN ('persisted', 'applied', 'rejected')),
    applied_epoch       BIGINT NULL CHECK (applied_epoch IS NULL OR applied_epoch >= 0),
    applied_at          TIMESTAMPTZ NULL,
    reject_reason       TEXT NOT NULL DEFAULT '',
    persisted_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at          TIMESTAMPTZ NULL,
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (run_id, result_kind),
    CHECK ((apply_state = 'applied') = (applied_at IS NOT NULL))
);

CREATE INDEX IF NOT EXISTS idx_step_result_receipts_pending
    ON step_result_receipts (persisted_at ASC)
    WHERE apply_state = 'persisted';

CREATE INDEX IF NOT EXISTS idx_step_result_receipts_task_step
    ON step_result_receipts (task_id, step_id, persisted_at DESC);

CREATE INDEX IF NOT EXISTS idx_step_result_receipts_applied_retention
    ON step_result_receipts (applied_at ASC)
    WHERE apply_state = 'applied';
"""

rollback_ddl = """\
DROP TABLE IF EXISTS step_result_receipts;
"""


async def pending(conn: asyncpg.Connection) -> bool:
    for table in _TABLES:
        exists = await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", table)
        if not exists:
            return True
    return False


async def apply(conn: asyncpg.Connection, *, sql: str, state: str) -> bool:
    del sql, state
    if not await pending(conn):
        return False
    await conn.execute(fresh_ddl)
    await conn.execute(
        "INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING",
        name,
    )
    return True
