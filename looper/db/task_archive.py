"""First-class archival records for non-active tasks, stored in ``system_settings``.

Archiving a task keeps its real ``tasks.status`` (such as ``stopped``, ``draft``,
``init``, ``failed``, ``cancelled`` or ``completed``), git history, logs and
distilled lessons untouched while hiding it from active attention counts and
work-list views until unarchived.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from contextlib import nullcontext
from datetime import datetime, timezone
from typing import Any
from weakref import WeakKeyDictionary

import asyncpg

from . import tasks as db_tasks
from .connection import _connection, get_pool

KEY = "tasks.archived"

_LOCKS: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = WeakKeyDictionary()


def _lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _LOCKS[loop] = lock
    return lock


def _parse_map(raw: str | None) -> dict[str, dict[str, Any]]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for task_id, entry in parsed.items():
        if isinstance(task_id, str) and task_id and isinstance(entry, dict):
            out[task_id] = dict(entry)
    return out


async def archived_map(
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, dict[str, Any]]:
    """Return ``{task_id: {"archived_at": ISO, "status_at_archive": str}}``."""
    pool = pool or get_pool()
    raw = await pool.fetchval("SELECT value FROM system_settings WHERE key = $1", KEY)
    return _parse_map(raw)


async def archived_ids(
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> set[str]:
    """Return the set of currently archived task IDs."""
    return set((await archived_map(pool=pool)).keys())


async def archive_task(
    task_id: str,
    *,
    status: str,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any]:
    """Mark ``task_id`` as archived (idempotent: keeps existing record if already archived)."""
    target = pool or get_pool()
    async with _lock():
        async with _connection(target) as conn:
            own = not conn.is_in_transaction()
            async with conn.transaction() if own else nullcontext():
                raw = await conn.fetchval(
                    "SELECT value FROM system_settings WHERE key = $1 FOR UPDATE",
                    KEY,
                )
                mapping = _parse_map(raw)
                existing = mapping.get(task_id)
                if existing is not None:
                    return dict(existing)
                record = {
                    "archived_at": datetime.now(timezone.utc).isoformat(),
                    "status_at_archive": status,
                }
                mapping[task_id] = record
                await conn.execute(
                    "INSERT INTO system_settings (key, value) VALUES ($1, $2) "
                    "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
                    KEY,
                    json.dumps(mapping, ensure_ascii=False, sort_keys=True),
                )
                try:
                    async with conn.transaction():
                        await conn.execute(
                            "UPDATE manager_sessions "
                            "SET lifecycle_state = 'archived', archived_at = COALESCE(archived_at, now()) "
                            "WHERE legacy_task_id = $1",
                            task_id,
                        )
                except asyncpg.UndefinedColumnError:
                    pass
                return dict(record)


async def archive_tasks(
    entries: Sequence[tuple[str, str]],
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> int:
    """Mark multiple ``(task_id, status)`` pairs archived in a single transaction.

    Idempotent: existing archive records are kept untouched and excluded from the
    returned count of newly archived tasks.
    """
    deduped: list[tuple[str, str]] = []
    seen: set[str] = set()
    for task_id, status in entries:
        if not isinstance(task_id, str) or not task_id or task_id in seen:
            continue
        seen.add(task_id)
        deduped.append((task_id, str(status)))
    if not deduped:
        return 0

    target = pool or get_pool()
    async with _lock():
        async with _connection(target) as conn:
            own = not conn.is_in_transaction()
            async with conn.transaction() if own else nullcontext():
                raw = await conn.fetchval(
                    "SELECT value FROM system_settings WHERE key = $1 FOR UPDATE",
                    KEY,
                )
                mapping = _parse_map(raw)
                now_iso = datetime.now(timezone.utc).isoformat()
                newly_archived_ids: list[str] = []
                for task_id, status in deduped:
                    if task_id in mapping:
                        continue
                    mapping[task_id] = {
                        "archived_at": now_iso,
                        "status_at_archive": status,
                    }
                    newly_archived_ids.append(task_id)
                if not newly_archived_ids:
                    return 0
                await conn.execute(
                    "INSERT INTO system_settings (key, value) VALUES ($1, $2) "
                    "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
                    KEY,
                    json.dumps(mapping, ensure_ascii=False, sort_keys=True),
                )
                try:
                    async with conn.transaction():
                        await conn.execute(
                            "UPDATE manager_sessions "
                            "SET lifecycle_state = 'archived', archived_at = COALESCE(archived_at, now()) "
                            "WHERE legacy_task_id = ANY($1::text[])",
                            newly_archived_ids,
                        )
                except asyncpg.UndefinedColumnError:
                    pass
                return len(newly_archived_ids)


async def unarchive_task(
    task_id: str,
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> bool:
    """Remove ``task_id`` from the archive map; return True if it was archived."""
    target = pool or get_pool()
    async with _lock():
        async with _connection(target) as conn:
            own = not conn.is_in_transaction()
            async with conn.transaction() if own else nullcontext():
                raw = await conn.fetchval(
                    "SELECT value FROM system_settings WHERE key = $1 FOR UPDATE",
                    KEY,
                )
                mapping = _parse_map(raw)
                if task_id not in mapping:
                    return False
                mapping.pop(task_id, None)
                await conn.execute(
                    "INSERT INTO system_settings (key, value) VALUES ($1, $2) "
                    "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
                    KEY,
                    json.dumps(mapping, ensure_ascii=False, sort_keys=True),
                )
                try:
                    async with conn.transaction():
                        await conn.execute(
                            "UPDATE manager_sessions "
                            "SET lifecycle_state = 'active', archived_at = NULL "
                            "WHERE legacy_task_id = $1",
                            task_id,
                        )
                except asyncpg.UndefinedColumnError:
                    pass
                return True


async def list_archived_tasks(
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> list[dict[str, Any]]:
    """Return archived task summaries ordered by ``archived_at DESC``, skipping deleted task rows."""
    target = pool or get_pool()
    mapping = await archived_map(pool=target)
    if not mapping:
        return []
    rows = await target.fetch(
        """
        SELECT t.id, t.title, t.goal_id, t.requirement, t.project_id, p.name AS project_name, t.status
        FROM tasks t
        JOIN projects p ON p.id = t.project_id
        WHERE t.id = ANY($1::text[])
        """,
        list(mapping.keys()),
    )
    items: list[dict[str, Any]] = []
    for row in rows:
        entry = mapping.get(row["id"]) or {}
        items.append({
            "task_id": row["id"],
            "title": db_tasks.task_name(
                title=row["title"],
                goal_id=row["goal_id"],
                requirement=row["requirement"],
                task_id=row["id"],
            ),
            "project_id": row["project_id"],
            "project_name": row["project_name"],
            "status": row["status"],
            "archived_at": str(entry.get("archived_at") or ""),
        })
    items.sort(key=lambda item: (item["archived_at"], item["task_id"]), reverse=True)
    return items
