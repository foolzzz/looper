"""Reliable bounded outbound alert retry queue schema additions (migration 2700).

Adds ``outbound_alert_retries`` for durable, deduplicated, bounded exponential
backoff retry of channel outage alerts, recovery notices, and schedule run
notices.
"""

from __future__ import annotations

import asyncpg

name = "reliable_alert_queue"
order = pending_order = 2700

_OUTBOUND_ALERT_RETRIES_DDL = """\
CREATE TABLE IF NOT EXISTS outbound_alert_retries (
    retry_id       TEXT PRIMARY KEY,
    source_kind    TEXT NOT NULL,
    source_id      TEXT NOT NULL,
    alert_kind     TEXT NOT NULL
                   CHECK (alert_kind IN ('alert', 'recovery', 'run_notice')),
    dedupe_key     TEXT NOT NULL UNIQUE,
    channel_id     TEXT NOT NULL,
    chat_id        TEXT NOT NULL,
    message_text   TEXT NOT NULL,
    attempt_count  INTEGER NOT NULL DEFAULT 0,
    max_attempts   INTEGER NOT NULL DEFAULT 5,
    next_retry_at  TIMESTAMPTZ NOT NULL,
    state          TEXT NOT NULL DEFAULT 'pending'
                   CHECK (state IN ('pending', 'delivered', 'superseded', 'expired')),
    last_error     TEXT NOT NULL DEFAULT '',
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_outbound_alert_retries_due
    ON outbound_alert_retries (state, next_retry_at);
CREATE INDEX IF NOT EXISTS idx_outbound_alert_retries_source
    ON outbound_alert_retries (source_kind, source_id, state);
"""

fresh_ddl = _OUTBOUND_ALERT_RETRIES_DDL

rollback_ddl = """\
DROP TABLE IF EXISTS outbound_alert_retries;
"""


async def _missing_table(conn: asyncpg.Connection) -> bool:
    return not bool(await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", "outbound_alert_retries"))


async def pending(conn: asyncpg.Connection) -> bool:
    if await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name
    ):
        return False
    return await _missing_table(conn)


async def apply(conn: asyncpg.Connection, *, sql: str, state: str) -> bool:
    if not await pending(conn):
        return False
    await conn.execute(_OUTBOUND_ALERT_RETRIES_DDL)
    await conn.execute(
        "INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name
    )
    return True
