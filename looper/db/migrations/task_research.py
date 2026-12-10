"""A research task's marker: ``tasks.research``.

The column is JSONB, nullable, default NULL: a constant default is applied from the catalog, so adding it rewrites no
table and scans no row, and every task that exists reads NULL, which means an ordinary task. A research task
(``agents.research``) carries ``{"source": {"kind", "id"}, "budget_usd", "created_via"}``, written once with the task.
A trigger refuses every later change of the column, so no update, restart, move or import can clear or set it.
On upgrade, the check constraint is added ``NOT VALID`` and validated online after commit so no table scan holds
``ACCESS EXCLUSIVE``.

``rollback_ddl`` drops the trigger, function, constraint and column for a test. Startup does not run it.
"""

from __future__ import annotations

from . import OnlineStep

name = "task_research"
order = pending_order = online_order = 2600

_CHECK_NAME = "tasks_research_check"
_CHECK_EXPR = "(jsonb_typeof(research) = 'object')"

_TRIGGER_STATEMENTS = (
    """CREATE OR REPLACE FUNCTION tasks_research_immutable() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.research IS DISTINCT FROM OLD.research THEN
        RAISE EXCEPTION 'tasks.research cannot change after the task is created';
    END IF;
    RETURN NEW;
END;
$$""",
    "DROP TRIGGER IF EXISTS tasks_research_immutable ON tasks",
    """CREATE TRIGGER tasks_research_immutable BEFORE UPDATE OF research ON tasks
    FOR EACH ROW EXECUTE FUNCTION tasks_research_immutable()""",
)

_FRESH_STATEMENTS = (
    "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS research JSONB",
    f"ALTER TABLE tasks DROP CONSTRAINT IF EXISTS {_CHECK_NAME}",
    f"ALTER TABLE tasks ADD CONSTRAINT {_CHECK_NAME} CHECK {_CHECK_EXPR}",
    *_TRIGGER_STATEMENTS,
)

_APPLY_STATEMENTS = (
    "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS research JSONB",
    f"ALTER TABLE tasks DROP CONSTRAINT IF EXISTS {_CHECK_NAME}",
    f"ALTER TABLE tasks ADD CONSTRAINT {_CHECK_NAME} CHECK {_CHECK_EXPR} NOT VALID",
    *_TRIGGER_STATEMENTS,
)

fresh_ddl = ";\n".join(_FRESH_STATEMENTS) + ";"
rollback_ddl = (
    "DROP TRIGGER IF EXISTS tasks_research_immutable ON tasks;\n"
    "DROP FUNCTION IF EXISTS tasks_research_immutable();\n"
    f"ALTER TABLE tasks DROP CONSTRAINT IF EXISTS {_CHECK_NAME};\n"
    "ALTER TABLE tasks DROP COLUMN IF EXISTS research;"
)

online = (
    OnlineStep(
        migration=name,
        marker="task_research_online",
        validate=(("tasks", _CHECK_NAME),),
    ),
)


async def pending(conn) -> bool:
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name):
        return False
    return not bool(
        await conn.fetchval(
            """
            SELECT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_schema = current_schema() AND table_name = 'tasks' AND column_name = 'research'
            ) AND EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conrelid = to_regclass('tasks') AND conname = $1
            ) AND EXISTS (
                SELECT 1 FROM pg_trigger
                WHERE tgrelid = to_regclass('tasks') AND tgname = 'tasks_research_immutable' AND NOT tgisinternal
            )
            """,
            _CHECK_NAME,
        )
    )


async def apply(conn, *, sql, state) -> bool:
    if not await pending(conn):
        return False
    for statement in _APPLY_STATEMENTS:
        await conn.execute(statement)
    await conn.execute("DELETE FROM schema_migrations WHERE name = $1", online[0].marker)
    await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
    return True
