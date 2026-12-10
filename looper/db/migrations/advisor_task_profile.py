"""Task-level advisor and advice_check profile columns, project advisor default, and consult judge snapshot.

All new columns are nullable without a default and never backfilled, so pre-upgrade tasks keep their NULL
state and existing built-in/role resolution until explicitly written. Constraints are added ``NOT VALID``
and validated online after commit so live upgrades never hold ``ACCESS EXCLUSIVE`` for a table scan.
"""

from __future__ import annotations

import asyncpg

from . import OnlineStep

name = "advisor_task_profile"
order = pending_order = online_order = 2550

_COLUMNS_DDL = """\
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS advisor_profile_state TEXT;
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS advisor_profile_id TEXT;
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS advisor_profile_code TEXT;
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS advisor_profile_reason TEXT;
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS advice_check_profile_id TEXT;
ALTER TABLE projects ADD COLUMN IF NOT EXISTS advisor_default_profile_id TEXT;
ALTER TABLE agent_spawns ADD COLUMN IF NOT EXISTS judge_profile_id TEXT;
"""

_CONSTRAINTS: tuple[tuple[str, str, str], ...] = (
    (
        "tasks",
        "tasks_advisor_profile_state_check",
        "CHECK (advisor_profile_state IN ('pending', 'planner', 'user', 'off', 'defaulted')) NOT VALID",
    ),
    (
        "tasks",
        "tasks_advisor_profile_code_check",
        "CHECK (advisor_profile_code IN ('not_chosen', 'incompatible', 'declined')) NOT VALID",
    ),
    (
        "tasks",
        "tasks_advisor_profile_reason_check",
        "CHECK (length(advisor_profile_reason) <= 1000) NOT VALID",
    ),
    (
        "tasks",
        "tasks_advisor_profile_state_id_check",
        "CHECK ((COALESCE(advisor_profile_state, '') IN ('planner', 'user')) = (advisor_profile_id IS NOT NULL)) "
        "NOT VALID",
    ),
    (
        "tasks",
        "tasks_advisor_profile_id_fkey",
        "FOREIGN KEY (advisor_profile_id) REFERENCES agent_profiles(id) ON DELETE RESTRICT NOT VALID",
    ),
    (
        "tasks",
        "tasks_advice_check_profile_id_fkey",
        "FOREIGN KEY (advice_check_profile_id) REFERENCES agent_profiles(id) ON DELETE RESTRICT NOT VALID",
    ),
    (
        "projects",
        "projects_advisor_default_profile_id_fkey",
        "FOREIGN KEY (advisor_default_profile_id) REFERENCES agent_profiles(id) ON DELETE RESTRICT NOT VALID",
    ),
)

_VALIDATE: tuple[tuple[str, str], ...] = tuple((table, constraint) for table, constraint, _ in _CONSTRAINTS)

_CONSTRAINTS_DDL = (
    "DO $$\nBEGIN\n"
    + "\n".join(
        f"    IF NOT EXISTS (\n"
        f"        SELECT 1 FROM pg_constraint\n"
        f"        WHERE conname = '{constraint}' AND conrelid = '{table}'::regclass\n"
        f"    ) THEN\n"
        f"        ALTER TABLE {table} ADD CONSTRAINT {constraint} {definition};\n"
        f"    END IF;"
        for table, constraint, definition in _CONSTRAINTS
    )
    + "\nEND $$;"
)

_DDL = _COLUMNS_DDL + "\n" + _CONSTRAINTS_DDL

online = (
    OnlineStep(
        migration=name,
        marker="advisor_task_profile_online",
        validate=_VALIDATE,
    ),
)

fresh_ddl = (
    _DDL
    + "\n"
    + "\n".join(f"ALTER TABLE {table} VALIDATE CONSTRAINT {constraint};" for table, constraint in _VALIDATE)
)


async def _missing_columns(conn: asyncpg.Connection) -> bool:
    return not bool(
        await conn.fetchval("""
            SELECT count(*) = 7 FROM information_schema.columns
            WHERE table_schema = current_schema() AND (
                (table_name = 'tasks' AND column_name IN (
                    'advisor_profile_state', 'advisor_profile_id', 'advisor_profile_code',
                    'advisor_profile_reason', 'advice_check_profile_id'))
                OR (table_name = 'projects' AND column_name = 'advisor_default_profile_id')
                OR (table_name = 'agent_spawns' AND column_name = 'judge_profile_id')
            )
        """)
    )


async def _missing_constraints(conn: asyncpg.Connection) -> bool:
    for table, constraint, _ in _CONSTRAINTS:
        present = await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM pg_constraint "
            "WHERE conrelid = to_regclass($1) AND conname = $2)",
            table,
            constraint,
        )
        if not present:
            return True
    return False


async def pending(conn: asyncpg.Connection) -> bool:
    if await _missing_columns(conn) or await _missing_constraints(conn):
        return True
    return False


async def apply(conn: asyncpg.Connection, *, sql: str, state: str) -> bool:
    did_work = False
    if await _missing_columns(conn):
        await conn.execute(_COLUMNS_DDL)
        did_work = True
    if await _missing_constraints(conn):
        await conn.execute(_CONSTRAINTS_DDL)
        await conn.execute("DELETE FROM schema_migrations WHERE name = $1", online[0].marker)
        did_work = True
    if did_work:
        await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
    return did_work
