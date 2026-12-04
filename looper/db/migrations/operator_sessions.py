"""The registry of an operator's named dashboard sessions: ``operator_sessions``, one row per session.

A row binds one dashboard thread (``op-<32 hex>``) to one operator session of the default Manager. The table is new
and empty, so nothing is rewritten and routing reads as before until a row is written. ``rollback_ddl`` drops the
table for a test; startup does not run it.
"""

name = "operator_sessions"
order = pending_order = 2330
fresh_ddl = """
CREATE TABLE IF NOT EXISTS operator_sessions (
    thread_id           TEXT PRIMARY KEY CHECK (thread_id ~ '^op-[0-9a-f]{32}$'),
    manager_id          TEXT NOT NULL REFERENCES managers(id) ON DELETE CASCADE,
    name                TEXT NOT NULL CHECK (char_length(name) BETWEEN 1 AND 40),
    name_key            TEXT NOT NULL,
    state               TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'archived')),
    selected_profile_id TEXT REFERENCES agent_profiles(id) ON DELETE RESTRICT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    name_updated_at     TIMESTAMPTZ,
    archived_at         TIMESTAMPTZ,
    CONSTRAINT operator_sessions_archived_at CHECK ((state = 'archived') = (archived_at IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS operator_sessions_active_name
    ON operator_sessions (manager_id, name_key) WHERE state = 'active';
CREATE INDEX IF NOT EXISTS idx_operator_sessions_manager ON operator_sessions (manager_id, state, created_at);
"""
rollback_ddl = "DROP TABLE IF EXISTS operator_sessions"


async def pending(conn) -> bool:
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name):
        return False
    return not await conn.fetchval("SELECT to_regclass('operator_sessions') IS NOT NULL")


async def apply(conn, *, sql, state) -> bool:
    if not await pending(conn):
        return False
    await conn.execute(fresh_ddl)
    await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
    return True
