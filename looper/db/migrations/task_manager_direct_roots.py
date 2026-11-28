"""Which repositories a task Manager's direct session has run in: Looper's git stays confined there.

One new table with no foreign keys (the record outlives its task and project), so no online step is needed. An
upgrade records the in-place tasks that already have a task branch, which every direct turn writes.
"""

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
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (work_dir, project_id)
);
"""


async def pending(conn) -> bool:
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name):
        return False
    return not await conn.fetchval("SELECT to_regclass('task_manager_direct_roots') IS NOT NULL")


async def apply(conn, *, sql, state) -> bool:
    if not await pending(conn):
        return False
    await conn.execute(fresh_ddl)
    await conn.execute(
        "INSERT INTO task_manager_direct_roots (work_dir, project_id, task_id) "
        "SELECT t.work_dir, t.project_id, t.id FROM task_manager_branches b JOIN tasks t ON t.id = b.task_id "
        "WHERE t.work_dir <> '' ON CONFLICT DO NOTHING")
    await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1)", name)
    return True
