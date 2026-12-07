"""Per-project process-confinement exemption. NULL follows the global mode."""
name = "process_confinement"
order = pending_order = 2480
fresh_ddl = """
ALTER TABLE projects ADD COLUMN IF NOT EXISTS sandbox_exemption TEXT
    CHECK (sandbox_exemption IN ('exempt'));
ALTER TABLE projects ADD COLUMN IF NOT EXISTS sandbox_exemption_reason TEXT
    CHECK (sandbox_exemption_reason IS NULL
           OR (length(btrim(sandbox_exemption_reason)) BETWEEN 1 AND 200));
ALTER TABLE projects ADD COLUMN IF NOT EXISTS sandbox_exemption_updated_at TIMESTAMPTZ;
ALTER TABLE projects ADD CONSTRAINT projects_sandbox_exemption_pair
    CHECK ((sandbox_exemption IS NULL) = (sandbox_exemption_reason IS NULL));
"""


async def pending(conn):
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name):
        return False
    columns = await conn.fetchval("""
        SELECT count(*) = 3 FROM information_schema.columns
        WHERE table_schema = current_schema() AND table_name = 'projects'
          AND column_name IN ('sandbox_exemption', 'sandbox_exemption_reason',
                              'sandbox_exemption_updated_at')
    """)
    constraint = await conn.fetchval("""
        SELECT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'projects_sandbox_exemption_pair')
    """)
    return not (columns and constraint)


async def apply(conn, *, sql, state) -> bool:
    did_work = False
    if await pending(conn):
        did_work = True
        await conn.execute(fresh_ddl)
        await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", name)
    return did_work
