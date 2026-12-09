"""How many times a provably unsent notice part has been opened again.

Each reopen resets the row's attempts and delivery deadline, so the count has to
live on the row. Existing rows start at zero and keep today's exhausted state.
"""

name = "channel_outbox_notice_reopen"
order = pending_order = 2510
fresh_ddl = "ALTER TABLE channel_outbox ADD COLUMN IF NOT EXISTS reopen_count INTEGER NOT NULL DEFAULT 0;\n"


async def pending(conn) -> bool:
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name):
        return False
    return not await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid=to_regclass('channel_outbox') "
        "AND attname='reopen_count' AND NOT attisdropped)")


async def apply(conn, *, sql, state) -> bool:
    if not await pending(conn):
        return False
    await conn.execute(fresh_ddl)
    await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
    return True
