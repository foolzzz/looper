"""The ``system_settings`` table: one text value per key.

Code owns each key's meaning, type and validation (such as the catalog's
last import report, ``looper.agents.catalog``); a key without a row has its
built-in default. Agent settings live in ``agent_setting_layers``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence

import asyncpg

from .connection import get_pool


async def get_settings(keys: Sequence[str], *, pool: asyncpg.Pool | None = None) -> dict[str, str]:
    """The stored values of ``keys``; a key without a row is absent."""
    pool = pool or get_pool()
    rows = await pool.fetch("SELECT key, value FROM system_settings WHERE key = ANY($1::text[])", list(keys))
    return {row["key"]: row["value"] for row in rows}


async def put_settings(values: Mapping[str, str | None], *, pool: asyncpg.Pool | None = None) -> None:
    """Store each value, in one transaction; None removes the key's row (its built-in default applies)."""
    pool = pool or get_pool()
    async with pool.acquire() as conn, conn.transaction():
        if set(values) & {"intents.rules.enabled", "intents.enabled", "delivery.enabled", "user.timezone"}:
            from .intent_rules import lock_admission
            await lock_admission(conn)
        for key, value in values.items():
            if value is None:
                await conn.execute("DELETE FROM system_settings WHERE key = $1", key)
            else:
                await conn.execute(
                    "INSERT INTO system_settings (key, value) VALUES ($1, $2) "
                    "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
                    key, value,
                )
    from ..agents import config_revision
    config_revision.bump("db.system_settings.put")


async def update_setting(
    key: str,
    updater: Callable[[str | None], str | None],
    *,
    pool: asyncpg.Pool | None = None,
) -> str | None:
    """Atomically read-modify-write one ``system_settings`` key inside a single transaction."""
    pool = pool or get_pool()
    async with pool.acquire() as conn, conn.transaction():
        current = await conn.fetchval(
            "SELECT value FROM system_settings WHERE key = $1 FOR UPDATE",
            key,
        )
        next_value = updater(current)
        if next_value is None:
            await conn.execute("DELETE FROM system_settings WHERE key = $1", key)
        else:
            await conn.execute(
                "INSERT INTO system_settings (key, value) VALUES ($1, $2) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
                key, next_value,
            )
        from ..agents import config_revision
        config_revision.bump(f"db.system_settings.update:{key}")
        return next_value


async def claim(key: str, value: str, *, pool: asyncpg.Pool | None = None) -> bool:
    """Set ``key`` to ``value`` unless it has that value already: True when this call set it (so of several callers,
    in any process, only one gets True for a value)."""
    pool = pool or get_pool()
    return await pool.fetchval(
        "INSERT INTO system_settings (key, value) VALUES ($1, $2) "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now() "
        "WHERE system_settings.value <> EXCLUDED.value RETURNING true", key, value) is True


async def claim_lease(key: str, owner: str, *, expired_pattern: str, seconds: int) -> bool:
    """Insert an absent lease or replace an expired one for the same operation."""
    return await get_pool().fetchval("""
        INSERT INTO system_settings (key, value) VALUES ($1, $2)
        ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()
        WHERE system_settings.value LIKE $3
          AND system_settings.updated_at <= now() - make_interval(secs => $4)
        RETURNING true
        """, key, owner, expired_pattern, seconds) is True


async def finish_lease(key: str, owner: str, *, receipt: str | None) -> bool:
    """Only the current owner can record a receipt or release its lease."""
    pool = get_pool()
    if receipt is None:
        return await pool.execute("DELETE FROM system_settings WHERE key=$1 AND value=$2", key, owner) == "DELETE 1"
    return await pool.execute(
        "UPDATE system_settings SET value=$3, updated_at=now() WHERE key=$1 AND value=$2",
        key, owner, receipt) == "UPDATE 1"
