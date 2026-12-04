"""Which repositories a task Manager's direct session has run in: Looper's git stays confined there.

One new table with no foreign keys (the record outlives its task and project), so no online step is needed. An
upgrade records the in-place tasks that already have a task branch, which every direct turn writes, with each
directory's device and inode when it can be looked at. What those past sessions were denied is not known.
"""
from __future__ import annotations

import asyncio
import os

name = "task_manager_direct_roots"
order = 2200
pending_order = 2200
fresh_ddl = """\
CREATE TABLE IF NOT EXISTS task_manager_direct_roots (
    work_dir    TEXT NOT NULL,
    project_id  TEXT NOT NULL,
    task_id     TEXT NOT NULL,
    device      BIGINT,
    inode       BIGINT,
    denied      TEXT[] NOT NULL DEFAULT '{}',
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (work_dir, project_id)
);
"""


def _located(work_dir: str) -> tuple[str, int | None, int | None]:
    real = os.path.realpath(work_dir)
    try:
        info = os.stat(real)
    except OSError:
        return real, None, None
    return real, info.st_dev, info.st_ino


async def pending(conn) -> bool:
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name):
        return False
    return not await conn.fetchval("SELECT to_regclass('task_manager_direct_roots') IS NOT NULL")


async def apply(conn, *, sql, state) -> bool:
    if not await pending(conn):
        return False
    await conn.execute(fresh_ddl)
    past = await conn.fetch("SELECT t.work_dir, t.project_id, t.id FROM task_manager_branches b "
                            "JOIN tasks t ON t.id = b.task_id WHERE t.work_dir <> ''")
    for row in past:
        found = await asyncio.to_thread(_located, row["work_dir"])
        await conn.execute(
            "INSERT INTO task_manager_direct_roots (work_dir, project_id, task_id, device, inode) "
            "VALUES ($1, $2, $3, $4, $5) ON CONFLICT DO NOTHING",
            found[0], row["project_id"], row["id"], found[1], found[2])
    await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1)", name)
    return True
