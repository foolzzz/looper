"""Give body deliveries immutable task-run ownership without backfilling legacy rows."""

from __future__ import annotations

from . import OnlineStep, _widen_check

name = "channel_outbox_task_run"
order = pending_order = online_order = 2570

INDEXES = (
    ("idx_channel_outbox_task_run", "ON channel_outbox (task_id, run_no) WHERE task_id IS NOT NULL"),
)

_TASK_RUN_EXPR = """(
    (task_id IS NULL AND run_no IS NULL)
    OR (task_id IS NOT NULL AND run_no IS NOT NULL AND run_no > 0)
)"""

_STATE_WIDEN_DDL = _widen_check.ddl("channel_outbox", "state", "channel_outbox_state_check", ("superseded",))

fresh_ddl = (
    f"""
ALTER TABLE channel_outbox ADD COLUMN IF NOT EXISTS task_id TEXT;
ALTER TABLE channel_outbox ADD COLUMN IF NOT EXISTS run_no INTEGER;
ALTER TABLE channel_outbox DROP CONSTRAINT IF EXISTS channel_outbox_task_run_check;
ALTER TABLE channel_outbox ADD CONSTRAINT channel_outbox_task_run_check CHECK {_TASK_RUN_EXPR};
"""
    + _STATE_WIDEN_DDL
    + "ALTER TABLE channel_outbox VALIDATE CONSTRAINT channel_outbox_state_check;\n"
    + "".join(f"CREATE INDEX IF NOT EXISTS {idx} {defn};\n" for idx, defn in INDEXES)
)

_APPLY_DDL = (
    f"""
ALTER TABLE channel_outbox ADD COLUMN IF NOT EXISTS task_id TEXT;
ALTER TABLE channel_outbox ADD COLUMN IF NOT EXISTS run_no INTEGER;
ALTER TABLE channel_outbox DROP CONSTRAINT IF EXISTS channel_outbox_task_run_check;
ALTER TABLE channel_outbox ADD CONSTRAINT channel_outbox_task_run_check CHECK {_TASK_RUN_EXPR} NOT VALID;
"""
    + _STATE_WIDEN_DDL
)

online = (
    OnlineStep(
        migration=name,
        marker="channel_outbox_task_run_online",
        validate=(
            ("channel_outbox", "channel_outbox_task_run_check"),
            ("channel_outbox", "channel_outbox_state_check"),
        ),
        indexes=INDEXES,
    ),
)


async def _satisfied(conn) -> bool:
    columns_and_check = bool(await conn.fetchval("""
        SELECT (SELECT count(*) = 2 FROM pg_attribute
                WHERE attrelid = to_regclass('channel_outbox')
                  AND attname IN ('task_id', 'run_no') AND NOT attisdropped AND NOT attnotnull)
           AND EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = to_regclass('channel_outbox')
                       AND conname = 'channel_outbox_task_run_check')
        """))
    if not columns_and_check:
        return False
    return not await _widen_check.pending(conn, "channel_outbox", "state", ("superseded",))


async def pending(conn) -> bool:
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name):
        return False
    return not await _satisfied(conn)


async def apply(conn, *, sql, state) -> bool:
    if not await pending(conn):
        return False
    await conn.execute(_APPLY_DDL)
    await conn.execute("DELETE FROM schema_migrations WHERE name = $1", online[0].marker)
    await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
    return True
