"""Store custom model modes and the selected mode key."""

name = "model_modes"
order = pending_order = 2460
fresh_ddl = """
CREATE TABLE IF NOT EXISTS model_modes (
    id TEXT PRIMARY KEY CHECK (id ~ '^mode-[0-9a-f-]{36}$'),
    name TEXT NOT NULL CHECK (length(btrim(name)) BETWEEN 1 AND 240),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS model_modes_name_lower ON model_modes (lower(btrim(name)));
CREATE TABLE IF NOT EXISTS model_mode_assignments (
    mode_id TEXT NOT NULL REFERENCES model_modes(id) ON DELETE CASCADE,
    use_id TEXT NOT NULL,
    profile_id TEXT,
    profile_name TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (mode_id, use_id),
    CHECK (profile_id IS NOT NULL OR profile_name = '')
);
CREATE TABLE IF NOT EXISTS model_mode_state (
    singleton BOOLEAN PRIMARY KEY DEFAULT true CHECK (singleton),
    active_key TEXT CHECK (active_key IS NULL OR active_key IN ('claude', 'deepseek') OR active_key ~ '^mode-')
);
"""


async def pending(conn) -> bool:
    # On a fresh schema the baseline runner has already installed fresh_ddl.
    return not await conn.fetchval(
        "SELECT to_regclass('model_modes') IS NOT NULL "
        "AND to_regclass('model_mode_assignments') IS NOT NULL "
        "AND to_regclass('model_mode_state') IS NOT NULL"
    )


async def apply(conn, *, sql, state) -> bool:
    if not await pending(conn):
        return False
    await conn.execute(fresh_ddl)
    await conn.execute("INSERT INTO schema_migrations(name) VALUES ($1) ON CONFLICT DO NOTHING", name)
    return True
