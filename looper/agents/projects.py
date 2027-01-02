"""Project and task operations shared by HTTP routes and the Manager tools.

Every task belongs to exactly one project and can move to another at any
time. A new task may choose the Agent Profile of its Planner, Workers or Reviewers
(``profile_overrides``), which wins over every layer for that task only. A task is created in an existing project (``project_id``) or in a new
one made by the same request (``project``). Its work directory is the one
given, else its project's default. The ops file's ``projects.root`` gives new
projects a directory when none is named. A project's
``background`` goes into the system prompt of its task agents (Planner,
Workers, Reviewers), read afresh when each prompt is built. Its execution
settings (``project_execution``) are top-level fields of the project too,
``null`` to inherit. Its agent settings (harness, Agent Profile with its model and
effort, environment, per-run cap) are layers of their own (``agent_settings``,
``POST /api/v1/project_agent_settings/update``). A task that can still run (any but a
completed one: a restart runs a failed, stopped or cancelled task again) may
change its own choices per role (``set_task_agents``): the Agent Profile of its
roles, and how many of its Workers or Reviewers run at once.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import inspect
import json
import logging
import os
import re
import shutil
import time
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from collections.abc import Collection
from typing import Any

import asyncpg

from ..db import agent_setting_layers as db_layers, connection as db_connection, llm_records as db_llm_records
from ..db import ledger as db_ledger, projects as db_projects, schedules as db_schedules, tasks as db_tasks
from .agent_settings import CONCURRENCY_MAX, PLANNER_CHOICE_ROLES, TASK_LIMIT_ROLES, AgentType, SettingsError
from .agent_settings import concurrency, index_layers, task_agents_view
from .agent_settings import TASK_ROLES, AgentSettings, Layer, resolve, resolve_task_concurrency
from . import task_containers
from .bus import MessageBus
from .message import (
    STOP_RUN_NO, TASK_ROUTER_ADDRESS, AgentAddress, CancelBy, MessageEnvelope, MessageType, RestartMode, planner_address,
)
from .project_execution import FIELDS as EXECUTION_FIELDS, ProjectExecution, TaskWorkspaces, execution_fields
from .project_execution import LessonsMode, ReviewPolicy, TaskBudgetAction, format_usd
from .step_workspaces import _size_text as size_text
from .task_workspaces import WarningKind, overwrites, task_branch
from .system_prompt import TASK_REQUIREMENT_LIMIT
from .tiers.task import TaskRouter, resolve_work_dir

logger = logging.getLogger(__name__)

HTTP_400 = "400 Bad Request"
HTTP_404 = "404 Not Found"
HTTP_409 = "409 Conflict"
HTTP_503 = "503 Service Unavailable"

# Per-task barrier for in-flight employee stop/cancel operations so restarts wait for them to settle.
_employee_stop_inflight: dict[str, asyncio.Event] = {}


def _accepts_kwarg(fn: Callable[..., Any], name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params


async def _notify_live_workers_task_started(live_workers: Any, task_id: str, *, run_no: int | None = None) -> None:
    if live_workers is None:
        return
    on_started = getattr(live_workers, "on_task_started", None)
    if not callable(on_started):
        return
    if run_no is not None and _accepts_kwarg(on_started, "run_no"):
        res = on_started(task_id, run_no=run_no)
    else:
        res = on_started(task_id)
    if inspect.isawaitable(res):
        await res


async def _stop_live_workers_for_run(
    live_workers: Any, task_id: str, *, action: str, run_no: int | None = None,
) -> None:
    stop_fn = getattr(live_workers, "stop_workers", None)
    if not callable(stop_fn):
        return
    if run_no is not None and _accepts_kwarg(stop_fn, "run_no"):
        await stop_fn(task_id=task_id, action=action, run_no=run_no)
    else:
        await stop_fn(task_id=task_id, action=action)

NAME_MAX_CHARS = 80
BACKGROUND_MAX_CHARS = 10000
NO_WORK_DIR = "a work directory is required: set one on the task or on its project"
BASE_MAX_CHARS = 200
TASKS_PAGE = 50
TASKS_PAGE_MAX = 200
PROJECT_DELETE_STOP_WAIT_SECONDS = 60
_project_delete_locks: dict[str, asyncio.Lock] = {}
_root = ""
# The roles a task may choose the Agent Profile of; the Manager spans every task.
TASK_PROFILE_ROLES = ("planner", "worker", "reviewer")
# Fields a project used to hold that are agent settings now (its layer and its roles' layers).
MOVED_FIELDS = ("planner_harness_prompt", "worker_harness_prompt", "model", "run_budget_usd")

_LEADING_BLANK_LINES = re.compile(r"\A(?:[ \t\r\f\v]*\n)+")


class RequestError(Exception):
    """A request the API refuses, with the HTTP status to answer it with."""

    def __init__(self, status: str, message: str, *, code: str | None = None,
                 details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.details = details


class _TaskActive(RequestError):
    """The task must finish stopping before deletion can take its workspace."""

    def __init__(self) -> None:
        super().__init__(HTTP_400, "stop the task before deleting", code="task_active")


class TaskRunChanged(RequestError):
    """A stop addressed a run number that is no longer the task's active run."""

    def __init__(self, task_id: str, expected_run_no: int, current_run_no: int | None) -> None:
        actual = f"run {current_run_no}" if current_run_no is not None else "another run"
        super().__init__(
            HTTP_409,
            f"task {task_id} is on {actual}, not run {expected_run_no}: stop did not affect the active run",
            code="task_run_changed",
            details={"current_run_no": current_run_no} if isinstance(current_run_no, int) else None,
        )


def check_requirement(text: str) -> str:
    """``text``, a task requirement, when it is at most ``TASK_REQUIREMENT_LIMIT`` characters; else a 400 that
    says so (a longer one would be clipped where agents read it)."""
    if len(text) > TASK_REQUIREMENT_LIMIT:
        raise RequestError(HTTP_400, f"the requirement has {len(text)} characters; at most "
                                     f"{TASK_REQUIREMENT_LIMIT} are allowed")
    return text


def project_name(raw: Any) -> str:
    """A project name: trimmed, 1 to 80 characters. Raises ``ValueError`` otherwise."""
    name = raw.strip() if isinstance(raw, str) else ""
    if not name:
        raise ValueError("a project name is required")
    if len(name) > NAME_MAX_CHARS:
        raise ValueError(f"a project name has at most {NAME_MAX_CHARS} characters")
    return name


def project_work_dir(raw: Any) -> str:
    """A project's default directory: absolute (``~`` expanded), or ``''`` for none."""
    if not isinstance(raw, str):
        raise ValueError("work_dir must be a string")
    return resolve_work_dir(raw) if raw.strip() else ""


def project_background(raw: Any) -> str:
    """A project's background as stored: the text without the blank lines around it.

    The first line keeps its indentation. ``''`` means none. Raises
    ``ValueError`` for a non-string or more than 10000 characters.
    """
    if not isinstance(raw, str):
        raise ValueError("background must be a string")
    text = _LEADING_BLANK_LINES.sub("", raw).rstrip()
    if len(text) > BACKGROUND_MAX_CHARS:
        raise ValueError(f"a project background has at most {BACKGROUND_MAX_CHARS} characters, got {len(text)}")
    return text


def project_view(row: dict[str, Any], *, include_knowledge_dir: bool = False) -> dict[str, Any]:
    return {
        "project_id": row["id"],
        "name": row["name"],
        "description": row["description"],
        "work_dir": row["work_dir"],
        "background": row["background"],
        "default_workflow": row.get("default_workflow"),
        **({"default_manager_id": row["default_manager_id"]} if row.get("default_manager_id") is not None else {}),
        **({"default_manager_name": row["default_manager_name"]}
           if row.get("default_manager_id") is not None and row.get("default_manager_name") is not None else {}),
        **({"knowledge_dir": row["knowledge_dir"]} if include_knowledge_dir and row.get("knowledge_dir") is not None else {}),
        **ProjectExecution.from_row(row).view(),
        **({"memory_lessons": row["memory_lessons"]} if row.get("memory_lessons") is not None else {}),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "task_count": row.get("task_count", 0),
        "active_count": row.get("active_count", 0),
        "schedule_count": row.get("schedule_count", 0),
        # Only a project that switched skill proposals on shows the key; every other view is as before.
        **({"skill_proposals": row["skill_proposals"]} if row.get("skill_proposals") else {}),
        # Omitted while off. Operator-only; not an agent-writable execution field.
        **({"memory_closeout": "on"} if row.get("memory_closeout") == "on" else {}),
        # Omitted unless this project is exempt from process confinement.
        **({"sandbox_exemption": row["sandbox_exemption"],
            "sandbox_exemption_reason": row["sandbox_exemption_reason"]}
           if row.get("sandbox_exemption") else {}),
        # Omitted while off. Operator-only; not an agent-writable execution field.
        **({"browser": True} if row.get("browser") else {}),
    }


def project_browser_enabled(row: Mapping[str, Any] | None) -> bool:
    """Whether ``row`` enables managed browser access for operator-initiated tasks."""
    return bool(row and row.get("browser") is True)


async def set_project_browser(project_id: str, enabled: bool) -> dict[str, Any]:
    """Update a project's operator-only browser flag and return the updated flag state."""
    if not isinstance(enabled, bool):
        raise RequestError(HTTP_400, "browser must be a boolean")
    updated = await db_projects.set_browser(project_id, enabled)
    if not updated:
        raise RequestError(HTTP_404, f"project {project_id!r} not found")
    return {"project_id": project_id, "browser": enabled}


def _project_fields(data: dict[str, Any], *, update: bool) -> dict[str, Any]:
    """The project fields in ``data``, validated; a new project needs a name."""
    if moved := [name for name in MOVED_FIELDS if name in data]:
        raise RequestError(HTTP_400, f"{moved[0]} is an agent setting now: set it with POST "
                                     "/api/v1/project_agent_settings/update (the project) or "
                                     "/api/v1/project_agent_settings/update_role (one role in the project)")
    fields: dict[str, Any] = {}
    try:
        if not update or "name" in data:
            fields["name"] = project_name(data.get("name"))
        if "description" in data:
            if not isinstance(data["description"], str):
                raise ValueError("description must be a string")
            fields["description"] = data["description"].strip()
        if "work_dir" in data:
            fields["work_dir"] = project_work_dir(data["work_dir"])
        if "background" in data:
            fields["background"] = project_background(data["background"])
        if "default_workflow" in data:
            from .task_templates import KEY_PATTERN
            key = data["default_workflow"]
            if key is not None and (not isinstance(key, str) or not re.fullmatch(KEY_PATTERN, key) or key == "none"):
                raise ValueError("default_workflow must be a workflow key or null")
            fields["default_workflow"] = key
        if "default_manager_id" in data:
            raw_manager = data["default_manager_id"]
            if raw_manager is None or (isinstance(raw_manager, str) and not raw_manager.strip()):
                fields["default_manager_id"] = None
            elif not isinstance(raw_manager, str):
                raise ValueError("default_manager_id must be a Manager id or null")
            else:
                fields["default_manager_id"] = raw_manager.strip()
        if "knowledge_dir" in data:
            from .vault import _path_problem
            value = data["knowledge_dir"]
            if value is not None and (problem := _path_problem(value)):
                raise ValueError(f"knowledge_dir {problem}")
            fields["knowledge_dir"] = value
        if execution := execution_fields(data):
            fields["execution"] = execution
    except ValueError as exc:
        raise RequestError(HTTP_400, str(exc)) from None
    if not update and "task_workspaces" not in data:
        # A new project's tasks run in worktrees of their workspace (the task workspaces RFC, W1).
        fields["execution"] = {**fields.get("execution", {}), "task_workspaces": TaskWorkspaces.WORKTREE.value}
    return fields


class ProjectNameTaken(RequestError):
    """A concurrent or duplicate project name, distinguished from other conflicts."""

    def __init__(self, name: str) -> None:
        super().__init__(HTTP_409, f"a project named {name!r} already exists")


def _name_taken(name: str) -> RequestError:
    return ProjectNameTaken(name)


async def _existing_project(project_id: str, *, manager_id: str | None = None, pool: Any = None) -> dict[str, Any]:
    project = await db_projects.get_project(project_id, manager_id=manager_id, **({"pool": pool} if pool is not None else {}))
    if project is None:
        raise RequestError(HTTP_404, f"project {project_id!r} not found")
    return project


async def list_projects(*, manager_id: str | None = None, project_ids: Sequence[str] | None = None,
                        include_knowledge_dir: bool = False) -> dict[str, Any]:
    return {"projects": [project_view(row, include_knowledge_dir=include_knowledge_dir) for row in await db_projects.list_projects(manager_id=manager_id, project_ids=project_ids)],
            "projects_root": projects_root()}


def configure_root(root: str) -> None:
    """Set the server's file-only ``projects.root``; an empty string keeps directories optional."""
    global _root
    _root = root


def projects_root() -> str:
    return _root


def project_directory_name(name: str, project_id: str) -> str:
    """The same safe directory component for creation and an explicit move."""
    safe = re.sub(r"-+", "-", re.sub(r"[^A-Za-z0-9._-]", "-", name)).strip("-.").lower()
    return safe or project_id


@contextmanager
def project_directories() -> Iterator[list[Path]]:
    """Keep newly made directories only when the enclosing create transaction succeeds."""
    created: list[Path] = []
    try:
        yield created
    except BaseException:
        for path in reversed(created):
            # rmdir refuses nonempty directories and symlinks; preserve the original failure.
            with suppress(OSError):
                path.rmdir()
        raise


async def _create_project_row(fields: dict[str, Any], *, pool: Any = None,
                              created_directories: list[Path] | None = None) -> dict[str, Any]:
    """Create within the caller's transaction, allocating a directory only for a new project without one."""
    root = projects_root()
    if not root or fields.get("work_dir"):
        return await db_projects.create_project(**fields, pool=pool)
    # Also serialize against explicit creates/updates/imports, which may claim the same path.
    await pool.execute("LOCK TABLE projects IN SHARE ROW EXCLUSIVE MODE")
    project_id = f"proj-{uuid.uuid4().hex[:12]}"
    name = project_directory_name(fields["name"], project_id)
    used = [Path(row["work_dir"]) for row in await pool.fetch("SELECT work_dir FROM projects WHERE work_dir <> ''")]
    path = Path(root) / name
    with project_directories() as created:
        try:
            resolved = {os.path.realpath(directory) for directory in used}
            suffix = 2
            while os.path.realpath(path) in resolved or (path.exists() and any(
                    directory.exists() and path.samefile(directory) for directory in used)):
                path = Path(root) / f"{name}-{suffix}"
                suffix += 1
            try:
                path.mkdir(mode=0o755, parents=True)
            except FileExistsError:
                if not path.is_dir():
                    raise
            else:
                created.append(path)
                path.chmod(0o755)
        except OSError as exc:
            raise RequestError(HTTP_400, f"cannot create project directory {path}: {exc}") from None
        row = await db_projects.create_project(**{**fields, "work_dir": str(path)}, project_id=project_id, pool=pool)
        if created_directories is not None:
            created_directories.extend(created)
        return row


async def _validate_knowledge_dir(fields: dict[str, Any]) -> None:
    if fields.get("knowledge_dir") is None:
        return
    from . import knowledge_directory, vault

    config, problem = await vault.load_any()
    if config is None:
        raise RequestError(HTTP_400, problem or "the knowledge vault is not configured")
    try:
        knowledge_directory.validate(config, fields["knowledge_dir"])
    except (ValueError, OSError, RuntimeError) as exc:
        raise RequestError(HTTP_400, f"invalid knowledge_dir: {exc}") from None


async def _validate_default_manager(
    fields: Mapping[str, Any], *, project_id: str | None = None, pool: Any = None,
) -> dict[str, Any] | None:
    """Validate that a non-null ``default_manager_id`` names an existing, enabled, non-deleted, in-scope Manager."""
    manager_id = fields.get("default_manager_id")
    if manager_id is None:
        return None
    from ..db import managers as db_managers

    manager = await db_managers.get_manager(manager_id, include_deleted=True,
                                            **({"pool": pool} if pool is not None else {}))
    if manager is None or manager.get("deleted_at") is not None:
        raise RequestError(HTTP_400, f"default_manager_id {manager_id!r} does not exist or was deleted")
    if not manager.get("enabled"):
        raise RequestError(HTTP_400, f"default_manager_id {manager_id!r} is disabled; enable the Manager first")
    if (manager.get("task_scope") == "projects"
            and (project_id is None or project_id not in (manager.get("scope_project_ids") or ()))):
        raise RequestError(
            HTTP_400,
            f"default_manager_id {manager_id!r} is scoped to other projects and cannot be the default for this project",
        )
    return manager


async def create_project(data: dict[str, Any], *, include_knowledge_dir: bool = False) -> dict[str, Any]:
    fields = _project_fields(data, update=False)
    await _validate_knowledge_dir(fields)
    default_manager = await _validate_default_manager(fields, project_id=None)
    try:
        if projects_root() and not fields.get("work_dir"):
            with project_directories() as created:
                async with db_connection.transaction() as conn:
                    row = await _create_project_row(fields, pool=conn, created_directories=created)
        else:
            row = await db_projects.create_project(**fields)
    except asyncpg.UniqueViolationError:
        raise _name_taken(fields["name"]) from None
    except asyncpg.ForeignKeyViolationError as exc:
        if "default_manager_id" in str(exc):
            raise RequestError(HTTP_400, "default_manager_id must name an existing Manager") from None
        raise RequestError(HTTP_400, "default_workflow must name an existing workflow") from None
    if default_manager is not None and row.get("default_manager_id") and row.get("default_manager_name") is None:
        row = {**row, "default_manager_name": default_manager.get("name")}
    return project_view(row, include_knowledge_dir=include_knowledge_dir)


DIRECTORY_CHANGED = ("the project's directory or the command schedules that run in it changed; run the tool again "
                     "to ask for confirmation")


@dataclass(frozen=True)
class DirectoryChange:
    """A project directory change and the command schedules it moves."""

    old: str
    new: str
    schedules: tuple[dict[str, Any], ...]  # directory_dependents; none when the directory stays
    version: str  # the project, both directories and each moved schedule's configuration


async def directory_change(project: Mapping[str, Any], raw: Any, *, db: Any = None) -> DirectoryChange:
    try:
        new = project_work_dir(raw)
    except ValueError as exc:
        raise RequestError(HTTP_400, str(exc)) from None
    old = project["work_dir"] or ""
    rows = await db_schedules.directory_dependents(project["id"], pool=db) if new != old else []
    settings = {"project_id": project["id"], "old": old, "new": new,
                "schedules": [db_schedules.configuration_version(row, project_work_dir=old) for row in rows]}
    version = hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()
    return DirectoryChange(old, new, tuple(rows), version)


async def update_project(project_id: str, data: dict[str, Any], *, manager_id: str | None = None,
                         expected_directory_version: str | None = None,
                         include_knowledge_dir: bool = False) -> dict[str, Any]:
    fields = _project_fields(data, update=True)
    await _validate_knowledge_dir(fields)
    await _validate_default_manager(fields, project_id=project_id)
    if not fields:
        raise RequestError(
            HTTP_400, "give at least one of " + ", ".join(("name", "description", "work_dir", "background",
                                                          "default_workflow", "default_manager_id", *EXECUTION_FIELDS)),
        )
    if "agent_room" in fields.get("execution", {}) and ProjectExecution.from_row(
            {"agent_room": fields["execution"]["agent_room"]}).room_on:
        await _refuse_room_for_plugin_worker(project_id)
    try:
        if expected_directory_version is None:
            updated = await db_projects.update_project(project_id, **fields)
        else:
            async with db_connection.transaction() as conn:
                # The row an enable or run-now confirmation's directory check holds FOR SHARE.
                current = await conn.fetchrow("SELECT * FROM projects WHERE id = $1 FOR UPDATE", project_id)
                if current is not None and (await directory_change(current, data["work_dir"], db=conn)).version \
                        != expected_directory_version:
                    raise RequestError(HTTP_409, DIRECTORY_CHANGED)
                updated = await db_projects.update_project(project_id, **fields, pool=conn)
    except asyncpg.UniqueViolationError:
        raise _name_taken(fields["name"]) from None
    except asyncpg.ForeignKeyViolationError as exc:
        if "default_manager_id" in str(exc):
            raise RequestError(HTTP_400, "default_manager_id must name an existing Manager") from None
        raise RequestError(HTTP_400, "default_workflow must name an existing workflow") from None
    if not updated:
        raise RequestError(HTTP_404, f"project {project_id!r} not found")
    return project_view(await _existing_project(project_id, manager_id=manager_id), include_knowledge_dir=include_knowledge_dir)


async def preview_project_move(project: Mapping[str, Any], data: Mapping[str, Any], *, db: Any = None):
    from .project_move import preview

    return await preview(project, data, db=db)


def project_move_impact(project: Mapping[str, Any], move) -> str:
    from .project_move import impact

    return impact(project, move)


async def move_project_dir(project_id: str, data: Mapping[str, Any], *, expected_move_version: str | None = None,
                           manager_id: str | None = None) -> dict[str, Any]:
    from .project_move import move

    return await move(project_id, data, expected_move_version=expected_move_version, manager_id=manager_id)


async def deletable_project(project_id: str, *, manager_id: str | None = None) -> dict[str, Any]:
    """Check existence, template use and Manager ownership before any confirmation or destructive work."""
    from ..db import managers as db_managers

    project = await _existing_project(project_id)
    if used := await db_managers.template_using_project(project_id):
        raise _used_by_template(project_id, used)
    if manager_id is not None and await db_projects.used_outside_manager(project_id, manager_id):
        raise RequestError(HTTP_409, f"project {project['name']!r} is still used outside this Manager: "
                                     "it cannot be deleted from here")
    return project


def _used_by_template(project_id: str, used: tuple[str, str]) -> RequestError:
    return RequestError(HTTP_409, f"project {project_id!r} is used by template {used[0]!r} of Manager {used[1]!r}: "
                                  "change the template first")


async def delete_project(project_id: str, bus: MessageBus, source: AgentAddress,
                         runtime_root: Path | None, *, manager_id: str | None = None,
                         task_router: TaskRouter | None = None) -> dict[str, Any]:
    """Remove schedules first, stop all active tasks, then share single-task cleanup before deleting the project.

    A conflict leaves completed cleanup in place; the user can resolve it and retry the same operation.
    """
    from ..db import managers as db_managers, schedules as db_schedules
    from . import schedules, task_workspaces
    from .scheduler import quiesce_project

    project = await deletable_project(project_id, manager_id=manager_id)
    lock = _project_delete_locks.setdefault(project_id, asyncio.Lock())
    if lock.locked():
        raise RequestError(HTTP_409, f"project {project['name']!r} is already being deleted")
    await lock.acquire()
    try:
        async with quiesce_project(project_id):
            if used := await db_managers.template_using_project(project_id):
                raise _used_by_template(project_id, used)
            for schedule in await db_schedules.list_schedules(project_id):
                if manager_id is not None and schedule["manager_id"] != manager_id:
                    continue  # A different owner added this after the scope check; the final FK guard keeps it.
                try:
                    await schedules.delete_schedule(schedule["id"])
                except RequestError as exc:
                    if exc.status != HTTP_404:  # another caller may already have removed this schedule
                        raise

            deadline = asyncio.get_running_loop().time() + PROJECT_DELETE_STOP_WAIT_SECONDS
            sent: set[str] = set()
            while True:
                tasks = await db_tasks.project_tasks(project_id, manager_id=manager_id)
                active = [task for task in tasks if task["status"] in db_tasks.ACTIVE_STATUSES
                          or (task_router is not None and task_router.has_planner(task["id"]))]
                if active:
                    for task in active:
                        task_id = task["id"]
                        if task["status"] not in db_tasks.ACTIVE_STATUSES or task["status"] == "stopping" \
                                or task_id in sent:
                            continue
                        try:
                            await control_task(task_id, "stop", bus, source)
                        except RequestError:
                            # Completion can race the control check; only ignore it when no stop is needed now.
                            current = await db_tasks.get_task(task_id)
                            if current is not None and current["status"] in db_tasks.ACTIVE_STATUSES \
                                    and current["status"] != "stopping":
                                raise
                        sent.add(task_id)
                    remaining = deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        ids = ", ".join(task["id"] for task in active[:5])
                        raise RequestError(HTTP_409, f"{len(active)} task(s) of project {project['name']!r} are still "
                                                     f"stopping ({ids}): delete the project again to finish")
                    await asyncio.sleep(min(1, remaining))
                    continue

                for deleted, task in enumerate(tasks):
                    try:
                        await delete_task(task["id"], runtime_root, task_router=task_router,
                                          expected_project_id=project_id)
                    except _TaskActive:
                        # A start claimed the row after the snapshot: stop it before touching any files.
                        break
                    except task_workspaces.TaskWorkspaceError as exc:
                        raise RequestError(HTTP_409, f"task {task['id']} kept its worktree, so nothing is lost: {exc}; "
                                                     f"{deleted} of {len(tasks)} tasks were deleted. Resolve it, then "
                                                     "delete the project again") from None
                else:
                    break
            affected = await db_managers.managers_scoped_to(project_id)
            try:
                deleted = await db_projects.delete_project(project_id)
            except asyncpg.ForeignKeyViolationError:
                if used := await db_managers.template_using_project(project_id):
                    raise _used_by_template(project_id, used) from None
                raise RequestError(HTTP_409, f"a task or schedule was added to project {project['name']!r} while it "
                                             "was being deleted: delete it again") from None
            if deleted:
                from . import managers_api

                for manager in affected:
                    await managers_api._on_change(manager["id"])
    finally:
        lock.release()
        _project_delete_locks.pop(project_id, None)
    return {"deleted": project_id}


def _remove_live_workers_dir(runtime_root: Path, task_id: str) -> None:
    live_workers_dir = runtime_root / ".local" / "live-workers" / task_id
    if live_workers_dir.exists():
        shutil.rmtree(live_workers_dir, ignore_errors=True)


async def delete_task(task_id: str, runtime_root: Path | None, *,
                      task_router: TaskRouter | None = None,
                      expected_project_id: str | None = None) -> dict[str, Any]:
    """Delete a stopped task in workspace/session order; a TaskWorkspaceError keeps its checkout and row."""
    from . import step_workspaces, task_workspaces

    task_id = task_id.strip()
    task = await db_tasks.get_task(task_id)
    if task is None:
        raise RequestError(HTTP_404, "task not found")
    if task.get("status", "") in db_tasks.ACTIVE_STATUSES or (
            task_router is not None and task_router.has_planner(task_id)):
        raise _TaskActive()
    from .tiers.task_manager import current_pool
    if manager_pool := current_pool():
        await manager_pool.forget(task_id)
    if lw := current_live_workers():
        with suppress(Exception):
            await lw.on_task_ended(task_id, include_keep_open=True)
    # Read before the task's rows go: the steward finds the task's containers from these directories afterwards.
    container_roots = await task_containers.capture_roots(task_id, runtime_root)
    async with db_connection.transaction() as conn:
        # Serialize cleanup with start_ready_task's UPDATE, using this connection throughout
        # so cleanup cannot wait for another connection while holding the row lock.
        task = await db_tasks.get_task(task_id, pool=conn, for_update=True)
        if task is None:
            raise RequestError(HTTP_404, "task not found")
        if expected_project_id is not None and task["project_id"] != expected_project_id:
            return {"skipped": task_id}  # It moved after the project's snapshot; its checkout belongs there now.
        if task["status"] in db_tasks.ACTIVE_STATUSES or (
                task_router is not None and task_router.has_planner(task_id)):
            raise _TaskActive()
        try:
            await step_workspaces.remove_task(task_id, pool=conn)
        except Exception:
            logger.warning("could not remove the step worktrees of task %s", task_id, exc_info=True)
        # Steps belong to the task checkout. Commit what the task left to its result branch, which stays.
        await task_workspaces.finish(task_id, deleted=True, pool=conn)
        await db_tasks.delete_task(task_id, pool=conn)
    if lw := current_live_workers():
        with suppress(Exception):
            await lw.on_task_ended(task_id, include_keep_open=True)
    task_containers.on_task_deleted(task_id, container_roots)  # queued for the steward; never waits for Docker
    if runtime_root is not None:
        from .acceptance_artifacts import remove_task as remove_evidence
        from .room import remove_run_sessions
        await asyncio.to_thread(remove_evidence, runtime_root, task_id)
        await asyncio.to_thread(_remove_live_workers_dir, runtime_root, task_id)
        await asyncio.to_thread(remove_run_sessions, runtime_root, task_id)
    if task_router is not None:
        task_router.forget_task(task_id)
    return {"deleted": task_id}


def _task_work_dir(raw: Any, project_default: str) -> str:
    """The explicit directory if given, else the project's default."""
    if raw is not None and not isinstance(raw, str):
        raise RequestError(HTTP_400, "work_dir must be a string")
    if raw and raw.strip():
        try:
            return resolve_work_dir(raw)
        except ValueError as exc:
            raise RequestError(HTTP_400, str(exc)) from None
    if project_default:
        return project_default
    raise RequestError(HTTP_400, NO_WORK_DIR)


async def create_task_core(
    data: dict[str, Any], *, task_fields: dict[str, Any] | None = None,
    profiles: dict[str, str | None] | None = None, roles: Sequence[dict[str, Any]] = (),
    workflow: str | None = None,
    template_name: str | None = None, lock_manager: bool = False, named: bool | None = None,
    visible_to: str | None = None, task_filter: db_tasks.TaskFilter | None = None, show_configuration: bool = False,
    template_display: tuple[str, Sequence[tuple[str, str]]] | None = None,
    conn: Any = None, draft: bool = False, profiles_chosen_by_role: Collection[str] = (),
) -> dict[str, Any]:
    """Place, check and store a ready task for either entry point. Adapters supply channel/template metadata;
    console config, project fields and role overrides share the same persistence path."""
    requirement = data.get("requirement")
    requirement = requirement.strip() if isinstance(requirement, str) else ""
    if not requirement and not draft:
        raise RequestError(HTTP_400, "requirement is required")
    if requirement:
        check_requirement(requirement)

    if draft and (workflow is not None or data.get("workflow") is not None or template_name is not None
                  or (task_fields or {}).get("template") is not None
                  or (task_fields or {}).get("schedule_id") is not None
                  or (isinstance(data.get("config"), dict) and data["config"].get("intent_rule_bound"))):
        raise RequestError(HTTP_400, "a draft has no workflow, template, schedule or rule")

    project_id = data.get("project_id") or None  # "" counts as absent
    new_project = data.get("project")
    if (project_id is None) == (new_project is None):
        raise RequestError(HTTP_400, "give exactly one of project_id (an existing project) and project (a new one)")
    project: dict[str, Any] | None = None
    new_fields: dict[str, Any] = {}
    if new_project is None:
        if not isinstance(project_id, str):
            raise RequestError(HTTP_400, "project_id must be a string")
        project = await _existing_project(project_id, pool=conn)
    else:
        if not isinstance(new_project, dict):
            raise RequestError(HTTP_400, "project must be an object with a name")
        new_fields = _project_fields(new_project, update=False)
        await _validate_default_manager(new_fields, project_id=None, pool=conn)

    workflow = data.get("workflow") if workflow is None else workflow
    if workflow is not None and (not isinstance(workflow, str) or not workflow.strip()):
        raise RequestError(HTTP_400, "workflow must be a key or none")
    if workflow is not None and (template_name is not None or (task_fields or {}).get("template") is not None):
        raise RequestError(HTTP_400, "workflow and template cannot be selected together")
    config = data.get("config")
    if config is not None and not isinstance(config, dict):
        raise RequestError(HTTP_400, "config must be a JSON object")
    profiles = await _profile_overrides(data.get("profile_overrides"), pool=conn) if profiles is None else profiles
    await _refuse_plugin_room(profiles, project=project, pool=conn)
    if new_project is not None and not projects_root():
        _task_work_dir(data.get("work_dir"), new_fields.get("work_dir", ""))
    named = bool(str(data.get("work_dir") or "").strip()) if named is None else named

    async def persist(conn: Any = None) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        nonlocal project
        if lock_manager:
            from ..db import managers as db_managers
            if not await db_managers.lock_for_task((task_fields or {}).get("manager_id", "manager"), conn=conn):
                raise RequestError(HTTP_409, "this Manager was turned off or deleted; the task was not created")
        if project is None:
            project = await _create_project_row(new_fields, pool=conn, created_directories=created_directories)
        work_dir = _task_work_dir(data.get("work_dir"), project["work_dir"])
        workspace = await task_workspace(data, work_dir=work_dir, named=named, project_dir=project["work_dir"],
                                         project_mode=ProjectExecution.from_row(project).task_mode, visible_to=visible_to,
                                         task_filter=task_filter,
                                         **({"pool": conn} if conn is not None else {}))
        from .advisor_profile import initial_task_advisor_fields
        from .ops import OpError

        try:
            advisor_fields = await initial_task_advisor_fields(
                project, advisor_profile_id=data.get("advisor_profile_id"), pool=conn,
            )
        except OpError as exc:
            raise RequestError(HTTP_400, str(exc)) from None
        task = {
            "task_id": f"task-{uuid.uuid4().hex[:12]}",
            "requirement": requirement,
            "goal_id": data.get("goal_id") or "",
            "work_dir": work_dir,
            "config": config or {},
            "status": db_tasks.DRAFT if draft else "init",
            "workspace_dir": work_dir,
            "workspace_mode": workspace["mode"],
            "workspace_base": workspace["base"],
            "title": db_tasks.task_title(data.get("title")),
            **advisor_fields,
            **(task_fields or {}),
        }
        selected_profiles, selected_roles = dict(profiles or {}), list(roles)
        selected_workflow = workflow
        if (not draft and selected_workflow is None and not template_name
                and not task.get("schedule_id") and not task.get("template")):
            selected_workflow = project.get("default_workflow")
        source, source_name = "template", template_name
        if selected_workflow and selected_workflow != "none":
            from ..db import workflows as db_workflows
            from .workflows import Workflow, WorkflowError, check_profiles
            row = await db_workflows.get(selected_workflow, pool=conn)
            if row is None:
                raise RequestError(HTTP_400, f"no workflow {selected_workflow!r}")
            try:
                definition = Workflow.from_row(row)
                await check_profiles(definition, pool=conn)
                for role, profile in definition.profiles.items():
                    if selected_profiles.get(role) and selected_profiles[role] != profile:
                        raise WorkflowError(f"the workflow {definition.name} sets the {role}'s Agent Profile to {profile}")
                    selected_profiles[role] = profile
            except WorkflowError as exc:
                raise RequestError(HTTP_400, str(exc)) from None
            task["workflow"] = definition.snapshot()
            task["budget_usd"] = definition.budget_usd
            selected_roles = [{**r, "role_key": r["key"]} for r in task["workflow"]["roles"]]
            source, source_name = "workflow", definition.name
        created = await db_tasks.create_task(**task, project_id=project["id"], pool=conn)
        if not draft and not task.get("workflow"):
            from . import live_workers as live_workers_mod
            from .session_routing import task_key
            if current_live_workers() is not None and await live_workers_mod.default_coordinator_mode(pool=conn) == "employee":
                from ..db import live_workers as db_live_workers
                await db_live_workers.set_task_coordinator(
                    task["task_id"],
                    coordinator_mode="employee",
                    coordinator_session_key=task_key(task["task_id"]).text,
                    pool=conn,
                )
        if selected_profiles:
            await db_layers.set_profile_overrides(conn, task["task_id"], selected_profiles,
                                                 chosen_by_role=profiles_chosen_by_role)
        if selected_roles:
            from ..db import task_roles as db_roles
            from .tiers.journal import JournalKind, SUMMARY_MAX_CHARS, clip
            for role in selected_roles:
                summary = f"Role {role['role_key']} v1 from the task {source} {source_name}"
                await db_roles.add_first_version(conn, task["task_id"], role["role_key"], {
                    **role, "reason": f"from {source} {source_name}", "via": source},
                    {"step_id": "", "kind": JournalKind.ROLE_DEFINED.value,
                     "summary": clip(summary, SUMMARY_MAX_CHARS), "learnings": []})
        return created, task, workspace

    try:
        if conn is not None:
            created, task, workspace = await persist(conn)
        elif (project is not None and not profiles and not lock_manager and not roles
                and workflow is None and not project.get("default_workflow")):
            created, task, workspace = await persist()
        else:
            with project_directories() as created_directories:
                async with db_connection.transaction() as transaction_conn:
                    created, task, workspace = await persist(transaction_conn)
    except asyncpg.UniqueViolationError:
        # The Manager adapter keeps its existing concurrent-create instruction.
        raise _name_taken(new_fields["name"]) from None
    except asyncpg.ForeignKeyViolationError:
        raise RequestError(HTTP_400, "an Agent Profile the task chose was removed meanwhile; choose again") from None
    if not draft:
        await db_ledger.register_task(task["task_id"], db=conn)
    work_dir = task["work_dir"]
    shown = task["title"] or task["goal_id"] or task["task_id"]
    block = (await configuration_block(task["task_id"], shown, project, work_dir, new_project is not None,
                                       workspace=workspace["check"], template=template_display,
                                       workflow=task.get("workflow"))
             if show_configuration else None)
    return {
        "task_id": task["task_id"],
        "status": db_tasks.DRAFT if draft else "init",
        "created_at": created["created_at"],
        "project_id": project["id"],
        # How it runs in its workspace, and what to know before starting it (task_workspaces.check).
        "workspace": workspace["check"],
        "project": project,
        "project_created": new_project is not None,
        "work_dir": work_dir,
        "name": shown,
        "configuration": block,
    }


async def task_workspace(data: dict[str, Any], *, work_dir: str, named: bool, project_dir: str,
                         project_mode: TaskWorkspaces, visible_to: str | None = None,
                         task_filter: db_tasks.TaskFilter | None = None,
                         pool: Any = None) -> dict[str, Any]:
    """A new task's ``workspace_mode`` (as ``data`` asks, else by ``task_workspaces.resolve_mode``) and ``base``,
    checked: the mode, the base and the workspace check, or a 400. Tasks outside ``task_filter`` or owned by
    another Manager when ``visible_to`` is set stay anonymous in the check's warnings."""
    from . import task_workspaces

    requested, base = data.get("workspace_mode"), data.get("base")
    if requested is not None and not isinstance(requested, str):
        raise RequestError(HTTP_400, "workspace_mode must be a string")
    if base is not None and (not isinstance(base, str) or len(base) > BASE_MAX_CHARS or "\n" in base):
        raise RequestError(HTTP_400, f"base must be a branch, tag or commit of at most {BASE_MAX_CHARS} characters")
    base = (base or "").strip()
    try:
        mode = task_workspaces.resolve_mode(requested=requested or None, named=work_dir if named else "",
                                            project_dir=project_dir, project_mode=project_mode)
    except ValueError as exc:
        raise RequestError(HTTP_400, str(exc)) from None
    if base and mode is not TaskWorkspaces.WORKTREE:
        raise RequestError(HTTP_400, "base is where a task's worktree starts: give it with workspace_mode worktree")
    try:
        check = await task_workspaces.check(work_dir, mode=mode, base=base, asked=bool(requested),
                                            visible_to=visible_to, task_filter=task_filter,
                                            **({"pool": pool} if pool is not None else {}))
    except task_workspaces.TaskWorkspaceError as exc:
        raise RequestError(HTTP_400, str(exc)) from None
    return {"mode": mode.value, "base": base, "check": check}


async def check_workspace(query: dict[str, str]) -> dict[str, Any]:
    """``workspaces.check``: what a new task in ``dir`` (else ``project_id``'s directory) would run in,
    with ``mode`` and ``base`` as the create form has them, and the warnings."""
    project = await _existing_project(query["project_id"]) if query.get("project_id") else None
    named = (query.get("dir") or "").strip()
    default_dir = str((project or {}).get("work_dir") or "")
    work_dir = _task_work_dir(named or None, default_dir)
    execution = ProjectExecution.from_row(project) if project is not None else ProjectExecution(
        task_workspaces=TaskWorkspaces.WORKTREE)  # a project the form is about to create
    from . import task_workspaces

    workspace = await task_workspace({"workspace_mode": query.get("mode") or None, "base": query.get("base") or None},
                                     work_dir=work_dir, named=bool(named), project_dir=default_dir,
                                     project_mode=execution.task_mode)
    default = task_workspaces.resolve_mode(requested=None, named=work_dir if named else "", project_dir=default_dir,
                                           project_mode=execution.task_mode)
    return {**workspace["check"], "default_mode": default.value, "notes_on": execution.notes_on}


async def _refuse_room_for_plugin_worker(project_id: str) -> None:
    """Turning the agent room on is refused (400) while the project's Worker profile, as its layers resolve now,
    loads DSH plugins: the sdk entry they run on has no room (the launch checks again). A per-task choice made later
    is checked when it is made."""
    from .agent_settings import load_agent_settings
    from .engine_options import NONE, PluginRefusal, check_room

    settings = await load_agent_settings(AgentType.WORKER, project_id, static=True)
    try:
        check_room(getattr(settings.profile, "engine_options", NONE), settings.profile.name, True)
    except PluginRefusal as exc:
        raise RequestError(HTTP_400, f"agent_room: {exc}") from None


async def _refuse_plugin_room(profiles: Mapping[str, str], *, project: Mapping[str, Any] | None, pool: Any) -> None:
    """A task whose Worker profile loads DSH plugins cannot have the agent room on: the sdk entry they run on has no
    room. A new project has the room on, as a project does unless it turned it off. 400 otherwise (the launch
    checks again)."""
    worker = profiles.get("worker")
    if not worker or (project is not None and not ProjectExecution.from_row(project).room_on):
        return
    from ..db import profile_registry as db_profiles
    from .engine_options import EngineOptions, PluginRefusal, check_room

    row = await db_profiles.get_profile(worker, pool=pool)
    if row is None:
        return
    try:
        check_room(EngineOptions.stored(row.get("engine_options")), str(row["name"]), True)
    except PluginRefusal as exc:
        raise RequestError(HTTP_400, f"profile_overrides.worker: {exc}") from None


async def _profile_overrides(raw: Any, *, roles: Sequence[str] = TASK_PROFILE_ROLES, pool: Any = None) -> dict[str, str]:
    """``profile_overrides``, a new task's (or a schedule's) choice of Agent Profile per role, checked as
    ``profile_choices`` checks a task's choice (by id or name), as role -> profile id; an empty or null entry
    chooses nothing."""
    if isinstance(raw, dict):
        raw = {role: None if profile == "" else profile for role, profile in raw.items()}
    chosen = await profile_choices(raw, clearing=True, field="profile_overrides", roles=roles, pool=pool)
    return {role: profile_id for role, profile_id in chosen.items() if profile_id is not None}


def task_listed(task: Mapping[str, Any]) -> dict[str, Any]:
    """A task's compact list row, also the common fields of its compact detail."""
    return {"task_id": task["id"], "name": task["name"], "status": task["status"],
            "group": db_tasks.task_group(task.get("status")).value,
            "project": task.get("project_name"), "created_at": task.get("created_at")}


async def list_tasks_page(
    *, limit: int = TASKS_PAGE, project_id: str | None = None, status: str | None = None,
    statuses: Sequence[str] | None = None,
    group: db_tasks.TaskGroup | None = None, schedule_id: str | None = None, before: str | None = None,
    manager_id: str | None = None, project_ids: Sequence[str] | None = None,
    query: str = "", compact: bool = False, search_limit: int = 200, exclude_scheduled: bool = False,
    since_days: int | None = None, sort: str = "recent", include_archived: bool = False,
) -> dict[str, Any]:
    """A console page or the Manager's compact list; keyword searches retain its bounded recent-task search.
    ``exclude_scheduled`` leaves out tasks an agent schedule created and reports how many the other filters hid.
    ``statuses`` is the union of those status filters and is not combined with ``status``. Counts stay per filter.
    Archived tasks are excluded in SQL before ``LIMIT`` unless ``include_archived`` is True.
    ``since_days`` restricts rows and counts to tasks updated/created within the last ``since_days`` days.
    ``sort='priority'`` orders by status priority (anomalous -> in progress -> waiting/pending -> completed), then
    most recent activity descending, using a composite keyset cursor for ``next_before``."""
    from ..db import managers as db_managers
    from ..db import task_archive as db_task_archive
    from ..db.connection import PoolNotInitializedError
    from ..db.llm_records import task_costs

    query = " ".join(query.split()).casefold()
    if sort not in ("recent", "priority"):
        raise RequestError(HTTP_400, f"unknown sort {sort!r}; sort accepts recent, priority")
    if since_days is not None and (isinstance(since_days, bool) or not isinstance(since_days, int) or not 1 <= since_days <= 3650):
        raise RequestError(HTTP_400, "since_days must be an integer between 1 and 3650")
    priority_cursor: tuple[int, datetime, str] | None = None
    before_id: str | None = before
    if before is not None:
        if before.startswith(db_tasks.PRIORITY_CURSOR_PREFIX):
            if sort != "priority":
                raise RequestError(HTTP_400, "priority cursor requires sort='priority'")
            try:
                priority_cursor = db_tasks.decode_priority_cursor(before)
            except ValueError:
                raise RequestError(HTTP_400, f"invalid priority cursor {before!r}") from None
            before_id = None
        elif not await db_tasks.task_exists(before):
            raise RequestError(HTTP_400, f"before must be a task id; {before!r} is not one")
    if exclude_scheduled and schedule_id is not None:
        raise RequestError(HTTP_400, "exclude_scheduled cannot be combined with schedule_id")
    if statuses is not None and status is not None:
        raise RequestError(HTTP_400, "give status or statuses, not both")
    if statuses is not None:
        if not 1 <= len(statuses) <= 10:
            raise RequestError(HTTP_400, "statuses takes 1 to 10 status filter names")
        unknown = next((name for name in statuses if name not in db_tasks.STATUS_GROUPS), None)
        if unknown is not None:
            accepted = ", ".join(db_tasks.STATUS_GROUPS)
            raise RequestError(HTTP_400, f"unknown status filter {unknown!r}; status accepts {accepted}")
    if manager_id is not None and await db_managers.get_manager(manager_id) is None:
        return {"tasks": [], "more": False} if compact else {
            "tasks": [], "counts": {}, "next_before": None, "hidden_scheduled": 0}
    excluded: list[str] | None = None
    if not include_archived:
        try:
            archived = await db_task_archive.archived_ids()
        except PoolNotInitializedError:
            archived = set()
        excluded = sorted(archived) if archived else None
    filters = {"project_id": project_id, "group": group, "schedule_id": schedule_id, "manager_id": manager_id,
               "project_ids": project_ids}
    fetch_limit = (search_limit if query else limit) if compact else limit + 1
    search = {"query": query} if query and not compact else {}
    hiding = {"exclude_scheduled": True} if exclude_scheduled else {}
    extra_filters: dict[str, Any] = {}
    if excluded:
        extra_filters["exclude_ids"] = excluded
    if since_days is not None:
        extra_filters["since_days"] = since_days
    sort_kwargs: dict[str, Any] = {}
    if sort != "recent":
        sort_kwargs["sort"] = sort
    if priority_cursor is not None:
        sort_kwargs["priority_cursor"] = priority_cursor
    page = await db_tasks.list_tasks(limit=fetch_limit, status=status, statuses=statuses, before=before_id,
                                     **filters, **search, **hiding, **extra_filters, **sort_kwargs)
    if compact:
        if query:
            page = [t for t in page if query in " ".join(
                str(t.get(key) or "") for key in ("id", "name", "requirement", "project_name", "goal_id")).casefold()]
        return {"tasks": [task_listed(task) for task in page[:limit]], "more": len(page) > limit}

    tasks = page[:limit]
    counts = await db_tasks.count_by_status(**filters, **search, **hiding, **extra_filters)
    hidden = (sum((await db_tasks.count_by_status(**filters, **search, **extra_filters)).values()) - sum(counts.values())
              if exclude_scheduled else 0)
    costs = await task_costs([t["id"] for t in tasks])
    manager_names = {m["id"]: m["name"] for m in await db_managers.list_managers(include_deleted=True)}
    result = []
    for t in tasks:
        result.append({
            "task_id": t.get("id", ""),
            "requirement": t.get("requirement", ""),
            "name": t.get("name", ""),
            "goal_id": t.get("goal_id", ""),
            "project_id": t.get("project_id", ""),
            "project_name": t.get("project_name", ""),
            "work_dir": t.get("work_dir", ""),
            # The Manager the task belongs to.
            "manager_id": t.get("manager_id") or "manager",
            "manager_name": manager_names.get(t.get("manager_id") or "manager"),
            # The task template it came from, as it said then (null for none).
            "template": t.get("template"),
            "workflow": t.get("workflow"),
            "status": t.get("status", "pending"),
            "group": db_tasks.task_group(t.get("status")).value,
            "phase": t.get("phase", "pending"),
            "planner_id": t.get("planner_id"),
            "correlation_id": t.get("correlation_id", ""),
            "created_at": t.get("created_at"),
            "updated_at": t.get("updated_at"),
            "completed_at": t.get("completed_at"),
            # The schedule that created it (null for any other task, or once the schedule is deleted).
            "schedule_id": t.get("schedule_id"),
            "schedule_name": t.get("schedule_name"),
            "continues_schedule_session": t.get("continues_schedule_session", False),
            # Execution coordinator mode (optional on TaskInfo).
            **({"coordinator_mode": t["coordinator_mode"]} if t.get("coordinator_mode") in ("planner", "employee") else {}),
            # What the task's Planner, Workers and Reviewers spent so far.
            "cost": costs.get(t.get("id", "")),
        })
    await _attach_failed_checks(result)
    next_before: str | None = None
    if len(page) > limit and tasks:
        last = tasks[-1]
        if sort == "priority":
            last_ts = last.get("updated_at") or last.get("created_at")
            if isinstance(last_ts, str):
                try:
                    last_ts = datetime.fromisoformat(last_ts)
                except ValueError:
                    last_ts = None
            if isinstance(last_ts, datetime):
                next_before = db_tasks.encode_priority_cursor(
                    db_tasks.priority_rank(last.get("status")), last_ts, str(last["id"]),
                )
            else:
                next_before = last["id"]
        else:
            next_before = last["id"]
    return {"tasks": result, "next_before": next_before, "counts": counts,
            "hidden_scheduled": hidden}


async def _attach_failed_checks(rows: list[dict[str, Any]]) -> None:
    """Name the required checks that failed, on attention rows only, and only when there is one.

    One query covers the page. The keys stay off every other row, so a list with no such failure
    is unchanged. The compact Manager list never reaches here.
    """
    attention = [row["task_id"] for row in rows
                 if row.get("group") == db_tasks.TaskGroup.ATTENTION.value and row.get("task_id")]
    if not attention:
        return
    from ..db import step_check_runs

    found = await step_check_runs.failed_required_current(attention)
    for row in rows:
        items = found.get(row["task_id"])
        if not items:
            continue
        row["failed_checks"] = [item["check_id"] for item in items]
        row["failed_check_step"] = items[0]["step_id"]


async def task_readiness(task: dict[str, Any], *, compact: bool = False) -> list[dict[str, Any]]:
    """Project step readiness and waits identically for task detail and the pipeline tool."""
    from .wait_service import waits_view

    task_id = task["id"]
    waits = await waits_view(task_id, compact=compact)
    steps = task.get("steps", [])
    if any(step.get("ready_when") is not None or step.get("accept_when") is not None for step in steps):
        from ..db import user_gates as db_user_gates
        from types import SimpleNamespace
        from .tiers.conditions import StepOutcome, evaluate, parse

        gates_by_id = {g["step_id"]: SimpleNamespace(**g) for g in await db_user_gates.list_for_task(task_id)}
        waits_by_id = {w["step_id"]: SimpleNamespace(**w) for w in waits}
        outcomes = {step["id"]: StepOutcome.from_step(SimpleNamespace(
            **step, gate=gates_by_id.get(step["id"]), wait=waits_by_id.get(step["id"]))) for step in steps}
        project = await db_projects.get_task_project(task_id)
        isolate_steps = ProjectExecution.from_row(project).isolate_steps
        for step in steps:
            step["accept_state"] = (evaluate(parse(step["accept_when"], "accept_when"), outcomes.__getitem__).value
                                    if step.get("accept_when") is not None else None)
            step["ready_state"] = (evaluate(parse(step["ready_when"], "ready_when"), outcomes.__getitem__,
                                           isolate_steps=isolate_steps and not step.get("reviews")).value
                                   if step["status"] == "pending" and step.get("ready_when") is not None else None)
    done = {step.get("id") for step in steps if step.get("status") == "verified"}
    for step in steps:
        step.setdefault("ready_when", None)
        step.setdefault("accept_when", None)
        step.setdefault("accept_state", None)
        step.setdefault("reviews", None)
        if step.get("ready_when") is None:
            step["ready_state"] = (("satisfied" if all(dep in done for dep in step.get("depends_on", [])) else "pending")
                                   if step.get("status") == "pending" else None)
    by_id = {step["id"]: step for step in steps if "id" in step}
    for wait in waits:
        step = by_id.get(wait["step_id"], {})
        if not compact or step.get("ready_when") is not None:
            wait.update({key: step.get(key) for key in ("ready_when", "ready_state")})
    return waits


_TASK_DETAIL_CACHE_TTL = 2.0
_TASK_DETAIL_CACHE_MAX = 128
# Bounded short-TTL LRU projection cache: task_id -> (expires_at, fingerprint, projected_dict)
_task_detail_cache: OrderedDict[str, tuple[float, tuple[Any, ...], dict[str, Any]]] = OrderedDict()

# Single-roundtrip child-table watermark executed in parallel with get_task_with_steps() so the 2s
# projection cache never returns stale data even when a child table (cost, gates, concurrency, room,
# overrides, layers, workspaces, advisor) is mutated directly without bumping tasks.updated_at.
_TASK_DETAIL_WATERMARK_SQL = """
SELECT
    (SELECT count(*) || ':' || COALESCE(max(id), 0) || ':' || COALESCE(sum(cost_usd), 0)
            || ':' || count(finished_at) || ':' || count(*) FILTER (WHERE status = 'running')
       FROM llm_records WHERE task_id = $1) AS llm_sig,
    (SELECT count(*) || ':' || COALESCE(max(updated_at)::text, '')
       FROM task_user_gates WHERE task_id = $1) AS gate_sig,
    (SELECT count(*) || ':' || COALESCE(max(id), 0) || ':' || COALESCE(sum(post_attempts), 0)
            || ':' || count(*) FILTER (WHERE post_state = 'sent')
            || ':' || count(*) FILTER (WHERE post_state = 'failed')
            || ':' || COALESCE(max(post_error), '')
       FROM task_user_gate_messages WHERE task_id = $1) AS gate_msg_sig,
    (SELECT count(*) || ':' || COALESCE(max(updated_at)::text, '')
       FROM task_waits WHERE task_id = $1) AS wait_sig,
    (SELECT count(*) || ':' || COALESCE(max(updated_at)::text, '')
            || ':' || COALESCE(sum(max_concurrency), 0)
       FROM agent_setting_layers) AS layer_sig,
    (SELECT count(*) || ':' || COALESCE(max(updated_at)::text, '')
       FROM agent_profiles) AS profile_sig,
    (SELECT COALESCE(string_agg(role || '=' || profile_id, ',' ORDER BY role), '')
       FROM task_profile_overrides WHERE task_id = $1) AS override_sig,
    (SELECT COALESCE(string_agg(role || '=' || max_concurrency::text, ',' ORDER BY role), '')
       FROM task_concurrency_limits WHERE task_id = $1) AS concurrency_sig,
    (SELECT COALESCE(string_agg(role || '=' || system_prompt_mode, ',' ORDER BY role), '')
       FROM task_system_prompt_modes WHERE task_id = $1) AS prompt_mode_sig,
    (SELECT COALESCE(string_agg(COALESCE(step_id, '') || ':' || role || '=' || profile_id, ',' ORDER BY step_id NULLS FIRST, role), '')
       FROM task_planner_profiles WHERE task_id = $1) AS planner_profile_sig,
    (SELECT count(*) || ':' || COALESCE(max(id), 0) || ':' || count(*) FILTER (WHERE planner_pending)
       FROM room_messages WHERE task_id = $1) AS room_sig,
    (SELECT count(*) || ':' || COALESCE(max(id), 0) || ':' || count(*) FILTER (WHERE state = 'running')
            || ':' || count(finished_at)
       FROM room_consults WHERE task_id = $1) AS room_consult_sig,
    (SELECT count(*) || ':' || COALESCE(max(id), 0)
       FROM manager_actions WHERE task_id = $1) AS action_sig,
    (SELECT count(*) || ':' || COALESCE(max(version), 0) || ':' || count(delivered_at)
       FROM task_requirement_versions WHERE task_id = $1) AS req_sig,
    (SELECT count(*) || ':' || COALESCE(max(spawn_id), 0) || ':' || count(advice)
            || ':' || count(adopted_at) || ':' || count(unlocked_at)
       FROM advisor_advice WHERE task_id = $1) AS advisor_sig,
    (SELECT count(*) || ':' || COALESCE(max(version), 0)
       FROM task_roles WHERE task_id = $1) AS role_sig,
    (SELECT COALESCE(state, '') || ':' || COALESCE(result_commit, '') || ':' || COALESCE(removed_at::text, '')
       FROM task_worktrees WHERE task_id = $1) AS worktree_sig,
    (SELECT count(*) || ':' || COALESCE(max(updated_at)::text, '')
       FROM step_workspaces WHERE task_id = $1) AS step_ws_sig,
    (SELECT COALESCE(md5(row_to_json(p)::text), '') || ':' || COALESCE(md5(row_to_json(m)::text), '')
            || ':' || COALESCE(t.delivery::text, '')
       FROM tasks t
       LEFT JOIN projects p ON p.id = t.project_id
       LEFT JOIN managers m ON m.id = COALESCE(t.manager_id, 'manager')
       WHERE t.id = $1) AS parent_sig,
    (SELECT count(*) || ':' || COALESCE(max(failure_id), 0) || ':' || COALESCE(max(reminded_at)::text, '')
       FROM step_holds WHERE task_id = $1) AS hold_sig,
    (SELECT count(*) || ':' || COALESCE(max(id), 0) || ':' || COALESCE(max(state), '') || ':' || count(ended_at)
       FROM task_network_pauses WHERE task_id = $1) AS net_pause_row_sig,
    (SELECT COALESCE(value, '') FROM system_settings WHERE key = 'engine.network_pause.enabled') AS net_pause_sig
"""


async def _task_detail_watermark(task_id: str) -> tuple[Any, ...] | None:
    """Fetch a single-roundtrip freshness watermark across all child tables read by ``task_detail``.

    Returns ``("no_pool",)`` when no PG pool is initialized (mocked unit tests) so fingerprint-based
    caching remains testable without a database, or ``None`` if a partial/migrating schema cannot
    answer the query (which safely bypasses the cache).
    """
    try:
        pool = db_connection.get_pool()
    except db_connection.PoolNotInitializedError:
        return ("no_pool",)
    try:
        row = await pool.fetchrow(_TASK_DETAIL_WATERMARK_SQL, task_id)
    except Exception:
        return None
    return tuple(row.values()) if row is not None else None


def invalidate_task_detail_cache(task_id: str | None = None) -> None:
    """Drop cached ``task_detail`` projections for ``task_id`` (or all tasks when ``None`` / ``'*'``)."""
    if task_id is None or task_id == "*":
        _task_detail_cache.clear()
        return
    _task_detail_cache.pop(task_id, None)


def _task_detail_fingerprint(raw: Mapping[str, Any]) -> tuple[Any, ...]:
    steps = raw.get("steps") or ()
    journal = raw.get("journal") or ()
    step_sig = tuple(
        (
            s.get("id"),
            s.get("status"),
            s.get("updated_at"),
            s.get("instruction"),
            s.get("role_key"),
            json.dumps(s.get("ready_when"), sort_keys=True, default=str) if s.get("ready_when") is not None else None,
            json.dumps(s.get("accept_when"), sort_keys=True, default=str) if s.get("accept_when") is not None else None,
            json.dumps(s.get("result"), sort_keys=True, default=str) if s.get("result") is not None else None,
        )
        for s in steps
    )
    return (
        raw.get("status"),
        raw.get("phase"),
        raw.get("updated_at"),
        raw.get("completed_at"),
        raw.get("attempt_ended_at"),
        raw.get("run_no"),
        raw.get("requirement"),
        raw.get("title"),
        raw.get("result_summary"),
        raw.get("error"),
        raw.get("fail_kind"),
        raw.get("work_dir"),
        raw.get("project_id"),
        raw.get("manager_id"),
        raw.get("advisor_profile_state"),
        raw.get("advisor_profile_id"),
        raw.get("advisor_profile_code"),
        raw.get("advisor_profile_reason"),
        raw.get("advice_check_profile_id"),
        raw.get("budget_usd"),
        raw.get("task_budget_usd"),
        raw.get("coordinator_mode"),
        json.dumps(raw.get("config"), sort_keys=True, default=str) if raw.get("config") is not None else None,
        json.dumps(raw.get("process_record"), sort_keys=True, default=str) if raw.get("process_record") is not None else None,
        len(journal),
        sum(1 for entry in journal if entry.get("delivered_at") is not None),
        journal[-1].get("created_at") if journal else None,
        step_sig,
    )


async def _const(value: Any) -> Any:
    return value


async def task_detail(task_id: str, *, compact: bool = False, use_cache: bool = True) -> dict[str, Any]:
    """A task's detail for the console, or its compact Manager view with the same tool contract."""
    if compact:
        raw = await db_tasks.get_task_with_steps(task_id)
        if raw is None:
            raise RequestError(HTTP_404, "task not found")
        costs, agents, waits = await asyncio.gather(
            db_llm_records.task_costs([task_id]),
            agents_view(raw),
            task_readiness(raw, compact=True),
        )
        return await _compact_task_detail(raw, cost=costs.get(task_id), agents=agents, waits=waits)

    if use_cache:
        raw, watermark = await asyncio.gather(
            db_tasks.get_task_with_steps(task_id),
            _task_detail_watermark(task_id),
        )
    else:
        raw = await db_tasks.get_task_with_steps(task_id)
        watermark = None
    if raw is None:
        raise RequestError(HTTP_404, "task not found")

    from . import admission

    fingerprint = (_task_detail_fingerprint(raw), watermark) if (use_cache and watermark is not None) else None
    if use_cache and fingerprint is not None:
        entry = _task_detail_cache.get(task_id)
        now_mono = time.monotonic()
        if entry is not None:
            expires_at, cached_fp, cached_view = entry
            if now_mono <= expires_at and cached_fp == fingerprint:
                _task_detail_cache.move_to_end(task_id)
                result = copy.deepcopy(cached_view)
                # In-memory usage_hold can toggle without touching PG; always overlay fresh state.
                usage_hold = admission.task_hold(task_id)
                if usage_hold is not None:
                    result["usage_hold"] = usage_hold.view()
                else:
                    result.pop("usage_hold", None)
                return result
            _task_detail_cache.pop(task_id, None)

    from ..db import api_clients as db_api_clients, managers as db_managers
    from ..db.agent_setting_layers import profile_overrides
    from ..db.advisor_advice import consults_view, summary_line
    from ..db.llm_records import list_task_runs
    from ..db.manager_actions import for_task as manager_actions
    from ..db.task_changes import requirement_versions
    from ..db import network_pauses, task_delivery as db_task_delivery
    from . import gate_service, network_pause_settings, profile_registry
    from .delivery_state import DeliveryRecord, delivery_status_view
    from .failure_handling import get_service
    from .room import task_view as room_task_view
    from .task_roles import roles_view, run_roles
    from .tiers.journal import progress_notes

    steps = raw.get("steps", [])
    client_id = raw.get("client_id")
    failure_service = get_service()

    async def _safe_room() -> Any:
        try:
            return await room_task_view(task_id, limit=1)
        except Exception:
            # The room's numbers are help on the page: without them, the task still shows.
            logger.warning("cannot read the room of task %s", task_id, exc_info=True)
            return None

    async def _safe_delivery() -> Any:
        try:
            return await db_task_delivery.read_delivery(task_id)
        except Exception:
            logger.debug("cannot read delivery state for task %s", task_id, exc_info=True)
            return None

    # Batch 1: all independent read-only views depending only on the primary task row.
    (
        costs,
        agents,
        waits,
        task_runs,
        consults,
        overrides,
        versions,
        actions,
        owner,
        client_names,
        roles,
        gates,
        task_workspace,
        room,
        failure_holds,
        net_pause_cfg,
        raw_delivery,
    ) = await asyncio.gather(
        db_llm_records.task_costs([task_id]),
        agents_view(raw),
        task_readiness(raw, compact=False),
        list_task_runs([task_id]),
        consults_view(task_id),
        profile_overrides(task_id),
        requirement_versions(task_id),
        manager_actions(task_id),
        db_managers.get_manager(raw.get("manager_id") or "manager", include_deleted=True),
        db_api_clients.names([client_id]) if client_id else _const({}),
        roles_view(task_id, steps),
        gate_service.gates_view(task_id),
        task_workspace_view(raw),
        _safe_room(),
        failure_service.holds_view(task_id) if failure_service is not None else _const(None),
        network_pause_settings.load(),
        _safe_delivery(),
    )

    # Batch 2: reads that depend on Batch 1 results (consults, workspace mode, pause toggle, overrides).
    consult_line, workspaces, current_pause, profile_override_views = await asyncio.gather(
        summary_line(task_id) if consults else _const(None),
        step_workspaces_view(task_id, steps, in_worktree=bool(task_workspace["worktree"])),
        network_pauses.get_with_task(task_id) if net_pause_cfg.enabled else _const(None),
        profile_registry.profile_views(overrides),
    )

    cost = costs.get(task_id)
    ran_as = run_roles(task_runs, steps)
    client_name = client_names.get(client_id) if client_id else None
    by_id = {step["id"]: step for step in steps if "id" in step}
    for gate in gates:
        step = by_id.get(gate["step_id"], {})
        gate.update({key: step.get(key) for key in ("ready_when", "ready_state")})
    if failure_holds is not None:
        from .v1_domains.task_failures import hold_view
        failure_holds = [hold_view(row) for row in failure_holds]
    status = raw.get("status", "pending")
    phase = raw.get("phase", "pending")
    network_pause = None
    if current_pause is not None and current_pause["pause"] is not None:
        network_pause = current_pause["pause"]
        status = current_pause["status"]
        phase = current_pause["phase"]
        if status in db_tasks.ACTIVE_STATUSES:
            # The pause is durable before the TaskRouter consumes the Planner's status message.
            phase = "waiting" if network_pause["state"] == network_pauses.State.PAUSED else "waiting_user"
    # A turn of this task that account admission holds for usage now: typed, beside the activity text.
    usage_hold = admission.task_hold(task_id)
    delivery_view = None
    if raw_delivery is not None:
        try:
            delivery_record = DeliveryRecord.from_json(raw_delivery)
            if delivery_record is not None and delivery_record.run_no == raw.get("run_no"):
                delivery_view = delivery_status_view(delivery_record)
        except Exception:
            logger.debug("cannot decode delivery state for task %s", task_id, exc_info=True)
    projected = {
        **({"holds": failure_holds} if failure_holds is not None else {}),
        **({"network_pause": network_pauses.view(network_pause)} if network_pause is not None else {}),
        **({"usage_hold": usage_hold.view()} if usage_hold is not None else {}),
        **({"delivery": delivery_view} if delivery_view is not None else {}),
        "task_id": raw.get("id", ""),
        "requirement": raw.get("requirement", ""),
        "name": raw.get("name", ""),
        "title": raw.get("title") or "",
        # Every version of an edited requirement, oldest first (none for one never edited): version, text, via,
        # created_at, delivered_at (when the Planner had the edit in a turn).
        "requirement_versions": versions,
        # What the user added to the task while it ran, oldest first: text, via, created_at, delivered_at.
        "supplements": [{"text": entry["summary"], "via": entry.get("via") or "", "created_at": entry["created_at"],
                         "delivered_at": entry.get("delivered_at")}
                        for entry in raw.get("journal", []) if entry.get("kind") == "supplement"],
        # What the Manager did to the task through its tools, or asked the user to confirm, newest first.
        "manager_actions": actions,
        # The Manager the task belongs to, and the task template it was created from (as it said then), or null.
        "manager_id": raw.get("manager_id") or "manager",
        "manager_name": owner["name"] if owner else None,
        "template": raw.get("template"),
        "workflow": raw.get("workflow"),
        # The API client the task was created through (also a revoked one), or null.
        "client": {"id": client_id, "name": client_name} if client_id and client_name else None,
        "goal_id": raw.get("goal_id", ""),
        "project_id": raw.get("project_id", ""),
        "project_name": raw.get("project_name", ""),
        "status": status,
        "group": db_tasks.task_group(status).value,
        "phase": phase,
        "planner_id": raw.get("planner_id"),
        "correlation_id": raw.get("correlation_id", ""),
        "work_dir": raw.get("work_dir", ""),
        "config": raw.get("config", {}),
        # The Agent Profile the task chose for some of its roles, over the layers (agent_settings.Layer.TASK).
        "profile_overrides": profile_override_views,
        # Each task role's Agent Profile, and its Workers' and Reviewers' concurrency, with where each comes from;
        # the task's own choices are source "task" (projects.agents_view).
        "agents": agents,
        # The roles the task's Planner defined for its steps (current version, earlier versions, the steps that
        # name each, its numbers), and the built-in Worker's and Reviewer's numbers (task_roles.roles_view).
        "roles": roles["roles"],
        "builtin_role_stats": roles["builtin"],
        # The user gates of its plan, in plan order: state, agenda, findings, how each closed, and whom each
        # waiting one waits for (gate_service.gate_view); their discussions are at .../gates/<step>/messages.
        "gates": gates,
        # Wait steps in plan order, with their check, timing and latest result (wait_service.wait_view).
        # Only waiting rows accept .../waits/<step>/resume or /cancel; the Planner settles moved rows.
        "waits": waits,
        # Its workspace: the directory it names, how it runs there, and the worktree it runs in (its branch,
        # where it started, the commands that take the work over), null for none (task_workspaces).
        "task_workspace": task_workspace,
        # Its steps' worktrees, in a project with step workspaces (null when it had none): where its branch
        # started, each worktree oldest first, and the commands that undo the task's commits (none for a task
        # in a worktree of its own: they would change its branch, not the user's).
        "step_workspaces": workspaces,
        # Its agent room in numbers: whether its project has it on, its messages by kind and its unanswered
        # questions, and each step's (sent, received, unanswered); the messages are at .../room.
        "room": {**{key: room[key] for key in ("enabled", "counts", "by_step")},
                 "consults": {k: v for k, v in room["consults"].items() if k != "list"}} if room else None,
        # The role each Worker and Reviewer run that ran as one ran as, by agent id (task_roles.run_roles); only
        # in a task with such runs.
        **({"run_roles": ran_as} if ran_as else {}),
        # Its Planner's consults of the advisor, oldest first (advisor_advice.consults_view); also shown with a
        # typed summary line when the task's advisor state is off so skipped checkpoints are never mislabeled.
        **({"advisor": {"consults": consults, "summary": consult_line or ""}} if consults else (
            {"advisor": {"consults": [], "summary": _off_advisor_summary(raw)}}
            if raw.get("advisor_profile_state") == "off" else {})),
        "origin_channel_id": raw.get("origin_channel_id", ""),
        "result_summary": raw.get("result_summary"),
        "process_record": raw.get("process_record"),
        "error": raw.get("error"),
        "fail_kind": raw.get("fail_kind"),  # "task_budget": it failed at its project's task spend cap
        # The task's spend cap as the Planner enforces it (its own, else its project's); null for none.
        "task_budget_usd": ProjectExecution.from_row(
            {"id": raw.get("project_id"), "task_budget_usd": raw.get("task_budget_usd")}).task_budget_usd,
        # The task's own cap (a scheduled run's), raised alone when it continues at its cap; null for none.
        "own_budget_usd": raw.get("budget_usd"),
        "schedule_id": raw.get("schedule_id"),
        "schedule_name": raw.get("schedule_name"),
        "continues_schedule_session": raw.get("continues_schedule_session", False),
        **({"coordinator_mode": raw["coordinator_mode"]} if raw.get("coordinator_mode") in ("planner", "employee") else {}),
        "created_at": raw.get("created_at"),
        "updated_at": raw.get("updated_at"),
        "completed_at": raw.get("completed_at"),
        "attempt_ended_at": raw.get("attempt_ended_at"),
        "steps": steps,
        # The task journal, oldest first: an entry per accepted step with its summary and learnings.
        "journal": raw.get("journal", []),
        # The Planner's progress notes (journal kind progress), newest first: done, now, next, risks, estimate, at.
        "progress": progress_notes(raw.get("journal", [])),
        # What the task spent: the total, by role (room consults included), and the run count.
        "cost": cost,
    }
    if use_cache and fingerprint is not None and not net_pause_cfg.enabled and failure_holds is None:
        _task_detail_cache[task_id] = (time.monotonic() + _TASK_DETAIL_CACHE_TTL, fingerprint, copy.deepcopy(projected))
        _task_detail_cache.move_to_end(task_id)
        while len(_task_detail_cache) > _TASK_DETAIL_CACHE_MAX:
            _task_detail_cache.popitem(last=False)
    return projected


def step_condition_view(step: Mapping[str, Any], labels: Mapping[str, str]) -> dict[str, Any]:
    """The Manager's condition fields, absent on steps without a condition."""
    from .tiers.conditions import parse, render, to_json

    fields = {}
    for name in ("ready", "accept"):
        if step.get(f"{name}_when") is not None:
            fields[f"{name}_when_text"] = render(parse(to_json(
                parse(step[f"{name}_when"], f"{name}_when"), labels), f"{name}_when"))
            fields[f"{name}_state"] = step.get(f"{name}_state")
    if step.get("reviews") is not None:
        fields["reviews"] = labels.get(step["reviews"], step["reviews"])
    return fields


def step_review_view(step: Mapping[str, Any]) -> dict[str, Any]:
    """Bounded panel-seat evidence for the Manager; ordinary steps keep their existing shape."""
    from types import SimpleNamespace

    from .tiers.conditions import State, StepOutcome
    from .tiers.journal import clip

    if not step.get("reviews"):
        return {}
    result = step.get("result") or {}
    findings = result.get("findings") or []
    passed = StepOutcome.from_step(SimpleNamespace(kind="review", status=step.get("status"), result=result)).passed
    # Reasons are separate so adjudications beyond the five findings shown remain visible.
    reasons = [{"where": clip(f.get("where"), 120), "reason": clip(f["reason"], 300)}
               for f in findings if f.get("reason")][:5]
    return {"verdict": {State.SATISFIED: "pass", State.UNSATISFIABLE: "fail", State.PENDING: "pending"}[passed],
            "blocking": sum(f.get("severity") == "blocking" for f in findings),
            "suggestions": sum(f.get("severity") == "suggestion" for f in findings),
            "findings": [{"level": f.get("severity"), "where": clip(f.get("where"), 120),
                          "text": clip(f.get("text"), 200)} for f in findings[:5]],
            **({"reasons": reasons} if reasons else {})}


async def _compact_task_detail(task: dict[str, Any], *, cost: dict[str, Any] | None, agents: dict[str, Any],
                               waits: list[dict[str, Any]]) -> dict[str, Any]:
    from ..db import task_changes as db_changes, task_roles as db_roles, user_gates as db_user_gates
    from .tiers.journal import clip
    from .workflow_reporting import process_record_text

    labels = {s["id"]: s.get("step_key") or s["id"] for s in task.get("steps") or [] if "id" in s}
    task_id = task["id"]
    journal = task.get("journal") or []
    supplements = [entry for entry in journal if entry.get("kind") == db_changes.SUPPLEMENT]
    progress = [entry for entry in journal if entry.get("kind") == "progress"]
    result = task.get("result_summary") or ""
    project_row, current_roles, task_gates = await asyncio.gather(
        db_projects.get_task_project(task_id) if result else _const(None),
        db_roles.current(task_id),
        db_user_gates.list_for_task(task_id),
    )
    if result and (project_row or {}).get("advisor") != "on":
        # What the model sees leaves out the advisor while its project has it off (the advisor RFC, section 13);
        # the task's page keeps its history.
        from ..db.advisor_advice import without_summary

        result = without_summary(result)
    roles = [{"id": r["role_key"], "kind": r["kind"], "version": r["version"]} for r in current_roles]
    gates = [task_gate_view(g) for g in task_gates if g.get("state") != "pending"]
    return {
        **task_listed(task),
        "workflow": task.get("workflow"),
        "phase": task.get("phase"),
        "work_dir": task.get("work_dir"),
        "requirement": task.get("requirement"),
        "steps": [{"step": s.get("step_key") or s.get("id"), "status": s.get("status"),
                   "kind": s.get("kind") or "work",
                   **step_condition_view(s, labels),
                   **step_review_view(s),
                   "instruction": clip(s.get("instruction") or "", 200),
                   # The roles its Planner defined that the step runs as and is reviewed by, when it has them.
                   **({"role": s["role_key"]} if s.get("role_key") else {}),
                   **({"review_roles": [item["role"] if item.get("required") is not False
                                        else {"role": item["role"], "required": False}
                                        for item in s["review_roles"]]} if s.get("review_roles") else {})}
                  for s in task.get("steps") or []],
        "waits": waits,
        # The roles the task's Planner defined, when it has any (task_roles).
        **({"roles": roles} if roles else {}),
        "supplements": [{"text": clip(entry["summary"], 300), "delivered": entry.get("delivered_at") is not None}
                        for entry in supplements],
        "latest_progress": progress[-1]["summary"] if progress else None,
        "result": clip(result or task.get("error") or "", 1_000) or None,
        **({"process_record": process_record_text(task["process_record"])} if task.get("process_record") else {}),
        "cost_usd": (cost or {}).get("cost_usd"),
        # Historical explorer spend stays visible after the project switch is turned off.
        **({"cost_by_role": cost["by_role"]}
           if cost and cost.get("by_role", {}).get("explorer", {}).get("runs", 0) else {}),
        # How many of its Workers and Reviewers run at once, with the source; its own limits (task).
        "concurrency": {role: view["concurrency"] for role, view in agents["roles"].items()
                        if "concurrency" in view},
        # Its user gates (looper_task_gate_reply answers one that waits for the user), when it has any.
        **({"gates": gates} if gates else {}),
    }


def task_gate_view(gate: Mapping[str, Any]) -> dict[str, Any]:
    """A gate as looper_tasks shows it: its label, state, topic, questions (the open ones' options), and how it
    closed."""
    from .tiers.journal import clip

    view: dict[str, Any] = {"gate": gate["step_key"], "state": gate["state"], "topic": clip(gate["topic"], 200),
                            "questions": [{"id": item.get("id"), "question": clip(str(item.get("question") or ""), 200),
                                           "status": item.get("status"),
                                           **({"options": item["options"]} if item.get("options") else {}),
                                           **({"answer": clip(str(item["answer"]), 200)} if item.get("answer")
                                              else {})}
                                          for item in gate.get("agenda") or []]}
    if gate["state"] in ("open", "discussing"):
        view["waiting_for"] = "planner" if gate.get("waiting_for_planner") else "user"
    if gate.get("summary"):
        view["summary"] = gate["summary"]
    if gate.get("resolution"):
        view["resolution"] = clip(gate["resolution"], 300)
    return view


async def task_workspace_view(task: dict[str, Any]) -> dict[str, Any]:
    from ..db import task_worktrees as db_task_worktrees
    from .task_workspaces import TaskWorktree

    row = await db_task_worktrees.get(str(task["id"]))
    return {"workspace_dir": task.get("workspace_dir") or task.get("work_dir") or "",
            "mode": task.get("workspace_mode") or "in_place", "base": task.get("workspace_base") or "",
            "worktree": TaskWorktree.from_row(row).view() if row is not None else None}


async def step_workspaces_view(task_id: str, steps: list[dict[str, Any]], *,
                               in_worktree: bool = False) -> dict[str, Any] | None:
    from ..db import step_workspaces as db_step_workspaces
    from . import step_workspaces

    rows = await db_step_workspaces.list_for_task(task_id)
    if not rows:
        return None
    start = await db_step_workspaces.task_start(task_id)
    view = step_workspaces.task_view(task_id, rows, start_branch=start[0], start_commit=start[1],
                                     step_keys={str(s["id"]): str(s.get("step_key") or "") for s in steps})
    return {**view, "undo": []} if in_worktree else view


async def move_task(task_id: str, data: dict[str, Any], task_router: TaskRouter) -> dict[str, Any]:
    """Move a task, whatever its status, to another project; a live task follows."""
    project_id = data.get("project_id")
    if not isinstance(project_id, str) or not project_id:
        raise RequestError(HTTP_400, "project_id is required")
    project = await _existing_project(project_id)
    if not await db_tasks.set_task_project(task_id, project_id):
        raise RequestError(HTTP_404, "task not found")
    task_router.set_task_project(task_id, project_id)
    return {"task_id": task_id, "project_id": project_id, "project_name": project["name"]}


_live_workers_pool: Any = None


def set_live_workers(pool: Any) -> None:
    """Register the server's active ``LiveWorkerPool`` for task creation, start, control, and quick squad."""
    global _live_workers_pool
    _live_workers_pool = pool


def current_live_workers() -> Any:
    """Return the active ``LiveWorkerPool`` wired by ``looper serve``, or None."""
    return _live_workers_pool


async def _record_employee_task_activity(
    task_id: str,
    summary: str,
    *,
    kind: str = "phase",
    live_workers: Any = None,
) -> None:
    """Record a task-level lifecycle activity row for employee tasks and fan out via broadcaster."""
    from ..db import activity as db_activity

    seq: int | None = None
    try:
        seq = await db_activity.insert_activity(
            task_id=task_id,
            worker="coordinator",
            kind=kind,
            category=db_activity.ActivityCategory.PROGRESS,
            summary=summary,
        )
    except Exception:
        logger.debug("failed to record employee task activity for %s", task_id, exc_info=True)
        return
    lw = live_workers if live_workers is not None else current_live_workers()
    broadcaster = getattr(lw, "broadcaster", None) if lw is not None else None
    if broadcaster is not None and isinstance(seq, int) and seq > 0:
        try:
            published_event: dict[str, Any] = {"kind": kind, "summary": summary, "worker": "coordinator"}
            activity_row: dict[str, Any] = {
                **published_event,
                "seq": seq,
                "task_id": task_id,
                "metadata": None,
                "input_tokens": None,
                "output_tokens": None,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            broadcaster.publish(task_id, published_event, activity_row=activity_row)
        except Exception:
            logger.debug("failed to broadcast employee task activity for %s", task_id, exc_info=True)


async def _wake_employee_coordinator(
    bus: MessageBus,
    task: Mapping[str, Any],
    *,
    coord_key: str,
    reason: str,
    note: str = "",
) -> None:
    import uuid
    from ..db.chat import task_thread
    from .managers_api import DEFAULT_MANAGER_ID
    from .message import channel_address, manager_address

    task_id = str(task["id"])
    manager_id = str(task.get("manager_id") or DEFAULT_MANAGER_ID)
    title = str(task.get("title") or task.get("name") or task_id).strip()
    req = str(task.get("requirement") or "").strip()
    work_dir = str(task.get("work_dir") or "").strip()
    lines = [f"[EMPLOYEE TASK {reason.upper()} — {task_id}] {title}"]
    if work_dir:
        lines.append(f"Workspace: {work_dir}")
    if note:
        lines.append(note)
    lines.append(
        "Coordination rule: if you dispatch workers with looper_worker_start/send, summarize your action and end "
        "this turn immediately (Looper wakes you automatically when workers finish or fail). If you handle this "
        f"task directly without starting workers, or all workers have finished and no user input is required, call "
        f"looper_task_finish(task_id='{task_id}', status='completed', summary=...) before ending this turn. Never "
        "call runtime built-in schedule/timer/sleep tools inside a turn."
    )
    if req:
        lines.extend(["", req])
    reply_id = f"emp-{uuid.uuid4().hex[:12]}:reply"
    envelope = MessageEnvelope.create(
        source=channel_address("web", "channel-web"),
        target=manager_address(manager_id),
        message_type=MessageType.USER_MESSAGE,
        payload={
            "text": "\n".join(lines),
            "channel_context": {"session_id": coord_key, "task_id": task_id},
        },
        metadata={
            "origin_channel_id": "channel-web",
            "task_id": task_id,
            "target_session_key": coord_key,
            "reply_route": {"session_id": task_thread(task_id), "message_id": reply_id},
            "live_worker_wake": {"task_id": task_id, "reason": reason},
        },
    )
    await bus.publish(envelope)


async def start_ready_task(task_id: str, bus: MessageBus, source: AgentAddress, *, pool: Any = None,
                           live_workers: Any = None) -> dict[str, Any]:
    """Start a ready task: in ``employee`` mode wakes the owning Digital Employee directly; otherwise sends
    ``TASK_START`` to ``TaskRouter``."""
    from .tiers.task_manager import current_pool
    if (manager_pool := current_pool()) and manager_pool.in_turn(task_id):
        raise RequestError(HTTP_409, "the task Manager is working in this task: stop its turn first")
    task = await db_tasks.get_task(task_id, **({"pool": pool} if pool is not None else {}))
    if task is None:
        raise RequestError(HTTP_404, "task not found")
    if task["status"] not in (db_tasks.READY, db_tasks.DRAFT):
        raise RequestError(HTTP_400, f"the task is {task['status']}, not ready: only a task that was created and "
                                     "never started can be started")
    if task["status"] == db_tasks.DRAFT:
        if not (task.get("requirement") or "").strip():
            raise RequestError(HTTP_400, "a draft needs a requirement before it starts")
        if not (task.get("work_dir") or "").strip():
            raise RequestError(HTTP_400, f"task {task_id} has no directory: set one with looper_task_update first")

    lw = live_workers if live_workers is not None else current_live_workers()
    use_employee = task.get("coordinator_mode") == "employee"
    if not use_employee and lw is not None and not task.get("workflow"):
        from . import live_workers as live_workers_mod
        use_employee = await live_workers_mod.default_coordinator_mode(pool=pool) == "employee"

    if use_employee:
        from .session_routing import task_key

        coord_key = str(task.get("coordinator_session_key") or task_key(task_id).text)
        try:
            claimed = await db_tasks.claim_employee_task_start(
                task_id,
                coordinator_session_key=coord_key,
                pool=pool,
            )
        except db_connection.PoolNotInitializedError:
            if getattr(db_tasks.update_task_status, "__module__", "") == "looper.db.tasks":
                raise
            await db_tasks.update_task_status(task_id, "executing", notify=False)
            claimed = {
                **task,
                "status": "executing",
                "coordinator_mode": "employee",
                "coordinator_session_key": coord_key,
            }
        if claimed is None:
            current = await db_tasks.get_task(task_id, **({"pool": pool} if pool is not None else {}))
            if current is None:
                raise RequestError(HTTP_404, "task not found")
            if (current.get("config") or {}).get("intent_rule_bound") and current["status"] in (db_tasks.READY, db_tasks.DRAFT):
                raise RequestError(HTTP_409, "the rule task has been revoked")
            raise RequestError(
                HTTP_409,
                f"the task is {current['status']}, not ready: only a task that was created and "
                "never started can be started",
            )
        if lw is not None:
            if hasattr(lw, "cancel_pending_wakes"):
                lw.cancel_pending_wakes(task_id)
            if hasattr(lw, "stop_coordinator"):
                await lw.stop_coordinator(str(claimed.get("manager_id") or "manager"), coord_key, via="task_start")
            await _stop_live_workers_for_run(lw, task_id, action="release", run_no=claimed.get("run_no"))
            await _notify_live_workers_task_started(lw, task_id, run_no=claimed.get("run_no"))
        await _record_employee_task_activity(task_id, "Task started (employee mode)", live_workers=lw)
        await _wake_employee_coordinator(bus, claimed, coord_key=coord_key, reason="task_start")
    elif (task.get("config") or {}).get("intent_rule_bound"):
        from ..db import intent_rule_execution
        from ..db.connection import _connection
        async with _connection(pool or db_connection.get_pool()) as conn, conn.transaction():
            await conn.fetchrow("SELECT id FROM tasks WHERE id=$1 FOR UPDATE", task_id)
            execution = await intent_rule_execution.get_execution(conn, task_id=task_id, lock=True)
            if execution is None or execution["revoke_state"] != "none":
                raise RequestError(HTTP_409, "the rule task has been revoked")
            await conn.fetchrow("SELECT task_id FROM intent_rule_task_starts WHERE task_id=$1 FOR UPDATE", task_id)
            await bus.publish(MessageEnvelope.create(source=source, target=TASK_ROUTER_ADDRESS,
                message_type=MessageType.TASK_START, payload={"task_id": task_id}))
    else:
        await bus.publish(MessageEnvelope.create(
            source=source, target=TASK_ROUTER_ADDRESS, message_type=MessageType.TASK_START, payload={"task_id": task_id},
        ))
    if task["status"] == db_tasks.DRAFT:
        await db_ledger.register_task(task_id, db=pool)
    from .ops import optional_capabilities

    await optional_capabilities.desktop_revoke_on_background(f"taskmgr:{task_id}")
    return {"started": task_id, "project_id": task["project_id"]}


async def check_task_control(task_id: str, action: str, *, pool: Any = None,
                             start_pending: bool = False,
                             expected_run_no: int | None = None) -> dict[str, Any]:
    """The task when its state allows a control action, also used before asking for confirmation."""
    task = await db_tasks.get_task(task_id, **({"pool": pool} if pool is not None else {}))
    if task is None:
        raise RequestError(HTTP_404, f"no task {task_id}: find its id with looper_tasks")
    status = task["status"]
    if action == "stop":
        if status not in db_tasks.ACTIVE_STATUSES and not (start_pending and status in (db_tasks.READY, db_tasks.DRAFT)):
            raise RequestError(HTTP_409, f"task {task_id} is {status}: only a running task can be stopped")
        if expected_run_no is not None and task.get("run_no") != expected_run_no:
            raise TaskRunChanged(task_id, expected_run_no, task.get("run_no"))
    elif action == "cancel":
        if db_tasks.task_group(status) not in (db_tasks.TaskGroup.IN_PROGRESS, db_tasks.TaskGroup.NEEDS_YOU):
            raise RequestError(HTTP_409, f"task {task_id} is {status}: only a running task can be cancelled")
        if expected_run_no is not None and task.get("run_no") != expected_run_no:
            raise TaskRunChanged(task_id, expected_run_no, task.get("run_no"))
    elif action in ("restart", "start_over"):
        if status not in db_tasks.RESTARTABLE_STATUSES:
            raise RequestError(HTTP_409, f"task {task_id} is {status}: restart and start_over run a stopped, "
                                         "failed or cancelled task again (a ready one starts with action start)")
        if not (task.get("work_dir") or "").strip():
            raise RequestError(HTTP_400, f"task {task_id} has no directory: set one with looper_task_update first")
    else:
        raise RequestError(HTTP_400, f"unknown task control action {action!r}")
    return task


async def control_task(task_id: str, action: str, bus: MessageBus, source: AgentAddress, *,
                       by: CancelBy = CancelBy.USER, operator_actor: str | None = None,
                       expected_run_no: int | None = None,
                       task_router: Any = None,
                       live_workers: Any = None,
                       scheduler: Any = None) -> None:
    """Check a stop, cancel or restart and dispatch it to either the ``employee`` lifecycle or ``TaskRouter``."""
    # Snapshot before reading the row. The router may finish the start while the read is in flight.
    start_pending = action == "stop" and bus.has_pending_task_start(task_id)
    task = await check_task_control(task_id, action, start_pending=start_pending, expected_run_no=expected_run_no)

    lw = live_workers if live_workers is not None else current_live_workers()
    use_employee = task.get("coordinator_mode") == "employee"
    pending_employee_coord_key: str | None = None
    if (
        not use_employee
        and action in ("restart", "start_over")
        and lw is not None
        and not task.get("workflow")
    ):
        from . import live_workers as live_workers_mod

        if await live_workers_mod.default_coordinator_mode() == "employee":
            from .session_routing import task_key

            # Defer the DB switch until reset_task_for_restart atomically claims the row so a 409 race
            # leaves a live legacy Planner task's coordinator_mode untouched.
            pending_employee_coord_key = str(task.get("coordinator_session_key") or task_key(task_id).text)
            use_employee = True

    if use_employee:
        from ..db import live_workers as db_live_workers, task_outcomes as db_task_outcomes
        from .session_routing import task_key

        sched = scheduler if scheduler is not None else (getattr(lw, "scheduler", None) if lw is not None else None)
        if action in ("stop", "cancel"):
            target_run_no = expected_run_no if expected_run_no is not None else task.get("run_no")
            allowed_statuses = (
                db_tasks.ACTIVE_STATUSES
                if action == "stop"
                else tuple(
                    s for s in db_tasks.STATUS_GROUPS
                    if db_tasks.task_group(s) in (db_tasks.TaskGroup.IN_PROGRESS, db_tasks.TaskGroup.NEEDS_YOU)
                )
            )
            try:
                claimed_stop = await db_tasks.claim_task_stop(
                    task_id,
                    expected_run_no=target_run_no,
                    allowed_statuses=allowed_statuses,
                )
            except db_connection.PoolNotInitializedError:
                if getattr(db_tasks.update_task_status, "__module__", "") == "looper.db.tasks":
                    raise
                claimed_stop = dict(task)
            if claimed_stop is None:
                current = await db_tasks.get_task(task_id)
                if (
                    current is not None
                    and current["status"] in db_tasks.ACTIVE_STATUSES
                    and target_run_no is not None
                    and current.get("run_no") != target_run_no
                ):
                    raise TaskRunChanged(task_id, target_run_no, current.get("run_no"))
                cur_status = current["status"] if current is not None else "missing"
                verb = "stopped" if action == "stop" else "cancelled"
                raise RequestError(HTTP_409, f"task {task_id} is {cur_status}: only a running task can be {verb}")

            stop_event = asyncio.Event()
            _employee_stop_inflight[task_id] = stop_event
            try:
                coord_key = str(claimed_stop.get("coordinator_session_key") or task_key(task_id).text)
                manager_id = str(claimed_stop.get("manager_id") or "manager")
                if lw is not None:
                    if hasattr(lw, "cancel_pending_wakes"):
                        lw.cancel_pending_wakes(task_id)
                    if hasattr(lw, "stop_coordinator"):
                        await lw.stop_coordinator(manager_id, coord_key, via=f"task_{action}")
                    await _stop_live_workers_for_run(lw, task_id, action="release", run_no=target_run_no)
                else:
                    active = await db_live_workers.list_dispatches(
                        task_id=task_id,
                        states=("starting", "working", "idle", "stopping"),
                    )
                    for row in active:
                        await db_live_workers.update_dispatch(
                            str(row["id"]),
                            {"state": "released", "idle_expires_at": None, "ended_at": datetime.now(timezone.utc)},
                        )
                new_status = "stopped" if action == "stop" else "cancelled"
                stop_cause = (
                    "user_stop"
                    if action == "stop"
                    else ("manager_cancel" if by is CancelBy.MANAGER else "user_cancel")
                )
                updated = await db_tasks.update_task_status(
                    task_id, new_status, notify=False, expected_run_no=target_run_no,
                )
                if not updated:
                    current = await db_tasks.get_task(task_id)
                    if (
                        current is not None
                        and target_run_no is not None
                        and current.get("run_no") != target_run_no
                    ):
                        raise TaskRunChanged(task_id, target_run_no, current.get("run_no"))
                    cur_status = current["status"] if current is not None else "missing"
                    verb = "stopped" if action == "stop" else "cancelled"
                    raise RequestError(HTTP_409, f"task {task_id} is {cur_status}: only a running task can be {verb}")
                await _record_employee_task_activity(
                    task_id,
                    f"Task {new_status} by operator",
                    live_workers=lw,
                )
                try:
                    await db_task_outcomes.record_outcomes([task_id], new_status, stop_cause)
                except Exception:
                    logger.debug("could not record task_outcomes for employee %s on %s", action, task_id, exc_info=True)
                if _accepts_kwarg(db_tasks._task_ended, "run_no"):
                    await db_tasks._task_ended(task_id, run_no=target_run_no)
                else:
                    await db_tasks._task_ended(task_id)
                if sched is not None and hasattr(sched, "task_ended"):
                    try:
                        await sched.task_ended(task_id, new_status)
                    except Exception:
                        logger.warning("task %s: scheduler.task_ended failed on %s", task_id, action, exc_info=True)
                return
            finally:
                if _employee_stop_inflight.get(task_id) is stop_event:
                    _employee_stop_inflight.pop(task_id, None)
                stop_event.set()

        # Wait for any in-flight employee stop/cancel on this task to settle before claiming a restart.
        inflight = _employee_stop_inflight.get(task_id)
        if inflight is not None:
            await inflight.wait()
            task = await check_task_control(task_id, action, expected_run_no=expected_run_no)

        # restart / start_over in employee mode: atomically claim, clear terminal fields, and migrate
        # coordinator_mode in one transaction so a crash cannot leave a dual-coordinator recovery state.
        restart_kwargs: dict[str, Any] = {
            "keep_steps": (action != "start_over"),
            "expected_status": str(task["status"]),
            "status": "executing",
            "phase": "pending",
            "notify": False,
        }
        if pending_employee_coord_key is not None and _accepts_kwarg(db_tasks.reset_task_for_restart, "coordinator_mode"):
            restart_kwargs["coordinator_mode"] = "employee"
            restart_kwargs["coordinator_session_key"] = pending_employee_coord_key
        claimed = await db_tasks.reset_task_for_restart(task_id, **restart_kwargs)
        if not claimed:
            current = await db_tasks.get_task(task_id)
            cur_status = current["status"] if current is not None else "missing"
            raise RequestError(
                HTTP_409,
                f"task {task_id} is {cur_status}: restart and start_over run a stopped, "
                "failed or cancelled task again (a ready one starts with action start)",
            )
        if pending_employee_coord_key is not None:
            await db_live_workers.set_task_coordinator(
                task_id,
                coordinator_mode="employee",
                coordinator_session_key=pending_employee_coord_key,
            )
            task = {
                **task,
                "coordinator_mode": "employee",
                "coordinator_session_key": pending_employee_coord_key,
            }
        from .ops import optional_capabilities

        await optional_capabilities.desktop_revoke_on_background(f"taskmgr:{task_id}")
        if operator_actor is not None:
            from .failure_handling import get_service

            service = get_service()
            if service is not None and service.mode.value == "act":
                await service.operator_reset(task_id, operator=True, actor=operator_actor)
        coord_key = str(task.get("coordinator_session_key") or task_key(task_id).text)
        manager_id = str(task.get("manager_id") or "manager")
        new_run_no = int(task.get("run_no") or 1) + 1
        if lw is not None:
            if hasattr(lw, "cancel_pending_wakes"):
                lw.cancel_pending_wakes(task_id)
            if hasattr(lw, "stop_coordinator"):
                await lw.stop_coordinator(manager_id, coord_key, via=f"task_{action}")
            try:
                await _stop_live_workers_for_run(
                    lw,
                    task_id,
                    action="kill" if action == "start_over" else "release",
                    run_no=int(task.get("run_no") or 1),
                )
            except Exception:
                logger.warning("task %s: stop_workers failed during %s; proceeding with coordinator wake", task_id, action, exc_info=True)
            await _notify_live_workers_task_started(lw, task_id, run_no=new_run_no)
        await _record_employee_task_activity(
            task_id,
            "Task started over (employee mode)" if action == "start_over" else "Task restarted (employee mode)",
            live_workers=lw,
        )
        note = (
            "Task was started over from scratch by the operator; previous worker handles were cleared."
            if action == "start_over"
            else "Task was restarted; resume coordination from the current workspace state."
        )
        restarted_task = {
            **task,
            "status": "executing",
            "phase": "pending",
            "run_no": new_run_no,
        }
        await _wake_employee_coordinator(bus, restarted_task, coord_key=coord_key, reason=action, note=note)
        return

    message_type = {"stop": MessageType.TASK_STOP, "cancel": MessageType.TASK_CANCEL,
                    "restart": MessageType.TASK_RESTART, "start_over": MessageType.TASK_RESTART}[action]
    payload: dict[str, Any] = {"task_id": task_id}
    metadata = ({"cancel_by": by.value, **({STOP_RUN_NO: task["run_no"]} if "run_no" in task else {})}
                if action == "cancel" else None)
    if action == "stop":
        target_run_no = expected_run_no if expected_run_no is not None else task["run_no"]
        metadata = {STOP_RUN_NO: target_run_no}
        if getattr(task_router, "_running", False):
            metadata["reply_requested"] = True
            envelope = MessageEnvelope.create(
                source=source, target=TASK_ROUTER_ADDRESS, message_type=message_type, payload=payload,
                metadata=metadata,
            )
            reply = await bus.request(envelope, timeout=30.0)
            if reply.payload.get("stopped") is not True:
                if reply.payload.get("reason") == "run_changed":
                    raise TaskRunChanged(task_id, target_run_no, reply.payload.get("current_run_no"))
                if reply.payload.get("reason") == "persist_failed":
                    detail = reply.payload.get("error") or "database update failed"
                    raise RequestError(
                        HTTP_503,
                        f"task {task_id} was stopped in memory but failed to persist stopped status: {detail}",
                    )
                status = reply.payload.get("status") or "not active"
                raise RequestError(HTTP_409, f"task {task_id} is {status}: only a running task can be stopped")
            return
        # No live router to wait for: revoke this run's send authorization immediately before publishing stop.
        from .channels.outbound import revoke_send_authorization

        revoke_send_authorization(task_id, target_run_no)
    if action in ("restart", "start_over"):
        from .ops import optional_capabilities

        await optional_capabilities.desktop_revoke_on_background(f"taskmgr:{task_id}")
        if operator_actor is not None:
            from .failure_handling import get_service
            service = get_service()
            if service is not None and service.mode.value == "act":
                await service.operator_reset(task_id, operator=True, actor=operator_actor)
        payload["mode"] = (RestartMode.START_OVER if action == "start_over" else RestartMode.CONTINUE).value
    await bus.publish(MessageEnvelope.create(
        source=source, target=TASK_ROUTER_ADDRESS, message_type=message_type, payload=payload,
        metadata=metadata,
    ))


# How a change to a task came: on the task page, or in a message sent to its Planner on the Chat page.
VIA_TASK_PAGE = "task_page"
VIA_CHAT = "chat"
# The statuses a task's requirement can be edited in: not started, or started (whatever its Planner is doing).
EDITABLE_STATUSES = (db_tasks.READY, db_tasks.DRAFT, *db_tasks.ACTIVE_STATUSES)
# The statuses a task's own agents can change in: those its requirement can, and those of a task that ended without
# completing, which a restart runs again with its new agents. Only a completed task's agents are final.
AGENTS_EDITABLE_STATUSES = (*EDITABLE_STATUSES, *db_tasks.RESTARTABLE_STATUSES)


async def add_task_supplement(
    task_id: str, text: str, *, via: str, wake: Callable[[int | None], Awaitable[Any]], best_effort: bool = False,
    from_operator: bool | None = None,
) -> Any:
    """Store a supplement before waking its Planner through the entry's existing delivery protocol.

    Chat wakes it with USER_MESSAGE, carrying the supplement id and reply context; the Manager's tool uses
    TASK_CHANGE. Chat may fall back to the Planner's durable write if storage fails, as it did before.
    """
    from ..db import task_changes
    from .tiers.journal import SUPPLEMENTS_MAX_CHARS, kept_text

    supplement_id = None
    try:
        supplement_id = await task_changes.add_supplement(task_id, kept_text(text, SUPPLEMENTS_MAX_CHARS), via=via,
                                                          from_operator=from_operator)
    except Exception:
        if not best_effort:
            raise
        logger.exception("could not store a chat message to %s as a supplement", planner_address(task_id).agent_id)
    return await wake(supplement_id)


async def store_chat_supplement(target: AgentAddress, text: str) -> int | None:
    """The durable supplement id for a Planner chat, or None when the Planner must store it itself."""
    if target.agent_type != "planner":
        return None

    async def stored(supplement_id: int | None) -> int | None:
        return supplement_id

    return await add_task_supplement(target.agent_id.removeprefix("planner-"), text, via=VIA_CHAT,
                                     wake=stored, best_effort=True)


async def edit_requirement(
    task_id: str, data: dict[str, Any], *, task_router: TaskRouter, bus: MessageBus, source: AgentAddress, via: str,
) -> dict[str, Any]:
    """Make ``data["requirement"]`` the task's requirement, keeping the old text as a version: 404 for an unknown
    task, 409 for one that has ended, 400 for an empty or unchanged text. A running task's Planner gets the edit in
    a turn (``TASK_CHANGE``), and so does one whose Planner is starting, at its PLAN turn; a task not started
    plans the new text. Optional ``expected_version`` is checked under the write lock; an obsolete version
    raises ``task_changes.RequirementChanged`` without writing."""
    from ..db import task_changes

    requirement = data.get("requirement")
    if not isinstance(requirement, str) or not requirement.strip():
        raise RequestError(HTTP_400, "requirement must be a non-empty string")
    check_requirement(requirement)
    expected_version = data.get("expected_version")
    if "expected_version" in data and type(expected_version) is not int:
        raise RequestError(HTTP_400, "expected_version must be an integer")
    task = await db_tasks.get_task(task_id)
    if task is None:
        raise RequestError(HTTP_404, "task not found")
    if task["status"] not in EDITABLE_STATUSES:
        raise RequestError(HTTP_409, f"the task is {task['status']}: only a task that has not ended can change; "
                                     "start it again to run the requirement it has")
    if expected_version is None and requirement == task["requirement"]:
        raise RequestError(HTTP_400, "the requirement is unchanged")
    not_started = task["status"] in (db_tasks.READY, db_tasks.DRAFT)
    try:
        outcome = await task_changes.edit_requirement(
            task_id,
            requirement,
            via=via,
            delivered=not_started,
            expected_version=expected_version,
            editable_statuses=EDITABLE_STATUSES,
            unstarted_statuses=(db_tasks.READY, db_tasks.DRAFT),
            return_outcome=True,
        )
    except task_changes.TaskNotEditable as exc:
        raise RequestError(
            HTTP_409,
            f"the task is {exc.status}: only a task that has not ended can change; "
            "start it again to run the requirement it has",
        ) from None
    except ValueError as exc:
        raise RequestError(HTTP_400, str(exc)) from None
    if outcome is None:
        raise RequestError(HTTP_404, "task not found")
    version = outcome.version if isinstance(outcome, task_changes.RequirementEditOutcome) else int(outcome)
    delivered = outcome.delivered if isinstance(outcome, task_changes.RequirementEditOutcome) else not_started
    effective_status = (
        outcome.status if isinstance(outcome, task_changes.RequirementEditOutcome) and outcome.status is not None
        else task["status"]
    )
    effective_mode = (
        outcome.coordinator_mode
        if isinstance(outcome, task_changes.RequirementEditOutcome) and outcome.coordinator_mode is not None
        else task.get("coordinator_mode")
    )
    if task_router.has_planner(task_id):
        await bus.publish(MessageEnvelope.create(
            source=source, target=planner_address(task_id), message_type=MessageType.TASK_CHANGE,
            payload={"task_id": task_id}))
    elif not delivered and effective_mode == "employee" and effective_status in db_tasks.ACTIVE_STATUSES:
        lw = current_live_workers()
        note = f"Task requirement updated (v{version}): {requirement.strip()[:400]}"
        if lw is not None and hasattr(lw, "wake_coordinator"):
            await lw.wake_coordinator(task_id, reason="requirement_edited", summary=note)
        else:
            from .session_routing import task_key
            coord_key = str(
                (outcome.coordinator_session_key if isinstance(outcome, task_changes.RequirementEditOutcome) else None)
                or task.get("coordinator_session_key")
                or task_key(task_id).text
            )
            await _wake_employee_coordinator(bus, task, coord_key=coord_key, reason="requirement_edited", note=note)
    return {"task_id": task_id, "version": version, "requirement": requirement}


async def rename_task(task_id: str, data: dict[str, Any], *, via: str) -> dict[str, Any]:
    """Make ``data["title"]`` the task's title, in any status (a title is a label, not part of the run): 404 for an
    unknown task, 400 for a missing, non-string or empty title. A change is noted in the task's journal (a
    supplement the Planner needs no turn for); naming it what it is called changes nothing."""
    from ..db import task_changes

    title = data.get("title")
    if not isinstance(title, str):
        raise RequestError(HTTP_400, "title must be a string")
    stored = db_tasks.task_title(title)
    if stored is None:
        raise RequestError(HTTP_400, "title must not be empty")
    task = await db_tasks.get_task(task_id)
    if task is None:
        raise RequestError(HTTP_404, "task not found")
    if stored != task.get("title"):
        if not await db_tasks.set_task_title(task_id, stored):
            raise RequestError(HTTP_404, "task not found")
        old = db_tasks.task_name(title=task.get("title"), goal_id=task.get("goal_id"),
                                 requirement=task.get("requirement"), task_id=task_id)
        await task_changes.add_supplement(task_id, f"Renamed from {old!r} to {stored!r}.", via=via, delivered=True)
    return {"task_id": task_id, "title": stored}


# What a task's own choices per role are (``set_task_agents``), and when a new profile applies.
TASK_AGENT_FIELDS = ("profiles", "concurrency", "system_prompt_modes")
PROFILES_NOTE = ("a Worker or Reviewer uses its new profile from its next step on; the Planner moves to its new "
                 "profile at its next turn, after a handoff")


async def agents_view(task: dict[str, Any]) -> dict[str, Any]:
    """Task ``task``'s agents, read now: each task role's Agent Profile and concurrency with their sources
    (``agent_settings.task_agents_view``), the most a limit may be, whether the task can change its own
    choices (it has not completed), and—only when its project's advisor is on—its advisor & advice_check view."""
    project_id = task.get("project_id")
    layers = index_layers(await db_layers.list_layers(project_id, task_id=task["id"]), project_id)
    result: dict[str, Any] = {
        "roles": task_agents_view(layers, project_id),
        "concurrency_max": CONCURRENCY_MAX,
        "editable": task.get("status") in AGENTS_EDITABLE_STATUSES,
    }
    project = await db_projects.get_project(project_id) if project_id else None
    if ProjectExecution.from_row(project).advisor_on:
        from .advisor_profile import task_advisor_view

        result["advisor"] = await task_advisor_view(task, project)
    return result


def _off_advisor_summary(task: Mapping[str, Any]) -> str:
    from .advisor_profile import off_summary_line

    return off_summary_line(task.get("advisor_profile_code"), task.get("advisor_profile_reason"))


def _prompt_modes(raw: Any) -> dict[str, str | None]:
    """``system_prompt_modes``, a task's own append or replace per role (null drops it). 400 for another role or value."""
    if not isinstance(raw, dict):
        raise RequestError(HTTP_400, 'system_prompt_modes must be an object: {"planner" | "worker" | "reviewer": '
                                     '"append" | "replace" | null}')
    modes: dict[str, str | None] = {}
    for role, value in raw.items():
        if role not in TASK_PROFILE_ROLES:
            raise RequestError(HTTP_400, f"system_prompt_modes: a task sets the mode of its "
                                         f"{', '.join(TASK_PROFILE_ROLES)} only, not {role!r}")
        if value is not None and value not in ("append", "replace"):
            raise RequestError(HTTP_400, f'system_prompt_modes.{role} must be "append", "replace" or null; got {value!r}')
        modes[role] = value
    return modes


async def profile_choices(raw: Any, *, clearing: bool, field: str = "profiles",
                          pool: asyncpg.Pool | asyncpg.Connection | None = None,
                          roles: Sequence[str] = TASK_PROFILE_ROLES) -> dict[str, str | None]:
    """``profiles`` (the request's ``field``), a task's choice of Agent Profile per role (by id or name), as role ->
    profile id (None: drop the task's choice, only when ``clearing``); each one registered and able to run its role.
    400 otherwise."""
    from ..db import profile_registry as db_profiles
    from .acp_guards import refuse_profile
    from .profile_registry import RegistryError, check_selection

    if not raw:
        return {}
    if not isinstance(raw, dict):
        listed = " | ".join(f'"{role}"' for role in roles)
        raise RequestError(HTTP_400, f"{field} must be an object: {{{listed}: profile}}")
    registered: list[dict[str, Any]] | None = None
    chosen: dict[str, str | None] = {}
    for role, wanted in raw.items():
        if role not in roles:
            raise RequestError(HTTP_400, f"{field}: a task chooses the Agent Profile of its "
                                         f"{', '.join(roles)} only, not {role!r}")
        if wanted is None:
            if not clearing:
                raise RequestError(HTTP_400, f"{field}.{role}: give an Agent Profile, or leave the role out")
            chosen[role] = None
            continue
        if not isinstance(wanted, str):
            raise RequestError(HTTP_400, f"{field}.{role}: give an Agent Profile's id or name, or null")
        if registered is None:
            registered = await db_profiles.list_profiles(pool=pool)
        match = next((p for p in registered if p["id"] == wanted), None) or next(
            (p for p in registered if str(p["name"]).casefold() == wanted.strip().casefold()), None)
        if match is None:
            names = ", ".join(str(p["name"]) for p in registered[:20])
            raise RequestError(HTTP_400, f"{field}.{role}: no Agent Profile {wanted!r}; registered: {names}")
        try:
            await refuse_profile(match["id"], "task profile choices", pool=pool)
            await check_selection(match["id"], [role], pool=pool)
        except RegistryError as exc:
            raise RequestError(HTTP_400, f"{field}.{role}: {exc}") from None
        chosen[role] = match["id"]
    return chosen


# The roles whose Agent Profile a task's Planner may choose, from the profiles its project allows (``choosable_profiles``, ``ops.planner``).
_CHOOSABLE = tuple(role.value for role in PLANNER_CHOICE_ROLES)


async def choosable_profiles(project_id: str | None, *,
                             pool: asyncpg.Pool | asyncpg.Connection | None = None) -> tuple[list[dict[str, Any]], bool]:
    """The Agent Profiles (``profile_registry.PROFILE_JSON``) project ``project_id``'s Planners may choose, and
    whether the project restricts them: with a list, the list; with an empty list, or no project, every registered
    profile that can run the Worker or the Reviewer. Whether one can run a given role is checked where it is
    chosen. The one place that decides; every Planner choice goes through it."""
    from ..db import profile_registry as db_profiles
    from .profile_registry import AgentProfile, servable_roles

    listed = await db_projects.allowed_profiles(project_id, pool=pool) if project_id else []
    if listed:
        return [row for row in listed if row["runtime_type"] != "acp"], True
    return [row for row in await db_profiles.list_profiles(pool=pool)
            if row["runtime_type"] != "acp" and set(servable_roles((profile := AgentProfile.from_row(row)).runtime.capabilities,
                                  profile.runtime.type)) & set(_CHOOSABLE)], False


def allowed_profile_view(row: dict[str, Any]) -> dict[str, Any]:
    """A profile on a project's list (``profile_registry.PROFILE_JSON``) as the list shows it: what it runs, which of
    the Worker and Reviewer it can run, and its input and output price per million tokens (None where unknown)."""
    from .profile_registry import ResolvedAgentProfile, servable_roles
    from .runtimes.pricing import model_price

    profile = ResolvedAgentProfile.from_row(row)
    price = model_price(profile.resolved_model, profile.model)
    return {"profile_id": profile.id, "name": profile.name, "runtime": profile.runtime.type, "model": profile.model,
            "effort": profile.effort or None,
            "roles": [role for role in servable_roles(profile.runtime.capabilities, profile.runtime.type)
                      if role in _CHOOSABLE],
            "usd_per_million_tokens": {"input": price.input_usd_per_mtok, "output": price.output_usd_per_mtok}}


async def allowed_profiles_view(project_id: str) -> dict[str, Any]:
    """The Agent Profiles project ``project_id``'s Planners may choose for their tasks' Workers and Reviewers, by
    name (``profiles``; empty by default, which lets them choose any profile), and what they may choose
    (``choosable``) under ``restricted``. 404 for an unknown project."""
    if await db_projects.get_project(project_id) is None:
        raise RequestError(HTTP_404, f"project {project_id!r} not found")
    choosable, restricted = await choosable_profiles(project_id)
    return {"project_id": project_id, "restricted": restricted,
            "profiles": [allowed_profile_view(row) for row in await db_projects.allowed_profiles(project_id)],
            "choosable": [allowed_profile_view(row) for row in choosable]}


async def set_allowed_profiles(project_id: str, data: dict[str, Any]) -> dict[str, Any]:
    """Make ``profile_ids`` (ids or names) the whole list of the Agent Profiles project ``project_id``'s Planners may
    choose; ``[]`` lifts the restriction (they may choose any profile), and a non-empty list drops its tasks'
    Planners' choices of a profile it leaves out. Each profile must
    be registered and able to run the Worker or the Reviewer. 400 otherwise, and nothing changes; 404 for an
    unknown project. Answers the list as it is then."""
    from ..db import profile_registry as db_profiles
    from .profile_registry import AgentProfile, servable_roles

    unknown = sorted(set(data) - {"profile_ids"})
    if unknown or "profile_ids" not in data:
        raise RequestError(HTTP_400, 'give {"profile_ids": [...]}: the whole list, by id or name ([] empties it)')
    wanted = data["profile_ids"]
    if not isinstance(wanted, list) or any(not isinstance(item, str) for item in wanted):
        raise RequestError(HTTP_400, "profile_ids must be a list of Agent Profile ids or names")
    if await db_projects.get_project(project_id) is None:
        raise RequestError(HTTP_404, f"project {project_id!r} not found")
    registered = await db_profiles.list_profiles() if wanted else []
    ids: list[str] = []
    for item in wanted:
        match = next((p for p in registered if p["id"] == item), None) or next(
            (p for p in registered if str(p["name"]).casefold() == item.strip().casefold()), None)
        if match is None:
            names = ", ".join(str(p["name"]) for p in registered[:20])
            raise RequestError(HTTP_400, f"profile_ids: no Agent Profile {item!r}; registered: {names}")
        profile = AgentProfile.from_row(match)
        if not set(servable_roles(profile.runtime.capabilities, profile.runtime.type)) & set(_CHOOSABLE):
            raise RequestError(HTTP_400, f"profile_ids: Agent Profile {match['name']!r} can run neither the worker "
                                         "nor the reviewer, so a Planner could never choose it")
        if match["id"] not in ids:
            ids.append(match["id"])
    try:
        await db_projects.set_allowed_profiles(project_id, ids)
    except asyncpg.ForeignKeyViolationError:
        raise RequestError(HTTP_404, "the project, or an Agent Profile on the list, was removed meanwhile") from None
    return await allowed_profiles_view(project_id)


def _concurrency_limits(raw: Any, *, field: str = "concurrency") -> dict[str, int | None]:
    """``concurrency`` (the request's ``field``), how many of a task's Workers or Reviewers run at once (null drops
    the task's own)."""
    roles = [role.value for role in TASK_LIMIT_ROLES]
    if not isinstance(raw, dict):
        raise RequestError(HTTP_400, f'{field} must be an object: {{"worker" | "reviewer": limit}}')
    limits: dict[str, int | None] = {}
    for role, value in raw.items():
        if role == AgentType.PLANNER.value:
            raise RequestError(HTTP_400, f"{field}: one Planner runs a task, so a task has no Planner limit, and "
                                         "nothing limits how many tasks run at once")
        if role not in roles:
            raise RequestError(HTTP_400, f"{field}: unknown role {role!r}; a task limits its {' and '.join(roles)}")
        try:
            limits[role] = None if value is None else concurrency(value)
        except SettingsError as exc:
            raise RequestError(HTTP_400, f"{field}.{role}: {exc}") from None
    return limits


async def set_task_agents(task_id: str, data: dict[str, Any], *,
                          profiles_chosen_by_role: bool = False) -> dict[str, Any]:
    """Change the task's own choices per role, together: ``profiles`` (an Agent Profile, by id or name, for its
    Planner, Workers or Reviewers) and ``concurrency`` (how many of its Workers or Reviewers run at once) and ``system_prompt_modes`` (append or replace); null drops
    the task's choice of that role, and its layers apply. 400 for a bad field, role or
    value, 404 for an unknown task, 409 for a completed one (a failed, stopped or cancelled task changes too, and its
    restart runs with them). Answers the task's agents as they are then (and when a new profile applies). The caller
    lets waiting runs check again; a lowered limit stops nothing that runs."""
    unknown = sorted(set(data) - set(TASK_AGENT_FIELDS))
    if unknown:
        raise RequestError(HTTP_400, f"unknown field {unknown[0]!r}; the fields are {', '.join(TASK_AGENT_FIELDS)}")
    if not any(data.get(field) for field in TASK_AGENT_FIELDS):
        raise RequestError(HTTP_400, f"give at least one role's {', '.join(TASK_AGENT_FIELDS)}")
    limits = _concurrency_limits(data["concurrency"]) if data.get("concurrency") else {}
    modes = _prompt_modes(data["system_prompt_modes"]) if "system_prompt_modes" in data else {}
    task = await db_tasks.get_task(task_id)
    if task is None:
        raise RequestError(HTTP_404, "task not found")
    if task["status"] not in AGENTS_EDITABLE_STATUSES:
        raise RequestError(HTTP_409, f"the task is {task['status']}: only a task that can still run, or run again "
                                     "after a restart, can change its agents")
    profiles = await profile_choices(data.get("profiles"), clearing=True)
    try:
        await db_layers.set_task_layer(task_id, profiles=profiles, limits=limits, modes=modes,
                                       profiles_chosen_by_role=profiles_chosen_by_role)
    except asyncpg.ForeignKeyViolationError:
        raise RequestError(HTTP_404, "the task, or an Agent Profile it chose, was removed meanwhile") from None
    return {"task_id": task_id, "agents": await agents_view(task), **({"note": PROFILES_NOTE} if profiles else {})}


async def check_cap_to_continue(task_id: str, data: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate continuation and return the task and proposed cap without writing or restarting.

    Only a task that failed at its cap qualifies, and the new ``task_budget_usd``
    must be above what the task has spent, or it would stop again at once.
    The cap is the project's, so it applies to its other tasks too, unless the
    task has its own (a scheduled run's ``run_budget_usd``): then only that one
    is raised.
    """
    task = await db_tasks.get_task(task_id)
    if task is None:
        raise RequestError(HTTP_404, "task not found")
    if task.get("status") != "failed" or task.get("fail_kind") != db_tasks.FailKind.TASK_BUDGET.value:
        raise RequestError(HTTP_400, "only a task that failed at its spend cap can continue with a higher cap; "
                                     "start it again instead")
    if data.get("task_budget_usd") is None:
        raise RequestError(HTTP_400, "task_budget_usd is required: the new spend cap per task, in US dollars")
    try:
        cap = execution_fields({"task_budget_usd": data["task_budget_usd"]})["task_budget_usd"]
    except ValueError as exc:
        raise RequestError(HTTP_400, str(exc)) from None
    spent = float((await db_llm_records.task_costs([task_id]))[task_id]["cost_usd"])
    if cap <= spent:
        raise RequestError(HTTP_400, f"task_budget_usd must be above the ${format_usd(spent)} the task has "
                                     f"spent; got {format_usd(cap)}")
    return task, {"task_id": task_id, "project_id": task["project_id"], "task_budget_usd": cap, "spent_usd": spent}


async def raise_cap_to_continue(task_id: str, data: dict[str, Any], *,
                                expected_scope: tuple[str, bool] | None = None) -> dict[str, Any]:
    """Validate and raise the task's own cap, or its project's per-task cap; the caller restarts it."""
    task, result = await check_cap_to_continue(task_id, data)
    if expected_scope is not None and expected_scope != (task["project_id"], task.get("budget_usd") is not None):
        raise RequestError(HTTP_409, "the budget scope changed; request continuation again")
    cap = result["task_budget_usd"]
    if task.get("budget_usd") is not None:
        if not await db_tasks.set_task_budget(task_id, cap):
            raise RequestError(HTTP_404, "task not found")
    elif not await db_projects.update_project(task["project_id"], execution={"task_budget_usd": cap}):
        raise RequestError(HTTP_404, f"project {task['project_id']!r} not found")
    return result


# Where a setting in a task's configuration came from (``agent_settings.Layer``), named as the dashboard names it.
SOURCE_WORDS = {
    Layer.BUILTIN: "内置默认",
    Layer.SYSTEM: "共用默认（Settings → Roles → Shared defaults）",
    Layer.ROLE: "角色默认",
    Layer.PROJECT: "本项目",
    Layer.ROLE_PROJECT: "本项目里的这个角色",
    Layer.PLANNER_TASK: "规划者为本任务剩下的步骤所选",
    Layer.PLANNER_STEP: "规划者为这一步所选",
    Layer.TASK: "本任务",
    Layer.LADDER_STRONG: "升级阶梯强模型",
}
START_QUESTION = "现在开始吗？回复「开始」就会启动；也可以稍后在 Tasks 页面点 Start。"


def _workspace_lines(task_id: str, check: Mapping[str, Any]) -> list[str]:
    """How the task runs in its directory, and each warning, in the user's words (the RFC's W5)."""
    git = check.get("git") or {}
    if check.get("mode") == TaskWorkspaces.WORKTREE.value:
        start = str(git.get("base_commit") or "")[:12]
        lines = [f"- 运行方式：在这个目录所在仓库的 git worktree 里，开始时建分支 {task_branch(task_id)}"
                 f"（从 {git.get('branch') or 'HEAD'} 的 {start} 开始）；做完分支留给你，Looper 不合并"]
    else:
        lines = ["- 运行方式：直接在这个目录里（原地）"]
    for warning in check.get("warnings") or ():
        kind = warning.get("kind")
        if kind == WarningKind.NOT_GIT.value:
            lines.append("- 提醒：目录不在 git 仓库里（或仓库还没有提交），任务会直接在目录里运行")
        elif kind == WarningKind.UNCOMMITTED.value:
            files = "、".join(str(f) for f in (warning.get("files") or [])[:5])
            lines.append(f"- 提醒：目录里有 {len(warning.get('files') or [])} 个未提交的改动不会进入任务的 worktree"
                         f"（{files}），任务需要的话先提交")
        elif kind == WarningKind.SHARED.value:
            shared = warning.get("tasks") or []
            own = [t for t in shared if not t.get("foreign")]
            names = "、".join(f"{t['name']}（{t['status']}）" for t in own[:5])
            if foreign := len(shared) - len(own):
                names += ("、" if names else "") + f"另有 {foreign} 个范围外任务正在此目录运行"
            effect = ("原地运行的任务会互相覆盖文件" if overwrites(check.get("mode") or "in_place", shared)
                      else "worktree 里的任务各在自己的分支上，不会互相干扰，合并时可能冲突")
            lines.append(f"- 提醒：这个仓库上还有进行中的任务：{names}；{effect}")
        elif kind == WarningKind.LARGE_CHECKOUT.value:
            lines.append(f"- 提醒：仓库检出有 {size_text(int(warning.get('bytes') or 0))}，任务的 worktree 是它的一份完整拷贝")
    return lines


def _role_line(role: AgentType, settings: AgentSettings) -> str:
    """One task role's line in a task's configuration: its Agent Profile with the profile's effort and where the
    profile came from, and, but for the Planner (which never has them), whether it has agent teams."""
    effort = f"effort {settings.effort}" if settings.effort else "effort 默认"
    line = (f"- {role.value.capitalize()}：{settings.profile.name}"
            f"（{effort}，来源：{SOURCE_WORDS[settings.profile_source]}）")
    if role is not AgentType.PLANNER:
        line += f"，agent teams {'开' if settings.profile.agent_teams else '关'}"
    return line


async def configuration_block(
    task_id: str, name: str | None, project: Mapping[str, Any], work_dir: str, created: bool, *,
    workspace: Mapping[str, Any] | None = None, template: tuple[str, Sequence[tuple[str, str]]] | None = None,
    workflow: Mapping[str, Any] | None = None,
) -> str:
    """The new ready task's configuration, from the settings in effect for it (resolved as the project's agent
    settings view resolves them, with the task's own choices), with how it runs in its directory and what to know
    about it (``workspace``: ``task_workspaces.check``), ending with the question whether to start it."""
    project_id = project["id"]
    lines = [
        "任务已创建，还没有开始（Ready — not started）：",
        f"- 任务：{name}（{task_id}）" if name else f"- 任务：{task_id}",
        f"- 项目：{project['name']}（{'新建' if created else '已有'}）",
    ]
    if template is not None:
        template_name, template_inputs = template
        inputs = "；".join(f"{label}：{value}" for label, value in template_inputs)
        lines.append(f"- 模板：{template_name}（{inputs}）" if inputs else f"- 模板：{template_name}")
    if workflow:
        lines.append(f"- 工作流：{workflow['name']}（{workflow['key']}）")
    lines.append(f"- 目录：{work_dir}")
    if workspace is not None:
        lines += _workspace_lines(task_id, workspace)
    if workflow:
        # Keep the workflow card short without dropping workspace warnings or any role.
        directory = next(i for i, line in enumerate(lines) if line.startswith("- 目录："))
        lines = [lines[0], "- " + "；".join(line.removeprefix("- ") for line in lines[1:directory]),
                 *lines[directory:]]
        if workspace is not None:
            lines[2:4] = [lines[2] + "；" + lines[3].removeprefix("- ")]
    # Runtime reads the task's own cap ahead of the project's cap, then overlays its workflow.
    execution_row = dict(project)
    if workflow and workflow.get("budget_usd") is not None:
        execution_row["task_budget_usd"] = workflow["budget_usd"]
    execution = ProjectExecution.from_row(execution_row).overlaid(workflow)
    limits: list[int] = []
    try:
        layers = index_layers(await db_layers.list_layers(project_id, task_id=task_id), project_id)
        settings = {role: resolve(role, layers, project_id) for role in TASK_ROLES}
        if workflow:
            from .workflows import configuration_lines
            lines += await configuration_lines(workflow, settings, review_all=execution.review_all)
        else:
            lines += [_role_line(role, settings[role]) for role in TASK_ROLES]
        limits = [resolve_task_concurrency(role, layers).value for role in TASK_LIMIT_ROLES]
    except Exception as exc:
        logger.warning("could not read the agent settings of project %s", project_id, exc_info=True)
        lines.append(f"- Agent 设置：暂时读不到（{type(exc).__name__}），可以在项目的 Settings 页查看")
    if not workflow:
        lines.append("- 评审：每一步都要 Reviewer 评审通过" if execution.review_policy is ReviewPolicy.ALL
                     else "- 评审：由 Planner 决定哪些步骤要 Reviewer 评审")
    controls_start = len(lines)
    if execution.task_budget_usd is None:
        lines.append("- 每个任务的花费上限：不限")
    else:
        at_cap = ("再让 Planner 总结一轮后结束" if execution.on_task_budget is TaskBudgetAction.WRAP_UP
                  else "立即失败")
        lines.append(f"- 每个任务的花费上限：${format_usd(execution.task_budget_usd)}，达到时{at_cap}")
    if workflow:
        lines.append(f"- 每步重试次数：{execution.step_retries}")
        lines.append(f"- 依赖条件：{'开' if execution.conditions_on else '关'}")
    lines.append({
        LessonsMode.OFF: "- 经验沉淀：关",
        LessonsMode.DRAFT: "- 经验沉淀：任务完成后生成草稿，由你确认后写入项目知识",
        LessonsMode.WRITE: "- 经验沉淀：任务完成后直接写入项目知识",
    }[execution.distill_lessons])
    if limits:
        lines.append(f"- 并发：这个任务同时最多运行 {limits[0]} 个 Worker、{limits[1]} 个 Reviewer")
    if workflow:
        lines[controls_start - 1:] = [lines[controls_start - 1] + "；" + "；".join(
            line.removeprefix("- ") for line in lines[controls_start:])]
        return "\n".join([*lines, "", START_QUESTION])
    return "\n".join([*lines, "", START_QUESTION])
