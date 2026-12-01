"""Who admitted a task, for a later token check.

``tasks.initiator`` is nullable and has no default. Rows that already exist stay NULL, and NULL is a value
the check allows, so the check is on the column itself rather than added ``NOT VALID``. The column is not
part of task JSON: readers omit it, including when it is NULL. This migration does not write it.

``rollback_ddl`` drops the column for a test. Startup does not run it.
"""

name = "tasks_initiator"
order = 2230
pending_order = 2230
fresh_ddl = """\
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS initiator TEXT
    CHECK (initiator IN ('operator', 'schedule', 'colleague', 'client', 'manager'));
"""
rollback_ddl = "ALTER TABLE tasks DROP COLUMN IF EXISTS initiator"


async def pending(conn) -> bool:
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name):
        return False
    return not await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'tasks' AND column_name = 'initiator')")


async def apply(conn, *, sql, state) -> bool:
    if not await pending(conn):
        return False
    await conn.execute(fresh_ddl)
    await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1)", name)
    return True
