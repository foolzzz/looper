"""Session-level Bot routing events, disambiguation proposals, and ownership transfers (migration 2790).

Adds ``session_route_events`` to track:
- Secretary -> ``<Bot, Session>`` two-level routing dispatches and low-confidence proposals;
- Bounded peer Bot transfers (``hop_depth`` 0..3 with ``visited_sessions`` cycle tracking) and consults;
- Manual Route Capsule reroutes, recalls, and cross-Bot Session ownership transfers.
"""

from __future__ import annotations

import asyncpg

from . import OnlineStep

name = "session_routing_events"
order = pending_order = online_order = 2790

_CONSTRAINTS = (
    "session_route_events_target_mode_check",
    "session_route_events_route_kind_check",
    "session_route_events_hop_depth_check",
    "session_route_events_state_check",
)

online = (
    OnlineStep(
        name,
        "session_routing_events_online",
        validate=tuple(("session_route_events", cname) for cname in _CONSTRAINTS),
    ),
)

_TABLE_DDL = """\
CREATE TABLE IF NOT EXISTS session_route_events (
    id                   TEXT PRIMARY KEY,
    source_bot_id        TEXT NOT NULL,
    source_session_key   TEXT NOT NULL,
    source_message_id    TEXT,
    from_bot_id          TEXT NOT NULL,
    to_bot_id            TEXT NOT NULL,
    target_session_key   TEXT NOT NULL,
    target_mode          TEXT NOT NULL,
    route_kind           TEXT NOT NULL,
    confidence           DOUBLE PRECISION,
    hop_depth            INTEGER NOT NULL DEFAULT 1,
    visited_sessions     JSONB NOT NULL DEFAULT '[]'::jsonb,
    project_id           TEXT REFERENCES projects(id) ON DELETE SET NULL,
    subject              TEXT NOT NULL DEFAULT '',
    brief                TEXT NOT NULL DEFAULT '',
    handoff_summary      TEXT,
    candidates           JSONB NOT NULL DEFAULT '[]'::jsonb,
    state                TEXT NOT NULL DEFAULT 'routed',
    rerouted_to_event_id TEXT REFERENCES session_route_events(id) ON DELETE SET NULL,
    correlation_id       TEXT,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);
DO $migration$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = to_regclass('session_route_events')
          AND conname = 'session_route_events_target_mode_check'
    ) THEN
        ALTER TABLE session_route_events ADD CONSTRAINT session_route_events_target_mode_check
            CHECK (target_mode IN ('existing_session', 'new_session')) NOT VALID;
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = to_regclass('session_route_events')
          AND conname = 'session_route_events_route_kind_check'
    ) THEN
        ALTER TABLE session_route_events ADD CONSTRAINT session_route_events_route_kind_check
            CHECK (route_kind IN (
                'auto_route', 'transfer', 'consult', 'manual_reroute', 'reassigned', 'recalled'
            )) NOT VALID;
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = to_regclass('session_route_events')
          AND conname = 'session_route_events_hop_depth_check'
    ) THEN
        ALTER TABLE session_route_events ADD CONSTRAINT session_route_events_hop_depth_check
            CHECK (hop_depth BETWEEN 0 AND 3) NOT VALID;
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = to_regclass('session_route_events')
          AND conname = 'session_route_events_state_check'
    ) THEN
        ALTER TABLE session_route_events ADD CONSTRAINT session_route_events_state_check
            CHECK (state IN ('proposed', 'routed', 'rerouted', 'recalled', 'needs_you')) NOT VALID;
    END IF;
END
$migration$;
CREATE INDEX IF NOT EXISTS idx_session_route_events_source_session
    ON session_route_events (source_bot_id, source_session_key, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_session_route_events_target_session
    ON session_route_events (to_bot_id, target_session_key, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_session_route_events_state
    ON session_route_events (state, updated_at DESC);
"""

fresh_ddl = (
    _TABLE_DDL
    + "".join(
        f"ALTER TABLE session_route_events VALIDATE CONSTRAINT {cname};\n"
        for cname in _CONSTRAINTS
    )
)

rollback_ddl = """\
DROP INDEX IF EXISTS idx_session_route_events_state;
DROP INDEX IF EXISTS idx_session_route_events_target_session;
DROP INDEX IF EXISTS idx_session_route_events_source_session;
DROP TABLE IF EXISTS session_route_events;
"""


async def _missing_objects(conn: asyncpg.Connection) -> bool:
    if not bool(await conn.fetchval("SELECT to_regclass('session_route_events') IS NOT NULL")):
        return True
    col_count = await conn.fetchval(
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'session_route_events' "
        "AND column_name IN ("
        "'id', 'source_bot_id', 'source_session_key', 'source_message_id', "
        "'from_bot_id', 'to_bot_id', 'target_session_key', 'target_mode', "
        "'route_kind', 'confidence', 'hop_depth', 'visited_sessions', "
        "'project_id', 'subject', 'brief', 'handoff_summary', 'candidates', "
        "'state', 'rerouted_to_event_id', 'correlation_id', 'created_at', 'updated_at')"
    )
    if int(col_count or 0) < 22:
        return True
    constraint_count = await conn.fetchval(
        "SELECT count(*) FROM pg_constraint "
        "WHERE conrelid = to_regclass('session_route_events') "
        "AND conname = ANY($1::text[])",
        list(_CONSTRAINTS),
    )
    return int(constraint_count or 0) < len(_CONSTRAINTS)


async def pending(conn: asyncpg.Connection) -> bool:
    return await _missing_objects(conn)


async def apply(conn: asyncpg.Connection, *, sql: str, state: str) -> bool:
    del sql, state
    did_work = False
    from .. import connection as legacy

    if await _missing_objects(conn):
        did_work = True
        await conn.execute(_TABLE_DDL)
        await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
        await conn.execute("DELETE FROM schema_migrations WHERE name = $1", online[0].marker)
    elif await legacy._unvalidated(conn, name):
        did_work = True
        await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
        await conn.execute("DELETE FROM schema_migrations WHERE name = $1", online[0].marker)
    return did_work
