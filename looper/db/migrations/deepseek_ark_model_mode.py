"""Allow the built-in ``deepseek-ark`` model mode in ``model_mode_state.active_key``."""

from __future__ import annotations

import asyncpg

from . import OnlineStep

name = "deepseek_ark_model_mode"
order = pending_order = online_order = 2800

_TABLE = "model_mode_state"
_CONSTRAINT = "model_mode_state_active_key_check"

_DDL = """\
DO $migration$
DECLARE
    old_name text;
BEGIN
    IF to_regclass('model_mode_state') IS NULL THEN
        RETURN;
    END IF;
    SELECT c.conname
      INTO old_name
      FROM pg_constraint c
      JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)
     WHERE c.conrelid = to_regclass('model_mode_state')
       AND c.contype = 'c'
       AND a.attname = 'active_key'
       AND a.attnum > 0
       AND NOT a.attisdropped
       AND cardinality(c.conkey) = 1
     ORDER BY c.conname
     LIMIT 1;
    IF old_name IS NOT NULL THEN
        EXECUTE format('ALTER TABLE model_mode_state DROP CONSTRAINT %I', old_name);
    END IF;
    ALTER TABLE model_mode_state
        ADD CONSTRAINT model_mode_state_active_key_check
        CHECK (active_key IS NULL OR active_key IN ('claude', 'deepseek', 'deepseek-ark', 'gemini') OR active_key ~ '^mode-')
        NOT VALID;
END
$migration$;
"""

online = (
    OnlineStep(
        migration=name,
        marker="deepseek_ark_model_mode_online",
        validate=((_TABLE, _CONSTRAINT),),
    ),
)

fresh_ddl = (
    _DDL
    + f"\nALTER TABLE {_TABLE} VALIDATE CONSTRAINT {_CONSTRAINT};\n"
)


async def pending(conn: asyncpg.Connection) -> bool:
    if not await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", _TABLE):
        return False
    definition = await conn.fetchval(
        "SELECT pg_get_constraintdef(c.oid) "
        "FROM pg_constraint c "
        "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey) "
        "WHERE c.conrelid = to_regclass($1) AND c.contype = 'c' AND a.attname = 'active_key' "
        "AND a.attnum > 0 AND NOT a.attisdropped AND cardinality(c.conkey) = 1 "
        "ORDER BY c.conname LIMIT 1",
        _TABLE,
    )
    return not definition or "'deepseek-ark'" not in definition


async def apply(conn: asyncpg.Connection, *, sql: str, state: str) -> bool:
    from .. import connection as legacy

    del sql, state
    needs = await pending(conn)
    if needs:
        await conn.execute(_DDL)
    if needs or await legacy._unvalidated(conn, name):
        await conn.execute("DELETE FROM schema_migrations WHERE name = $1", online[0].marker)
        await conn.execute("INSERT INTO schema_migrations(name) VALUES ($1) ON CONFLICT DO NOTHING", name)
        return True
    return False
