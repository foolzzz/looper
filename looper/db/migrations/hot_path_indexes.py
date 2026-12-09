"""Hot-path indexes for schedule notifications, llm_records, tasks, proactive bodies and source events."""

from __future__ import annotations

import asyncpg

from . import OnlineStep

name = "hot_path_indexes"
order = 2510
pending_order = 2510
online_order = 2510

INDEXES = (
    (
        "idx_schedule_notifications_channel_status",
        "ON schedule_notifications (channel, status, created_at DESC) WHERE status IN ('sent', 'failed')",
    ),
    (
        "idx_llm_records_created_at",
        "ON llm_records (created_at DESC)",
    ),
    (
        "idx_llm_records_running",
        "ON llm_records (created_at, id) WHERE status = 'running'",
    ),
    (
        "idx_tasks_created_at_id",
        "ON tasks (created_at DESC, id DESC)",
    ),
    (
        "idx_proactive_deliveries_body_stored",
        "ON proactive_deliveries (body_stored_at) WHERE body IS NOT NULL",
    ),
    (
        "idx_source_events_source_ingested",
        "ON source_events (source_id, ingested_at DESC, seq)",
    ),
)

fresh_ddl = "".join(
    f"CREATE INDEX IF NOT EXISTS {index} {definition};\n"
    for index, definition in INDEXES
)

online = (
    OnlineStep(
        migration=name,
        marker="hot_path_indexes_online",
        validate=(),
        indexes=INDEXES,
    ),
)


async def pending(conn: asyncpg.Connection) -> bool:
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name):
        return False
    return not await conn.fetchval(
        "SELECT bool_and(to_regclass(idx) IS NOT NULL) FROM unnest($1::text[]) AS idx",
        [index for index, _ in INDEXES],
    )


async def apply(conn: asyncpg.Connection, *, sql: str, state: str) -> bool:
    if not await pending(conn):
        return False
    await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
    return True
