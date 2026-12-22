"""Optional default dispatch Manager/Bot for a project; unset falls back to the default Manager."""

name = "project_default_manager"
order = pending_order = 2790
fresh_ddl = (
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS "
    "default_manager_id TEXT REFERENCES managers(id) ON DELETE SET NULL;\n"
)
rollback_ddl = "ALTER TABLE projects DROP COLUMN IF EXISTS default_manager_id"


async def pending(conn) -> bool:
    from .. import connection

    return await connection._column_pending(conn, name, "projects", "default_manager_id")


async def apply(conn, *, sql, state) -> bool:
    did_work = False
    if await pending(conn):
        did_work = True
        await conn.execute(fresh_ddl)
        await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1)", name)
    return did_work
