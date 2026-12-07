"""Store explicitly pinned profiles for individual model uses."""

name = "model_use_profile_overrides"
order = pending_order = 2440
fresh_ddl = """
CREATE TABLE IF NOT EXISTS model_use_profile_overrides (
    use_id TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL REFERENCES agent_profiles(id) ON DELETE RESTRICT
);
"""


async def pending(conn) -> bool:
    return not await conn.fetchval("SELECT to_regclass('model_use_profile_overrides') IS NOT NULL")


async def apply(conn, *, sql, state) -> bool:
    if not await pending(conn):
        return False
    await conn.execute(fresh_ddl)
    await conn.execute("INSERT INTO schema_migrations(name) VALUES ($1) ON CONFLICT DO NOTHING", name)
    return True
