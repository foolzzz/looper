"""The escalation ladder's operator-only project settings and the per-attempt level column.

All four columns are nullable, so existing projects and attempts keep their rows and their behavior:
the ladder is off until an operator switches a project on, and nothing writes ``ladder_level`` until
the Planner wiring lands. ``rollback_ddl`` is for tests; startup does not run it.
"""

name = "ladder"
order = pending_order = 2350
fresh_ddl = """
ALTER TABLE projects ADD COLUMN IF NOT EXISTS ladder TEXT
    CHECK (ladder IN ('off', 'on'));
ALTER TABLE projects ADD COLUMN IF NOT EXISTS ladder_strong_profile TEXT
    CHECK (length(ladder_strong_profile) BETWEEN 1 AND 200);
ALTER TABLE projects ADD COLUMN IF NOT EXISTS ladder_repeat INTEGER
    CHECK (ladder_repeat BETWEEN 2 AND 3);
ALTER TABLE step_attempts ADD COLUMN IF NOT EXISTS ladder_level TEXT
    CHECK (ladder_level IN ('base', 'evidence_retry', 'advisor', 'strong', 'handoff'));
"""
rollback_ddl = """
ALTER TABLE projects DROP COLUMN IF EXISTS ladder;
ALTER TABLE projects DROP COLUMN IF EXISTS ladder_strong_profile;
ALTER TABLE projects DROP COLUMN IF EXISTS ladder_repeat;
ALTER TABLE step_attempts DROP COLUMN IF EXISTS ladder_level;
"""


async def pending(conn):
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name):
        return False
    return not await conn.fetchval("""
        SELECT count(*) = 4 FROM information_schema.columns
        WHERE table_schema = current_schema() AND
          ((table_name = 'projects' AND column_name IN ('ladder', 'ladder_strong_profile', 'ladder_repeat')) OR
           (table_name = 'step_attempts' AND column_name = 'ladder_level'))
    """)


async def apply(conn, *, sql, state) -> bool:
    did_work = False
    if await pending(conn):
        did_work = True
        await conn.execute(fresh_ddl)
        await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1)", name)
    return did_work
