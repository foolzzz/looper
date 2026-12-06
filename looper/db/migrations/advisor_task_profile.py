"""Task-level advisor and advice_check profile columns, project advisor default, and consult judge snapshot.

All new columns are nullable and never backfilled, so pre-upgrade tasks keep their NULL state and
existing built-in/role resolution until the user explicitly writes a task-level advisor profile.
"""

from __future__ import annotations

name = "advisor_task_profile"
order = pending_order = 2470
fresh_ddl = """
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS advisor_profile_state TEXT
    CHECK (advisor_profile_state IN ('pending', 'planner', 'user', 'off', 'defaulted'));
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS advisor_profile_id TEXT
    REFERENCES agent_profiles(id) ON DELETE RESTRICT;
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS advisor_profile_code TEXT
    CHECK (advisor_profile_code IN ('not_chosen', 'incompatible', 'declined'));
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS advisor_profile_reason TEXT
    CHECK (length(advisor_profile_reason) <= 1000);
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS advice_check_profile_id TEXT
    REFERENCES agent_profiles(id) ON DELETE RESTRICT;
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'tasks_advisor_profile_state_id_check'
          AND conrelid = 'tasks'::regclass
    ) THEN
        ALTER TABLE tasks ADD CONSTRAINT tasks_advisor_profile_state_id_check
            CHECK ((COALESCE(advisor_profile_state, '') IN ('planner', 'user')) = (advisor_profile_id IS NOT NULL));
    END IF;
END $$;
ALTER TABLE projects ADD COLUMN IF NOT EXISTS advisor_default_profile_id TEXT
    REFERENCES agent_profiles(id) ON DELETE RESTRICT;
ALTER TABLE agent_spawns ADD COLUMN IF NOT EXISTS judge_profile_id TEXT;
"""


async def pending(conn) -> bool:
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name):
        return False
    return not await conn.fetchval("""
        SELECT count(*) = 7 FROM information_schema.columns
        WHERE table_schema = current_schema() AND (
            (table_name = 'tasks' AND column_name IN (
                'advisor_profile_state', 'advisor_profile_id', 'advisor_profile_code',
                'advisor_profile_reason', 'advice_check_profile_id'))
            OR (table_name = 'projects' AND column_name = 'advisor_default_profile_id')
            OR (table_name = 'agent_spawns' AND column_name = 'judge_profile_id')
        )
    """)


async def apply(conn, *, sql, state) -> bool:
    did_work = False
    if await pending(conn):
        did_work = True
        await conn.execute(fresh_ddl)
        await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
    return did_work
