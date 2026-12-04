"""The registry of an operator's named dashboard sessions (``operator_sessions``): which dashboard thread is bound to
which operator session of a Manager, and whether it is active or archived. Routing reads it; the operations that
create, rename, archive and restore rows write it."""

from __future__ import annotations

from typing import Any

import asyncpg

from .connection import get_pool

_COLUMNS = ("thread_id, manager_id, name, name_key, state, selected_profile_id, created_at, name_updated_at, "
            "archived_at")


async def get(manager_id: str, thread_id: str, *,
              pool: asyncpg.Pool | asyncpg.Connection | None = None) -> dict[str, Any] | None:
    """The row of ``thread_id`` under ``manager_id``; None when the thread is not registered. A read error is raised
    to the caller: routing never falls back to main on it."""
    pool = pool or get_pool()
    record = await pool.fetchrow(
        f"SELECT {_COLUMNS} FROM operator_sessions WHERE manager_id = $1 AND thread_id = $2", manager_id, thread_id)
    return None if record is None else dict(record)
