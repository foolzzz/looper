"""Rows that give a database the behaviour the six default-on switches had before they shipped on."""

from __future__ import annotations

import asyncio

import asyncpg

OLD_DEFAULT_KEYS = ("manager.stable_context", "manager.turn_context.enabled", "manager.research_order",
                    "manager.delivery_guard.enabled", "ledger.enabled", "manager.metrics.enabled")


async def _seed(database_url: str, keys: tuple[str, ...]) -> None:
    conn = await asyncpg.connect(database_url)
    try:
        for key in keys:
            await conn.execute("INSERT INTO system_settings (key, value) VALUES ($1, 'false') "
                               "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", key)
    finally:
        await conn.close()


def seed_explicit_off(database_url: str, keys: tuple[str, ...] = OLD_DEFAULT_KEYS) -> None:
    """Store an explicit ``false`` for the keys, before a server process starts on that database."""
    asyncio.run(_seed(database_url, keys))
