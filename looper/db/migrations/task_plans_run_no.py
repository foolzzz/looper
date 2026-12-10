"""Record the owning run number on ``task_plans`` rows and backfill existing rows from ``tasks``."""

name = "task_plans_run_no"
order = pending_order = 2580
fresh_ddl = """
ALTER TABLE task_plans ADD COLUMN IF NOT EXISTS run_no INTEGER;
ALTER TABLE task_plans DROP CONSTRAINT IF EXISTS task_plans_run_no_check;
ALTER TABLE task_plans ADD CONSTRAINT task_plans_run_no_check CHECK (
    run_no IS NULL OR run_no > 0
);
"""


async def _satisfied(conn) -> bool:
    return bool(await conn.fetchval("""
        SELECT EXISTS (SELECT 1 FROM pg_attribute
                       WHERE attrelid = to_regclass('task_plans')
                         AND attname = 'run_no' AND NOT attisdropped AND NOT attnotnull)
           AND EXISTS (SELECT 1 FROM pg_constraint
                       WHERE conrelid = to_regclass('task_plans')
                         AND conname = 'task_plans_run_no_check' AND convalidated)
        """))


async def pending(conn) -> bool:
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name):
        return False
    return not await _satisfied(conn)


async def apply(conn, *, sql, state) -> bool:
    if not await pending(conn):
        return False
    await conn.execute(fresh_ddl)
    await conn.execute("""
        UPDATE task_plans p
        SET run_no = t.run_no
        FROM tasks t
        WHERE p.task_id = t.id AND p.run_no IS NULL AND t.run_no > 0
        """)
    await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
    return True
