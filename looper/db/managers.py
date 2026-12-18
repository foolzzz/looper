"""The ``managers`` table (definitions), ``manager_task_templates`` and ``chat_threads`` (who owns a chat thread).

A Manager is the default one (``manager``) or a scenario Manager (``manager-<key>``). A scenario Manager is only
ever soft-deleted (``deleted_at``): its row stays so its chat threads keep their owner and its id is never reused.
Nothing here validates; ``looper.agents.manager_defs`` does. Soft delete only updates the row, so the foreign keys
of ``tasks`` and ``manager_task_templates`` never fire: creating a task or writing a template locks the Manager's
row (``lock_for_task``, ``put_template``) and the delete locks it too, so whichever transaction locks first wins.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, Literal

import asyncpg

from . import api_sessions
from .chat import claim_thread, thread_owner  # noqa: F401 (the thread ownership helpers live with the chat)
from .connection import get_pool

DEFAULT_MANAGER_ID = "manager"

# The columns update_manager and insert_manager write.
_FIELDS = ("name", "description", "system_prompt", "profile_id", "tools", "task_scope", "task_policy", "enabled",
           "idle_timeout_seconds", "scope_project_ids", "session_routing", "routing_aliases", "routing_hint",
           "routing_mode", "access_scope", "default_scope_id", "routing_priority")
_TEMPLATE_FIELDS = ("name", "description", "project_id", "work_dir", "workspace_mode", "requirement",
                    "planner_instructions", "planner_profile_id", "worker_profile_id", "reviewer_profile_id",
                    "role_templates", "inputs")

_SELECT = ("SELECT m.*, p.name AS profile_name FROM managers m "
           "LEFT JOIN agent_profiles p ON p.id = m.profile_id ")


def _manager(row: Mapping[str, Any]) -> dict[str, Any]:
    return dict(row)


def _template(row: Mapping[str, Any]) -> dict[str, Any]:
    template = dict(row)
    inputs = template.get("inputs")
    template["inputs"] = json.loads(inputs) if isinstance(inputs, str) else list(inputs or [])
    template["role_templates"] = list(template.get("role_templates") or [])
    return template


def _scope_values(values: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(values)
    if "scope_project_ids" in result:
        result["scope_project_ids"] = sorted(set(result["scope_project_ids"]))
    return result


async def lock_scope_projects(ids: Sequence[str], *, conn: asyncpg.Connection) -> set[str]:
    """Lock scope projects before any Manager row, excluding a concurrent project deletion."""
    return {row["id"] for row in await conn.fetch(
        "SELECT id FROM projects WHERE id = ANY($1::text[]) FOR KEY SHARE", ids)}


async def managers_scoped_to(project_id: str, *,
                             pool: asyncpg.Pool | asyncpg.Connection | None = None) -> list[dict[str, Any]]:
    pool = pool or get_pool()
    return [dict(row) for row in await pool.fetch(
        "SELECT id, name FROM managers WHERE deleted_at IS NULL AND $1 = ANY(scope_project_ids) "
        "ORDER BY lower(name), id", project_id)]


async def list_managers(*, include_deleted: bool = False,
                        pool: asyncpg.Pool | asyncpg.Connection | None = None) -> list[dict[str, Any]]:
    """Every Manager not deleted (with ``include_deleted``, the deleted ones too), the default first, then by
    name; each with its ``profile_name``."""
    pool = pool or get_pool()
    rows = await pool.fetch(f"{_SELECT} WHERE ($1::boolean OR m.deleted_at IS NULL) ORDER BY (m.id <> 'manager'), lower(m.name), m.id",
                           include_deleted)
    return [_manager(row) for row in rows]


async def get_manager(manager_id: str, *, include_deleted: bool = False,
                      pool: asyncpg.Pool | asyncpg.Connection | None = None) -> dict[str, Any] | None:
    """Manager ``manager_id``; a deleted one only with ``include_deleted``."""
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"{_SELECT} WHERE m.id = $1 AND ($2::boolean OR m.deleted_at IS NULL)", manager_id, include_deleted)
    return _manager(row) if row else None


async def key_used(manager_id: str, *, pool: asyncpg.Pool | asyncpg.Connection | None = None) -> bool:
    """Whether a row has this id, deleted or not (an id is never reused)."""
    pool = pool or get_pool()
    return bool(await pool.fetchval("SELECT EXISTS (SELECT 1 FROM managers WHERE id = $1)", manager_id))


async def insert_manager(values: Mapping[str, Any], *, conn: asyncpg.Connection) -> dict[str, Any]:
    """Insert a Manager: ``id`` and the ``_FIELDS`` given (the rest take the column defaults)."""
    values = _scope_values(values)
    columns = ["id"] + [name for name in _FIELDS if name in values]
    placeholders = ", ".join(f"${i}" for i in range(1, len(columns) + 1))
    await conn.execute(f"INSERT INTO managers ({', '.join(columns)}) VALUES ({placeholders})",
                       *(values[name] for name in columns))
    row = await get_manager(values["id"], pool=conn)
    assert row is not None
    from ..agents import config_revision
    config_revision.bump("db.managers.insert")
    return row


async def update_manager(manager_id: str, values: Mapping[str, Any], *,
                         conn: asyncpg.Connection, only_if_changed: bool = False) -> dict[str, Any] | None:
    """Set the keys given in ``values`` on a Manager not deleted and bump its ``revision``; None when there is
    none. ``only_if_changed`` locks and leaves identical configuration, including its revision, alone."""
    values = _scope_values(values)
    names = [name for name in _FIELDS if name in values]
    if only_if_changed:
        current = await lock_for_update(manager_id, conn=conn)
        if current is None or current["deleted_at"] is not None:
            return None
        if all(current[name] == values[name] for name in names):
            return await get_manager(manager_id, pool=conn)
    sets = [f"{name} = ${i}" for i, name in enumerate(names, 2)]
    sets += ["updated_at = now()", "revision = revision + 1"]
    updated = await conn.fetchval(
        f"UPDATE managers SET {', '.join(sets)} WHERE id = $1 AND deleted_at IS NULL RETURNING id",
        manager_id, *(values[name] for name in names))
    if updated:
        from ..agents import config_revision
        config_revision.bump(f"db.managers.update:{manager_id}")
    return await get_manager(manager_id, pool=conn) if updated else None


async def lock_managers(conn: asyncpg.Connection) -> None:
    """The one lock every create and every ``enabled: true`` update takes before counting the enabled Managers.
    ``FOR NO KEY UPDATE`` serializes them against each other, not against task creation's ``FOR KEY SHARE`` on
    the default row."""
    await conn.execute("SELECT 1 FROM managers WHERE id = 'manager' FOR NO KEY UPDATE")


async def lock_for_update(manager_id: str, *, conn: asyncpg.Connection) -> dict[str, Any] | None:
    """Manager ``manager_id`` (deleted ones too) locked ``FOR UPDATE``; None when there is none."""
    row = await conn.fetchrow("SELECT * FROM managers WHERE id = $1 FOR UPDATE", manager_id)
    return _manager(row) if row else None


async def lock_for_task(manager_id: str, *, conn: asyncpg.Connection) -> bool:
    """Lock the row ``FOR KEY SHARE`` (it conflicts with ``delete_manager``, not with ``lock_managers``): whether
    the Manager exists, is enabled and is not deleted. First thing in the transaction that inserts a task."""
    return bool(await conn.fetchval(
        "SELECT enabled AND deleted_at IS NULL FROM managers WHERE id = $1 FOR KEY SHARE", manager_id))


async def lock_installs(manager_id: str, *, conn: asyncpg.Connection) -> None:
    """Serialize installs with the entire delete, including its drain, without blocking task writes."""
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('manager_installs:' || $1, 0))", manager_id)


async def delete_manager(
    manager_id: str,
    *,
    before_delete: Callable[[], Awaitable[None]] | None = None,
    reassign_dependents: bool = False,
) -> Literal[
    "deleted",
    "missing",
    "has_tasks",
    "has_schedules",
    "has_bots",
    "has_bindings",
    "still_enabled",
    "has_active_tasks",
]:
    """Soft-delete a scenario Manager in one transaction that holds its row lock: ``"has_tasks"`` (nothing written)
    when a task belongs to it, ``"has_schedules"`` when a schedule does, ``"has_bots"`` when a channel bot does,
    ``"has_bindings"`` when a chat is explicitly bound to it; ``"missing"`` for the default Manager, an unknown
    or a deleted one. When ``reassign_dependents`` is True, the Manager must already be disabled
    (``"still_enabled"`` otherwise) and have no active tasks (``"has_active_tasks"``): its historical tasks and
    schedules (disabled, with template cleared) are reassigned to the default Manager and its chat bindings are
    removed before soft deletion (channel bots still refuse with ``"has_bots"``). Its templates and its session
    (including API history) go, its profile is let go; its chat threads and messages stay. ``before_delete``
    drains the resident process only after all refusal checks. An install lock spans the transaction, including
    the drain; the row lock is taken only after the drain so a turn can finish work needing this row. The checks
    run again under the row lock before deletion, excluding new dependents; bus messages must wait for the delete
    to commit."""
    from .tasks import ACTIVE_STATUSES

    pool = get_pool()
    async with pool.acquire() as conn, conn.transaction():
        await lock_installs(manager_id, conn=conn)
        while True:
            row_lock = " FOR UPDATE" if before_delete is None else ""
            row = await conn.fetchrow(
                "SELECT deleted_at, enabled FROM managers WHERE id = $1 AND id <> 'manager'" + row_lock, manager_id)
            if row is None or row["deleted_at"] is not None:
                return "missing"
            if reassign_dependents:
                if row["enabled"]:
                    return "still_enabled"
                if await conn.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM tasks WHERE manager_id = $1 AND status = ANY($2::text[]))",
                    manager_id,
                    list(ACTIVE_STATUSES),
                ):
                    return "has_active_tasks"
                if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM channel_configs WHERE manager_id = $1)", manager_id):
                    return "has_bots"
            else:
                if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM tasks WHERE manager_id = $1)", manager_id):
                    return "has_tasks"
                if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM schedules WHERE manager_id = $1)", manager_id):
                    return "has_schedules"
                if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM channel_configs WHERE manager_id = $1)", manager_id):
                    return "has_bots"
                if await conn.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM manager_chat_bindings WHERE manager_id = $1) "
                    "OR EXISTS (SELECT 1 FROM chat_binding_managers WHERE manager_id = $1)",
                    manager_id,
                ):
                    return "has_bindings"
            if before_delete is None:
                if reassign_dependents:
                    await conn.execute("UPDATE tasks SET manager_id = 'manager' WHERE manager_id = $1", manager_id)
                    await conn.execute(
                        "UPDATE schedules SET manager_id = 'manager', template_key = NULL, "
                        "template_inputs = '{}'::jsonb, enabled = false, next_fire_at = NULL, updated_at = now() "
                        "WHERE manager_id = $1",
                        manager_id,
                    )
                    await conn.execute("DELETE FROM chat_binding_managers WHERE manager_id = $1", manager_id)
                    await conn.execute("DELETE FROM manager_chat_bindings WHERE manager_id = $1", manager_id)
                await conn.execute("DELETE FROM manager_task_templates WHERE manager_id = $1", manager_id)
                await conn.execute("DELETE FROM manager_library_installs WHERE manager_id = $1", manager_id)
                session = await conn.fetchrow(
                    "DELETE FROM agent_sessions WHERE agent_id = $1 RETURNING session_id, runtime_type", manager_id)
                if session and session["runtime_type"] == "api" and session["session_id"] is not None:
                    await api_sessions.delete(session["session_id"], pool=conn)
                await conn.execute(
                    "UPDATE managers SET deleted_at = now(), enabled = false, profile_id = NULL, updated_at = now() "
                    "WHERE id = $1", manager_id)
                return "deleted"
            await before_delete()
            before_delete = None


async def count_enabled(*, conn: asyncpg.Connection | None = None) -> int:
    pool = conn or get_pool()
    return await pool.fetchval("SELECT count(*) FROM managers WHERE enabled AND deleted_at IS NULL")


async def has_tasks(manager_id: str, *, pool: asyncpg.Pool | asyncpg.Connection | None = None) -> bool:
    """Whether a task belongs to the Manager (the API's early check; ``delete_manager`` decides)."""
    pool = pool or get_pool()
    return bool(await pool.fetchval("SELECT EXISTS (SELECT 1 FROM tasks WHERE manager_id = $1)", manager_id))


async def revision_of(manager_id: str, *,
                      pool: asyncpg.Pool | asyncpg.Connection | None = None) -> tuple[int, bool] | None:
    """``(revision, enabled and not deleted)`` of the Manager; None when there is none."""
    pool = pool or get_pool()
    row = await pool.fetchrow(
        "SELECT revision, enabled AND deleted_at IS NULL AS live FROM managers WHERE id = $1", manager_id)
    return (row["revision"], row["live"]) if row else None


async def list_templates(manager_id: str, *,
                         pool: asyncpg.Pool | asyncpg.Connection | None = None) -> list[dict[str, Any]]:
    pool = pool or get_pool()
    rows = await pool.fetch("SELECT * FROM manager_task_templates WHERE manager_id = $1 ORDER BY key", manager_id)
    return [_template(row) for row in rows]


async def get_template(manager_id: str, key: str, *,
                       pool: asyncpg.Pool | asyncpg.Connection | None = None) -> dict[str, Any] | None:
    pool = pool or get_pool()
    row = await pool.fetchrow(
        "SELECT * FROM manager_task_templates WHERE manager_id = $1 AND key = $2", manager_id, key)
    return _template(row) if row else None


async def _lock_for_template(conn: asyncpg.Connection, manager_id: str) -> bool:
    """Lock the Manager's row ``FOR NO KEY UPDATE`` (it waits for ``delete_manager`` and the other way round):
    whether the Manager exists and is not deleted."""
    row = await conn.fetchrow("SELECT deleted_at FROM managers WHERE id = $1 FOR NO KEY UPDATE", manager_id)
    return row is not None and row["deleted_at"] is None


async def _bump(conn: asyncpg.Connection, manager_id: str) -> None:
    await conn.execute("UPDATE managers SET revision = revision + 1, updated_at = now() WHERE id = $1", manager_id)


async def put_template(manager_id: str, key: str, values: Mapping[str, Any], *,
                       conn: asyncpg.Connection | None = None,
                       only_if_changed: bool = False) -> dict[str, Any] | None:
    """Create template ``key`` of the Manager or replace it with ``values`` (``_TEMPLATE_FIELDS``; the ones not
    given take their defaults) and bump the Manager's ``revision``; None, nothing written, when the Manager is
    missing or deleted. A caller's ``conn`` owns the transaction; ``only_if_changed`` keeps identical
    configuration's revision and timestamp intact."""
    if conn is None:
        async with get_pool().acquire() as connection, connection.transaction():
            return await put_template(manager_id, key, values, conn=connection, only_if_changed=only_if_changed)
    if not await _lock_for_template(conn, manager_id):
        return None
    given = {name: values[name] for name in _TEMPLATE_FIELDS if name in values}
    if only_if_changed:
        current = await get_template(manager_id, key, pool=conn)
        if current is not None and all(current[name] == value for name, value in given.items()):
            return current
    if "inputs" in given:
        given["inputs"] = json.dumps(list(given["inputs"] or []))
    if "role_templates" in given:
        given["role_templates"] = list(given["role_templates"] or [])
    columns = ["manager_id", "key", *given]
    params = [manager_id, key, *given.values()]
    placeholders = [f"${i}" + ("::jsonb" if name == "inputs" else "") for i, name in enumerate(columns, 1)]
    updates = [f"{name} = EXCLUDED.{name}" for name in given] + ["updated_at = now()"]
    await conn.execute(
        f"INSERT INTO manager_task_templates ({', '.join(columns)}) VALUES ({', '.join(placeholders)}) "
        f"ON CONFLICT (manager_id, key) DO UPDATE SET {', '.join(updates)}", *params)
    await _bump(conn, manager_id)
    return await get_template(manager_id, key, pool=conn)


async def template_schedule(manager_id: str, key: str) -> str | None:
    return await get_pool().fetchval(
        "SELECT name FROM schedules WHERE manager_id = $1 AND template_key = $2 ORDER BY id LIMIT 1",
        manager_id, key)


async def delete_template(manager_id: str, key: str) -> Literal["deleted", "missing", "no_manager"]:
    """Delete template ``key`` of the Manager and bump its ``revision``; ``"no_manager"`` when the Manager is
    missing or deleted, ``"missing"`` (nothing written) when it has no such template."""
    async with get_pool().acquire() as conn, conn.transaction():
        if not await _lock_for_template(conn, manager_id):
            return "no_manager"
        if await conn.execute("DELETE FROM manager_task_templates WHERE manager_id = $1 AND key = $2",
                              manager_id, key) != "DELETE 1":
            return "missing"
        await _bump(conn, manager_id)
        return "deleted"


async def template_profile_roles(profile_id: str, *, pool: asyncpg.Pool | asyncpg.Connection | None = None) -> set[str]:
    """The roles ``profile_id`` is selected for by a Manager not deleted: ``manager`` when it is a definition's
    profile, ``planner`` / ``worker`` / ``reviewer`` for the template columns that name it."""
    pool = pool or get_pool()
    roles: set[str] = set()
    if await pool.fetchval("SELECT EXISTS (SELECT 1 FROM managers WHERE deleted_at IS NULL AND profile_id = $1)",
                           profile_id):
        roles.add("manager")
    row = await pool.fetchrow(
        "SELECT coalesce(bool_or(t.planner_profile_id = $1), false) AS planner, "
        "coalesce(bool_or(t.worker_profile_id = $1), false) AS worker, "
        "coalesce(bool_or(t.reviewer_profile_id = $1), false) AS reviewer "
        "FROM manager_task_templates t JOIN managers m ON m.id = t.manager_id "
        "WHERE m.deleted_at IS NULL AND $1 IN (t.planner_profile_id, t.worker_profile_id, t.reviewer_profile_id)",
        profile_id)
    roles.update(role for role in ("planner", "worker", "reviewer") if row and row[role])
    return roles


async def template_using_project(project_id: str, *,
                                 pool: asyncpg.Pool | asyncpg.Connection | None = None) -> tuple[str, str] | None:
    """``(template name, Manager name)`` of a template that names the project; None when none does."""
    pool = pool or get_pool()
    row = await pool.fetchrow(
        "SELECT t.name AS template, m.name AS manager FROM manager_task_templates t "
        "JOIN managers m ON m.id = t.manager_id WHERE t.project_id = $1 ORDER BY m.id, t.key LIMIT 1", project_id)
    return (row["template"], row["manager"]) if row else None
