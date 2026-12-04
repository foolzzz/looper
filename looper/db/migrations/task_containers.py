"""The registry of containers a task clearly owns, with where each one is in its lifecycle."""

import json
import logging

name = "task_containers"
order = pending_order = 2360
logger = logging.getLogger(__name__)
LEGACY_PREFIX = "task_containers.paused."

# No foreign key to tasks: a deleted task's containers are stopped from the rows kept here, after the task is gone.
fresh_ddl = """
CREATE TABLE IF NOT EXISTS task_containers (
    task_id TEXT NOT NULL CHECK (task_id <> ''),
    container_id TEXT NOT NULL CHECK (container_id <> ''),
    ownership TEXT NOT NULL CHECK (ownership IN ('strong', 'weak')),
    state TEXT NOT NULL CHECK (state IN ('running', 'pausing', 'paused', 'stopped', 'removed')),
    first_seen TIMESTAMPTZ NOT NULL DEFAULT now(),
    paused_at TIMESTAMPTZ,
    stopped_at TIMESTAMPTZ,
    limit_outcome TEXT,
    PRIMARY KEY (task_id, container_id)
);
CREATE INDEX IF NOT EXISTS idx_task_containers_state ON task_containers(state) WHERE state <> 'removed';
"""


async def pending(conn):
    return not await conn.fetchval("SELECT to_regclass('task_containers') IS NOT NULL")


async def _import_legacy(conn) -> None:
    """Move the paused ids an earlier version kept in ``system_settings`` into the table.

    A key that cannot be read stays where it is and is logged, so it is neither lost nor silently dropped."""
    rows = await conn.fetch("SELECT key, value FROM system_settings WHERE key LIKE $1", LEGACY_PREFIX + "%")
    for row in rows:
        task_id = row["key"][len(LEGACY_PREFIX):]
        try:
            ids = [str(item) for item in json.loads(row["value"])]
            if not task_id or any(not item for item in ids):
                raise ValueError("empty id")
        except (ValueError, TypeError):
            logger.warning("the paused containers recorded for task %s could not be read and were kept as they are",
                           task_id)
            continue
        for container_id in ids:
            await conn.execute(
                "INSERT INTO task_containers (task_id, container_id, ownership, state, paused_at) "
                "VALUES ($1, $2, 'strong', 'paused', now()) ON CONFLICT DO NOTHING", task_id, container_id)
        await conn.execute("DELETE FROM system_settings WHERE key = $1", row["key"])


async def apply(conn, *, sql, state) -> bool:
    did_work = False
    if await pending(conn):
        did_work = True
        await conn.execute(fresh_ddl)
        if await conn.fetchval("SELECT to_regclass('system_settings') IS NOT NULL"):
            await _import_legacy(conn)
        await conn.execute("INSERT INTO schema_migrations(name) VALUES ($1) ON CONFLICT DO NOTHING", name)
    return did_work
