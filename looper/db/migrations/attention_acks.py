"""The "needs you" acknowledgements: ``attention_acks``, one row per acknowledged item.

An acknowledgement belongs to the reminder layer only: it never stores a source status and never changes the state of
what it covers. The table is new and empty, so nothing is rewritten and every summary reads as before until a row is
written. ``rollback_ddl`` drops the table for a test; startup does not run it.
"""

name = "attention_acks"
order = pending_order = 2280
fresh_ddl = """
CREATE TABLE IF NOT EXISTS attention_acks (
    item_key TEXT PRIMARY KEY CHECK (item_key <> ''),
    kind TEXT NOT NULL CHECK (kind <> ''),
    fingerprint JSONB NOT NULL DEFAULT '{}'::jsonb,
    title TEXT NOT NULL CHECK (char_length(title) <= 120),
    acked_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    operator TEXT NOT NULL CHECK (operator <> ''),
    via TEXT NOT NULL CHECK (via <> ''),
    batch_id TEXT NOT NULL CHECK (batch_id <> ''),
    filter JSONB,
    undone_at TIMESTAMPTZ,
    missing_since TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_attention_acks_batch ON attention_acks (batch_id);
"""
rollback_ddl = "DROP TABLE IF EXISTS attention_acks"


async def pending(conn) -> bool:
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name):
        return False
    return not await conn.fetchval("SELECT to_regclass('attention_acks') IS NOT NULL")


async def apply(conn, *, sql, state) -> bool:
    if not await pending(conn):
        return False
    await conn.execute(fresh_ddl)
    await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
    return True
