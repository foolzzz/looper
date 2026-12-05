"""A project's override of the default memory cap applied to its tasks' containers.

NULL inherits the computed default; ``none`` means no cap; a digit string is an explicit byte limit.
"""

name = "project_task_container_memory_cap"
order = pending_order = 2410
fresh_ddl = """
ALTER TABLE projects ADD COLUMN IF NOT EXISTS task_container_memory_cap TEXT
    CHECK (task_container_memory_cap IS NULL
           OR task_container_memory_cap = 'none'
           OR task_container_memory_cap ~ '^[0-9]+$');
"""


async def pending(conn):
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name):
        return False
    return not await conn.fetchval("""
        SELECT EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_schema = current_schema()
              AND table_name = 'projects' AND column_name = 'task_container_memory_cap')
    """)


async def apply(conn, *, sql, state) -> bool:
    did_work = False
    if await pending(conn):
        did_work = True
        await conn.execute(fresh_ddl)
        await conn.execute("INSERT INTO schema_migrations(name) VALUES ($1) ON CONFLICT DO NOTHING", name)
    return did_work
