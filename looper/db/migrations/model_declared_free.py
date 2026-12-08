"""An explicit operator declaration that a model is self-hosted and free: ``llm_models.declared_free``.

The column is BOOLEAN NOT NULL DEFAULT false. A constant default is applied from the catalog, so adding it
rewrites no table and scans no row; every model that exists reads ``false``, which keeps the previous
behaviour (no price stays no price). This migration does not write the column.

``rollback_ddl`` drops the column for a test. Startup does not run it.
"""

name = "model_declared_free"
order = 2310
pending_order = 2310
fresh_ddl = (
    "ALTER TABLE llm_models ADD COLUMN IF NOT EXISTS declared_free BOOLEAN NOT NULL DEFAULT false;\n"
)
rollback_ddl = "ALTER TABLE llm_models DROP COLUMN IF EXISTS declared_free"


async def pending(conn) -> bool:
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name):
        return False
    return not await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema() "
        "AND table_name = 'llm_models' AND column_name = 'declared_free')")


async def apply(conn, *, sql, state) -> bool:
    if not await pending(conn):
        return False
    await conn.execute(fresh_ddl)
    await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1)", name)
    return True
