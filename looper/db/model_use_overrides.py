"""Sparse per-use Agent Profile override persistence (``model_use_overrides``)."""

from __future__ import annotations

import asyncpg

from .connection import get_pool


async def get_override(use_id: str, *, pool: asyncpg.Pool | asyncpg.Connection | None = None) -> str | None:
    """Return the explicitly pinned Agent Profile id for ``use_id``, or None while it follows its target."""
    try:
        db = pool or get_pool()
    except RuntimeError:
        return None
    return await db.fetchval("SELECT profile_id FROM model_use_overrides WHERE use_id = $1", use_id)


async def list_overrides(*, pool: asyncpg.Pool | asyncpg.Connection | None = None) -> dict[str, str]:
    """Return all stored per-use overrides as ``{use_id: profile_id}``."""
    db = pool or get_pool()
    rows = await db.fetch("SELECT use_id, profile_id FROM model_use_overrides ORDER BY use_id")
    return {row["use_id"]: row["profile_id"] for row in rows}


async def set_override(use_id: str, profile_id: str, *,
                       pool: asyncpg.Pool | asyncpg.Connection | None = None) -> None:
    """Atomically upsert ``use_id``'s override to ``profile_id``.

    Raises ``asyncpg.ForeignKeyViolationError`` if ``profile_id`` does not exist (including when deleted
    concurrently).
    """
    db = pool or get_pool()
    await db.execute(
        "INSERT INTO model_use_overrides (use_id, profile_id, updated_at) VALUES ($1, $2, now()) "
        "ON CONFLICT (use_id) DO UPDATE SET profile_id = EXCLUDED.profile_id, updated_at = now()",
        use_id, profile_id,
    )


async def clear_override(use_id: str, *, pool: asyncpg.Pool | asyncpg.Connection | None = None) -> bool:
    """Idempotently remove ``use_id``'s override so it follows its default target again."""
    db = pool or get_pool()
    return await db.execute("DELETE FROM model_use_overrides WHERE use_id = $1", use_id) == "DELETE 1"
