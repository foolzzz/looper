"""An Agent Profile's engine options: ``agent_profiles.engine_options``.

The column is JSONB, NOT NULL, default ``{}``. A constant default is applied from the catalog, so adding it rewrites
no table and scans no row; every profile that exists reads ``{}``, which means no options (no DSH plugins). This
migration does not write the column.

``rollback_ddl`` drops the column for a test. Startup does not run it.
"""

name = "profile_engine_options"
order = 2270
pending_order = 2270
fresh_ddl = "ALTER TABLE agent_profiles ADD COLUMN IF NOT EXISTS engine_options JSONB NOT NULL DEFAULT '{}'::jsonb;\n"
rollback_ddl = "ALTER TABLE agent_profiles DROP COLUMN IF EXISTS engine_options"


async def pending(conn) -> bool:
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name):
        return False
    return not await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema() "
        "AND table_name = 'agent_profiles' AND column_name = 'engine_options')")


async def apply(conn, *, sql, state) -> bool:
    if not await pending(conn):
        return False
    await conn.execute(fresh_ddl)
    await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1)", name)
    return True
