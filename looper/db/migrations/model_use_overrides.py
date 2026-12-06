"""Sparse per-use Agent Profile overrides for independently configurable following uses.

Empty by default: with no rows, every following use inherits its target exactly as before.
Foreign key ``ON DELETE RESTRICT`` prevents deleting an Agent Profile that a use still selects,
even under concurrent delete/set races. No destructive downgrade migration is provided: rolling
back keeps the table intact (clear overrides first if desired).
"""

name = "model_use_overrides"
order = pending_order = 2450
fresh_ddl = """
CREATE TABLE IF NOT EXISTS model_use_overrides (
    use_id     TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL REFERENCES agent_profiles(id) ON DELETE RESTRICT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


async def pending(conn):
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name):
        return False
    return not await conn.fetchval("SELECT to_regclass('model_use_overrides') IS NOT NULL")


async def apply(conn, *, sql, state) -> bool:
    did_work = False
    if await pending(conn):
        did_work = True
        await conn.execute(fresh_ddl)
        await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1)", name)
    return did_work
