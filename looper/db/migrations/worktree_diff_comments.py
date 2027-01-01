"""Add worktree_diff_comments table for Worktree Live Diff inline comments (migration 2960)."""

from __future__ import annotations

import asyncpg

name = "worktree_diff_comments"
order = pending_order = 2960

_TABLES = ("worktree_diff_comments",)

fresh_ddl = """\
CREATE TABLE IF NOT EXISTS worktree_diff_comments (
    comment_id       TEXT PRIMARY KEY,
    worktree_key     TEXT NOT NULL
                     CHECK (char_length(btrim(worktree_key)) BETWEEN 1 AND 256),
    file_path        TEXT NOT NULL
                     CHECK (char_length(btrim(file_path)) BETWEEN 1 AND 1024),
    line_start       INTEGER NOT NULL CHECK (line_start >= 1),
    line_end         INTEGER NOT NULL CHECK (line_end >= line_start),
    side             TEXT NOT NULL DEFAULT 'new'
                     CHECK (side IN ('old', 'new')),
    body             TEXT NOT NULL
                     CHECK (char_length(btrim(body)) BETWEEN 1 AND 4000),
    code_excerpt     TEXT NOT NULL DEFAULT ''
                     CHECK (char_length(code_excerpt) <= 2000),
    status           TEXT NOT NULL DEFAULT 'open'
                     CHECK (status IN ('open', 'injected', 'resolved', 'dismissed')),
    session_key      TEXT NULL,
    injected_run_id  TEXT NULL,
    injected_at      TIMESTAMPTZ NULL,
    created_by       TEXT NOT NULL DEFAULT 'operator',
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_worktree_diff_comments_wt_status
    ON worktree_diff_comments (worktree_key, status, created_at ASC);

CREATE INDEX IF NOT EXISTS idx_worktree_diff_comments_wt_file
    ON worktree_diff_comments (worktree_key, file_path, status);

CREATE INDEX IF NOT EXISTS idx_worktree_diff_comments_run
    ON worktree_diff_comments (injected_run_id)
    WHERE injected_run_id IS NOT NULL;
"""

rollback_ddl = """\
DROP TABLE IF EXISTS worktree_diff_comments;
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
