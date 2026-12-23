"""Add hot/cold SessionJournal tables (session_journal_items and content-addressed session_journal_blobs)."""

from __future__ import annotations

import asyncpg

name = "session_journal_and_blobs"
order = pending_order = 2820

_TABLES = ("session_journal_blobs", "session_journal_items")

fresh_ddl = """\
CREATE TABLE IF NOT EXISTS session_journal_blobs (
    sha256 TEXT PRIMARY KEY,
    byte_length INTEGER NOT NULL,
    kind TEXT NOT NULL DEFAULT 'tool_output',
    content TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS session_journal_items (
    session_scope TEXT NOT NULL,
    epoch INTEGER NOT NULL DEFAULT 0,
    seq BIGINT NOT NULL,
    item_kind TEXT NOT NULL,
    role TEXT,
    tool_name TEXT,
    tool_call_id TEXT,
    is_error BOOLEAN NOT NULL DEFAULT FALSE,
    preview_text TEXT NOT NULL DEFAULT '',
    payload_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    blob_sha256 TEXT REFERENCES session_journal_blobs(sha256) ON DELETE SET NULL,
    record_id BIGINT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (session_scope, epoch, seq)
);

CREATE INDEX IF NOT EXISTS idx_session_journal_items_recent
    ON session_journal_items (session_scope, epoch DESC, seq DESC);
"""

rollback_ddl = """\
DROP TABLE IF EXISTS session_journal_items;
DROP TABLE IF EXISTS session_journal_blobs;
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
