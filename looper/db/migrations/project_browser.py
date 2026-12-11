"""Per-project managed browser switch; defaults to false on every project."""

name = "project_browser"
order = pending_order = 2620
fresh_ddl = "ALTER TABLE projects ADD COLUMN IF NOT EXISTS browser BOOLEAN NOT NULL DEFAULT FALSE;\n"
rollback_ddl = "ALTER TABLE projects DROP COLUMN IF EXISTS browser"


async def pending(conn) -> bool:
    from .. import connection

    return await connection._column_pending(conn, name, "projects", "browser")


async def apply(conn, *, sql, state) -> bool:
    did_work = False
    if await pending(conn):
        did_work = True
        await conn.execute(fresh_ddl)
        await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1)", name)
    return did_work
