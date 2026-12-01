"""Per-session approval to read or control one desktop app.

A grant names the session, the app's bundle id, and a scope of ``read`` or ``control``. Control is for one
turn, so ``turn_id`` is set on those rows and empty otherwise. ``session_id``, ``bundle_id`` and ``scope``
are required, and deleting the session deletes the grant. Nothing reads or writes the table yet, and there
is no denylist table here. No existing row is rewritten, so there is no online step.

``rollback_ddl`` drops the table for a test. Startup does not run it.
"""

name = "desktop_app_grants"
order = 2220
pending_order = 2220
fresh_ddl = """\
CREATE TABLE IF NOT EXISTS desktop_app_grants (
    id          BIGSERIAL PRIMARY KEY,
    session_id  BIGINT NOT NULL REFERENCES browser_sessions(id) ON DELETE CASCADE,
    bundle_id   TEXT NOT NULL,
    scope       TEXT NOT NULL CHECK (scope IN ('read', 'control')),
    turn_id     TEXT,
    granted_at  TIMESTAMPTZ,
    revoked_at  TIMESTAMPTZ,
    UNIQUE (session_id, bundle_id, scope)
);
"""
rollback_ddl = "DROP TABLE IF EXISTS desktop_app_grants"


async def pending(conn) -> bool:
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name):
        return False
    return await conn.fetchval("SELECT to_regclass('desktop_app_grants') IS NULL")


async def apply(conn, *, sql, state) -> bool:
    if not await pending(conn):
        return False
    await conn.execute(fresh_ddl)
    await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1)", name)
    return True
