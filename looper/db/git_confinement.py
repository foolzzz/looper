"""The record of direct sessions' repositories, and the Agent Profiles' environments (``agents.git_confinement``)."""
from __future__ import annotations

import json
from typing import Any

import asyncpg

from .connection import get_pool

# Every directory registered for a project that has a record, besides the recorded ones.
_ROOTS = """
WITH sticky AS (SELECT DISTINCT project_id FROM task_manager_direct_roots),
     own AS (SELECT t.id, t.work_dir, t.workspace_dir FROM tasks t JOIN sticky USING (project_id))
SELECT work_dir AS path, device, inode FROM task_manager_direct_roots
UNION SELECT p.work_dir, NULL, NULL FROM projects p JOIN sticky s ON s.project_id = p.id
UNION SELECT work_dir, NULL, NULL FROM own
UNION SELECT workspace_dir, NULL, NULL FROM own
UNION SELECT w.repo_dir, NULL, NULL FROM task_worktrees w JOIN own ON own.id = w.task_id
UNION SELECT w.path, NULL, NULL FROM task_worktrees w JOIN own ON own.id = w.task_id
UNION SELECT w.repo_dir, NULL, NULL FROM step_workspaces w JOIN own ON own.id = w.task_id
UNION SELECT w.path, NULL, NULL FROM step_workspaces w JOIN own ON own.id = w.task_id
"""


async def record(work_dir: str, project_id: str, task_id: str, device: int | None, inode: int | None, *,
                 pool: asyncpg.Pool | None = None) -> None:
    await (pool or get_pool()).execute(
        "INSERT INTO task_manager_direct_roots (work_dir, project_id, task_id, device, inode) "
        "VALUES ($1, $2, $3, $4, $5) ON CONFLICT (work_dir, project_id) DO UPDATE SET device = EXCLUDED.device, "
        "inode = EXCLUDED.inode", work_dir, project_id, task_id, device, inode)


async def add_denied(work_dir: str, project_id: str, denied: list[str], *,
                     pool: asyncpg.Pool | None = None) -> None:
    done = await (pool or get_pool()).execute(
        "UPDATE task_manager_direct_roots SET denied = ARRAY(SELECT DISTINCT unnest(denied || $3::text[])) "
        "WHERE work_dir = $1 AND project_id = $2", work_dir, project_id, denied)
    if done != "UPDATE 1":
        raise RuntimeError("the direct session has no record to store its denied reads with")


async def records(*, pool: asyncpg.Pool | asyncpg.Connection) -> list[asyncpg.Record]:
    return await pool.fetch("SELECT work_dir, project_id, task_id FROM task_manager_direct_roots")


async def denied(*, pool: asyncpg.Pool | asyncpg.Connection | None = None) -> list[str]:
    """Every read any recorded session was denied."""
    db = pool or get_pool()
    if not await has_table("task_manager_direct_roots", db):
        return []
    rows = await db.fetch("SELECT DISTINCT unnest(denied) AS path FROM task_manager_direct_roots")
    return [row["path"] for row in rows]


async def has_table(name: str, pool: asyncpg.Pool | asyncpg.Connection) -> bool:
    return await pool.fetchval("SELECT to_regclass($1) IS NOT NULL", name)


async def roots(*, pool: asyncpg.Pool | asyncpg.Connection | None = None) -> list[tuple[str, int | None, int | None]]:
    """None on a database ``looper serve`` has not given the table yet: nothing was recorded there."""
    db = pool or get_pool()
    if not await has_table("task_manager_direct_roots", db):
        return []
    rows = await db.fetch(_ROOTS)
    return [(row["path"], row["device"], row["inode"]) for row in rows if row["path"]]


async def environments(*, pool: asyncpg.Pool | None = None) -> list[Any]:
    """The ``env`` lists of every model provider an Agent Profile runs on and of every agent settings layer."""
    rows = await (pool or get_pool()).fetch(
        "SELECT p.env FROM llm_providers p WHERE EXISTS (SELECT 1 FROM agent_profiles a JOIN llm_models m "
        "ON m.id = a.model_id WHERE m.provider_id = p.id) UNION ALL SELECT env FROM agent_setting_layers")
    return [json.loads(row["env"]) if isinstance(row["env"], str) else row["env"] for row in rows]
