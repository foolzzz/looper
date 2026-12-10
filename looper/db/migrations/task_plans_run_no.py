"""Record the owning run number on ``task_plans`` rows and backfill existing rows from ``tasks``."""

from __future__ import annotations

from . import OnlineStep

name = "task_plans_run_no"
order = pending_order = online_order = 2580

fresh_ddl = """
ALTER TABLE task_plans ADD COLUMN IF NOT EXISTS run_no INTEGER;
ALTER TABLE task_plans DROP CONSTRAINT IF EXISTS task_plans_run_no_check;
ALTER TABLE task_plans ADD CONSTRAINT task_plans_run_no_check CHECK (
    run_no IS NULL OR run_no > 0
);
"""

_APPLY_DDL = """
ALTER TABLE task_plans ADD COLUMN IF NOT EXISTS run_no INTEGER;
ALTER TABLE task_plans DROP CONSTRAINT IF EXISTS task_plans_run_no_check;
ALTER TABLE task_plans ADD CONSTRAINT task_plans_run_no_check CHECK (
    run_no IS NULL OR run_no > 0
) NOT VALID;
"""

online = (
    OnlineStep(
        migration=name,
        marker="task_plans_run_no_online",
        validate=(("task_plans", "task_plans_run_no_check"),),
    ),
)


async def _satisfied(conn) -> bool:
    return bool(await conn.fetchval("""
        SELECT EXISTS (SELECT 1 FROM pg_attribute
                       WHERE attrelid = to_regclass('task_plans')
                         AND attname = 'run_no' AND NOT attisdropped AND NOT attnotnull)
           AND EXISTS (SELECT 1 FROM pg_constraint
                       WHERE conrelid = to_regclass('task_plans')
                         AND conname = 'task_plans_run_no_check')
        """))


async def pending(conn) -> bool:
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name):
        return False
    return not await _satisfied(conn)


async def apply(conn, *, sql, state) -> bool:
    if not await pending(conn):
        return False
    await conn.execute(_APPLY_DDL)
    await conn.execute("""
        UPDATE task_plans p
        SET run_no = t.run_no
        FROM tasks t
        WHERE p.task_id = t.id AND p.run_no IS NULL AND t.run_no > 0
        """)
    await conn.execute("DELETE FROM schema_migrations WHERE name = $1", online[0].marker)
    await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
    return True
