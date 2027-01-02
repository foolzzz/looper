"""Add session_prompt_snapshots table for universal per-session prompt inspection (migration 2980)."""

from __future__ import annotations

import asyncpg

name = "session_prompt_snapshots"
order = pending_order = 2980

fresh_ddl = """\
CREATE TABLE IF NOT EXISTS session_prompt_snapshots (
    snapshot_id                  TEXT PRIMARY KEY,
    session_key                  TEXT NOT NULL,
    session_kind                 TEXT NOT NULL
                                 CHECK (session_kind IN ('bot', 'coordinator', 'worker')),
    task_id                      TEXT NULL,
    bot_id                       TEXT NULL,
    agent_id                     TEXT NULL,
    runtime_type                 TEXT NULL,
    model                        TEXT NULL,
    delivery_mode                TEXT NOT NULL DEFAULT 'unknown',
    revision                     INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1),
    system_prompt_blob_hash      TEXT NULL,
    system_prompt_char_count     INTEGER NOT NULL DEFAULT 0 CHECK (system_prompt_char_count >= 0),
    system_prompt_est_tokens     INTEGER NOT NULL DEFAULT 0 CHECK (system_prompt_est_tokens >= 0),
    system_prompt_sections_json  JSONB NOT NULL DEFAULT '[]'::jsonb,
    first_user_prompt_blob_hash  TEXT NULL,
    first_user_prompt_char_count INTEGER NOT NULL DEFAULT 0 CHECK (first_user_prompt_char_count >= 0),
    first_user_prompt_est_tokens INTEGER NOT NULL DEFAULT 0 CHECK (first_user_prompt_est_tokens >= 0),
    created_at                   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_session_prompt_snapshots_key_rev
    ON session_prompt_snapshots (session_key, revision);

CREATE INDEX IF NOT EXISTS idx_session_prompt_snapshots_task_created
    ON session_prompt_snapshots (task_id, created_at DESC)
    WHERE task_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_session_prompt_snapshots_bot_created
    ON session_prompt_snapshots (bot_id, created_at DESC)
    WHERE bot_id IS NOT NULL;
"""

rollback_ddl = """\
DROP INDEX IF EXISTS idx_session_prompt_snapshots_bot_created;
DROP INDEX IF EXISTS idx_session_prompt_snapshots_task_created;
DROP INDEX IF EXISTS idx_session_prompt_snapshots_key_rev;
DROP TABLE IF EXISTS session_prompt_snapshots;
"""


async def _required_indexes():
    from ..connection import IndexSpec

    return (
        IndexSpec(
            name="idx_session_prompt_snapshots_key_rev",
            table="session_prompt_snapshots",
            columns="(session_key, revision)",
            unique=True,
        ),
        IndexSpec(
            name="idx_session_prompt_snapshots_task_created",
            table="session_prompt_snapshots",
            columns="(task_id, created_at desc)",
            predicate="task_id is not null",
        ),
        IndexSpec(
            name="idx_session_prompt_snapshots_bot_created",
            table="session_prompt_snapshots",
            columns="(bot_id, created_at desc)",
            predicate="bot_id is not null",
        ),
    )


async def pending(conn: asyncpg.Connection) -> bool:
    from .. import connection as db_conn

    exists = await conn.fetchval("SELECT to_regclass('session_prompt_snapshots') IS NOT NULL")
    if not exists:
        return True
    if await db_conn.missing_or_invalid_indexes(conn, await _required_indexes()):
        return True
    return False


async def apply(conn: asyncpg.Connection, *, sql: str, state: str) -> bool:
    from .. import connection as db_conn

    del sql, state
    if not await pending(conn):
        return False
    indexes = await _required_indexes()
    key_rev_spec = next(spec for spec in indexes if spec.name == "idx_session_prompt_snapshots_key_rev")
    if not await db_conn.index_ready(conn, key_rev_spec):
        await db_conn.assert_no_unique_duplicates(
            conn,
            table="session_prompt_snapshots",
            index_name="idx_session_prompt_snapshots_key_rev",
            columns=("session_key", "revision"),
        )
    await db_conn.drop_mismatched_indexes(conn, indexes)
    await conn.execute(fresh_ddl)
    await conn.execute(
        "INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING",
        name,
    )
    return True
