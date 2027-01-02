"""Add cross-route llmrec_blobs dedup table and PG FTS columns/indexes on llm_requests (migration 2970)."""

from __future__ import annotations

import asyncpg

from . import OnlineStep

name = "llmrec_blobs_and_fts"
order = pending_order = online_order = 2970
ONLINE_MARKER = f"{name}_online"

_REQUIRED_COLUMNS = (
    "system_blob_hash",
    "tool_names",
    "has_error",
    "cache_miss",
    "search_tsv",
)

ONLINE_INDEXES = (
    ("idx_llm_requests_search_tsv", "ON llm_requests USING GIN (search_tsv)"),
    ("idx_llm_requests_tool_names", "ON llm_requests USING GIN (tool_names)"),
    (
        "idx_llm_requests_task_started",
        "ON llm_requests (task_id, started_at DESC, id DESC) WHERE task_id IS NOT NULL",
    ),
    (
        "idx_llm_requests_error_cache",
        "ON llm_requests (has_error, cache_miss, started_at DESC)",
    ),
)

upgrade_ddl = """\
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
"""

fresh_ddl = (
    upgrade_ddl
    + "\n"
    + "\n\n".join(
        f"CREATE INDEX IF NOT EXISTS {idx_name}\n    {idx_def};"
        for idx_name, idx_def in ONLINE_INDEXES
    )
    + "\n"
)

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


async def _blob_indexes():
    from ..connection import IndexSpec

    return (
        IndexSpec(
            name="idx_llmrec_blobs_gc",
            table="llmrec_blobs",
            columns="(ref_count, last_seen_at)",
            predicate="ref_count = 0",
        ),
    )


async def _online_index_specs():
    from ..connection import IndexSpec

    return (
        IndexSpec(
            name="idx_llm_requests_search_tsv",
            table="llm_requests",
            columns="(search_tsv)",
            access_method="gin",
        ),
        IndexSpec(
            name="idx_llm_requests_tool_names",
            table="llm_requests",
            columns="(tool_names)",
            access_method="gin",
        ),
        IndexSpec(
            name="idx_llm_requests_task_started",
            table="llm_requests",
            columns="(task_id, started_at desc, id desc)",
            predicate="task_id is not null",
        ),
        IndexSpec(
            name="idx_llm_requests_error_cache",
            table="llm_requests",
            columns="(has_error, cache_miss, started_at desc)",
        ),
    )


async def _transactional_structure_pending(conn: asyncpg.Connection) -> bool:
    from .. import connection as db_conn

    blobs_exists = await conn.fetchval("SELECT to_regclass('llmrec_blobs') IS NOT NULL")
    if not blobs_exists:
        return True
    if await db_conn.missing_or_invalid_indexes(conn, await _blob_indexes()):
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


async def pending(conn: asyncpg.Connection) -> bool:
    from .. import connection as db_conn

    if await _transactional_structure_pending(conn):
        return True
    if not await conn.fetchval("SELECT to_regclass('llm_requests') IS NOT NULL"):
        return False
    recorded = await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)",
        name,
    )
    online_recorded = await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)",
        ONLINE_MARKER,
    )
    if recorded and not online_recorded:
        # Transactional DDL already ran; the concurrent index build is queued for the post-commit online step.
        return False
    if await db_conn.missing_or_invalid_indexes(conn, await _online_index_specs()):
        return True
    return False


async def apply(conn: asyncpg.Connection, *, sql: str, state: str) -> bool:
    from .. import connection as db_conn

    del sql, state
    if not await pending(conn):
        return False
    await db_conn.drop_mismatched_indexes(conn, await _blob_indexes())
    # Only run metadata-only column additions and the new blobs table inside the schema transaction;
    # the four llm_requests indexes are built concurrently outside the transaction via OnlineStep.
    await conn.execute(upgrade_ddl)
    await conn.execute(
        "INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING",
        name,
    )
    if await conn.fetchval("SELECT to_regclass('llm_requests') IS NOT NULL"):
        if await db_conn.missing_or_invalid_indexes(conn, await _online_index_specs()):
            await conn.execute(
                "DELETE FROM schema_migrations WHERE name = $1",
                ONLINE_MARKER,
            )
    return True


online = (
    OnlineStep(name, ONLINE_MARKER, indexes=ONLINE_INDEXES),
)
