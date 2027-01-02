"""Task CRUD operations."""

from __future__ import annotations

import base64
import binascii
import inspect
import json
import logging
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from types import MappingProxyType
from typing import Any

import asyncpg

from . import journal as db_journal
from .connection import _connection, get_pool
from .directories import canonical_directory

logger = logging.getLogger(__name__)

# A ready task: created (from the dashboard or by the Manager) and never started. Only a user starts it
# (``start_ready_task``); a server start never resumes it.
READY = "init"
DRAFT = "draft"


class TaskGroup(str, Enum):
    """What a task's status means at a glance: the dashboard counts tasks by group, the Tasks page filters by one."""

    NEEDS_YOU = "needs_you"  # its Planner runs, and a user gate of its plan waits for the user
    IN_PROGRESS = "in_progress"  # its Planner runs, or is starting
    READY = "ready"  # created, never started
    DRAFT = "draft"  # created in work mode, never handed to the background; may have no requirement
    ATTENTION = "attention"  # failed or stopped: it needs a look, a restart or a continue
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    OTHER = "other"  # a status this mapping does not know: counted and listed, never dropped


# Every status a task row can hold, and its group; the only place that groups them.
STATUS_GROUPS: Mapping[str, TaskGroup] = MappingProxyType({
    "assigned": TaskGroup.IN_PROGRESS,
    "running": TaskGroup.IN_PROGRESS,
    # The Planner's own statuses, which the TaskRouter stores as the task's ("stopping": winding down at its cap).
    "planning": TaskGroup.IN_PROGRESS,
    "executing": TaskGroup.IN_PROGRESS,
    "verifying": TaskGroup.IN_PROGRESS,
    "stopping": TaskGroup.IN_PROGRESS,
    # What the Planner reports while a user gate of the plan waits for the user (other steps may run meanwhile).
    "waiting_user": TaskGroup.NEEDS_YOU,
    "awaiting_budget": TaskGroup.NEEDS_YOU,
    # No gate waits: a wait step holds the task and no step is running (plan-wait-step RFC, D8).
    "waiting": TaskGroup.IN_PROGRESS,
    # Started, its Planner starting (it used to wait here for room under its project's Planner limit).
    "pending": TaskGroup.IN_PROGRESS,
    READY: TaskGroup.READY,
    DRAFT: TaskGroup.DRAFT,
    "failed": TaskGroup.ATTENTION,
    "stopped": TaskGroup.ATTENTION,
    "completed": TaskGroup.COMPLETED,
    "cancelled": TaskGroup.CANCELLED,
})


@dataclass(frozen=True)
class TaskFilter:
    """The tasks a read may return: only ``manager_id``'s, only those in ``project_ids`` (None: no bound)."""

    manager_id: str | None = None
    project_ids: tuple[str, ...] | None = None

    @property
    def bounded(self) -> bool:
        return self.manager_id is not None or self.project_ids is not None

    def admits(self, task: Mapping[str, Any]) -> bool:
        return ((self.manager_id is None or task.get("manager_id") == self.manager_id)
                and (self.project_ids is None or task.get("project_id") in self.project_ids))


# The Planner stores its own phase as the task's status, so Running covers those phases too.
STATUS_FILTERS: Mapping[str, tuple[str, ...]] = MappingProxyType({
    "running": tuple(status for status, group in STATUS_GROUPS.items()
                     if group is TaskGroup.IN_PROGRESS and status not in ("waiting", "pending")),
    **{status: (status,) for status in (
        READY, DRAFT, "waiting", "waiting_user", "awaiting_budget", "pending", "completed", "failed", "cancelled", "stopped",
    )},
})


# The statuses a Planner ends its task with (its final GOAL_STATUS); a user's stop or cancel ends it otherwise.
PLANNER_END_STATUSES = frozenset({"completed", "failed"})

# A task in one of these is running or starting: the sidebar's active count, the guard on deleting, and what a server
# start resumes (with a live plan), starts (``pending``) or else marks stopped.
ACTIVE_STATUSES = tuple(status for status, group in STATUS_GROUPS.items()
                        if group in (TaskGroup.NEEDS_YOU, TaskGroup.IN_PROGRESS))


class InteractionMode(str, Enum):
    DIRECT = "direct"              # the task Manager may write: never started, ready, or ended
    ORCHESTRATED = "orchestrated"  # the background owns the task's workspace (ACTIVE_STATUSES)


def interaction_mode(status: str | None) -> InteractionMode:
    """Who may write the task's workspace. A status this mapping does not know is direct: only the background
    writes while a task is active, so an unknown status is not one it owns."""
    return InteractionMode.ORCHESTRATED if status in ACTIVE_STATUSES else InteractionMode.DIRECT


async def others_active_in(work_dir: str, task_id: str, *, pool: asyncpg.Pool | None = None) -> bool:
    """Whether a task other than ``task_id`` is running or starting (``ACTIVE_STATUSES``) in the directory
    ``work_dir``: its agents may change files there."""
    pool = pool or get_pool()
    return bool(await pool.fetchval(
        "SELECT EXISTS (SELECT 1 FROM tasks WHERE work_dir = $1 AND id <> $2 AND status = ANY($3::text[]))",
        work_dir, task_id, list(ACTIVE_STATUSES)))


# A task in one of these ended without completing (failed, stopped or cancelled): a restart runs it again, from its
# saved plan or planned anew.
RESTARTABLE_STATUSES = tuple(status for status, group in STATUS_GROUPS.items()
                             if group in (TaskGroup.ATTENTION, TaskGroup.CANCELLED))

# Status priority tiers for project/background task lists:
# 0: anomalous / failed / stopped / error / blocked / stuck
# 1: in progress / actively executing / planning / verifying / assigned / stopping
# 2: waiting / pending / needs user / ready / draft / queued / paused
# 3: completed / cancelled / other terminal statuses
PRIORITY_ANOMALOUS_STATUSES: tuple[str, ...] = (
    "failed", "stopped", "error", "blocked", "stuck", "timed_out", "interrupted", "gate_failed",
)
PRIORITY_IN_PROGRESS_STATUSES: tuple[str, ...] = (
    "running", "executing", "planning", "verifying", "assigned", "stopping", "handing_back", "gating",
)
PRIORITY_WAITING_STATUSES: tuple[str, ...] = (
    "waiting_user", "awaiting_budget", "waiting", "pending", READY, DRAFT, "queued", "paused",
)
PRIORITY_COMPLETED_STATUSES: tuple[str, ...] = (
    "completed", "done", "succeeded", "cancelled",
)
PRIORITY_TIERS: tuple[tuple[str, ...], ...] = (
    PRIORITY_ANOMALOUS_STATUSES,
    PRIORITY_IN_PROGRESS_STATUSES,
    PRIORITY_WAITING_STATUSES,
    PRIORITY_COMPLETED_STATUSES,
)
PRIORITY_CURSOR_PREFIX = "prio:"


def priority_rank(status: str | None) -> int:
    """Priority tier for ``status``: 0=anomalous, 1=in progress, 2=waiting/pending, 3=completed/other."""
    value = status or ""
    if value in PRIORITY_ANOMALOUS_STATUSES:
        return 0
    if value in PRIORITY_IN_PROGRESS_STATUSES:
        return 1
    if value in PRIORITY_WAITING_STATUSES:
        return 2
    return 3


def _sql_in_literals(values: Sequence[str]) -> str:
    return ", ".join(f"'{value}'" for value in values)


def _priority_rank_sql(alias: str = "t") -> str:
    return (
        f"CASE "
        f"WHEN {alias}.status IN ({_sql_in_literals(PRIORITY_ANOMALOUS_STATUSES)}) THEN 0 "
        f"WHEN {alias}.status IN ({_sql_in_literals(PRIORITY_IN_PROGRESS_STATUSES)}) THEN 1 "
        f"WHEN {alias}.status IN ({_sql_in_literals(PRIORITY_WAITING_STATUSES)}) THEN 2 "
        f"ELSE 3 END"
    )


def encode_priority_cursor(rank: int, sort_at: datetime, task_id: str) -> str:
    """Encode a composite keyset cursor for ``sort='priority'`` pagination."""
    if isinstance(rank, bool) or not isinstance(rank, int) or not 0 <= rank <= 3:
        raise ValueError(f"invalid priority rank: {rank!r}")
    if not task_id or "\x00" in task_id:
        raise ValueError("invalid task_id for priority cursor")
    ts = sort_at if sort_at.tzinfo is not None else sort_at.replace(tzinfo=timezone.utc)
    payload = json.dumps(["priority", rank, ts.isoformat(), task_id], separators=(",", ":")).encode("utf-8")
    return PRIORITY_CURSOR_PREFIX + base64.urlsafe_b64encode(payload).decode("ascii")


def decode_priority_cursor(cursor: str) -> tuple[int, datetime, str]:
    """Decode a cursor created by ``encode_priority_cursor`` into ``(rank, sort_at, task_id)``."""
    if not cursor.startswith(PRIORITY_CURSOR_PREFIX):
        raise ValueError("not a priority cursor")
    raw = cursor[len(PRIORITY_CURSOR_PREFIX):]
    try:
        parsed = json.loads(base64.b64decode(raw, altchars=b"-_", validate=True))
        if (not isinstance(parsed, list) or len(parsed) != 4 or parsed[0] != "priority"
                or isinstance(parsed[1], bool) or not isinstance(parsed[1], int) or not 0 <= parsed[1] <= 3
                or not isinstance(parsed[2], str) or not isinstance(parsed[3], str) or not parsed[3]):
            raise ValueError
        sort_at = datetime.fromisoformat(parsed[2])
        if sort_at.tzinfo is None or "\x00" in parsed[3]:
            raise ValueError
        parsed[3].encode("utf-8")
        return parsed[1], sort_at, parsed[3]
    except (ValueError, TypeError, binascii.Error, UnicodeError, RecursionError) as exc:
        raise ValueError("invalid priority sort cursor") from exc


def task_group(status: str | None) -> TaskGroup:
    return STATUS_GROUPS.get(status or "", TaskGroup.OTHER)


def _group_filter(group: TaskGroup | None) -> tuple[list[str] | None, bool]:
    """``group`` as the statuses a row's status must be in (True) or, for ``OTHER``, not in (False)."""
    if group is None:
        return None, True
    if group is TaskGroup.OTHER:
        return list(STATUS_GROUPS), False
    return [status for status, of in STATUS_GROUPS.items() if of is group], True


# A task row plus its project's name, its spend cap (its own, a scheduled run's, over its project's) and the name of
# the schedule that created it.
_WITH_PROJECT = ("SELECT t.*, p.name AS project_name, COALESCE(t.budget_usd, p.task_budget_usd) AS task_budget_usd, "
                 "s.name AS schedule_name "
                 "FROM tasks t JOIN projects p ON p.id = t.project_id LEFT JOIN schedules s ON s.id = t.schedule_id")


def planner_agent_id(task_id: str) -> str:
    """The agent id of ``task_id``'s Planner, which keys its saved session."""
    return f"planner-{task_id}"


class FailKind(str, Enum):
    """Why a failed task failed, when code can tell (``tasks.fail_kind``); also why the Planner stopped one."""

    TASK_BUDGET = "task_budget"  # it reached its project's task spend cap (task_budget_usd)
    QUOTA_EXHAUSTED = "quota_exhausted"
    ENVIRONMENT = "environment"
    # Not a failure: its plan stopped at the Planner's model-request limit (``stopped``); a restart resumes planning.
    PLANNER_REQUEST_CAP = "planner_request_cap"


def _config_json(config: Mapping[str, Any] | None) -> str:
    """``config`` for the JSONB ``config`` column: an object, never a string."""
    if config is None:
        return "{}"
    if not isinstance(config, Mapping):
        raise TypeError(f"a task config must be an object, not {type(config).__name__}")
    return json.dumps(dict(config))


def _read_config(value: Any) -> dict[str, Any]:
    """Decode asyncpg's JSONB text once and require an object."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


TITLE_MAX_CHARS = 60


def task_title(raw: Any) -> str | None:
    """A task's ``title`` as stored: its words on one line, at most ``TITLE_MAX_CHARS``; None for none."""
    text = " ".join(raw.split())[:TITLE_MAX_CHARS] if isinstance(raw, str) else ""
    return text or None


def task_name(*, title: str | None, goal_id: str | None, requirement: str | None, task_id: str) -> str:
    """What a task is called where it is listed or announced: its title (the Manager's, in the user's language),
    else its goal id, else the first line of its requirement, else its id."""
    for value in (title, goal_id):
        if isinstance(value, str) and value.strip():
            return " ".join(value.split())
    first = (requirement or "").strip().split("\n", 1)[0].strip()
    return first or task_id


def _task(row: Mapping[str, Any]) -> dict[str, Any]:
    task = dict(row)
    # Admission only: who may later be issued a browser token. It is not part of the task JSON,
    # and a NULL value must not add a key.
    task.pop("initiator", None)
    # Read through task_delivery. A null column is an old row and is not part of the task JSON.
    task.pop("delivery", None)
    if "config" in task:
        task["config"] = _read_config(task["config"])
    for field in ("template", "workflow", "process_record", "research"):
        if isinstance(task.get(field), str):
            task[field] = json.loads(task[field])
    if isinstance(task.get("origin_reply_route"), str):
        task["origin_reply_route"] = json.loads(task["origin_reply_route"])
    task["name"] = task_name(title=task.get("title"), goal_id=task.get("goal_id"),
                             requirement=task.get("requirement"), task_id=str(task.get("id") or ""))
    return task


async def create_task(
    *,
    task_id: str,
    requirement: str,
    project_id: str,
    goal_id: str = "",
    work_dir: str = "",
    config: dict[str, Any] | None = None,
    status: str = "pending",
    correlation_id: str = "",
    origin_channel_id: str = "",
    chat_id: str | None = None,
    chat_kind: str | None = None,
    chat_mention: str | None = None,
    chat_group: bool = False,
    original_user_text: str | None = None,
    title: str | None = None,
    schedule_id: str | None = None,
    budget_usd: float | None = None,
    workspace_dir: str = "",
    workspace_mode: str | None = None,
    workspace_base: str = "",
    manager_id: str = "manager",
    template: Mapping[str, Any] | None = None,
    workflow: Mapping[str, Any] | None = None,
    origin_session: str | None = None,
    origin_chat: str | None = None,
    origin_sender: str | None = None,
    origin_thread: str | None = None,
    origin_reply_route: Mapping[str, Any] | None = None,
    client_id: str | None = None,
    advisor_profile_state: str | None = None,
    advisor_profile_id: str | None = None,
    advisor_profile_code: str | None = None,
    advisor_profile_reason: str | None = None,
    advice_check_profile_id: str | None = None,
    research: Mapping[str, Any] | None = None,
    initiator: str | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any]:
    """Insert a task; ``schedule_id`` names the schedule that fired it, ``budget_usd`` its own spend cap.

    ``workspace_dir`` is the directory the user named for it (``work_dir`` until the task first starts), and
    ``workspace_mode`` and ``workspace_base`` how it runs there (``agents.task_workspaces``).

    ``chat_id``, ``chat_kind``, ``chat_mention`` and ``chat_group`` are who to tell when the task ends
    (``agents.task_notice``): a Telegram chat, a Lark sender's open_id, or a Lark group and the sender to @-mention
    there, ``chat_group`` saying the chat is a group chat; None for a task that did not come from either.
    ``original_user_text`` is the user's message the Manager's task JSON answered (kept as history); ``title`` the few words the Manager names the task with.
    ``manager_id`` is the Manager the task belongs to, ``template`` what the task template it came from said then.
    ``origin_thread`` is the web chat thread it was asked in (None for a task from anywhere else), ``client_id``
    the API client it came through (None for none).
    ``origin_reply_route`` keeps the original chat and Lark message for progress after a channel restart.
    ``research`` is a research task's marker (``agents.research.marker``), stored with the row and never changed
    after (a trigger refuses it); its ``budget_usd`` is the task's own spend cap, so a research task is never
    created without one, and it always runs ``in_place``.
    """
    pool = pool or get_pool()
    if research is not None:
        budget_usd, workspace_mode = research["budget_usd"], "in_place"  # it reads the checkout, in place
    now = datetime.now(timezone.utc)
    config_json = _config_json(config)
    # Real paths are what tasks.select compares. The stored text stays as the caller wrote it.
    real_work, real_space = canonical_directory(work_dir), canonical_directory(workspace_dir)
    extra_columns: list[str] = []
    extra_params: list[Any] = []
    for col, val in (
        ("origin_session", origin_session),
        ("origin_chat", origin_chat),
        ("origin_sender", origin_sender),
        ("advisor_profile_state", advisor_profile_state),
        ("advisor_profile_id", advisor_profile_id),
        ("advisor_profile_code", advisor_profile_code),
        ("advisor_profile_reason", advisor_profile_reason),
        ("advice_check_profile_id", advice_check_profile_id),
        ("initiator", initiator),
    ):
        if val is not None:
            extra_columns.append(col)
            extra_params.append(val)
    extra_sql = "".join(f", {col}" for col in extra_columns)
    extra_placeholders = "".join(f", ${i}" for i in range(28, 28 + len(extra_params)))
    real_start = 28 + len(extra_params)
    real_values = f"${real_start}, ${real_start + 1}"
    research_param = f"${real_start + 2}"
    await pool.execute(
        f"""
        INSERT INTO tasks (id, requirement, goal_id, work_dir, project_id,
                           config, status, correlation_id, origin_channel_id, chat_id, original_user_text, title,
                           created_at, updated_at, schedule_id, budget_usd, chat_kind, chat_mention,
                           workspace_dir, workspace_mode, workspace_base, manager_id, template, origin_thread,
                           client_id, origin_reply_route, workflow, chat_group{extra_sql},
                           work_dir_real, workspace_dir_real, research)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $13, $14, $15, $16, $17, $18, $19, $20,
                $21, $22::jsonb, $23, $24, $25::jsonb, $26::jsonb, $27{extra_placeholders}, {real_values}, {research_param}::jsonb)
        ON CONFLICT (id) DO NOTHING
        """,
        task_id, requirement, goal_id, work_dir, project_id,
        config_json, status, correlation_id, origin_channel_id, chat_id, original_user_text, task_title(title), now,
        schedule_id, budget_usd, chat_kind, chat_mention, workspace_dir, workspace_mode, workspace_base,
        manager_id, json.dumps(dict(template)) if template is not None else None,
        origin_thread or None, client_id,
        json.dumps(dict(origin_reply_route)) if origin_reply_route is not None else None,
        json.dumps(dict(workflow)) if workflow is not None else None, chat_group,
        *extra_params,
        real_work, real_space, json.dumps(dict(research)) if research is not None else None,
    )
    from ..agents.channels.outbound import clear_task_revocations

    clear_task_revocations(task_id)
    try:
        from . import bot_sessions as db_bot_sessions

        await db_bot_sessions.sync_task_to_session(
            {
                "id": task_id,
                "manager_id": manager_id,
                "title": task_name(title=task_title(title), goal_id=goal_id, requirement=requirement, task_id=task_id),
                "requirement": requirement,
                "project_id": project_id,
                "work_dir": work_dir,
                "workspace_dir": workspace_dir,
                "status": status,
                "schedule_id": schedule_id,
                "created_at": now,
                "updated_at": now,
            },
            pool=pool,
        )
    except Exception:
        logger.debug("could not mirror task %s into bot session", task_id, exc_info=True)
    return {"task_id": task_id, "created_at": now.isoformat()}


async def set_work_dir(task_id: str, work_dir: str, *, pool: asyncpg.Pool | None = None) -> None:
    """Where the task runs from now on: its worktree's task directory, once the worktree is made."""
    pool = pool or get_pool()
    await pool.execute(
        "UPDATE tasks SET work_dir = $2, work_dir_real = $3, updated_at = now() WHERE id = $1",
        task_id, work_dir, canonical_directory(work_dir))


async def get_task_initiator(task_id: str, *, pool: asyncpg.Pool | asyncpg.Connection | None = None) -> str | None:
    """Read ``tasks.initiator`` for admission checks; omitted from public task JSON."""
    pool = pool or get_pool()
    value = await pool.fetchval("SELECT initiator FROM tasks WHERE id = $1", task_id)
    return str(value) if isinstance(value, str) else None


async def active_workspaces(*, besides: str | None = None,
                            pool: asyncpg.Pool | asyncpg.Connection | None = None) -> list[dict[str, Any]]:
    """The tasks in progress (or waiting for the user) and the directory each names as its workspace (its work_dir
    for a task from before workspaces), but ``besides``."""
    pool = pool or get_pool()
    rows = await pool.fetch(
        "SELECT id, title, goal_id, requirement, status, workspace_mode, manager_id, project_id, "
        "COALESCE(NULLIF(workspace_dir, ''), work_dir) AS workspace FROM tasks "
        "WHERE status = ANY($1::text[]) AND id <> COALESCE($2, '') ORDER BY created_at",
        list(ACTIVE_STATUSES), besides,
    )
    return [_task(row) for row in rows]


async def manager_of(task_ids: Collection[str], *, pool: asyncpg.Pool | asyncpg.Connection | None = None) -> dict[str, str]:
    """The Manager each of the tasks belongs to (a task that does not exist is left out)."""
    if not task_ids:
        return {}
    pool = pool or get_pool()
    rows = await pool.fetch("SELECT id, manager_id FROM tasks WHERE id = ANY($1::text[])", list(task_ids))
    return {row["id"]: row["manager_id"] for row in rows}


async def direct_chat_of(channel_id: str, person: str, *, pool: asyncpg.Pool | asyncpg.Connection | None = None
                         ) -> str | None:
    """The direct chat ``person`` (a Lark open_id) talks to the bot ``channel_id`` in, as their latest task asked for
    there recorded it (``origin_reply_route.chat_id``); None when none did."""
    return await (pool or get_pool()).fetchval(
        "SELECT origin_reply_route->>'chat_id' FROM tasks WHERE origin_channel_id = $1 AND chat_id = $2 "
        "AND chat_kind = 'user' AND NOT chat_group AND origin_reply_route ? 'chat_id' "
        "ORDER BY created_at DESC LIMIT 1", channel_id, person)


async def names_and_projects_of(
    task_ids: Collection[str], *, pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, dict[str, Any]]:
    """Current names and projects in one read; missing tasks are left out."""
    if not task_ids:
        return {}
    pool = pool or get_pool()
    rows = await pool.fetch(
        "SELECT id, project_id, title, goal_id, requirement FROM tasks WHERE id = ANY($1::text[])", list(task_ids))
    return {row["id"]: {"project_id": row["project_id"],
                        "name": task_name(title=row["title"], goal_id=row["goal_id"],
                                          requirement=row["requirement"], task_id=row["id"])} for row in rows}


# Called with a task's id (and optional ``run_no`` when the listener accepts it) when it leaves the active statuses
# or is reset for a restart (the server registers the explorer cascade and live-worker cleanup here); a failing
# listener never blocks the status change.
task_ended_listeners: list[Callable[..., Awaitable[None]]] = []


def _listener_accepts_run_no(listener: Callable[..., Any]) -> bool:
    try:
        params = inspect.signature(listener).parameters
    except (TypeError, ValueError):
        return False
    return "run_no" in params


async def _emit_task_ended(task_id: str, *, run_no: int | None = None) -> None:
    if run_no is not None and _listener_accepts_run_no(_task_ended):
        await _task_ended(task_id, run_no=run_no)
    else:
        await _task_ended(task_id)


async def _task_ended(task_id: str, *, run_no: int | None = None) -> None:
    for listener in list(task_ended_listeners):
        try:
            if run_no is not None and _listener_accepts_run_no(listener):
                await listener(task_id, run_no=run_no)
            else:
                await listener(task_id)
        except Exception:
            logger.warning("task %s: a task-end listener failed", task_id, exc_info=True)


async def claim_task_stop(
    task_id: str,
    *,
    expected_run_no: int | None = None,
    allowed_statuses: Sequence[str] = ACTIVE_STATUSES,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any] | None:
    """Atomically claim a running task for stopping on ``expected_run_no`` by moving it to ``stopping``.

    Returns the claimed row, or ``None`` when the task is missing, not in ``allowed_statuses``, already
    ``stopping``, or its ``run_no`` no longer matches ``expected_run_no``.
    """
    pool = pool or get_pool()
    row = await pool.fetchrow(
        """
        UPDATE tasks
        SET status = 'stopping', updated_at = now()
        WHERE id = $1
          AND status = ANY($2::text[])
          AND status <> 'stopping'
          AND ($3::integer IS NULL OR run_no = $3)
        RETURNING *
        """,
        task_id,
        list(allowed_statuses),
        expected_run_no,
    )
    return _task(row) if row is not None else None


async def update_task_status(
    task_id: str,
    status: str,
    *,
    planner_id: str | None = None,
    result_summary: str | None = None,
    process_record: Mapping[str, Any] | None = None,
    error: str | None = None,
    fail_kind: FailKind | None = None,
    pool: asyncpg.Pool | None = None,
    notify: bool = True,
    keep_ended: bool = False,
    expected_run_no: int | None = None,
) -> bool:
    """Set the task's status; the fields given (not ``None``) are set too, and kept until a restart.

    ``keep_ended`` leaves a ``stopped`` or ``cancelled`` row as it is when ``status`` is another one (a Planner's late
    status must not undo a stop); the result is False when it did. A restart moves the row through its own claim.

    ``notify`` runs the task-end listeners. A caller that still holds this task's row lock passes False and
    runs them after committing: a listener takes its own connection and would wait on that lock.
    """
    pool = pool or get_pool()
    now = datetime.now(timezone.utc)
    completed_at = now if status in ("completed", "failed", "cancelled") else None
    attempt_ended_at = now if status in ("completed", "failed", "cancelled", "stopped") else None

    result = await pool.execute(
        """
        UPDATE tasks
        SET status = $2,
            planner_id = COALESCE($3, planner_id),
            result_summary = COALESCE($4, result_summary),
            error = COALESCE($5, error),
            updated_at = $6,
            completed_at = COALESCE($7, completed_at),
            fail_kind = COALESCE($8, fail_kind),
            attempt_ended_at = COALESCE($9, attempt_ended_at),
            process_record = COALESCE($10::jsonb, process_record)
        WHERE id = $1 AND ($12::integer IS NULL OR run_no = $12)
          AND NOT ($11 AND status IN ('completed', 'failed', 'stopped', 'cancelled') AND $2 <> status)
        """,
        task_id, status, planner_id, result_summary, error, now, completed_at,
        FailKind(fail_kind).value if fail_kind else None,
        attempt_ended_at,
        json.dumps(process_record, ensure_ascii=False) if process_record is not None else None,
        keep_ended, expected_run_no,
    )
    if expected_run_no is not None and result != "UPDATE 1":
        return False
    if keep_ended and result == "UPDATE 0" and await get_task(task_id, pool=pool):
        return False
    if status in ("stopped", "cancelled") and result == "UPDATE 1":
        from ..agents.channels.outbound import revoke_send_authorization
        from . import channel_outbox

        revoke_send_authorization(task_id, expected_run_no)
        try:
            in_tx = getattr(pool, "is_in_transaction", None)
            if callable(in_tx) and in_tx():
                async with pool.transaction():
                    await channel_outbox.cancel_task_run(task_id, expected_run_no, pool=pool)
            else:
                await channel_outbox.cancel_task_run(task_id, expected_run_no, pool=pool)
        except Exception:
            logger.debug("could not retire outbox rows on status=%s for task %s", status, task_id, exc_info=True)
    if notify and status in ("completed", "failed", "cancelled", "stopped"):
        await _emit_task_ended(task_id, run_no=expected_run_no)
    return True


async def settle_completion(
    task_id: str,
    *,
    expected_run_no: int,
    result_summary: str,
    plan: Mapping[str, Any] | None = None,
    process_record: Mapping[str, Any] | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> bool:
    """Check the run, write the task result and write the completed plan row in one transaction.

    When the task is missing, its run number differs, or it is already in a terminal non-completed
    state (``stopped``, ``cancelled`` or ``failed``), neither ``tasks`` nor ``task_plans`` is written
    and the result is ``False``.
    """
    from . import plans as db_plans

    pool = pool or get_pool()
    now = datetime.now(timezone.utc)
    async with _connection(pool) as conn:
        own = not conn.is_in_transaction()
        async with conn.transaction() if own else nullcontext():
            updated = await conn.fetchval(
                """
                UPDATE tasks
                SET status = 'completed',
                    phase = 'completed',
                    result_summary = $2,
                    updated_at = $3,
                    completed_at = COALESCE($3, completed_at),
                    attempt_ended_at = COALESCE($3, attempt_ended_at),
                    process_record = COALESCE($4::jsonb, process_record)
                WHERE id = $1 AND run_no = $5
                  AND status NOT IN ('stopped', 'cancelled', 'failed')
                RETURNING id
                """,
                task_id, result_summary, now,
                json.dumps(process_record, ensure_ascii=False) if process_record is not None else None,
                expected_run_no,
            )
            if updated is None:
                return False
            if plan is not None:
                await db_plans.write(
                    conn, task_id, plan={**plan, "status": "completed", "run_no": expected_run_no},
                )
            return True


async def update_task_phase(
    task_id: str,
    phase: str,
    *,
    pool: asyncpg.Pool | None = None,
    expected_run_no: int | None = None,
) -> bool:
    pool = pool or get_pool()
    result = await pool.execute(
        "UPDATE tasks SET phase = $2, updated_at = now() WHERE id = $1 "
        "AND ($3::integer IS NULL OR run_no = $3)",
        task_id, phase, expected_run_no,
    )
    return result == "UPDATE 1"


async def get_task_run_no(task_id: str) -> int | None:
    return await get_pool().fetchval("SELECT run_no FROM tasks WHERE id = $1", task_id)


async def get_task(task_id: str, *, pool: asyncpg.Pool | None = None,
                   for_update: bool = False) -> dict[str, Any] | None:
    """Read a task; ``for_update`` locks its status in the caller's transaction until cleanup commits."""
    pool = pool or get_pool()
    lock = " FOR NO KEY UPDATE" if for_update else ""
    row = await pool.fetchrow("SELECT * FROM tasks WHERE id = $1" + lock, task_id)
    if row is None:
        return None
    return _task(row)


async def set_continues_schedule_session(task_id: str, continues: bool) -> None:
    """Whether this run actually resumed the schedule's claimed Planner conversation."""
    await get_pool().execute("UPDATE tasks SET continues_schedule_session = $2 WHERE id = $1", task_id, continues)


async def set_planner_session_label(task_id: str, label: str) -> None:
    """Persist the session-directory label this task's Planner uses.

    Resume uses it to find that session's directory, and cleanup keeps the directory of every live task.
    It is ``planner-schedule-<id>`` while the task is in the schedule's stored conversation, and the task's
    own label (``planner-<task id>``) once a fresh session is its own, so that session's directory and
    per-turn cleanup stay off the schedule's.
    """
    await get_pool().execute("UPDATE tasks SET planner_session_label = $2 WHERE id = $1", task_id, label)


async def live_planner_session_labels(*, pool: asyncpg.Pool | None = None) -> list[tuple[str, str | None]]:
    """``(planner_session_label, runtime_type)`` of every live task that persisted a Planner storage label.

    The runtime is the one on that task's Planner session, when it has one. Startup cleanup keeps those
    directories after a schedule reset clears the stored session. A task that is not live, including one
    that was deleted, contributes nothing.
    """
    pool = pool or get_pool()
    rows = await pool.fetch(
        """
        SELECT t.planner_session_label AS label, s.runtime_type
        FROM tasks t
        LEFT JOIN agent_sessions s ON s.agent_id = 'planner-' || t.id
        WHERE t.planner_session_label IS NOT NULL AND t.status = ANY($1::text[])
        """,
        list(ACTIVE_STATUSES),
    )
    return [(row["label"], row["runtime_type"]) for row in rows]


def step_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """A ``task_steps`` row as the plan and the task page read it: ``result`` and ``review_roles`` decoded, the array
    columns as lists."""
    step = dict(row)
    for name in ("result", "review_roles", "ready_when", "accept_when", "checks"):
        if isinstance(step.get(name), str):
            step[name] = json.loads(step[name])
    for name in ("target_files", "validation_commands", "acceptance_criteria", "depends_on", "feedback",
                 "missed_messages"):
        step[name] = list(step.get(name) or [])
    if not step.get("checks"):
        step.pop("checks", None)
    return step


async def get_task_with_steps(task_id: str, *, pool: asyncpg.Pool | None = None) -> dict[str, Any] | None:
    pool = pool or get_pool()
    task_row = await pool.fetchrow(f"{_WITH_PROJECT} WHERE t.id = $1", task_id)
    if task_row is None:
        return None

    step_rows = await pool.fetch(
        "SELECT * FROM task_steps WHERE task_id = $1 ORDER BY step_index",
        task_id,
    )
    result = _task(task_row)
    result["steps"] = [step_row(r) for r in step_rows]
    result["journal"] = await db_journal.list_entries(task_id, pool=pool)
    return result


async def delete_task(
    task_id: str,
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> bool:
    pool = pool or get_pool()
    async with _connection(pool) as conn:
        own = not conn.is_in_transaction()
        async with conn.transaction() if own else nullcontext():
            exists = await conn.fetchval("SELECT 1 FROM tasks WHERE id = $1 FOR UPDATE", task_id)
            if exists is None:
                return False
            await conn.execute("DELETE FROM task_steps WHERE task_id = $1", task_id)
            await conn.execute("DELETE FROM activity WHERE task_id = $1", task_id)
            await conn.execute("DELETE FROM task_plans WHERE task_id = $1", task_id)
            await conn.execute("DELETE FROM agent_sessions WHERE agent_id = $1", planner_agent_id(task_id))
            result = await conn.execute("DELETE FROM tasks WHERE id = $1", task_id)
            return result == "DELETE 1"


async def _restore_template_roles(conn: asyncpg.Connection, task_id: str) -> None:
    """Restore version 1 roles from the task's template or workflow snapshot when planning anew."""
    from . import task_roles as db_task_roles  # task_roles imports projects, which imports this module

    row = await conn.fetchrow("SELECT template, workflow FROM tasks WHERE id = $1", task_id)
    for source in ("template", "workflow"):
        snapshot = row[source]
        if isinstance(snapshot, str):
            snapshot = json.loads(snapshot)
        for item in (snapshot or {}).get("roles") or ():
            key = item.get("role_key") or item["key"]
            profile_id = item.get("profile_id")
            if profile_id is not None and not await conn.fetchval(
                    "SELECT 1 FROM agent_profiles WHERE id = $1", profile_id):
                profile_id = None
            name = snapshot.get("name") or ""
            await db_task_roles.add_first_version(
                conn, task_id, key,
                {**item, "via": source, "reason": f"from {source} {name}", "profile_id": profile_id},
                {"step_id": "", "kind": "role_defined", "learnings": [],
                 "summary": f"Role {key} v1 restored from the task {source} {name}"})


async def _clear_restart_plan(conn: asyncpg.Connection, task_id: str) -> None:
    """Drop the plan a restart planned anew, and restore the template roles. The caller owns the transaction."""
    await conn.execute("DELETE FROM task_planner_profiles WHERE task_id = $1", task_id)
    await conn.execute("DELETE FROM task_roles WHERE task_id = $1", task_id)
    await _restore_template_roles(conn, task_id)
    # Its room goes with the plan: what its agents agreed on was for the steps planned anew.
    for table in ("room_consults", "room_watches", "room_reads", "room_messages"):
        await conn.execute(f"DELETE FROM {table} WHERE task_id = $1", task_id)
    await conn.execute("DELETE FROM task_steps WHERE task_id = $1", task_id)
    await conn.execute("DELETE FROM task_plans WHERE task_id = $1", task_id)
    await conn.execute("DELETE FROM agent_sessions WHERE agent_id = $1", planner_agent_id(task_id))
    # Replanning resets Planner-initialized / off / defaulted advisor profile state to pending (while project
    # advisor is still on) so the new planning pass initializes again; user choices and legacy NULL stay intact.
    await conn.execute(
        """
        UPDATE tasks
           SET advisor_profile_state = CASE
                   WHEN advisor_profile_state IN ('planner', 'off', 'defaulted')
                   THEN CASE WHEN (SELECT advisor FROM projects WHERE id = tasks.project_id) = 'on'
                             THEN 'pending' ELSE NULL END
                   ELSE advisor_profile_state
               END,
               advisor_profile_id = CASE
                   WHEN advisor_profile_state IN ('planner', 'off', 'defaulted') THEN NULL
                   ELSE advisor_profile_id
               END,
               advisor_profile_code = CASE
                   WHEN advisor_profile_state IN ('planner', 'off', 'defaulted') THEN NULL
                   ELSE advisor_profile_code
               END,
               advisor_profile_reason = CASE
                   WHEN advisor_profile_state IN ('planner', 'off', 'defaulted') THEN NULL
                   ELSE advisor_profile_reason
               END
         WHERE id = $1
        """,
        task_id,
    )


async def update_advisor_profile(
    task_id: str,
    *,
    state: str | None,
    profile_id: str | None,
    code: str | None = None,
    reason: str | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> bool:
    """Persist a task's advisor profile state and selection. Callers must go through ``agents.advisor_profile``."""
    pool = pool or get_pool()
    result = await pool.execute(
        """
        UPDATE tasks
           SET advisor_profile_state = $2,
               advisor_profile_id = $3,
               advisor_profile_code = $4,
               advisor_profile_reason = $5,
               updated_at = now()
         WHERE id = $1
        """,
        task_id, state, profile_id, code, reason,
    )
    return result == "UPDATE 1"


async def update_advice_check_profile(
    task_id: str,
    profile_id: str | None,
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> bool:
    """Persist a task's user-chosen advice_check profile override (NULL clears). Call via ``agents.advisor_profile``."""
    pool = pool or get_pool()
    result = await pool.execute(
        "UPDATE tasks SET advice_check_profile_id = $2, updated_at = now() WHERE id = $1",
        task_id, profile_id,
    )
    return result == "UPDATE 1"


# ``delivery = NULL`` hides the previous run's claim on a pending task. The authority that a new run
# delivers again is the run number and body hash checked in code, including when the body is unchanged.
_RESET_FOR_RESTART = """
        UPDATE tasks
        SET status = $2, phase = $3, run_no = run_no + 1,
            error = NULL, completed_at = NULL, attempt_ended_at = NULL, fail_kind = NULL,
            result_summary = NULL, process_record = NULL, delivery = NULL, updated_at = now()
        WHERE id = $1
        """

_RESET_FOR_RESTART_WITH_COORDINATOR = """
        UPDATE tasks
        SET status = $2, phase = $3, run_no = run_no + 1,
            coordinator_mode = COALESCE($4, coordinator_mode),
            coordinator_session_key = COALESCE($5, coordinator_session_key),
            error = NULL, completed_at = NULL, attempt_ended_at = NULL, fail_kind = NULL,
            result_summary = NULL, process_record = NULL, delivery = NULL, updated_at = now()
        WHERE id = $1
        """


async def reset_task_for_restart(
    task_id: str,
    *,
    keep_steps: bool = False,
    expected_status: str | None = None,
    status: str = "pending",
    phase: str = "pending",
    coordinator_mode: str | None = None,
    coordinator_session_key: str | None = None,
    notify: bool = True,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> bool:
    """Clear the task's outcome before it runs again.

    Planned anew, its steps, its plan, its Planner's session, its Planner's
    choices of Agent Profile and the roles its Planner defined go; continuing its
    plan (``keep_steps``), they stay. ``expected_status`` claims the row only while
    it still has that status, in the caller's transaction when one is already open.
    ``status`` and ``phase`` default to ``"pending"`` for Planner restarts; employee
    restarts pass ``status="executing", phase="pending"``. When ``coordinator_mode``
    (and optionally ``coordinator_session_key``) is supplied, the coordinator
    migration is applied atomically inside the same transaction as the restart
    claim, and any live legacy plan row is retired so it serves as handoff context
    only. ``notify`` runs the task-end listeners; a caller that still holds the
    row passes False and runs them after committing.
    """
    pool = pool or get_pool()
    old_run_no: int | None = None
    async with _connection(pool) as conn:
        own = not conn.is_in_transaction()
        async with conn.transaction() if own else nullcontext():
            row = await conn.fetchrow("SELECT status, run_no FROM tasks WHERE id = $1 FOR UPDATE", task_id)
            if row is None or (expected_status is not None and row["status"] != expected_status):
                updated = False
            else:
                old_run_no = row.get("run_no")
                if not keep_steps:
                    await _clear_restart_plan(conn, task_id)
                elif coordinator_mode == "employee":
                    await conn.execute(
                        "UPDATE task_plans SET status = 'stopping', updated_at = now() "
                        "WHERE task_id = $1 AND status IN ('planning', 'executing', 'verifying')",
                        task_id,
                    )
                if coordinator_mode is not None or coordinator_session_key is not None:
                    if expected_status is None:
                        result = await conn.execute(
                            _RESET_FOR_RESTART_WITH_COORDINATOR,
                            task_id, status, phase, coordinator_mode, coordinator_session_key,
                        )
                    else:
                        result = await conn.execute(
                            _RESET_FOR_RESTART_WITH_COORDINATOR + " AND status = $6",
                            task_id, status, phase, coordinator_mode, coordinator_session_key, expected_status,
                        )
                elif expected_status is None:
                    result = await conn.execute(_RESET_FOR_RESTART, task_id, status, phase)
                else:
                    result = await conn.execute(
                        _RESET_FOR_RESTART + " AND status = $4",
                        task_id, status, phase, expected_status,
                    )
                updated = result == "UPDATE 1"
                if updated and old_run_no is not None:
                    from . import channel_outbox

                    await channel_outbox.cancel_task_run(task_id, old_run_no, pool=conn)
        if updated:
            from ..agents.channels.outbound import clear_task_stop_revocation

            clear_task_stop_revocation(task_id, previous_run_no=old_run_no)
        if updated and notify and own:
            await _emit_task_ended(task_id, run_no=old_run_no)
        return updated


async def claim_employee_task_start(
    task_id: str,
    *,
    coordinator_session_key: str,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any] | None:
    """Atomically claim a ``ready`` or ``draft`` task for ``employee`` mode execution.

    Returns the updated task row for the single winning caller, or ``None`` if the task was missing,
    already claimed by a concurrent start, or revoked by an intent rule.
    """
    pool = pool or get_pool()
    async with _connection(pool) as conn, conn.transaction():
        current = await conn.fetchrow("SELECT id, status, config FROM tasks WHERE id = $1 FOR UPDATE", task_id)
        if current is None or current["status"] not in (READY, DRAFT):
            return None
        raw_cfg = current["config"]
        config = json.loads(raw_cfg) if isinstance(raw_cfg, str) else (raw_cfg or {})
        execution_id = None
        if config.get("intent_rule_bound"):
            execution = await conn.fetchrow(
                "SELECT id, revoke_state FROM intent_rule_executions WHERE task_id = $1 FOR UPDATE", task_id,
            )
            if execution is None or execution["revoke_state"] != "none":
                return None
            start = await conn.fetchrow(
                "SELECT state FROM intent_rule_task_starts WHERE task_id = $1 FOR UPDATE", task_id,
            )
            if start is not None and start["state"] == "cancelled":
                return None
            execution_id = execution["id"]
        row = await conn.fetchrow(
            """
            UPDATE tasks
            SET status = 'executing',
                coordinator_mode = 'employee',
                coordinator_session_key = $2,
                updated_at = now()
            WHERE id = $1 AND status = ANY($3::text[])
            RETURNING *
            """,
            task_id,
            coordinator_session_key,
            [READY, DRAFT],
        )
        if row is not None and execution_id is not None:
            await conn.execute(
                "UPDATE intent_rule_executions SET start_state = 'started', updated_at = now() WHERE id = $1",
                execution_id,
            )
            await conn.execute(
                "UPDATE intent_rule_task_starts SET state = 'acknowledged', lease_token = NULL, "
                "lease_until = NULL, updated_at = now() WHERE task_id = $1",
                task_id,
            )
        return _task(row) if row is not None else None


async def start_ready_task(task_id: str, *, pool: asyncpg.Pool | None = None) -> dict[str, Any] | None:
    """Move a ready task to ``pending`` (its Planner starting), once: its row, or None when there is no such task or
    it is not ready."""
    pool = pool or get_pool()
    snapshot = await pool.fetchrow("SELECT config FROM tasks WHERE id=$1", task_id)
    config = json.loads(snapshot["config"]) if snapshot and isinstance(snapshot["config"], str) else snapshot["config"] if snapshot else {}
    if (config or {}).get("intent_rule_bound"):
        from .connection import _connection
        async with _connection(pool) as conn, conn.transaction():
            await conn.fetchrow("SELECT id FROM tasks WHERE id=$1 FOR UPDATE", task_id)
            execution = await conn.fetchrow("SELECT id,revoke_state FROM intent_rule_executions WHERE task_id=$1 FOR UPDATE", task_id)
            if execution is None or execution["revoke_state"] != "none":
                return None
            start = await conn.fetchrow("SELECT state FROM intent_rule_task_starts WHERE task_id=$1 FOR UPDATE", task_id)
            if start is None or start["state"] == "cancelled":
                return None
            row = await conn.fetchrow("UPDATE tasks SET status='pending',updated_at=now() WHERE id=$1 AND status=$2 RETURNING *", task_id, READY)
            if row:
                await conn.execute("UPDATE intent_rule_executions SET start_state='started',updated_at=now() WHERE id=$1", execution["id"])
                await conn.execute("UPDATE intent_rule_task_starts SET state='acknowledged',lease_token=NULL,lease_until=NULL,updated_at=now() WHERE task_id=$1", task_id)
            return _task(row) if row is not None else None
    row = await pool.fetchrow(
        "UPDATE tasks SET status = 'pending', updated_at = now() WHERE id = $1 AND status = ANY($2::text[]) RETURNING *",
        task_id, [READY, DRAFT],
    )
    return _task(row) if row is not None else None


async def started_task_ids(*, besides: list[str], pool: asyncpg.Pool | None = None) -> list[str]:
    """The tasks a previous server left started without a Planner (``pending``), but ``besides`` (resumed instead),
    oldest first. Excludes ``employee``-mode tasks, which are coordinated by a Digital Employee rather than TaskRouter."""
    pool = pool or get_pool()
    rows = await pool.fetch(
        "SELECT id FROM tasks WHERE status = 'pending' AND completed_at IS NULL "
        "AND COALESCE(coordinator_mode, 'planner') != 'employee' "
        "AND NOT (id = ANY($1::text[])) "
        "ORDER BY created_at, id", list(besides),
    )
    return [row["id"] for row in rows]


async def repair_restarted_active_tasks(
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> int:
    """Clear stale terminal fields left on active tasks (e.g. from pre-fix employee restarts)."""
    conn = pool or get_pool()
    result = await conn.execute(
        """
        UPDATE tasks
        SET completed_at = NULL,
            attempt_ended_at = NULL,
            error = NULL,
            fail_kind = NULL,
            result_summary = NULL,
            process_record = NULL,
            delivery = NULL,
            phase = CASE
                WHEN phase IN ('completed', 'failed', 'cancelled', 'stopped') THEN 'pending'
                ELSE phase
            END,
            updated_at = now()
        WHERE status = ANY($1::text[])
          AND (completed_at IS NOT NULL OR attempt_ended_at IS NOT NULL)
        """,
        list(ACTIVE_STATUSES),
    )
    if not isinstance(result, str):
        return 0
    parts = result.split()
    return int(parts[-1]) if len(parts) == 2 and parts[0] == "UPDATE" and parts[1].isdigit() else 0


async def mark_orphaned_tasks_stopped(
    *,
    keep: list[str] | None = None,
    pool: asyncpg.Pool | None = None,
) -> int:
    """Mark the tasks a previous server left running as stopped, except ``keep`` (resumed instead)."""
    pool = pool or get_pool()
    rows = await pool.fetch(
        """
        UPDATE tasks
        SET status = 'stopped', updated_at = now(), attempt_ended_at = now()
        WHERE status = ANY($1::text[]) AND completed_at IS NULL AND NOT (id = ANY($2::text[]))
        RETURNING id
        """,
        list(ACTIVE_STATUSES), list(keep or []),
    )
    from . import step_attempts, task_outcomes

    task_ids = [row["id"] for row in rows]
    if task_ids:
        try:
            await step_attempts.close_attempts_batch(task_ids, "task_ended", "stopped", pool=pool)
        except Exception:
            logger.exception("Failed to close orphaned task attempts")
        try:
            await task_outcomes.record_outcomes(task_ids, "stopped", "restart", pool=pool)
        except Exception:
            logger.exception("Failed to record orphaned task outcomes")
    return len(rows)


async def set_task_title(task_id: str, title: Any, *, pool: asyncpg.Pool | asyncpg.Connection | None = None) -> bool:
    """Make ``title`` (as ``task_title`` stores it) the title of the task, in any status; False when there is no such
    task. ``ValueError`` when nothing is left of ``title`` once normalised."""
    stored = task_title(title)
    if stored is None:
        raise ValueError("a task's title cannot be empty")
    pool = pool or get_pool()
    result = await pool.execute("UPDATE tasks SET title = $2, updated_at = now() WHERE id = $1", task_id, stored)
    return result == "UPDATE 1"


async def update_task_config(
    task_id: str,
    *,
    requirement: str | None = None,
    work_dir: str | None = None,
    config: dict[str, Any] | None = None,
    pool: asyncpg.Pool | None = None,
) -> bool:
    pool = pool or get_pool()
    sets: list[str] = []
    args: list[Any] = [task_id]
    idx = 2
    if requirement is not None:
        sets.append(f"requirement = ${idx}")
        args.append(requirement)
        idx += 1
    if work_dir is not None:
        sets.append(f"work_dir = ${idx}")
        args.append(work_dir)
        idx += 1
        sets.append(f"work_dir_real = ${idx}")
        args.append(canonical_directory(work_dir))
        idx += 1
    if config is not None:
        # Execution ownership is server metadata, retained under the same row
        # update even when the caller replaces every editable config field.
        sets.append(f"config = ${idx}::jsonb || CASE WHEN config->'intent_rule_bound'='true'::jsonb "
                    "THEN '{\"intent_rule_bound\":true}'::jsonb ELSE '{}'::jsonb END")
        args.append(_config_json(config))
        idx += 1
    if not sets:
        return False
    sets.append("updated_at = now()")
    sql = f"UPDATE tasks SET {', '.join(sets)} WHERE id = $1 AND status = 'init'"
    result = await pool.execute(sql, *args)
    return result == "UPDATE 1"


async def set_task_budget(task_id: str, budget_usd: float, *, pool: asyncpg.Pool | None = None) -> bool:
    """Set the task's own spend cap (over its project's)."""
    pool = pool or get_pool()
    result = await pool.execute("UPDATE tasks SET budget_usd = $2, updated_at = now() WHERE id = $1",
                                task_id, budget_usd)
    return result == "UPDATE 1"


async def set_task_project(
    task_id: str,
    project_id: str,
    *,
    pool: asyncpg.Pool | None = None,
) -> bool:
    """Move a task, whatever its status, to another project; False when there is no such task."""
    pool = pool or get_pool()
    result = await pool.execute(
        "UPDATE tasks SET project_id = $2, updated_at = now() WHERE id = $1",
        task_id, project_id,
    )
    return result == "UPDATE 1"


# The filters a task list takes ($1 project, $2 status, $3 and $4 a group's statuses, $5 schedule).
_FILTERS = """
    ($1::text IS NULL OR t.project_id = $1) AND ($2::text[] IS NULL OR t.status = ANY($2::text[]))
    AND ($3::text[] IS NULL OR (t.status = ANY($3::text[])) = $4) AND ($5::text IS NULL OR t.schedule_id = $5)
"""
# A literal substring, so '%' and '_' in a search never become SQL wildcards.
_SEARCH = ("strpos(lower(regexp_replace(concat_ws(' ', t.id, t.title, t.requirement, p.name, t.goal_id), "
           "'\\s+', ' ', 'g')), {parameter}) > 0")


async def project_tasks(project_id: str, *, manager_id: str | None = None,
                        pool: asyncpg.Pool | None = None) -> list[dict[str, Any]]:
    """All project task ids and statuses (only this Manager's when given), without pagination or detail joins."""
    pool = pool or get_pool()
    return [dict(row) for row in await pool.fetch(
        "SELECT id, status FROM tasks WHERE project_id = $1 AND ($2::text IS NULL OR manager_id = $2) "
        "ORDER BY created_at, id", project_id, manager_id)]


def _covered_statuses(names: Sequence[str]) -> list[str]:
    """Task statuses the filter names cover, first seen first. An unknown name matches itself."""
    covered: list[str] = []
    for name in names:
        for status in STATUS_FILTERS.get(name, (name,)):
            if status not in covered:
                covered.append(status)
    return covered


async def list_tasks(
    *,
    limit: int = 50,
    offset: int = 0,
    project_id: str | None = None,
    status: str | None = None,
    statuses: Sequence[str] | None = None,
    group: TaskGroup | None = None,
    schedule_id: str | None = None,
    before: str | None = None,
    manager_id: str | None = None,
    project_ids: Sequence[str] | None = None,
    query: str = "",
    exclude_scheduled: bool = False,
    exclude_ids: Sequence[str] | None = None,
    since_days: int | None = None,
    sort: str = "recent",
    priority_cursor: tuple[int, datetime, str] | None = None,
    pool: asyncpg.Pool | None = None,
) -> list[dict[str, Any]]:
    """The newest tasks (by creation, then id — or by status priority when ``sort='priority'``), each with its
    ``project_name`` and ``schedule_name``; only one project's when ``project_id`` is given, one schedule's when
    ``schedule_id`` is, only those covered by the ``status`` filter or the union of ``statuses`` (unknown names match
    exactly), or in ``group``, when it is, only those after the cursor ``before`` / ``priority_cursor`` when given,
    and only ``manager_id``'s when given. ``query`` searches the id, title, requirement, project name and goal before
    paging. ``exclude_scheduled`` leaves out the tasks an agent schedule created. ``exclude_ids`` leaves out matching
    task IDs (e.g. archived tasks) before ``LIMIT``. ``since_days`` keeps only tasks whose
    ``COALESCE(updated_at, created_at)`` falls within the last ``since_days`` days."""
    if sort not in ("recent", "priority"):
        raise ValueError(f"unknown sort {sort!r}; expected 'recent' or 'priority'")
    if since_days is not None and (isinstance(since_days, bool) or not isinstance(since_days, int) or since_days < 1):
        raise ValueError(f"since_days must be a positive integer, got {since_days!r}")
    pool = pool or get_pool()
    group_statuses, inside = _group_filter(group)
    covered = (_covered_statuses(statuses) if statuses is not None
               else STATUS_FILTERS.get(status, (status,)) if status is not None else None)
    excluded = list(exclude_ids) if exclude_ids else None
    if sort == "priority":
        t_rank = _priority_rank_sql("t")
        t_ts = "COALESCE(t.updated_at, t.created_at)"
        if priority_cursor is not None:
            cursor_rank, cursor_ts, cursor_id = priority_cursor
            cursor_clause = (
                f"AND (({t_rank}) > $6::integer "
                f"OR (({t_rank}) = $6::integer AND ({t_ts}, t.id) < ($15::timestamptz, $16::text)))"
            )
            args: list[Any] = [
                project_id, covered, group_statuses, inside, schedule_id, cursor_rank, limit, offset,
                manager_id, query, project_ids, exclude_scheduled, excluded, since_days, cursor_ts, cursor_id,
            ]
        else:
            b_rank = _priority_rank_sql("b")
            cursor_clause = (
                f"AND ($6::text IS NULL OR ({t_rank}) > (SELECT {b_rank} FROM tasks b WHERE b.id = $6) "
                f"OR (({t_rank}) = (SELECT {b_rank} FROM tasks b WHERE b.id = $6) "
                f"AND ({t_ts}, t.id) < (SELECT COALESCE(b.updated_at, b.created_at), b.id FROM tasks b WHERE b.id = $6)))"
            )
            args = [
                project_id, covered, group_statuses, inside, schedule_id, before, limit, offset,
                manager_id, query, project_ids, exclude_scheduled, excluded, since_days,
            ]
        order_clause = f"ORDER BY ({t_rank}) ASC, {t_ts} DESC, t.id DESC LIMIT $7 OFFSET $8"
    else:
        cursor_clause = "AND ($6::text IS NULL OR (t.created_at, t.id) < (SELECT b.created_at, b.id FROM tasks b WHERE b.id = $6))"
        order_clause = "ORDER BY t.created_at DESC, t.id DESC LIMIT $7 OFFSET $8"
        args = [
            project_id, covered, group_statuses, inside, schedule_id, before, limit, offset,
            manager_id, query, project_ids, exclude_scheduled, excluded, since_days,
        ]
    rows = await pool.fetch(
        f"""
        {_WITH_PROJECT}
        WHERE {_FILTERS}
          {cursor_clause}
          AND ($9::text IS NULL OR t.manager_id = $9)
          AND ($10 = '' OR {_SEARCH.format(parameter='$10')})
          AND ($11::text[] IS NULL OR t.project_id = ANY($11))
          AND (NOT $12 OR t.schedule_id IS NULL)
          AND ($13::text[] IS NULL OR NOT (t.id = ANY($13::text[])))
          AND ($14::integer IS NULL OR COALESCE(t.updated_at, t.created_at) >= now() - make_interval(days => $14))
        {order_clause}
        """,
        *args,
    )
    return [_task(r) for r in rows]


async def count_by_status(
    *,
    project_id: str | None = None,
    group: TaskGroup | None = None,
    schedule_id: str | None = None,
    manager_id: str | None = None,
    project_ids: Sequence[str] | None = None,
    query: str = "",
    exclude_scheduled: bool = False,
    exclude_ids: Sequence[str] | None = None,
    since_days: int | None = None,
    pool: asyncpg.Pool | None = None,
) -> dict[str, int]:
    """How many tasks ``list_tasks`` with these filters (``exclude_scheduled``, ``exclude_ids``, ``since_days``
    included) holds, by status filter; unknown statuses keep their keys. Each task counts once, so summing the values
    gives the total."""
    if since_days is not None and (isinstance(since_days, bool) or not isinstance(since_days, int) or since_days < 1):
        raise ValueError(f"since_days must be a positive integer, got {since_days!r}")
    pool = pool or get_pool()
    statuses, inside = _group_filter(group)
    excluded = list(exclude_ids) if exclude_ids else None
    rows = await pool.fetch(
        f"SELECT t.status, count(*) AS n FROM tasks t JOIN projects p ON p.id=t.project_id "
        f"WHERE {_FILTERS} AND ($6 = '' OR {_SEARCH.format(parameter='$6')}) "
        "AND ($7::text IS NULL OR t.manager_id = $7) "
        "AND ($8::text[] IS NULL OR t.project_id = ANY($8)) AND (NOT $9 OR t.schedule_id IS NULL) "
        "AND ($10::text[] IS NULL OR NOT (t.id = ANY($10::text[]))) "
        "AND ($11::integer IS NULL OR COALESCE(t.updated_at, t.created_at) >= now() - make_interval(days => $11)) "
        "GROUP BY t.status",
        project_id, None, statuses, inside, schedule_id, query, manager_id, project_ids, exclude_scheduled,
        excluded, since_days,
    )
    counts: dict[str, int] = {}
    for row in rows:
        name = next((name for name, statuses in STATUS_FILTERS.items() if row["status"] in statuses), row["status"])
        counts[name] = counts.get(name, 0) + int(row["n"])
    return counts


async def task_exists(task_id: str, *, pool: asyncpg.Pool | None = None) -> bool:
    pool = pool or get_pool()
    return bool(await pool.fetchval("SELECT EXISTS (SELECT 1 FROM tasks WHERE id = $1)", task_id))


async def status_counts(*, manager_id: str | None = None, project_ids: Sequence[str] | None = None,
                        exclude_ids: Sequence[str] | None = None,
                        exclude_statuses: Sequence[str] | None = None,
                        pool: asyncpg.Pool | None = None) -> list[dict[str, Any]]:
    """How many tasks are in each status, every task counted (with ``manager_id``, that Manager's only): one row
    per project and status (``project_id``, ``project_name``, ``status``, ``count``). A project without tasks has
    one row with ``status`` None and ``count`` 0; tasks of no project have ``project_id`` None.
    When ``exclude_ids`` is given, matching task rows (optionally restricted to ``exclude_statuses``) are excluded."""
    pool = pool or get_pool()
    excluded = list(exclude_ids) if exclude_ids else None
    excluded_statuses = list(exclude_statuses) if exclude_statuses else None
    rows = await pool.fetch(
        """
        SELECT p.id AS project_id, p.name AS project_name, t.status, count(t.id) AS count
        FROM projects p FULL JOIN (
             SELECT * FROM tasks
             WHERE ($1::text IS NULL OR manager_id = $1)
               AND ($2::text[] IS NULL OR project_id = ANY($2))
               AND ($3::text[] IS NULL OR NOT (id = ANY($3) AND ($4::text[] IS NULL OR status = ANY($4))))
        ) t ON t.project_id = p.id
        WHERE ($2::text[] IS NULL OR p.id = ANY($2))
        GROUP BY p.id, p.name, t.status
        """,
        manager_id, project_ids, excluded, excluded_statuses,
    )
    return [dict(r) for r in rows]


UNTRUSTED_SOURCES = ("leads", "intent")


async def mark_untrusted(task_id: str, source: str, *, pool: asyncpg.Pool | asyncpg.Connection | None = None) -> None:
    """Note that outside content (``source``: leads or an intent) went into the task; a mark is never removed."""
    if source not in UNTRUSTED_SOURCES:
        raise ValueError(f"untrusted input is one of {', '.join(UNTRUSTED_SOURCES)}")
    pool = pool or get_pool()
    await pool.execute("UPDATE tasks SET untrusted_inputs = untrusted_inputs || ARRAY[$2]::text[] "
                       "WHERE id = $1 AND NOT ($2 = ANY(untrusted_inputs))", task_id, source)


async def untrusted_inputs(task_id: str, *, pool: asyncpg.Pool | asyncpg.Connection | None = None) -> tuple[str, ...]:
    """The outside content that went into the task (``mark_untrusted``); none for a task that is gone."""
    pool = pool or get_pool()
    return tuple(await pool.fetchval("SELECT untrusted_inputs FROM tasks WHERE id = $1", task_id) or ())
