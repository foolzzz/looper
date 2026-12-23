"""Add Bot 4-tier operational memory tables (bot_memories and bot_memory_history)."""

from __future__ import annotations

import asyncpg

name = "bot_operational_memory"
order = pending_order = 2830

_TABLES = ("bot_memories", "bot_memory_history")

fresh_ddl = """\
CREATE TABLE IF NOT EXISTS bot_memories (
    bot_id TEXT NOT NULL,
    doc_key TEXT NOT NULL,
    content TEXT NOT NULL DEFAULT '',
    sha256 TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    writers JSONB NOT NULL DEFAULT '{}'::jsonb,
    tombstones JSONB NOT NULL DEFAULT '[]'::jsonb,
    last_write_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (bot_id, doc_key)
);

CREATE INDEX IF NOT EXISTS idx_bot_memories_bot_updated
    ON bot_memories (bot_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS bot_memory_history (
    bot_id TEXT NOT NULL,
    doc_key TEXT NOT NULL,
    version INTEGER NOT NULL,
    batch_id TEXT,
    prev_content TEXT NOT NULL DEFAULT '',
    new_content TEXT NOT NULL DEFAULT '',
    prev_sha256 TEXT NOT NULL DEFAULT '',
    new_sha256 TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT 'system',
    source_session TEXT,
    reason TEXT NOT NULL DEFAULT '',
    guardrail_events JSONB NOT NULL DEFAULT '[]'::jsonb,
    undone_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (bot_id, doc_key, version)
);

CREATE INDEX IF NOT EXISTS idx_bot_memory_history_batch
    ON bot_memory_history (bot_id, batch_id)
    WHERE batch_id IS NOT NULL;
"""

rollback_ddl = """\
DROP TABLE IF EXISTS bot_memory_history;
DROP TABLE IF EXISTS bot_memories;
"""


async def pending(conn: asyncpg.Connection) -> bool:
    for table in _TABLES:
        exists = await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", table)
        if not exists:
            return True
    return False


async def apply(conn: asyncpg.Connection, *, sql: str, state: str) -> bool:
    del sql, state
    if not await pending(conn):
        return False
    await conn.execute(fresh_ddl)
    await conn.execute(
        "INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING",
        name,
    )
    return True
