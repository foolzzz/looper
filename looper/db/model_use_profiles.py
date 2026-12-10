"""Sparse per-use Agent Profile selections."""

from .connection import get_pool


async def selected(use_id: str, *, conn=None) -> str | None:
    return await (conn or get_pool()).fetchval(
        "SELECT profile_id FROM model_use_profile_overrides WHERE use_id = $1", use_id)


async def selections(*, conn=None) -> dict[str, str]:
    rows = await (conn or get_pool()).fetch("SELECT use_id, profile_id FROM model_use_profile_overrides ORDER BY use_id")
    return {row["use_id"]: row["profile_id"] for row in rows}


async def set_profile(use_id: str, profile_id: str, *, conn=None) -> None:
    await (conn or get_pool()).execute(
        "INSERT INTO model_use_profile_overrides (use_id, profile_id) VALUES ($1, $2) "
        "ON CONFLICT (use_id) DO UPDATE SET profile_id = excluded.profile_id", use_id, profile_id)


async def clear_profile(use_id: str, *, conn=None) -> None:
    await (conn or get_pool()).execute("DELETE FROM model_use_profile_overrides WHERE use_id = $1", use_id)
