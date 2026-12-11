"""Persist model mode policy, launch attribution, and refusals."""

name = "model_mode_selection"
order = pending_order = 2490
fresh_ddl = """
ALTER TABLE llm_records ADD COLUMN IF NOT EXISTS mode_selection JSONB;
ALTER TABLE agent_sessions ADD COLUMN IF NOT EXISTS selected_profile_by_operator BOOLEAN;
ALTER TABLE agent_setting_layers ADD COLUMN IF NOT EXISTS profile_chosen_by TEXT CHECK (profile_chosen_by = 'role');
ALTER TABLE task_profile_overrides ADD COLUMN IF NOT EXISTS profile_chosen_by TEXT CHECK (profile_chosen_by = 'role');
ALTER TABLE schedule_profile_overrides ADD COLUMN IF NOT EXISTS profile_chosen_by TEXT CHECK (profile_chosen_by = 'role');
CREATE TABLE IF NOT EXISTS model_mode_strict (
    mode_id TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS model_mode_refusals (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    task_id TEXT,
    selection JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


async def pending(conn) -> bool:
    return not await conn.fetchval(
        "SELECT to_regclass('model_mode_refusals') IS NOT NULL AND EXISTS ("
        "SELECT 1 FROM pg_attribute WHERE attrelid = 'agent_sessions'::regclass "
        "AND attname = 'selected_profile_by_operator' AND NOT attisdropped)"
    )


async def apply(conn, *, sql, state) -> bool:
    if not await pending(conn):
        return False
    await conn.execute(fresh_ddl)
    await conn.execute("INSERT INTO schema_migrations(name) VALUES ($1) ON CONFLICT DO NOTHING", name)
    return True
