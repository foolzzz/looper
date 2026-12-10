"""Nullable typed delivery state on a task. Null means an old row; nothing is backfilled."""
name = "task_delivery"
order = pending_order = 2560
fresh_ddl = """
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS delivery JSONB;
ALTER TABLE tasks DROP CONSTRAINT IF EXISTS tasks_delivery_check;
ALTER TABLE tasks ADD CONSTRAINT tasks_delivery_check CHECK (
    delivery IS NULL OR (
        jsonb_typeof(delivery) = 'object'
        AND delivery->>'state' IS NOT NULL
        AND delivery->>'state' IN (
            'delivered_full', 'delivered_partial', 'delivery_failed', 'not_applicable'
        )
    )
);
"""


async def pending(conn):
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name):
        return False
    column = await conn.fetchval("""
        SELECT is_nullable = 'YES' FROM information_schema.columns
        WHERE table_schema = current_schema() AND table_name = 'tasks' AND column_name = 'delivery'
    """)
    constraint = await conn.fetchval("""
        SELECT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'tasks_delivery_check')
    """)
    return not (column and constraint)


async def apply(conn, *, sql, state) -> bool:
    did_work = False
    if await pending(conn):
        did_work = True
        await conn.execute(fresh_ddl)
        await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
    return did_work
