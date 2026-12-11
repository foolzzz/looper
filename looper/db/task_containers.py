"""The ``task_containers`` registry: one row per container a task owns, with its lifecycle state.

Only the container steward writes it (``looper.agents.task_containers``); everything else reads.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime
from typing import Any

import asyncpg

from .connection import get_pool

_Pool = asyncpg.Pool | asyncpg.Connection | None


async def list_for_task(task_id: str, *, pool: _Pool = None) -> list[dict[str, Any]]:
    rows = await (pool or get_pool()).fetch(
        "SELECT * FROM task_containers WHERE task_id = $1 ORDER BY container_id", task_id)
    result = []
    for row in rows:
        item = dict(row)
        if isinstance(item.get("limit_detail"), str):  # asyncpg hands JSONB back as text without a custom codec
            item["limit_detail"] = json.loads(item["limit_detail"])
        result.append(item)
    return result


async def task_ids(*, pool: _Pool = None) -> list[str]:
    """Tasks with a container that is not ``removed``."""
    rows = await (pool or get_pool()).fetch("SELECT DISTINCT task_id FROM task_containers WHERE state <> 'removed'")
    return [row["task_id"] for row in rows]


async def register(task_id: str, container_id: str, *, ownership: str, state: str, pool: _Pool = None) -> None:
    """Add a container, or move an existing row to ``state``.

    ``paused_at`` starts when the container enters pausing/paused and is kept while it stays there; ``stopped_at``
    starts when it enters stopped and is kept while it stays stopped or is removed. Writing the same state again
    never restarts a grace period."""
    await (pool or get_pool()).execute(
        "INSERT INTO task_containers (task_id, container_id, ownership, state, paused_at, stopped_at) "
        "VALUES ($1, $2, $3, $4, CASE WHEN $4 IN ('pausing', 'paused') THEN now() END, "
        "CASE WHEN $4 IN ('stopped', 'removed') THEN now() END) "
        "ON CONFLICT (task_id, container_id) DO UPDATE SET state = EXCLUDED.state, "
        "paused_at = CASE WHEN EXCLUDED.state = 'running' THEN NULL "
        "WHEN EXCLUDED.state IN ('pausing', 'paused') THEN "
        "CASE WHEN task_containers.state IN ('pausing', 'paused') THEN task_containers.paused_at ELSE now() END "
        "ELSE task_containers.paused_at END, "
        "stopped_at = CASE WHEN EXCLUDED.state IN ('stopped', 'removed') THEN "
        "CASE WHEN task_containers.state IN ('stopped', 'removed') THEN task_containers.stopped_at ELSE now() END "
        "ELSE NULL END",
        task_id, container_id, ownership, state)


async def set_limit_outcome(task_id: str, container_id: str, outcome: str, *, detail: dict[str, Any] | None = None,
                            pool: _Pool = None) -> None:
    """Record the typed cap outcome; ``detail`` (the planned cap and the usage read) is stored as JSONB and an
    outcome without detail clears a previously stored one."""
    db = pool or get_pool()
    if detail is None:
        await db.execute(
            "UPDATE task_containers SET limit_outcome = $3, limit_detail = NULL "
            "WHERE task_id = $1 AND container_id = $2",
            task_id, container_id, outcome)
        return
    await db.execute(
        "UPDATE task_containers SET limit_outcome = $3, limit_detail = $4::jsonb "
        "WHERE task_id = $1 AND container_id = $2",
        task_id, container_id, outcome, json.dumps(detail))


async def forget(task_id: str, container_ids: Sequence[str] | None = None, *, pool: _Pool = None) -> None:
    """Drop a task's rows (all of them, or the listed containers')."""
    pool = pool or get_pool()
    if container_ids is None:
        await pool.execute("DELETE FROM task_containers WHERE task_id = $1", task_id)
    else:
        await pool.execute("DELETE FROM task_containers WHERE task_id = $1 AND container_id = ANY($2::text[])",
                           task_id, list(container_ids))


def age_hours(since: datetime | None, now: datetime) -> float:
    return 0.0 if since is None else max(0.0, (now - since).total_seconds() / 3600)
