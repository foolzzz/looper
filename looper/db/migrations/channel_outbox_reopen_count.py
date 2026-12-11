"""Track bounded reopens of provably unsent notice parts in channel_outbox."""

from __future__ import annotations

import asyncpg

name = "channel_outbox_reopen_count"
order = 2540
pending_order = 2540

_COLUMN_DDL = (
    "ALTER TABLE channel_outbox "
    "ADD COLUMN IF NOT EXISTS reopen_count INTEGER NOT NULL DEFAULT 0;\n"
)
fresh_ddl = _COLUMN_DDL
rollback_ddl = "ALTER TABLE channel_outbox DROP COLUMN IF EXISTS reopen_count"


async def pending(conn: asyncpg.Connection) -> bool:
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name):
        return False
    return not await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'channel_outbox' AND column_name = 'reopen_count')"
    )


async def apply(conn: asyncpg.Connection, *, sql: str, state: str) -> bool:
    if not await pending(conn):
        return False
    await conn.execute(_COLUMN_DDL)
    await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
    return True
