"""Add provider handle lineage, context boundary, compact context receipts, and compaction generation."""

from __future__ import annotations

import asyncpg

name = "session_context_receipts_and_lineage"
order = pending_order = 2810

_TABLES = ("manager_sessions", "agent_sessions", "live_worker_dispatches")
_COLUMNS = (
    ("provider_handle_chain", "JSONB NOT NULL DEFAULT '[]'::jsonb"),
    ("context_boundary_seq", "BIGINT NOT NULL DEFAULT 0"),
    ("context_receipts", "JSONB NOT NULL DEFAULT '{}'::jsonb"),
    ("compaction_gen", "INTEGER NOT NULL DEFAULT 0"),
)

fresh_ddl = "".join(
    f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {definition};\n"
    for table in _TABLES
    for col, definition in _COLUMNS
)

rollback_ddl = ";\n".join(
    f"ALTER TABLE {table} DROP COLUMN IF EXISTS {col}"
    for table in _TABLES
    for col, _ in _COLUMNS
)


async def pending(conn: asyncpg.Connection) -> bool:
    for table in _TABLES:
        exists = await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", table)
        if not exists:
            continue
        for col, _ in _COLUMNS:
            has_col = await conn.fetchval(
                "SELECT EXISTS ("
                "  SELECT 1 FROM information_schema.columns "
                "  WHERE table_schema = current_schema() AND table_name = $1 AND column_name = $2"
                ")",
                table,
                col,
            )
            if not has_col:
                return True
    return False


async def apply(conn: asyncpg.Connection, *, sql: str, state: str) -> bool:
    del sql, state
    if not await pending(conn):
        return False
    for table in _TABLES:
        exists = await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", table)
        if not exists:
            continue
        for col, definition in _COLUMNS:
            await conn.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {definition}")
    await conn.execute(
        "INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING",
        name,
    )
    return True
