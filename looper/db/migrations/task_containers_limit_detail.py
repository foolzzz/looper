"""The numbers behind a task container's memory-cap outcome (the planned cap and the usage read), as JSONB."""

name = "task_containers_limit_detail"
order = pending_order = 2420
fresh_ddl = "ALTER TABLE task_containers ADD COLUMN IF NOT EXISTS limit_detail JSONB;"


async def pending(conn):
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name):
        return False
    return not await conn.fetchval("""
        SELECT EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_schema = current_schema
              AND table_name = 'task_containers' AND column_name = 'limit_detail')
    """)


async def apply(conn, *, sql, state) -> bool:
    did_work = False
    if await pending(conn):
        did_work = True
        await conn.execute(fresh_ddl)
        await conn.execute("INSERT INTO schema_migrations(name) VALUES ($1) ON CONFLICT DO NOTHING", name)
    return did_work
