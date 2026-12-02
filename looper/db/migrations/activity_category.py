"""What an activity row means to the operator: ``activity.category``.

The column is nullable, has no default and no CHECK, so adding it changes the catalog only: no table rewrite and
no scan of existing rows. Rows that exist stay NULL, and NULL counts as ``progress`` wherever the category is read
(``looper.db.activity.ActivityCategory``). This migration does not write the column.

``rollback_ddl`` drops the column for a test. Startup does not run it.
"""

name = "activity_category"
order = 2260
pending_order = 2260
fresh_ddl = "ALTER TABLE activity ADD COLUMN IF NOT EXISTS category TEXT;\n"
rollback_ddl = "ALTER TABLE activity DROP COLUMN IF EXISTS category"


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
