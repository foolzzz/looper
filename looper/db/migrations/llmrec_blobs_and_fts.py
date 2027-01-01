"""Add cross-route llmrec_blobs dedup table and PG FTS columns/indexes on llm_requests (migration 2970)."""

from __future__ import annotations

import asyncpg

name = "llmrec_blobs_and_fts"
order = pending_order = 2970

_REQUIRED_COLUMNS = (
    "system_blob_hash",
    "tool_names",
    "has_error",
    "cache_miss",
    "search_tsv",
)

fresh_ddl = """\
CREATE TABLE IF NOT EXISTS llmrec_blobs (
    content_hash     TEXT PRIMARY KEY
                     CHECK (content_hash ~ '^[0-9a-f]{64}$'),
    kind             TEXT NOT NULL DEFAULT 'block'
                     CHECK (kind IN ('system', 'tools', 'message', 'block')),
    codec            TEXT NOT NULL DEFAULT 'zlib'
                     CHECK (codec IN ('zlib', 'raw')),
    body_compressed  BYTEA NOT NULL,
    raw_bytes        INTEGER NOT NULL CHECK (raw_bytes >= 0),
    compressed_bytes INTEGER NOT NULL CHECK (compressed_bytes >= 0),
    sanitized        BOOLEAN NOT NULL DEFAULT TRUE CHECK (sanitized IS TRUE),
    ref_count        INTEGER NOT NULL DEFAULT 1 CHECK (ref_count >= 0),
    first_seen_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_llmrec_blobs_gc
    ON llmrec_blobs (ref_count, last_seen_at)
    WHERE ref_count = 0;

ALTER TABLE llm_requests
    ADD COLUMN IF NOT EXISTS system_blob_hash TEXT NULL,
    ADD COLUMN IF NOT EXISTS tool_names TEXT[] NOT NULL DEFAULT '{}'::TEXT[],
    ADD COLUMN IF NOT EXISTS has_error BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS cache_miss BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS search_tsv TSVECTOR NULL;

CREATE INDEX IF NOT EXISTS idx_llm_requests_search_tsv
    ON llm_requests USING GIN (search_tsv);

CREATE INDEX IF NOT EXISTS idx_llm_requests_tool_names
    ON llm_requests USING GIN (tool_names);

CREATE INDEX IF NOT EXISTS idx_llm_requests_task_started
    ON llm_requests (task_id, started_at DESC, id DESC)
    WHERE task_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_llm_requests_error_cache
    ON llm_requests (has_error, cache_miss, started_at DESC);
"""

rollback_ddl = """\
DROP INDEX IF EXISTS idx_llm_requests_error_cache;
DROP INDEX IF EXISTS idx_llm_requests_task_started;
DROP INDEX IF EXISTS idx_llm_requests_tool_names;
DROP INDEX IF EXISTS idx_llm_requests_search_tsv;
ALTER TABLE llm_requests
    DROP COLUMN IF EXISTS search_tsv,
    DROP COLUMN IF EXISTS cache_miss,
    DROP COLUMN IF EXISTS has_error,
    DROP COLUMN IF EXISTS tool_names,
    DROP COLUMN IF EXISTS system_blob_hash;
DROP INDEX IF EXISTS idx_llmrec_blobs_gc;
DROP TABLE IF EXISTS llmrec_blobs;
"""


async def pending(conn: asyncpg.Connection) -> bool:
    recorded = await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)",
        name,
    )
    if recorded:
        return False
    blobs_exists = await conn.fetchval("SELECT to_regclass('llmrec_blobs') IS NOT NULL")
    if not blobs_exists:
        return True
    if not await conn.fetchval("SELECT to_regclass('llm_requests') IS NOT NULL"):
        return False
    rows = await conn.fetch(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'llm_requests' "
        "AND column_name = ANY($1::text[])",
        list(_REQUIRED_COLUMNS),
    )
    existing = {row["column_name"] for row in rows}
    return any(col not in existing for col in _REQUIRED_COLUMNS)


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
