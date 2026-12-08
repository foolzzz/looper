"""Give body deliveries immutable task-run ownership without backfilling legacy rows."""

name = "channel_outbox_task_run"
order = pending_order = 2540
fresh_ddl = """
ALTER TABLE channel_outbox ADD COLUMN IF NOT EXISTS task_id TEXT;
ALTER TABLE channel_outbox ADD COLUMN IF NOT EXISTS run_no INTEGER;
ALTER TABLE channel_outbox DROP CONSTRAINT IF EXISTS channel_outbox_task_run_check;
ALTER TABLE channel_outbox ADD CONSTRAINT channel_outbox_task_run_check CHECK (
    (task_id IS NULL AND run_no IS NULL)
    OR (task_id IS NOT NULL AND run_no IS NOT NULL AND run_no > 0)
);
ALTER TABLE channel_outbox DROP CONSTRAINT IF EXISTS channel_outbox_state_check;
ALTER TABLE channel_outbox ADD CONSTRAINT channel_outbox_state_check CHECK (
    state IN ('pending', 'sending', 'sent', 'failed', 'uncertain', 'superseded')
);
"""


async def pending(conn):
    return not await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name)


async def apply(conn, *, sql, state) -> bool:
    if not await pending(conn):
        return False
    await conn.execute(fresh_ddl)
    await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
    return True
