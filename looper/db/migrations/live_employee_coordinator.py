"""Live Digital Employee Coordinator & Duplex Live Workers schema (migration 2760).

Adds:
- ``task`` kind on ``manager_sessions`` (``task:web:<task_id>``);
- ``coordinator_mode`` (``'planner'`` | ``'employee'``) and ``coordinator_session_key`` on ``tasks``;
- ``live_worker_dispatches`` table and indexes for resident duplex live worker & async reviewer seats.
"""

from __future__ import annotations

import asyncpg

from . import OnlineStep, _widen_check

name = "live_employee_coordinator"
order = pending_order = online_order = 2760
online = (
    OnlineStep(
        name,
        "live_employee_coordinator_online",
        validate=(("manager_sessions", "manager_sessions_kind_check"),),
    ),
)

_ADD_KINDS = ("task",)
_WIDEN_KIND_DDL = _widen_check.ddl(
    "manager_sessions",
    "kind",
    "manager_sessions_kind_check",
    _ADD_KINDS,
)

_TASKS_COLUMNS_DDL = """\
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS coordinator_mode TEXT NOT NULL DEFAULT 'planner';
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS coordinator_session_key TEXT;
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS review_enabled BOOLEAN;
DO $migration$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = to_regclass('tasks') AND conname = 'tasks_coordinator_mode_check'
    ) THEN
        ALTER TABLE tasks ADD CONSTRAINT tasks_coordinator_mode_check
            CHECK (coordinator_mode IN ('planner', 'employee'));
    END IF;
END
$migration$;
CREATE INDEX IF NOT EXISTS idx_tasks_coordinator_session
    ON tasks (coordinator_session_key)
    WHERE coordinator_session_key IS NOT NULL;
"""

_LIVE_WORKER_DISPATCHES_DDL = """\
CREATE TABLE IF NOT EXISTS live_worker_dispatches (
    id                      TEXT PRIMARY KEY,
    task_id                 TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    manager_id              TEXT NOT NULL,
    coordinator_session_key TEXT NOT NULL,
    seat_key                TEXT NOT NULL,
    role_kind               TEXT NOT NULL CHECK (role_kind IN ('work', 'review')),
    role_key                TEXT NOT NULL DEFAULT 'worker',
    role_charter            TEXT NOT NULL DEFAULT '',
    title                   TEXT NOT NULL DEFAULT '',
    spec                    TEXT NOT NULL,
    profile_id              TEXT,
    worktree_mode           TEXT NOT NULL CHECK (worktree_mode IN ('shared', 'worktree')),
    work_dir                TEXT NOT NULL,
    workspace_id            TEXT,
    owned_paths             JSONB NOT NULL DEFAULT '[]'::jsonb,
    state                   TEXT NOT NULL CHECK (state IN ('starting', 'working', 'idle', 'stopping', 'released', 'failed')),
    keep_open               BOOLEAN NOT NULL DEFAULT FALSE,
    transport_mode          TEXT NOT NULL DEFAULT 'duplex_chat' CHECK (transport_mode IN ('duplex_chat', 'per_turn_fallback')),
    prompt_signature        TEXT,
    provider_session_id     TEXT,
    runtime_type            TEXT,
    turn_count              INTEGER NOT NULL DEFAULT 0,
    cached_input_tokens     BIGINT NOT NULL DEFAULT 0,
    total_input_tokens      BIGINT NOT NULL DEFAULT 0,
    last_outcome            TEXT CHECK (last_outcome IS NULL OR last_outcome IN ('succeeded', 'failed')),
    last_summary            TEXT,
    files_modified          JSONB NOT NULL DEFAULT '[]'::jsonb,
    review_mode             TEXT NOT NULL DEFAULT 'async' CHECK (review_mode IN ('async', 'on_demand')),
    review_verdict          TEXT CHECK (review_verdict IS NULL OR review_verdict IN ('pending', 'approved', 'changes_requested')),
    last_reviewed_sha       TEXT,
    fast_fix_rounds         INTEGER NOT NULL DEFAULT 0,
    idle_expires_at         TIMESTAMPTZ,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    ended_at                TIMESTAMPTZ,
    UNIQUE (task_id, seat_key)
);
CREATE INDEX IF NOT EXISTS idx_live_worker_dispatches_task
    ON live_worker_dispatches (task_id, state, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_live_worker_dispatches_idle_expiry
    ON live_worker_dispatches (idle_expires_at)
    WHERE state = 'idle' AND NOT keep_open AND idle_expires_at IS NOT NULL;
"""

fresh_ddl = (
    _WIDEN_KIND_DDL
    + "ALTER TABLE manager_sessions VALIDATE CONSTRAINT manager_sessions_kind_check;\n"
    + _TASKS_COLUMNS_DDL
    + "\n"
    + _LIVE_WORKER_DISPATCHES_DDL
)

rollback_ddl = """\
DROP TABLE IF EXISTS live_worker_dispatches;
DROP INDEX IF EXISTS idx_tasks_coordinator_session;
ALTER TABLE tasks DROP CONSTRAINT IF EXISTS tasks_coordinator_mode_check;
ALTER TABLE tasks DROP COLUMN IF EXISTS review_enabled;
ALTER TABLE tasks DROP COLUMN IF EXISTS coordinator_session_key;
ALTER TABLE tasks DROP COLUMN IF EXISTS coordinator_mode;
"""


async def _missing_objects(conn: asyncpg.Connection) -> bool:
    if not bool(await conn.fetchval("SELECT to_regclass('live_worker_dispatches') IS NOT NULL")):
        return True
    cols = await conn.fetchval(
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_name = 'tasks' AND column_name IN ('coordinator_mode', 'coordinator_session_key', 'review_enabled')"
    )
    if int(cols or 0) < 3:
        return True
    has_constraint = await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM pg_constraint "
        "WHERE conrelid = to_regclass('tasks') AND conname = 'tasks_coordinator_mode_check')"
    )
    return not bool(has_constraint)


async def pending(conn: asyncpg.Connection) -> bool:
    if await _widen_check.pending(conn, "manager_sessions", "kind", _ADD_KINDS):
        return True
    if await _missing_objects(conn):
        return True
    return False


async def apply(conn: asyncpg.Connection, *, sql: str, state: str) -> bool:
    del sql, state
    did_work = False
    from .. import connection as legacy

    kind_pending = await _widen_check.pending(conn, "manager_sessions", "kind", _ADD_KINDS)
    objects_missing = await _missing_objects(conn)
    if kind_pending or objects_missing:
        did_work = True
        if kind_pending:
            await conn.execute(_WIDEN_KIND_DDL)
        if objects_missing:
            await conn.execute(_TASKS_COLUMNS_DDL)
            await conn.execute(_LIVE_WORKER_DISPATCHES_DDL)
        await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
        await conn.execute("DELETE FROM schema_migrations WHERE name = $1", online[0].marker)
    elif await legacy._unvalidated(conn, name):
        did_work = True
        await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
        await conn.execute("DELETE FROM schema_migrations WHERE name = $1", online[0].marker)
    return did_work
