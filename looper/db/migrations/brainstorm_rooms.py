"""Multi-Model Brainstorm Room schema additions (migration 2740).

Adds two tables supporting the Multi-Model Brainstorm Room:
- ``brainstorm_rooms``: room metadata, seat bindings, moderator profile, hop/budget
  limits, spent USD tracking, synthesized consensus Markdown, and converted task link;
- ``brainstorm_messages``: per-round blind proposals, cross-critiques, operator
  follow-ups, and moderator synthesis messages with cost and LLM record references.
"""

from __future__ import annotations

import asyncpg

name = "brainstorm_rooms"
order = pending_order = 2740

_BRAINSTORM_ROOMS_DDL = """\
CREATE TABLE IF NOT EXISTS brainstorm_rooms (
    room_id              TEXT PRIMARY KEY,
    title                TEXT NOT NULL,
    topic                TEXT NOT NULL,
    project_id           TEXT,
    status               TEXT NOT NULL DEFAULT 'draft',
    seats_json           JSONB NOT NULL,
    moderator_profile_id TEXT,
    max_hops             INTEGER NOT NULL DEFAULT 2,
    budget_cap_usd       DOUBLE PRECISION NOT NULL DEFAULT 2.0,
    spent_usd            DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    consensus_markdown   TEXT NOT NULL DEFAULT '',
    converted_task_id    TEXT,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_brainstorm_rooms_updated
    ON brainstorm_rooms (updated_at DESC, room_id ASC);
CREATE INDEX IF NOT EXISTS idx_brainstorm_rooms_project
    ON brainstorm_rooms (project_id, updated_at DESC)
    WHERE project_id IS NOT NULL;
"""

_BRAINSTORM_MESSAGES_DDL = """\
CREATE TABLE IF NOT EXISTS brainstorm_messages (
    message_id TEXT PRIMARY KEY,
    room_id    TEXT NOT NULL REFERENCES brainstorm_rooms(room_id) ON DELETE CASCADE,
    round_no   INTEGER NOT NULL,
    author_kind TEXT NOT NULL,
    seat_id    TEXT,
    profile_id TEXT,
    hop        INTEGER NOT NULL DEFAULT 0,
    blind      BOOLEAN NOT NULL DEFAULT FALSE,
    content    TEXT NOT NULL,
    cost_usd   DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    record_id  BIGINT,
    status     TEXT NOT NULL DEFAULT 'completed',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_brainstorm_messages_room_round
    ON brainstorm_messages (room_id, round_no ASC, created_at ASC, message_id ASC);
"""

_TABLES = (
    "brainstorm_rooms",
    "brainstorm_messages",
)

fresh_ddl = _BRAINSTORM_ROOMS_DDL + "\n" + _BRAINSTORM_MESSAGES_DDL

rollback_ddl = """\
DROP TABLE IF EXISTS brainstorm_messages;
DROP TABLE IF EXISTS brainstorm_rooms;
"""


async def _missing_tables(conn: asyncpg.Connection) -> bool:
    for table in _TABLES:
        if not bool(await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", table)):
            return True
    return False


async def pending(conn: asyncpg.Connection) -> bool:
    if await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name
    ):
        return False
    return await _missing_tables(conn)


async def apply(conn: asyncpg.Connection, *, sql: str, state: str) -> bool:
    if not await pending(conn):
        return False
    await conn.execute(_BRAINSTORM_ROOMS_DDL)
    await conn.execute(_BRAINSTORM_MESSAGES_DDL)
    await conn.execute(
        "INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name
    )
    return True
