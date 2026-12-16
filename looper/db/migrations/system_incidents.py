"""System Incidents Ledger schema migration (migration 2750).

Adds the ``system_incidents`` table and its partial/listing indexes for
upgrading existing databases without replaying ``schema.sql``.
"""

from __future__ import annotations

import asyncpg

name = "system_incidents"
order = pending_order = 2750

_SYSTEM_INCIDENTS_DDL = """\
CREATE TABLE IF NOT EXISTS system_incidents (
    incident_id      TEXT PRIMARY KEY,
    dedup_key        TEXT NOT NULL,
    source           TEXT NOT NULL,
    component        TEXT NOT NULL,
    severity         TEXT NOT NULL
                     CHECK (severity IN ('info', 'warn', 'error', 'critical')),
    state            TEXT NOT NULL DEFAULT 'open'
                     CHECK (state IN ('open', 'acknowledged', 'resolved')),
    summary          TEXT NOT NULL,
    detail_json      TEXT NOT NULL DEFAULT '{}',
    remediation      TEXT NOT NULL DEFAULT '',
    occurrences      INTEGER NOT NULL DEFAULT 1
                     CHECK (occurrences >= 1),
    first_seen_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    acknowledged_at  TIMESTAMPTZ,
    acknowledged_by  TEXT,
    resolved_at      TIMESTAMPTZ,
    resolution_note  TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_system_incidents_active_dedup
    ON system_incidents (dedup_key)
    WHERE state <> 'resolved';
CREATE INDEX IF NOT EXISTS idx_system_incidents_state_last_seen
    ON system_incidents (state, last_seen_at DESC);
CREATE INDEX IF NOT EXISTS idx_system_incidents_source_active
    ON system_incidents (source, dedup_key)
    WHERE state <> 'resolved';
CREATE INDEX IF NOT EXISTS idx_system_incidents_component_last_seen
    ON system_incidents (component, last_seen_at DESC);
"""

# ``schema.sql`` already includes the identical DDL for fresh databases.
fresh_ddl = ""

rollback_ddl = """\
DROP TABLE IF EXISTS system_incidents;
"""


async def pending(conn: asyncpg.Connection) -> bool:
    if await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name
    ):
        return False
    return not bool(await conn.fetchval("SELECT to_regclass('system_incidents') IS NOT NULL"))


async def apply(conn: asyncpg.Connection, *, sql: str, state: str) -> bool:
    if not await pending(conn):
        return False
    await conn.execute(_SYSTEM_INCIDENTS_DDL)
    await conn.execute(
        "INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name
    )
    return True
