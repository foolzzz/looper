"""Requests an API client makes that only the operator may confirm: ``client_confirm_requests``, one row per request.

The table is new and empty, so nothing is rewritten and nothing changes until a marked operation writes a row.
``decided_by`` can only be ``operator`` or ``system``: the database itself refuses a client as the decider.
``rollback_ddl`` drops the table for a test; startup does not run it.
"""

name = "client_confirm_requests"
order = pending_order = 2370
fresh_ddl = """
CREATE TABLE IF NOT EXISTS client_confirm_requests (
    id           TEXT PRIMARY KEY CHECK (id ~ '^cr-[0-9a-f]{24}$'),
    client_id    TEXT NOT NULL REFERENCES api_clients(id) ON DELETE CASCADE,
    client_name  TEXT NOT NULL,
    session      TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    arguments    JSONB NOT NULL CHECK (jsonb_typeof(arguments) = 'object'),
    confirmation JSONB NOT NULL DEFAULT '{}',
    impact       TEXT,
    state        TEXT NOT NULL DEFAULT 'pending' CHECK (state IN
                 ('pending', 'applying', 'applied', 'failed', 'declined', 'expired', 'interrupted')),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at   TIMESTAMPTZ NOT NULL,
    decided_at   TIMESTAMPTZ,
    decided_by   TEXT CHECK (decided_by IN ('operator', 'system')),
    reason       TEXT,
    action_id    BIGINT,
    CONSTRAINT client_confirm_requests_decided CHECK (
        (state = 'pending') = (decided_at IS NULL) AND (decided_at IS NULL) = (decided_by IS NULL)),
    CONSTRAINT client_confirm_requests_size CHECK (octet_length(arguments::text) <= 2097152)
);
CREATE INDEX IF NOT EXISTS idx_client_confirm_requests_pending
    ON client_confirm_requests (created_at) WHERE state = 'pending';
CREATE INDEX IF NOT EXISTS idx_client_confirm_requests_client ON client_confirm_requests (client_id, state);
"""
rollback_ddl = "DROP TABLE IF EXISTS client_confirm_requests"


async def pending(conn) -> bool:
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name):
        return False
    return not await conn.fetchval("SELECT to_regclass('client_confirm_requests') IS NOT NULL")


async def apply(conn, *, sql, state) -> bool:
    if not await pending(conn):
        return False
    await conn.execute(fresh_ddl)
    await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
    return True
