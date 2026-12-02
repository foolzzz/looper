"""What an activity row means to the operator: ``activity.category``.

The column is nullable, has no default and no CHECK, so adding it changes the catalog only: no table rewrite and
no scan of existing rows. Rows that exist stay NULL, and NULL counts as ``progress`` wherever the category is read
(``looper.db.activity.ActivityCategory``). This migration does not write the column.

The work list asks for a task's newest notifying row. A partial index on (task_id, seq) of exactly the notifying
categories answers that in one probe, however many progress rows the task has. The index starts empty (every
existing row is NULL), so it is built after commit, concurrently, by the online step, like the other indexes.

``rollback_ddl`` drops the index and the column for a test. Startup does not run it.
"""

from . import OnlineStep

name = "activity_category"
order = 2260
pending_order = 2260
online_order = 2260
# Spelled like ``looper.db.activity.NOTIFYING_PREDICATE``; a test keeps the two equal.
INDEXES = (
    ("idx_activity_task_notifying", "ON activity (task_id, seq) WHERE category IN "
     "('message', 'gate_opened', 'step_finished', 'step_failed')"),
)
fresh_ddl = ("ALTER TABLE activity ADD COLUMN IF NOT EXISTS category TEXT;\n"
             + "".join(f"CREATE INDEX IF NOT EXISTS {index} {definition};\n" for index, definition in INDEXES))
rollback_ddl = ("DROP INDEX IF EXISTS idx_activity_task_notifying; "
                "ALTER TABLE activity DROP COLUMN IF EXISTS category")
online = (OnlineStep(name, "activity_category_online", indexes=INDEXES),)


async def pending(conn) -> bool:
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name):
        return False
    return not await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'activity' AND column_name = 'category')")


async def apply(conn, *, sql, state) -> bool:
    if not await pending(conn):
        return False
    await conn.execute(fresh_ddl)
    await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1)", name)
    return True
