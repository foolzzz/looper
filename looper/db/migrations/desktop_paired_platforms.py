"""Allow desktop platforms ('macos', 'windows', 'linux') in ``mobile_devices.platform``.

Keeps existing paired iOS/Android rows intact while relaxing the ``platform``
CHECK constraint so ``Looper Desktop`` clients paired via ``looper://pair``
record their actual OS platform in Settings -> Paired Devices.
"""

from __future__ import annotations

import asyncpg

name = "desktop_paired_platforms"
order = pending_order = 2670

_EXPECTED_PLATFORMS = ("ios", "android", "macos", "windows", "linux")

_ALTER_CONSTRAINT_SQL = """\
DO $$
DECLARE
    rec RECORD;
BEGIN
    IF to_regclass('mobile_devices') IS NULL THEN
        RETURN;
    END IF;
    FOR rec IN
        SELECT conname
        FROM pg_constraint
        WHERE conrelid = 'mobile_devices'::regclass
          AND contype = 'c'
          AND pg_get_constraintdef(oid) LIKE '%platform%'
    LOOP
        EXECUTE format('ALTER TABLE mobile_devices DROP CONSTRAINT IF EXISTS %I', rec.conname);
    END LOOP;
    ALTER TABLE mobile_devices
        ADD CONSTRAINT mobile_devices_platform_check
        CHECK (platform IN ('ios', 'android', 'macos', 'windows', 'linux'));
END $$;
"""

fresh_ddl = _ALTER_CONSTRAINT_SQL


async def _needs_constraint_update(conn: asyncpg.Connection) -> bool:
    if not bool(await conn.fetchval("SELECT to_regclass('mobile_devices') IS NOT NULL")):
        return False
    defs = await conn.fetch(
        """
        SELECT pg_get_constraintdef(oid) AS definition
        FROM pg_constraint
        WHERE conrelid = 'mobile_devices'::regclass
          AND contype = 'c'
          AND pg_get_constraintdef(oid) LIKE '%platform%'
        """
    )
    if not defs:
        return True
    for row in defs:
        definition = str(row["definition"] or "")
        if not all(f"'{platform}'" in definition for platform in _EXPECTED_PLATFORMS):
            return True
    return False


async def pending(conn: asyncpg.Connection) -> bool:
    if await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name
    ):
        return await _needs_constraint_update(conn)
    return await _needs_constraint_update(conn)


async def apply(conn: asyncpg.Connection, *, sql: str, state: str) -> bool:
    if not await pending(conn):
        return False
    await conn.execute(_ALTER_CONSTRAINT_SQL)
    await conn.execute(
        "INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING",
        name,
    )
    return True
