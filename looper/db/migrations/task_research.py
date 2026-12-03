"""A research task's marker: ``tasks.research``.

The column is JSONB, nullable, default NULL: a constant default is applied from the catalog, so adding it rewrites no
table and scans no row, and every task that exists reads NULL, which means an ordinary task. A research task
(``agents.research``) carries ``{"source": {"kind", "id"}, "budget_usd", "created_via"}``, written once with the task.
A trigger refuses every later change of the column, so no update, restart, move or import can clear or set it.

``rollback_ddl`` drops the trigger and the column for a test. Startup does not run it.
"""

name = "task_research"
order = 2280
pending_order = 2280
_STATEMENTS = (
    "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS research JSONB CHECK (jsonb_typeof(research) = 'object')",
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
fresh_ddl = ";\n".join(_STATEMENTS) + ";"
rollback_ddl = ("DROP TRIGGER IF EXISTS tasks_research_immutable ON tasks;\n"
                "DROP FUNCTION IF EXISTS tasks_research_immutable();\n"
                "ALTER TABLE tasks DROP COLUMN IF EXISTS research;")


async def pending(conn) -> bool:
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name):
        return False
    return not await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema() "
        "AND table_name = 'tasks' AND column_name = 'research')")


async def apply(conn, *, sql, state) -> bool:
    if not await pending(conn):
        return False
    for statement in _STATEMENTS:
        await conn.execute(statement)
    await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1)", name)
    return True
