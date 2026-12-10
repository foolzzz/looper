"""Nullable typed delivery state on a task. Null means an old row; nothing is backfilled."""

from __future__ import annotations

from . import OnlineStep

name = "task_delivery"
order = pending_order = online_order = 2560

_CHECK_EXPR = """(
    delivery IS NULL OR (
        jsonb_typeof(delivery) = 'object'
        AND delivery->>'state' IS NOT NULL
        AND delivery->>'state' IN (
            'delivered_full', 'delivered_partial', 'delivery_failed', 'not_applicable'
        )
    )
)"""

fresh_ddl = f"""
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS delivery JSONB;
ALTER TABLE tasks DROP CONSTRAINT IF EXISTS tasks_delivery_check;
ALTER TABLE tasks ADD CONSTRAINT tasks_delivery_check CHECK {_CHECK_EXPR};
"""

_APPLY_DDL = f"""
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS delivery JSONB;
ALTER TABLE tasks DROP CONSTRAINT IF EXISTS tasks_delivery_check;
ALTER TABLE tasks ADD CONSTRAINT tasks_delivery_check CHECK {_CHECK_EXPR} NOT VALID;
"""

online = (
    OnlineStep(
        migration=name,
        marker="task_delivery_online",
        validate=(("tasks", "tasks_delivery_check"),),
    ),
)


async def pending(conn):
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name):
        return False
    column = await conn.fetchval("""
        SELECT is_nullable = 'YES' FROM information_schema.columns
        WHERE table_schema = current_schema() AND table_name = 'tasks' AND column_name = 'delivery'
    """)
    constraint = await conn.fetchval("""
        SELECT EXISTS (
            SELECT 1 FROM pg_constraint
            WHERE conrelid = to_regclass('tasks') AND conname = 'tasks_delivery_check'
        )
    """)
    return not (column and constraint)


async def apply(conn, *, sql, state) -> bool:
    if not await pending(conn):
        return False
    await conn.execute(_APPLY_DDL)
    await conn.execute("DELETE FROM schema_migrations WHERE name = $1", online[0].marker)
    await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
    return True
