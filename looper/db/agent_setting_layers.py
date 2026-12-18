"""The ``agent_setting_layers`` table: one row of agent settings per layer and place; and a task's profiles.

A layer is ``system``, ``role`` (with a role), ``project`` (with a project)
or ``role_project`` (with both). A schedule may choose the processor's profile (``schedule_profile_overrides``), over
those four. A NULL field is not set at its layer;
``env`` is a JSON list of ``{"key", "value"}`` (a null value unsets a key);
``profile_id`` is the Agent Profile its roles run (its model and effort with it); ``max_concurrency`` (the Workers'
or the Reviewers' role layer only) how many of them run at once in a task that sets none. A task may choose
the profile of some of its roles (``task_profile_overrides``) and how many of its Workers or Reviewers run at once
(``task_concurrency_limits``) and append or replace (``task_system_prompt_modes``): together, its task layer. Its Planner may choose the profile of its Workers or
Reviewers, for the rest of the task or for one step (``task_planner_profiles``), under the task layer; a choice
counts only while its profile is allowed by the task's project (on its list, ``project_allowed_profiles``, or any
while the list is empty); so does the
profile of a role its Planner defined (``task_roles``), for a run of that role. The system layer alone may hold
``boundaries``. Code owns the fields' types, validation and resolution (``looper.agents.agent_settings``); this module
only stores rows.
"""

from __future__ import annotations

import json
from contextlib import nullcontext
from collections.abc import Mapping
from collections.abc import Collection
from typing import Any

import asyncpg

from .profile_registry import PROFILE_JOIN, PROFILE_JSON
from .connection import get_pool
from .projects import profile_allowed_sql
from .workflows import role_profile_allowed_sql

FIELDS = ("harness_prompt", "profile_id", "env", "run_budget_usd", "max_concurrency", "boundaries",
          "system_prompt_mode")

# A task's Planner's choices that count: those whose profile its project allows now.
_PLANNER_CHOICES = (
    "FROM task_planner_profiles c JOIN tasks k ON k.id = c.task_id "
)
_CHOICE_ALLOWED = profile_allowed_sql("k.project_id", "c.profile_id")


def _row(row: asyncpg.Record) -> dict[str, Any]:
    data = dict(row)
    for key in ("env", "profile"):
        if isinstance(data.get(key), str):
            data[key] = json.loads(data[key])
    if data.get("profile_chosen_by") is None:
        data.pop("profile_chosen_by", None)
    return data


async def list_layers(
    project_id: str | None = None, *, task_id: str | None = None, step_id: str | None = None,
    task_role: tuple[str, int] | None = None, manager_id: str | None = None,
    with_session: bool = True, schedule_id: str | None = None, operator_thread: str | None = None,
    pool: asyncpg.Pool | None = None,
) -> list[dict[str, Any]]:
    """Every row outside projects (system and role layers), and ``project_id``'s rows when given, each with its
    ``profile`` (``profile_registry.PROFILE_JSON``, or None); with ``task_id``, also a ``task`` row per role the task
    chose a profile or a concurrency limit for, and a ``planner_task`` row per role its Planner chose a profile for
    the rest of the task (one its project allows); with ``step_id`` too, a ``planner_step`` row per role its
    Planner chose one for that step; with ``task_role`` too (a role's key and version), a ``task_role`` row for the
    role's kind when that version's profile is allowed by its project or its workflow snapshot; with ``manager_id``, a
    ``session`` row for that Manager when the user chose a profile for its current session (unless ``with_session``
    is False; with ``operator_thread``, the profile chosen in that operator session's registry row instead of the
    Manager's saved session) and, for a Manager other than ``manager``, a ``manager`` row when its definition has a profile; with
    ``schedule_id``, a ``schedule`` row for the processor when that schedule chose its profile."""
    pool = pool or get_pool()
    rows = await pool.fetch(
        f"SELECT l.scope, l.role, l.project_id, l.harness_prompt, l.profile_id, l.env, l.run_budget_usd, "
        f"l.max_concurrency, l.boundaries, l.system_prompt_mode, l.profile_chosen_by, "
        f"(SELECT {PROFILE_JSON} FROM {PROFILE_JOIN} WHERE a.id = l.profile_id) AS profile "
        "FROM agent_setting_layers l WHERE l.project_id IS NULL OR l.project_id = $1 "
        "ORDER BY array_position(ARRAY['system', 'role', 'project', 'role_project'], l.scope), "
        "l.project_id NULLS FIRST, array_position(ARRAY['manager', 'planner', 'worker', 'reviewer', 'processor', "
        "'advisor', 'advice_check', 'leads_check', 'outbound_check', 'memory_draft', 'memory_retro', 'chat_router'], l.role)",
        project_id,
    )
    layers = [_row(r) for r in rows]
    if schedule_id is not None:
        chosen_schedule = await pool.fetch(
            f"SELECT 'schedule' AS scope, o.role, o.profile_id, o.profile_chosen_by, "
            f"(SELECT {PROFILE_JSON} FROM {PROFILE_JOIN} WHERE a.id = o.profile_id) AS profile "
            "FROM schedule_profile_overrides o WHERE o.schedule_id = $1 AND o.role = 'processor'", schedule_id)
        layers += [_row(r) for r in chosen_schedule]
    if manager_id is not None and manager_id != "manager":
        defined = await pool.fetch(
            f"SELECT 'manager' AS scope, 'manager' AS role, md.profile_id, "
            f"(SELECT {PROFILE_JSON} FROM {PROFILE_JOIN} WHERE a.id = md.profile_id) AS profile "
            "FROM managers md WHERE md.id = $1 AND md.profile_id IS NOT NULL", manager_id)
        layers += [_row(r) for r in defined]
    if manager_id is not None and operator_thread is not None:
        chosen_operator = await pool.fetch(
            f"SELECT 'session' AS scope, 'manager' AS role, s.selected_profile_id AS profile_id, 'operator' AS profile_chosen_by, "
            f"(SELECT {PROFILE_JSON} FROM {PROFILE_JOIN} WHERE a.id = s.selected_profile_id) AS profile "
            "FROM operator_sessions s WHERE s.manager_id = $1 AND s.thread_id = $2 "
            "AND s.selected_profile_id IS NOT NULL", manager_id, operator_thread)
        layers += [_row(r) for r in chosen_operator]
    elif manager_id is not None and with_session:
        chosen_session = await pool.fetch(
            f"SELECT 'session' AS scope, 'manager' AS role, s.selected_profile_id AS profile_id, "
            f"CASE WHEN s.selected_profile_by_operator THEN 'operator' ELSE 'user' END AS profile_chosen_by, "
            f"(SELECT {PROFILE_JSON} FROM {PROFILE_JOIN} WHERE a.id = s.selected_profile_id) AS profile "
            "FROM agent_sessions s WHERE s.agent_id = $1 AND s.selected_profile_id IS NOT NULL", manager_id)
        layers += [_row(r) for r in chosen_session]
    if task_id:
        overrides = await pool.fetch(
            f"SELECT COALESCE(t.role, c.role) AS role, t.profile_id, t.profile_chosen_by, (SELECT {PROFILE_JSON} FROM {PROFILE_JOIN} "
            "WHERE a.id = t.profile_id) AS profile, c.max_concurrency "
            "FROM (SELECT * FROM task_profile_overrides WHERE task_id = $1) t "
            "FULL JOIN (SELECT * FROM task_concurrency_limits WHERE task_id = $1) c ON c.role = t.role "
            "ORDER BY COALESCE(t.role, c.role)", task_id,
        )
        task_rows = {r["role"]: {"scope": "task", "task_id": task_id, **_row(r)} for r in overrides}
        for r in await pool.fetch("SELECT role, system_prompt_mode FROM task_system_prompt_modes "
                                  "WHERE task_id = $1 ORDER BY role",
                                  task_id):
            task_rows.setdefault(r["role"], {"scope": "task", "task_id": task_id, "role": r["role"]})[
                "system_prompt_mode"] = r["system_prompt_mode"]
        layers += list(task_rows.values())
        chosen = await pool.fetch(
            f"SELECT CASE WHEN c.step_id IS NULL THEN 'planner_task' ELSE 'planner_step' END AS scope, c.role, "
            f"c.profile_id, (SELECT {PROFILE_JSON} FROM {PROFILE_JOIN} WHERE a.id = c.profile_id) AS profile "
            f"{_PLANNER_CHOICES} WHERE c.task_id = $1 AND (c.step_id IS NULL OR c.step_id = $2) "
            f"AND {_CHOICE_ALLOWED} ORDER BY c.step_id IS NOT NULL, c.step_id, c.role",
            task_id, step_id,
        )
        layers += [{"task_id": task_id, **_row(r)} for r in chosen]
        if task_role is not None:
            role = await pool.fetch(
                f"SELECT 'task_role' AS scope, CASE tr.kind WHEN 'work' THEN 'worker' ELSE 'reviewer' END AS role, "
                f"tr.profile_id, CASE tr.via WHEN 'planner' THEN 'role' "
                f"ELSE 'operator' END AS profile_chosen_by, (SELECT {PROFILE_JSON} FROM {PROFILE_JOIN} WHERE a.id = tr.profile_id) AS profile "
                "FROM task_roles tr JOIN tasks k ON k.id = tr.task_id "
                "WHERE tr.task_id = $1 AND tr.role_key = $2 AND tr.version = $3 "
                f"AND ({role_profile_allowed_sql('k', 'tr')} OR {profile_allowed_sql('k.project_id', 'tr.profile_id')})",
                task_id, task_role[0], task_role[1],
            )
            layers += [{"task_id": task_id, **_row(r)} for r in role]
    return layers


class EnvChanged(Exception):
    """The layer's environment is not the one the write expected: nothing was written."""


async def put_layer(
    scope: str,
    role: str | None,
    project_id: str | None,
    values: Mapping[str, Any],
    *,
    expected_env: Mapping[str, str | None] | None = None,
    profile_chosen_by: str | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> None:
    """Set the fields in ``values`` on one layer (``None`` unsets a field; ``env`` replaces the list).

    A row left with nothing set is removed. With ``expected_env`` (``{key: value}``), writes only while the layer's
    environment is that one, compared in the write's transaction with the row locked, and raises ``EnvChanged``
    otherwise. Raises ``asyncpg.ForeignKeyViolationError`` for an unknown project or Agent Profile.
    """
    unknown = sorted(set(values) - set(FIELDS))
    if unknown:
        raise ValueError(f"not an agent setting: {unknown[0]}")
    if not values:
        return
    pool = pool or get_pool()
    stored = {k: (json.dumps(list(v or []), ensure_ascii=False) if k == "env" else v) for k, v in values.items()}
    if "profile_id" in stored:
        stored["profile_chosen_by"] = profile_chosen_by if stored["profile_id"] else None
    columns = list(stored)
    params = [scope, role, project_id, *stored.values()]
    placeholders = [f"${i}" + ("::jsonb" if c == "env" else "") for i, c in enumerate(columns, start=4)]
    assignments = ", ".join(f"{c} = EXCLUDED.{c}" for c in columns)
    async with (pool.acquire() if isinstance(pool, asyncpg.Pool) else nullcontext(pool)) as conn, conn.transaction():
        if expected_env is not None:
            # Insert an empty row or take the existing one's lock, whichever it is: a change in flight is waited
            # for, and its environment is what comes back. The rollback of a refusal removes an inserted row.
            current = await conn.fetchval(
                "INSERT INTO agent_setting_layers (scope, role, project_id) VALUES ($1, $2, $3) "
                "ON CONFLICT (scope, (COALESCE(role, '')), (COALESCE(project_id, ''))) "
                "DO UPDATE SET updated_at = agent_setting_layers.updated_at RETURNING env",
                scope, role, project_id,
            )
            entries = json.loads(current) if isinstance(current, str) else current
            if {entry["key"]: entry.get("value") for entry in entries} != dict(expected_env):
                raise EnvChanged
        await conn.execute(
            f"INSERT INTO agent_setting_layers (scope, role, project_id, {', '.join(columns)}) "
            f"VALUES ($1, $2, $3, {', '.join(placeholders)}) "
            "ON CONFLICT (scope, (COALESCE(role, '')), (COALESCE(project_id, ''))) "
            f"DO UPDATE SET {assignments}, updated_at = now()",
            *params,
        )
        await conn.execute(
            "DELETE FROM agent_setting_layers WHERE scope = $1 AND role IS NOT DISTINCT FROM $2 "
            "AND project_id IS NOT DISTINCT FROM $3 AND harness_prompt IS NULL AND profile_id IS NULL "
            "AND env = '[]'::jsonb AND run_budget_usd IS NULL AND max_concurrency IS NULL AND boundaries IS NULL AND system_prompt_mode IS NULL",
            scope, role, project_id,
        )
    from ..agents import config_revision
    config_revision.bump(f"db.agent_setting_layers.put:{scope}")


async def set_profile_overrides(conn: asyncpg.Connection, task_id: str, profiles: Mapping[str, str], *,
                                chosen_by_role: Collection[str] = ()) -> None:
    """Give task ``task_id`` the Agent Profile of each role in ``profiles`` (role -> profile id)."""
    await conn.executemany(
        "INSERT INTO task_profile_overrides (task_id, role, profile_id, profile_chosen_by) VALUES ($1, $2, $3, $4)",
        [(task_id, role, profile_id, "role" if role in chosen_by_role else None) for role, profile_id in profiles.items()],
    )


async def set_task_limits(conn: asyncpg.Connection, task_id: str, limits: Mapping[str, int]) -> None:
    """Give task ``task_id`` its concurrency limit of each role in ``limits`` (role -> limit)."""
    await conn.executemany(
        "INSERT INTO task_concurrency_limits (task_id, role, max_concurrency) VALUES ($1, $2, $3)",
        [(task_id, role, limit) for role, limit in limits.items()],
    )


async def set_task_layer(task_id: str, *, profiles: Mapping[str, str | None] | None = None,
                         limits: Mapping[str, int | None] | None = None,
                         modes: Mapping[str, str | None] | None = None,
                         profiles_chosen_by_role: bool = False,
                         pool: asyncpg.Pool | asyncpg.Connection | None = None) -> None:
    """Change task ``task_id``'s own choices, in one transaction: its Agent Profile of each role in ``profiles``
    (role -> profile id) and its concurrency limit of each role in ``limits`` (role -> limit) and its system prompt mode of each role in ``modes`` (role -> append or replace); None drops the task's
    choice of that role. Raises ``asyncpg.ForeignKeyViolationError`` for an unknown task or profile."""
    pool = pool or get_pool()
    async with (pool.acquire() if isinstance(pool, asyncpg.Pool) else nullcontext(pool)) as conn, conn.transaction():
        for table, column, values in (("task_profile_overrides", "profile_id", profiles or {}),
                                      ("task_concurrency_limits", "max_concurrency", limits or {}),
                                      ("task_system_prompt_modes", "system_prompt_mode", modes or {})):
            for role, value in values.items():
                if value is None:
                    await conn.execute(f"DELETE FROM {table} WHERE task_id = $1 AND role = $2", task_id, role)
                elif table == "task_profile_overrides":
                    await conn.execute(
                        "INSERT INTO task_profile_overrides (task_id, role, profile_id, profile_chosen_by) "
                        "VALUES ($1, $2, $3, $4) ON CONFLICT (task_id, role) DO UPDATE SET "
                        "profile_id = EXCLUDED.profile_id, profile_chosen_by = EXCLUDED.profile_chosen_by",
                        task_id, role, value, "role" if profiles_chosen_by_role else None)
                else:
                    await conn.execute(
                        f"INSERT INTO {table} (task_id, role, {column}) VALUES ($1, $2, $3) "
                        f"ON CONFLICT (task_id, role) DO UPDATE SET {column} = EXCLUDED.{column}",
                        task_id, role, value)


async def task_concurrency(task_ids: list[str], *, pool: asyncpg.Pool | None = None) -> dict[str, dict[str, int]]:
    """The concurrency limits each of ``task_ids`` set of its own, by role; a task without one is left out."""
    pool = pool or get_pool()
    rows = await pool.fetch("SELECT task_id, role, max_concurrency FROM task_concurrency_limits "
                            "WHERE task_id = ANY($1::text[]) ORDER BY task_id, role", task_ids)
    limits: dict[str, dict[str, int]] = {}
    for row in rows:
        limits.setdefault(row["task_id"], {})[row["role"]] = row["max_concurrency"]
    return limits


async def profile_overrides(task_id: str, *, pool: asyncpg.Pool | None = None) -> dict[str, dict[str, Any]]:
    """The Agent Profiles task ``task_id`` chose, by role (``PROFILE_JSON``)."""
    pool = pool or get_pool()
    rows = await pool.fetch(
        f"SELECT t.role, (SELECT {PROFILE_JSON} FROM {PROFILE_JOIN} WHERE a.id = t.profile_id) AS profile "
        "FROM task_profile_overrides t WHERE t.task_id = $1 ORDER BY t.role", task_id,
    )
    return {r["role"]: _row(r)["profile"] for r in rows}


async def open_planner_choices(profile_id: str, statuses: list[str], *,
                               pool: asyncpg.Pool | asyncpg.Connection | None = None) -> list[dict[str, Any]]:
    """The tasks in one of ``statuses`` (not ended) whose Planner chose Agent Profile ``profile_id``, for its
    Workers and Reviewers (``task_planner_profiles``) or for a role it defined (``task_roles``), each ``{id,
    title}``, oldest first."""
    pool = pool or get_pool()
    rows = await pool.fetch(
        "SELECT DISTINCT k.id, COALESCE(NULLIF(k.title, ''), left(k.requirement, 40)) AS title, k.created_at "
        "FROM tasks k WHERE k.status = ANY($2::text[]) AND (EXISTS (SELECT 1 FROM task_planner_profiles c "
        "WHERE c.task_id = k.id AND c.profile_id = $1) OR EXISTS (SELECT 1 FROM task_roles r "
        "WHERE r.task_id = k.id AND r.profile_id = $1)) ORDER BY k.created_at, k.id", profile_id, statuses)
    return [{"id": r["id"], "title": r["title"]} for r in rows]


async def selected_roles(profile_id: str, *, pool: asyncpg.Pool | None = None) -> list[tuple[str, str | None]]:
    """Where Agent Profile ``profile_id`` is selected: (scope, role) of each layer, ('task', role) of each task's
    or task's Planner's choice and ('schedule', role) of each schedule's."""
    pool = pool or get_pool()
    rows = await pool.fetch(
        "SELECT scope, role FROM agent_setting_layers WHERE profile_id = $1 "
        "UNION SELECT 'task', role FROM task_profile_overrides WHERE profile_id = $1 "
        "UNION SELECT 'task', role FROM task_planner_profiles WHERE profile_id = $1 "
        "UNION SELECT 'schedule', role FROM schedule_profile_overrides WHERE profile_id = $1", profile_id,
    )
    return [(r["scope"], r["role"]) for r in rows]


async def planner_profiles(task_id: str, *, pool: asyncpg.Pool | None = None) -> list[dict[str, Any]]:
    """The Agent Profiles task ``task_id``'s Planner chose that its project allows, each ``{role, step_id,
    step_key, profile}`` (``step_id`` None for the rest of the task), the rest of the task first, then by step."""
    pool = pool or get_pool()
    rows = await pool.fetch(
        f"SELECT c.role, c.step_id, COALESCE(s.step_key, '') AS step_key, "
        f"(SELECT {PROFILE_JSON} FROM {PROFILE_JOIN} WHERE a.id = c.profile_id) AS profile "
        f"{_PLANNER_CHOICES} LEFT JOIN task_steps s ON s.id = c.step_id WHERE c.task_id = $1 "
        f"AND {_CHOICE_ALLOWED} ORDER BY c.step_id IS NOT NULL, s.step_index, c.role", task_id,
    )
    return [_row(r) for r in rows]


async def set_planner_profile(task_id: str, role: str, step_id: str | None, profile_id: str | None,
                              entry: Mapping[str, Any], *, pool: asyncpg.Pool | None = None) -> None:
    """Give task ``task_id``'s ``role`` the Agent Profile its Planner chose, for one step or (``step_id`` None) the
    rest of the task; ``profile_id`` None drops that choice. The journal ``entry`` (``journal.insert``) is added in
    the same transaction. Raises ``asyncpg.ForeignKeyViolationError`` for an unknown task, step or profile."""
    from . import journal

    pool = pool or get_pool()
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("DELETE FROM task_planner_profiles WHERE task_id = $1 AND role = $2 "
                           "AND step_id IS NOT DISTINCT FROM $3", task_id, role, step_id)
        if profile_id is not None:
            await conn.execute("INSERT INTO task_planner_profiles (task_id, role, step_id, profile_id) "
                               "VALUES ($1, $2, $3, $4)", task_id, role, step_id, profile_id)
        await journal.insert(conn, task_id, [entry])
