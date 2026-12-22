"""Project CRUD: every task belongs to one project.

A project may give its tasks a default directory (``work_dir``, ``''`` for
none) and a ``background`` its task agents get in their system prompt; ``''``
is none. Names are unique ignoring case; a taken name raises
``asyncpg.UniqueViolationError``. Its execution settings (``EXECUTION_COLUMNS``,
typed and validated by ``looper.agents.project_execution``) are NULL to inherit.
Its agent settings are layers of their own (``agent_setting_layers``). The Agent Profiles its tasks' Planners may
choose for their Workers and Reviewers are a list of their own (``project_allowed_profiles``); empty, the default,
allows every profile.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Collection, Mapping, Sequence
from types import EllipsisType
from typing import Any

import asyncpg

from .connection import _connection, get_pool
from .tasks import ACTIVE_STATUSES

# How the project's task agents run; NULL inherits (looper/agents/project_execution.py).
EXECUTION_COLUMNS = (
    "task_budget_usd", "task_budget_action", "supervise_interval_seconds", "review_policy",
    "distill_lessons", "step_workspaces", "workspace_links", "verification_paths", "max_step_retries", "planner_roles", "wait_commands",
    "role_text_max_chars", "user_gates", "gate_reminder_hours", "agent_room", "room_post_per_minute",
    "room_broadcasts_per_run", "room_message_max_chars", "room_messages_per_task", "room_ping_pong_rounds",
    "room_wait_max_seconds", "room_consult_budget_usd", "room_consult_timeout_seconds", "room_consults_per_task",
    "task_workspaces", "operator_notes", "vault", "dependency_conditions",
    "advisor", "advisor_consult_budget_usd", "advisor_budget_usd", "advisor_consults_per_task",
    "advisor_consults_per_step", "advisor_fallback_profile", "advisor_internal_domains",
    "subagents", "subagent_budget_usd", "subagent_task_budget_usd", "subagents_per_run", "subagents_per_task",
    "memory_lessons",
)


def _execution(execution: Mapping[str, Any] | None) -> dict[str, Any]:
    values = dict(execution or {})
    unknown = sorted(set(values) - set(EXECUTION_COLUMNS))
    if unknown:
        raise ValueError(f"not an execution column: {unknown[0]}")
    return values

_WITH_COUNTS = """
    SELECT p.*,
           dm.name AS default_manager_name,
           count(t.id) AS task_count,
           count(t.id) FILTER (WHERE t.status = ANY($1::text[])) AS active_count,
           (SELECT count(*) FROM schedules s WHERE s.project_id = p.id AND $2::text IS NULL) AS schedule_count
    FROM projects p
    LEFT JOIN managers dm ON dm.id = p.default_manager_id AND dm.deleted_at IS NULL
    LEFT JOIN tasks t ON t.project_id = p.id AND ($2::text IS NULL OR t.manager_id = $2)
"""


async def list_projects(*, manager_id: str | None = None, project_ids: Sequence[str] | None = None,
                        pool: asyncpg.Pool | None = None) -> list[dict[str, Any]]:
    """Every project with its ``task_count``, ``active_count`` and ``schedule_count``, ordered by name ignoring
    case; with ``manager_id``, the counts are of that Manager's tasks and its schedules are 0."""
    pool = pool or get_pool()
    rows = await pool.fetch(_WITH_COUNTS + "WHERE ($3::text[] IS NULL OR p.id = ANY($3)) "
                            "GROUP BY p.id, dm.name ORDER BY lower(p.name)", list(ACTIVE_STATUSES), manager_id, project_ids)
    return [dict(r) for r in rows]


async def get_project(project_id: str, *, manager_id: str | None = None,
                      pool: asyncpg.Pool | None = None) -> dict[str, Any] | None:
    """One project with its ``task_count``, ``active_count`` and ``schedule_count`` (``list_projects``'s
    ``manager_id``)."""
    pool = pool or get_pool()
    row = await pool.fetchrow(_WITH_COUNTS + "WHERE p.id = $3 GROUP BY p.id, dm.name", list(ACTIVE_STATUSES), manager_id,
                              project_id)
    return dict(row) if row else None


async def get_task_project(task_id: str, *, pool: asyncpg.Pool | None = None) -> dict[str, Any] | None:
    """The project task ``task_id`` belongs to now (it can move); None when there is no such task. Its
    ``task_budget_usd`` is the task's own cap when it has one (a scheduled run's ``run_budget_usd``), and
    ``task_schedule_id`` the schedule that started the task (None for one a user started).
    ``task_planner_session_label`` is the storage label persisted for this task's Planner session. Resume
    uses it to find that session's directory, and cleanup keeps it. It is the schedule's
    ``planner-schedule-<id>`` while the task is in that stored conversation, or the task's own
    ``planner-<task id>`` for a fresh session (None when the task has not stored one)."""
    pool = pool or get_pool()
    row = await pool.fetchrow(
        "SELECT p.*, t.budget_usd AS task_own_budget_usd, t.schedule_id AS task_schedule_id, "
        "t.planner_session_label AS task_planner_session_label, t.template AS task_template, "
        "t.workflow AS task_workflow, t.research AS task_research, "
        "s.user_gates AS task_schedule_user_gates "
        "FROM tasks t JOIN projects p ON p.id = t.project_id LEFT JOIN schedules s ON s.id = t.schedule_id "
        "WHERE t.id = $1", task_id,
    )
    if row is None:
        return None
    project = dict(row)
    if (own := project.pop("task_own_budget_usd")) is not None:
        project["task_budget_usd"] = own
    if isinstance(project.get("task_template"), str):
        project["task_template"] = json.loads(project["task_template"])
    if isinstance(project.get("task_workflow"), str):
        project["task_workflow"] = json.loads(project["task_workflow"])
    if isinstance(project.get("task_research"), str):
        project["task_research"] = json.loads(project["task_research"])
    return project


async def used_outside_manager(project_id: str, manager_id: str, *, pool: asyncpg.Pool | None = None) -> bool:
    """Whether deletion would touch another Manager's tasks or schedules, without returning their counts."""
    pool = pool or get_pool()
    return bool(await pool.fetchval(
        "SELECT EXISTS (SELECT 1 FROM tasks WHERE project_id = $1 AND manager_id <> $2) "
        "OR EXISTS (SELECT 1 FROM schedules WHERE project_id = $1 AND manager_id <> $2)", project_id, manager_id))


async def find_project_by_name(name: str, *, pool: asyncpg.Pool | None = None) -> dict[str, Any] | None:
    pool = pool or get_pool()
    row = await pool.fetchrow("SELECT * FROM projects WHERE lower(name) = lower($1)", name)
    return dict(row) if row else None


async def create_project(
    *,
    name: str,
    description: str = "",
    work_dir: str = "",
    background: str = "",
    default_workflow: str | None = None,
    default_manager_id: str | None = None,
    knowledge_dir: str | None = None,
    execution: Mapping[str, Any] | None = None,
    project_id: str | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any]:
    pool = pool or get_pool()
    settings = _execution(execution)
    columns = ["id", "name", "description", "work_dir", "background", "default_workflow", "default_manager_id",
               "knowledge_dir", *settings]
    values = [project_id or f"proj-{uuid.uuid4().hex[:12]}", name, description, work_dir, background,
              default_workflow, default_manager_id, knowledge_dir, *settings.values()]
    row = await pool.fetchrow(
        f"INSERT INTO projects ({', '.join(columns)}) "
        f"VALUES ({', '.join(f'${i}' for i in range(1, len(values) + 1))}) RETURNING *",
        *values,
    )
    return dict(row)


async def names_of(
    project_ids: Collection[str], *, pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, str]:
    """Current project names; an empty id set reads nothing, and a missing project is left out."""
    if not project_ids:
        return {}
    pool = pool or get_pool()
    rows = await pool.fetch("SELECT id, name FROM projects WHERE id = ANY($1::text[])", list(project_ids))
    return {row["id"]: row["name"] for row in rows}


async def update_project(
    project_id: str,
    *,
    name: str | None = None,
    description: str | None = None,
    work_dir: str | None = None,
    background: str | None = None,
    default_workflow: str | None | EllipsisType = ...,
    default_manager_id: str | None | EllipsisType = ...,
    knowledge_dir: str | None | EllipsisType = ...,
    execution: Mapping[str, Any] | None = None,
    pool: asyncpg.Pool | None = None,
) -> bool:
    """Set the fields given (not ``None``) and every execution column in ``execution`` (``None`` there
    goes back to inheriting); False when there is no such project. An omitted default_workflow or
    default_manager_id keeps its value; None clears it."""
    pool = pool or get_pool()
    settings = _execution(execution)
    if default_workflow is not ...:
        settings["default_workflow"] = default_workflow
    if default_manager_id is not ...:
        settings["default_manager_id"] = default_manager_id
    if knowledge_dir is not ...:
        settings["knowledge_dir"] = knowledge_dir
    assignments = "".join(f"{column} = ${i}, " for i, column in enumerate(settings, start=6))
    result = await pool.execute(
        f"""
        UPDATE projects
        SET name = COALESCE($2, name),
            description = COALESCE($3, description),
            work_dir = COALESCE($4, work_dir),
            background = COALESCE($5, background),
            {assignments}updated_at = now()
        WHERE id = $1
        """,
        project_id, name, description, work_dir, background, *settings.values(),
    )
    return result == "UPDATE 1"


async def worktree_projects(*, pool: asyncpg.Pool | asyncpg.Connection | None = None) -> list[dict[str, Any]]:
    """The projects whose parallel steps work in worktrees of their own, by name: their default directory and links."""
    pool = pool or get_pool()
    rows = await pool.fetch("SELECT id, name, work_dir, workspace_links FROM projects "
                            "WHERE step_workspaces = 'worktree' ORDER BY name")
    return [dict(row) for row in rows]


async def record_directory_move(project_id: str, old: str, new: str, *, pool: Any = None) -> int:
    pool = pool or get_pool()
    return await pool.fetchval("INSERT INTO project_activity (project_id, kind, summary) "
                               "VALUES ($1, 'directory_moved', $2) RETURNING seq",
                               project_id, f"directory moved from {old} to {new}")


async def delete_project(project_id: str, *, pool: asyncpg.Pool | asyncpg.Connection | None = None) -> bool:
    """Delete a project; one that still has tasks or schedules raises ``asyncpg.ForeignKeyViolationError``."""
    pool = pool or get_pool()
    async with _connection(pool) as conn, conn.transaction():
        deleted = await conn.execute("DELETE FROM projects WHERE id = $1", project_id) == "DELETE 1"
        if deleted:
            await conn.fetch(
                "UPDATE managers SET scope_project_ids = array_remove(scope_project_ids, $1), "
                "revision = revision + 1, updated_at = now() WHERE $1 = ANY(scope_project_ids) RETURNING id",
                project_id)
        return deleted


def profile_allowed_sql(project_col: str, profile_col: str) -> str:
    """SQL for whether a project's Planners may choose a profile now: it is on the project's list, or the list is
    empty (or there is no project), which allows every profile. Whether the profile can run a role is checked
    where it is chosen."""
    return (f"(EXISTS (SELECT 1 FROM project_allowed_profiles al WHERE al.project_id = {project_col} "
            f"AND al.profile_id = {profile_col}) OR NOT EXISTS (SELECT 1 FROM project_allowed_profiles al "
            f"WHERE al.project_id = {project_col}))")


async def allowed_profiles(project_id: str, *, pool: asyncpg.Pool | asyncpg.Connection | None = None,
                           ) -> list[dict[str, Any]]:
    """The Agent Profiles the project's Planners may choose (``profile_registry.PROFILE_JSON``), by name."""
    from .profile_registry import PROFILE_JOIN, PROFILE_JSON

    pool = pool or get_pool()
    rows = await pool.fetch(
        f"SELECT {PROFILE_JSON} AS profile FROM project_allowed_profiles l JOIN {PROFILE_JOIN} ON a.id = l.profile_id "
        "WHERE l.project_id = $1 ORDER BY a.name", project_id,
    )
    return [json.loads(r["profile"]) if isinstance(r["profile"], str) else r["profile"] for r in rows]


async def set_allowed_profiles(project_id: str, profile_ids: list[str], *, pool: asyncpg.Pool | None = None) -> None:
    """Make ``profile_ids`` the whole list of the profiles the project's Planners may choose; what its tasks'
    Planners chose of a profile it drops goes with it. Raises ``asyncpg.ForeignKeyViolationError`` for an unknown
    project or profile."""
    pool = pool or get_pool()
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("DELETE FROM project_allowed_profiles WHERE project_id = $1 AND NOT profile_id = ANY($2)",
                           project_id, profile_ids)
        if profile_ids:  # an empty list allows every profile, so no choice goes
            await conn.execute("DELETE FROM task_planner_profiles c USING tasks k WHERE k.id = c.task_id "
                               "AND k.project_id = $1 AND NOT c.profile_id = ANY($2)", project_id, profile_ids)
        await conn.executemany("INSERT INTO project_allowed_profiles (project_id, profile_id) VALUES ($1, $2) "
                               "ON CONFLICT DO NOTHING", [(project_id, profile_id) for profile_id in profile_ids])


async def set_acceptance_checks(project_id: str, mode: str | None, *, pool: Any = None) -> bool:
    """Store the operator's permission separately from agent-writable execution fields; NULL means off."""
    result = await (pool or get_pool()).execute(
        "UPDATE projects SET acceptance_checks = $2, updated_at = now() WHERE id = $1", project_id, mode)
    return result == "UPDATE 1"


async def set_sandbox_exemption(project_id: str, exemption: str | None, reason: str | None, *,
                                pool: Any = None) -> bool:
    """Store the operator's process-confinement exemption. NULL follows the global mode.

    ``exemption`` is ``exempt`` or None. The reason is required with an exemption and cleared with it.
    """
    if exemption is not None and exemption != "exempt":
        raise ValueError("sandbox_exemption must be exempt or null")
    if (exemption is None) != (reason is None):
        raise ValueError("sandbox exemption and its reason must both be set or both be null")
    if reason is not None and (not reason.strip() or len(reason.strip()) > 200):
        raise ValueError("reason must be 1 to 200 characters")
    stored = None if reason is None else reason.strip()
    result = await (pool or get_pool()).execute(
        "UPDATE projects SET sandbox_exemption = $2, sandbox_exemption_reason = $3, "
        "sandbox_exemption_updated_at = now(), updated_at = now() WHERE id = $1",
        project_id, exemption, stored)
    return result == "UPDATE 1"


async def set_memory_closeout(project_id: str, mode: str | None, *, pool: Any = None) -> bool:
    """Store the operator's memory-closeout switch; NULL means off. ``mode`` is ``'on'`` or None."""
    result = await (pool or get_pool()).execute(
        "UPDATE projects SET memory_closeout = $2, updated_at = now() WHERE id = $1", project_id, mode)
    return result == "UPDATE 1"


async def agent_profile_exists(name: str, *, pool: Any = None) -> bool:
    return bool(await (pool or get_pool()).fetchval(
        "SELECT EXISTS (SELECT 1 FROM agent_profiles WHERE name = $1)", name))


async def set_ladder_settings(project_id: str, *, ladder: Any = ..., ladder_strong_profile: Any = ...,
                              ladder_repeat: Any = ..., pool: Any = None) -> bool:
    """Store the operator's escalation ladder settings; an omitted argument keeps its column, NULL inherits.

    The columns are operator-only and never part of the agent-writable execution fields.
    """
    values = {"ladder": ladder, "ladder_strong_profile": ladder_strong_profile,
              "ladder_repeat": ladder_repeat}
    settings = {column: value for column, value in values.items() if value is not ...}
    if not settings:
        raise ValueError("set_ladder_settings needs at least one column")
    assignments = ", ".join(f"{column} = ${index}" for index, column in enumerate(settings, start=2))
    result = await (pool or get_pool()).execute(
        f"UPDATE projects SET {assignments}, updated_at = now() WHERE id = $1",
        project_id, *settings.values())
    return result == "UPDATE 1"


async def set_task_container_memory_cap(project_id: str, cap: str | None, *, pool: Any = None) -> bool:
    """Store a project's task-container memory cap override: NULL inherits the computed default, ``'none'``
    removes the cap, and a digit string is an explicit byte limit."""
    result = await (pool or get_pool()).execute(
        "UPDATE projects SET task_container_memory_cap = $2, updated_at = now() WHERE id = $1", project_id, cap)
    return result == "UPDATE 1"


async def set_advisor_default_profile(project_id: str, profile_id: str | None, *, pool: Any = None) -> bool:
    """Store a project's operator-only default advisor Agent Profile id; NULL clears it."""
    result = await (pool or get_pool()).execute(
        "UPDATE projects SET advisor_default_profile_id = $2, updated_at = now() WHERE id = $1",
        project_id, profile_id)
    return result == "UPDATE 1"


async def set_browser(project_id: str, enabled: bool, *, pool: Any = None) -> bool:
    """Store a project's operator-only managed browser switch (default false)."""
    if not isinstance(enabled, bool):
        raise ValueError("browser must be a boolean")
    result = await (pool or get_pool()).execute(
        "UPDATE projects SET browser = $2, updated_at = now() WHERE id = $1",
        project_id, enabled)
    return result == "UPDATE 1"
