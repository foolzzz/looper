"""Task entity and TaskRouter: per-task Planner lifecycle management.

The TaskRouter receives TASK_REQUESTs from the Manager and creates each task
ready (``tasks.READY``), without a Planner. A user starts it, from the
dashboard or through the Manager (TASK_START); the TaskRouter then creates a
dedicated PlannerAgent for it and manages the Planner lifecycle. When a task
completes or fails, the TaskRouter tears down the corresponding Planner and
forwards results to the Manager. Every task belongs to a project
(``project_id``), which can change while the task runs. A started task gets its
Planner at once: nothing limits how many tasks run (a task limits its own
Workers and Reviewers, ``agent_settings.resolve_task_concurrency``). At server
start it resumes the tasks the previous server was running, from their plans
in the database (``resume_tasks``), and starts those it had not given a
Planner yet (``start_tasks``). Each task that ends (completed, failed, cancelled or
stopped) is reported to ``on_task_end``: the scheduler records a scheduled
run's outcome there. Before a task's Planner starts, its workspace is made
ready (``task_workspaces.prepare``: a worktree task gets its git worktree);
when it completes, its worktree goes and its branch stays
(``task_workspaces.finish``).
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path
from typing import Any

from .. import admission, attempts, research, step_workspaces, task_workspaces
from ..room import remove_run_sessions
from ..kept_run import AdoptResult, RunHold
from ..broadcast import Broadcaster
from ..bus import MessageBus
from ..supervisor import cancel_and_wait
from ..message import (
    MANAGER_ADDRESS,
    STOP_RUN_NO,
    TASK_ROUTER_ADDRESS,
    AgentAddress,
    CancelBy,
    MessageEnvelope,
    MessageType,
    RestartMode,
    manager_address,
    planner_address,
)
from .. import acceptance_result, task_containers
from ..task_notice import (Notice, NotifyTarget, ends_task, notice_text,
                           notify_channel)
from .planner import PlannerAgent, closing_note

logger = logging.getLogger(__name__)

from ...db import activity as db_activity, ledger as db_ledger, plans as db_plans, tasks as db_tasks

# Told each task's id and final status when it ends.
TaskEndListener = Callable[[str, str], Awaitable[None]]

# What a Planner's final status means to the operator; any other reported status is progress.
_STATUS_CATEGORY = {"completed": db_activity.ActivityCategory.STEP_FINISHED,
                    "failed": db_activity.ActivityCategory.STEP_FAILED}
_TERMINAL_STATUSES = frozenset({"completed", "failed", "stopped", "cancelled"})


def resolve_work_dir(raw: str | None) -> str:
    """The absolute directory a task runs in; there is no default.

    ``~`` is expanded and the path normalized. Raises ``ValueError`` when the
    directory is missing or relative, so callers can ask for a real one.
    """
    text = (raw or "").strip()
    if not text:
        raise ValueError("a work directory is required")
    path = os.path.expanduser(text)
    if not os.path.isabs(path):
        raise ValueError(f"work directory must be an absolute path, got {text!r}")
    return os.path.normpath(path)


@dataclass
class Task:
    task_id: str
    requirement: str
    goal_id: str
    work_dir: str
    project_id: str
    status: str = "pending"  # "pending" | "assigned" | "running" | "completed" | "failed" | "cancelled"
    planner_id: str | None = None
    correlation_id: str = ""
    origin_channel_id: str = ""
    notify: NotifyTarget | None = None  # who is told when it ends (``task_notice``)
    title: str = ""  # the Manager's few words naming it (``db.tasks.task_name``)
    created_at: str = ""
    # Its workspace and how it runs there (``task_workspaces``); '' and None for a task from before them.
    workspace_dir: str = ""
    workspace_mode: str | None = None
    workspace_base: str = ""
    # The Manager it belongs to, and the web chat thread it was asked in ('' when it was not asked in one).
    manager_id: str = "manager"
    origin_thread: str = ""
    # The original chat/message for progress, independent of the task's end-notice recipient.
    origin_reply_route: dict[str, Any] | None = None
    # The research marker when the task only reads and reports (``tasks.research``); None for an ordinary task.
    research: dict[str, Any] | None = None
    run_no: int | None = None

    @classmethod
    def from_row(cls, task_id: str, row: dict[str, Any]) -> Task:
        """The task as its ``tasks`` row has it."""
        return cls(
            task_id=task_id,
            requirement=row["requirement"],
            goal_id=row.get("goal_id") or "",
            work_dir=row.get("work_dir") or "",
            project_id=row["project_id"],
            status=row.get("status", "pending"),
            correlation_id=row.get("correlation_id") or "",
            origin_channel_id=row.get("origin_channel_id") or "",
            notify=NotifyTarget.from_columns(row),
            title=row.get("title") or "",
            workspace_dir=row.get("workspace_dir") or "",
            workspace_mode=row.get("workspace_mode"),
            workspace_base=row.get("workspace_base") or "",
            manager_id=row.get("manager_id") or "manager",
            origin_thread=row.get("origin_thread") or "",
            origin_reply_route=row.get("origin_reply_route"),
            research=row.get("research") if isinstance(row.get("research"), dict) else None,
            run_no=row.get("run_no"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "requirement": self.requirement,
            "goal_id": self.goal_id,
            "status": self.status,
            "planner_id": self.planner_id,
            "correlation_id": self.correlation_id,
        }


@dataclass(frozen=True)
class DirectDone:
    """A task completed in direct mode: ``changed`` is false when it was already completed."""

    status: str
    changed: bool
    branch_line: str | None = None
    warning: str | None = None


class RestartRefusal(StrEnum):
    """Why a restart left the task unchanged.

    ``completed`` is a ``/done`` that won the task row. The restart waited for
    that write, then left the workspace and the plan alone.
    """

    COMPLETED = "completed"
    NOT_RESTARTABLE = "not_restartable"
    NOT_FOUND = "not_found"
    ACTIVE = "active"
    LOST = "lost"


class _RestartClaimLost(Exception):
    """The conditional restart write matched no row. The transaction rolls back."""


# The statuses a restart may claim. ``completed`` is refused on its own, before this check.
_RESTART_STATUSES = (*db_tasks.RESTARTABLE_STATUSES, "running", "executing", "waiting_user", "waiting",
                     "assigned", db_tasks.READY)


def _restart_refusal(row: dict[str, Any] | None) -> RestartRefusal | None:
    """Why ``row`` cannot be restarted, or None when a restart may claim it."""
    if row is None:
        return RestartRefusal.NOT_FOUND
    status = row["status"]
    if status == "completed":
        return RestartRefusal.COMPLETED
    if status not in _RESTART_STATUSES:
        return RestartRefusal.NOT_RESTARTABLE
    return None


def _log_restart_refusal(task_id: str, row: dict[str, Any] | None, refusal: RestartRefusal) -> None:
    if refusal is RestartRefusal.NOT_FOUND:
        logger.warning("task %s not found in DB, ignoring restart", task_id)
    elif refusal is RestartRefusal.COMPLETED:
        logger.info("task %s is completed; not restarting it", task_id)
    elif refusal is RestartRefusal.ACTIVE:
        logger.warning("task %s already active, ignoring restart", task_id)
    else:
        logger.warning("task %s status=%s not restartable", task_id, None if row is None else row.get("status"))


async def _close_restart_attempts(task_id: str, conn: Any) -> None:
    """Close this run's attempts before the restart increments ``run_no``.

    On the caller's transaction the write is a savepoint: a failure is logged and does not abort the claim.
    Without a connection (the in-memory stand-in) it is the same best-effort call as before.
    """
    if conn is None:
        await attempts.close_attempts(task_id, failure_kind=attempts.FailureKind.STOPPED)
        return
    from ...db import step_attempts as db_step_attempts

    try:
        async with conn.transaction():
            await db_step_attempts.close_attempts(
                task_id, attempts.Decision.TASK_ENDED.value, attempts.FailureKind.STOPPED.value, pool=conn)
    except Exception:
        logger.exception("Attempt observation failed: close_attempts")


@asynccontextmanager
async def _task_transaction():
    """A transaction on the process pool, held across a restart's re-read, cleanup and claim.

    The pool is taken directly. ``connection.transaction`` is only the fallback when no pool is open
    (agent tests mock that helper). A project move replaces ``connection.transaction`` for the whole
    move, including after the move has released its barrier, so the restart must not call it again.
    """
    from ...db import connection as db_connection

    try:
        pool = db_connection.get_pool()
    except db_connection.PoolNotInitializedError:
        async with db_connection.transaction() as conn:
            yield conn
        return
    async with pool.acquire() as conn:
        async with conn.transaction():
            yield conn


@dataclass(frozen=True)
class _WorkspaceFinish:
    branch_line: str | None = None
    warning: str | None = None


class TaskRouter:
    """Routes tasks to per-task PlannerAgent instances.

    Implements the ManagedAgent protocol so the Supervisor can manage it.
    Dynamically creates/destroys PlannerAgents as tasks arrive and complete.
    """

    def __init__(
        self,
        *,
        runtime_root: Path,
        broadcaster: Broadcaster | None = None,
        claude_bin: str = "claude",
        on_task_end: TaskEndListener | None = None,
        dashboard_url: str = "",
    ) -> None:
        self._runtime_root = runtime_root
        self._on_task_end = on_task_end
        # Where a task's end notice links to (``links``; empty: relative).
        self._dashboard_url = dashboard_url
        self._claude_bin = claude_bin  # each task's Planner runs it
        self._bus: MessageBus | None = None
        self._tasks: dict[str, Task] = {}
        self._handling_message = False
        self._state_lock = asyncio.Lock()
        self._pending_ops: dict[str, tuple[Callable[[], Awaitable[None]], asyncio.Future[None]]] = {}
        self._planners: dict[str, PlannerAgent] = {}
        self._loop_task: asyncio.Task[Any] | None = None
        self._running = False
        self._broadcaster = broadcaster
        # Each Planner's own platform tools (``ops.planner.PlannerOps``; set by ``looper serve``); None: it has none.
        self.planner_ops: Any = None
        self.adopter: Callable[[str, RunHold], Awaitable[AdoptResult]] | None = None
        # Whether a Manager runs now (``ManagerFleet.is_running``; set by ``looper serve``); None: every one does.
        self.manager_running: Callable[[str], bool] | None = None
        self._fallback_warned: set[str] = set()

    @property
    def agent_id(self) -> str:
        return "task-router"

    @property
    def agent_address(self) -> AgentAddress:
        return TASK_ROUTER_ADDRESS

    async def start(self, bus: MessageBus) -> None:
        self._bus = bus
        self._running = True
        self._loop_task = asyncio.create_task(self._message_loop())
        logger.info("task router started")

    async def stop(self) -> None:
        self._running = False
        if self._loop_task:
            await cancel_and_wait(self._loop_task)
        for _, future in list(self._pending_ops.values()):
            if not future.done():
                future.set_result(None)
        self._pending_ops.clear()
        planners = list(self._planners.values())
        # All at once: each waits for its runs and its Claude to end.
        stopped = await asyncio.gather(*(planner.stop() for planner in planners), return_exceptions=True)
        for planner, outcome in zip(planners, stopped):
            if isinstance(outcome, Exception):
                logger.error("planner %s did not stop cleanly", planner.agent_id, exc_info=outcome)
        self._planners.clear()

    def is_healthy(self) -> bool:
        return self._running

    def list_tasks(self) -> list[dict[str, Any]]:
        return [t.to_dict() for t in self._tasks.values()]

    def running_planners(self) -> list[dict[str, Any]]:
        """Tasks with a live Planner: the Planners a user can chat with."""
        planners = []
        for task_id, planner in self._planners.items():
            task = self._tasks.get(task_id)
            planners.append({
                "task_id": task_id,
                "planner_id": planner.agent_id,
                "requirement": task.requirement if task else "",
                "name": db_tasks.task_name(title=task.title, goal_id=task.goal_id, requirement=task.requirement,
                                           task_id=task_id) if task else task_id,
                "status": task.status if task else "running",
                "project_id": task.project_id if task else None,
            })
        return planners

    def drain_waiting(self) -> dict[str, Any]:
        # Do not hold Planner turns or TASK_START: results must reach the database before a decision.
        # Restart drops Planner bus queues, so also wait through message handling before its turn lock.
        return {"planner_turns": [p.agent_id for p in self._planners.values()
                                  if ((p._turn_lock.locked() or p._handling_message)
                                      and not admission.waiting(p.agent_id))
                                  or (self._bus is not None and self._bus.pending_count(p.agent_id))],
                "starting": int(self._handling_message or self._state_lock.locked() or bool(
                    self._bus is not None and self._bus.pending_count(self.agent_id)))}

    def has_planner(self, task_id: str) -> bool:
        """Whether the task has a Planner, including while its stop is still running."""
        return task_id in self._planners

    def set_task_project(self, task_id: str, project_id: str) -> None:
        """Record a moved task's new project on its live entry, if the router holds one."""
        task = self._tasks.get(task_id)
        if task is not None:
            task.project_id = project_id

    async def _message_loop(self) -> None:
        assert self._bus is not None
        try:
            async for envelope in self._bus.subscribe("task-router"):
                if not self._running:
                    if envelope.message_type is MessageType.TASK_START:
                        self._bus.finish_task_start(envelope.message_id)
                    break
                self._handling_message = True
                try:
                    async with self._state_lock:
                        await self._handle(envelope)
                except Exception:
                    logger.exception("task router error handling %s", envelope.message_id)
                finally:
                    self._handling_message = False
        except asyncio.CancelledError:
            pass

    async def _handle(self, envelope: MessageEnvelope) -> None:
        match envelope.message_type:
            case MessageType.TASK_REQUEST:
                await self._handle_task_request(envelope)
            case MessageType.TASK_START:
                assert self._bus is not None
                try:
                    await self._handle_start(envelope)
                finally:
                    self._bus.finish_task_start(envelope.message_id)
            case MessageType.GOAL_STATUS:
                await self._handle_planner_status(envelope)
            case MessageType.TASK_ACCEPTED:
                await self._handle_task_accepted(envelope)
            case MessageType.TASK_CANCEL:
                await self._handle_cancel(envelope)
            case MessageType.TASK_STOP:
                await self._handle_stop(envelope)
            case MessageType.TASK_RESTART:
                await self._handle_restart(envelope)
            case MessageType.SYSTEM_EVENT if envelope.payload.get("type") == "router_op":
                await self._handle_router_op(envelope)

    async def _handle_router_op(self, envelope: MessageEnvelope) -> None:
        entry = self._pending_ops.pop(str(envelope.payload.get("op_id") or ""), None)
        if entry is None:
            return
        op, future = entry
        if future.done():
            return
        try:
            await op()
        except BaseException as exc:
            if not future.done():
                future.set_exception(exc)
            raise
        if not future.done():
            future.set_result(None)

    async def _run_serialized(self, op: Callable[[], Awaitable[None]]) -> None:
        """Serialize TaskRouter state mutations through its message loop when running, else ``_state_lock``."""
        if asyncio.current_task() is self._loop_task:
            await op()
            return
        if (self._running and self._bus is not None
                and self._loop_task is not None and not self._loop_task.done()):
            op_id = uuid.uuid4().hex
            future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            self._pending_ops[op_id] = (op, future)
            try:
                await self._bus.publish(MessageEnvelope.create(
                    source=TASK_ROUTER_ADDRESS,
                    target=TASK_ROUTER_ADDRESS,
                    message_type=MessageType.SYSTEM_EVENT,
                    payload={"type": "router_op", "op_id": op_id},
                ))
                await future
            finally:
                self._pending_ops.pop(op_id, None)
            return
        async with self._state_lock:
            await op()

    async def resume_tasks(self, task_ids: list[str]) -> None:
        """Give each task the previous server was running a new Planner that carries on with its saved plan."""
        for task_id in task_ids:
            if self._loop_task is not None and not self._running:
                break
            await self._run_serialized(lambda tid=task_id: self._resume_task(tid))

    async def _resume_task(self, task_id: str, *, expected_run_no: int | None = None) -> None:
        if task_id in self._planners:
            logger.info("task %s already has a Planner; skipping resume", task_id)
            return
        try:
            row = await db_tasks.get_task(task_id)
        except Exception:
            logger.exception("cannot read task %s to resume it", task_id)
            return
        if row is None:
            return
        if row.get("coordinator_mode") == "employee":
            logger.info("task %s is in employee coordinator mode; skipping Planner resume", task_id)
            return
        if expected_run_no is not None and row.get("run_no") != expected_run_no:
            logger.info("task %s run_no changed (%s != %s); skipping resume",
                        task_id, row.get("run_no"), expected_run_no)
            return
        if row["status"] not in db_tasks.ACTIVE_STATUSES or row.get("completed_at") is not None:
            logger.info("task %s status is %s; skipping resume", task_id, row["status"])
            return
        task = Task.from_row(task_id, row)
        self._tasks[task_id] = task
        envelope = MessageEnvelope.create(
            source=TASK_ROUTER_ADDRESS,
            target=TASK_ROUTER_ADDRESS,
            message_type=MessageType.TASK_RESUME,
            payload={"task_id": task_id},
            correlation_id=task.correlation_id,
            metadata={"origin_channel_id": task.origin_channel_id},
        )
        await self._start(task, envelope)

    async def start_tasks(self, task_ids: list[str]) -> None:
        """Start each task a previous server left started without a Planner (``pending``: it waited for room under
        its project's limit before tasks ran without one, or the server ended before its Planner started): one with
        a saved plan carries on with it, as a restart does, and any other is planned."""
        for task_id in task_ids:
            if self._loop_task is not None and not self._running:
                break
            await self._run_serialized(lambda tid=task_id: self._start_task(tid))

    async def _start_task(self, task_id: str, *, expected_run_no: int | None = None) -> None:
        if task_id in self._planners:
            logger.info("task %s already has a Planner; skipping startup start", task_id)
            return
        try:
            row = await db_tasks.get_task(task_id)
            if row is None:
                return
            if row.get("coordinator_mode") == "employee":
                logger.info("task %s is in employee coordinator mode; skipping Planner startup start", task_id)
                return
            if expected_run_no is not None and row.get("run_no") != expected_run_no:
                logger.info("task %s run_no changed (%s != %s); skipping startup start",
                            task_id, row.get("run_no"), expected_run_no)
                return
            if row["status"] != "pending" or row.get("completed_at") is not None:
                logger.info("task %s status is %s; skipping startup start", task_id, row["status"])
                return
            saved = await db_plans.load(task_id)
        except Exception:
            logger.exception("cannot read task %s to start it", task_id)
            return
        task = Task.from_row(task_id, row)
        self._tasks[task_id] = task
        carry_on = bool(saved and saved.get("steps"))
        await self._start(task, MessageEnvelope.create(
            source=TASK_ROUTER_ADDRESS,
            target=TASK_ROUTER_ADDRESS,
            message_type=MessageType.TASK_REQUEST,
            payload={"requirement": task.requirement, "goal_id": task.goal_id, "work_dir": task.work_dir,
                     "project_id": task.project_id,
                     # Its restart was held back, and the server's end stopped it meanwhile.
                     **({"restart": RestartMode.CONTINUE.value, "ended": "stopped"} if carry_on else {})},
            correlation_id=task.correlation_id,
            metadata={"origin_channel_id": task.origin_channel_id},
        ))

    async def _handle_task_request(self, envelope: MessageEnvelope) -> None:
        """Create the requested task ready, without a Planner; it runs once a user starts it (``TASK_START``)."""
        payload = envelope.payload
        project_id = payload.get("project_id") or ""
        if not project_id:
            # Every task belongs to a project. A request without one predates
            # projects (replayed from the bus journal); creating it would fail.
            logger.error("dropping task request %s: it names no project", envelope.message_id)
            return
        # The Manager names the task, so it can show and start it, and a request replayed from the journal
        # creates it once.
        task_id = payload.get("task_id") or f"task-{uuid.uuid4().hex[:12]}"
        try:
            from ..advisor_profile import initial_task_advisor_fields

            advisor_fields = await initial_task_advisor_fields(
                project_id=project_id, advisor_profile_id=payload.get("advisor_profile_id"),
            )
            await db_tasks.create_task(
                task_id=task_id,
                requirement=payload.get("requirement", ""),
                goal_id=payload.get("goal_id", ""),
                work_dir=payload.get("work_dir", ""),
                project_id=project_id,
                status=db_tasks.READY,
                correlation_id=envelope.correlation_id,
                origin_channel_id=envelope.metadata.get("origin_channel_id") or "",
                chat_id=payload.get("chat_id") or None,
                original_user_text=payload.get("original_user_text") or None,
                title=payload.get("title"),
                **advisor_fields,
            )
        except Exception:
            logger.exception("failed to persist task %s", task_id)
            return
        await db_ledger.register_task(task_id)
        logger.info("task %s created ready in project %s", task_id, project_id)

    async def _handle_start(self, envelope: MessageEnvelope) -> None:
        """Start a ready task, once."""
        from ..scheduler import project_dispatch

        task_id = envelope.payload.get("task_id", "")
        try:
            snapshot = await db_tasks.get_task(task_id)
        except Exception:
            logger.exception("failed to read task %s before starting it", task_id)
            return
        if snapshot is None:
            return
        # Publication only queues TASK_START. Wait through cleanup, then keep the row claim,
        # workspace preparation and Planner start admitted together.
        async with project_dispatch(snapshot["project_id"], wait_for_delete=False) as allowed:
            if not allowed:
                return
            try:
                row = await db_tasks.start_ready_task(task_id)
            except Exception:
                logger.exception("failed to start task %s", task_id)
                return
            if row is None:
                logger.warning("task %s is not ready (unknown or started already); not starting it", task_id)
                return
            from ..ops import optional_capabilities
            from .. import projects as _projects

            await optional_capabilities.desktop_revoke_on_background(f"taskmgr:{task_id}")
            task = Task.from_row(task_id, row)
            await _projects._notify_live_workers_task_started(
                _projects.current_live_workers(), task_id, run_no=task.run_no,
            )
            self._tasks[task_id] = task
            await self._start(task, MessageEnvelope.create(
                source=TASK_ROUTER_ADDRESS,
                target=TASK_ROUTER_ADDRESS,
                message_type=MessageType.TASK_REQUEST,
                payload={"requirement": task.requirement, "goal_id": task.goal_id, "work_dir": task.work_dir,
                         "project_id": task.project_id},
                # A task asked for in a chat reports its plan and its outcome there.
                correlation_id=task.correlation_id,
                metadata={"origin_channel_id": task.origin_channel_id},
            ))

    async def _start(self, task: Task, envelope: MessageEnvelope) -> None:
        """Give ``task`` its Planner now, unless it has one."""
        if task.task_id in self._planners:
            logger.warning("task %s already has a Planner; not starting it again", task.task_id)
            return
        await self._assign_task(task, envelope)

    async def _assign_task(self, task: Task, envelope: MessageEnvelope) -> None:
        assert self._bus is not None
        initial_status = task.status
        try:
            work_dir = await self._prepare_workspace(task)
        except task_workspaces.TaskWorkspaceError as exc:
            await self._workspace_failed(task, envelope, str(exc))
            return
        except Exception as exc:  # git or the database failed under it: the task fails with why, not stuck
            logger.exception("cannot prepare the workspace of task %s", task.task_id)
            await self._workspace_failed(task, envelope, f"its workspace could not be prepared: {exc}")
            return
        if work_dir != task.work_dir:
            task.work_dir = work_dir
            if "work_dir" in envelope.payload:
                envelope = replace(envelope, payload={**envelope.payload, "work_dir": work_dir})
        if task.status in _TERMINAL_STATUSES and task.status != initial_status:
            return
        held_at_budget = task.status == "awaiting_budget"
        task.status = "awaiting_budget" if held_at_budget else "assigned"
        planner = PlannerAgent(task_id=task.task_id, runtime_root=self._runtime_root, claude_bin=self._claude_bin,
                               ops=self.planner_ops, adopter=self.adopter)
        task.planner_id = planner.agent_id
        self._planners[task.task_id] = planner
        refused: str | None = None
        try:
            # What an earlier Planner of the task left unread is not for this one: the cancel of a stop that came
            # during its turn would end this Planner at once, and a late result answers no step it runs.
            stale = await self._bus.drain_queue(planner.agent_id)
            if stale:
                logger.info("task %s: dropped %d message(s) its earlier Planner left unread", task.task_id, len(stale))

            # Registered above, before this drain, so a stop or restart during start can find the Planner.
            # Registering only after a successful start would hide it for the whole drain and start.
            try:
                await planner.start(self._bus, run_no=task.run_no)
            except Exception as exc:
                if type(task.run_no) is not int or task.run_no <= 0:
                    refused = f"task {task.task_id} cannot start because its stored run number is not usable"
                else:
                    logger.exception("cannot start the planner of task %s", task.task_id)
                    refused = f"its planner could not start: {exc}"
        except BaseException:
            if self._planners.get(task.task_id) is planner:
                self._planners.pop(task.task_id, None)
            if task.planner_id == planner.agent_id:
                task.planner_id = None
            try:
                await planner.stop()
            except Exception:
                logger.warning("task %s: its Planner did not stop after start was cancelled", task.task_id)
            raise
        if refused is not None:
            # Still registered while it stops. Drop it before the task is failed, with no yield in between.
            try:
                await planner.stop()
            except Exception:
                logger.warning("task %s: its Planner did not stop after start was refused", task.task_id)
            finally:
                if self._planners.get(task.task_id) is planner:
                    self._planners.pop(task.task_id, None)
                if task.planner_id == planner.agent_id:
                    task.planner_id = None
            await self._workspace_failed(task, envelope, refused)
            return
        if task.status in _TERMINAL_STATUSES or self._planners.get(task.task_id) is not planner:
            if self._planners.get(task.task_id) is planner:
                self._planners.pop(task.task_id, None)
            try:
                await planner.stop()
            except Exception:
                logger.warning("task %s: its Planner did not stop after the task ended during start", task.task_id)
            return
        next_status = "awaiting_budget" if held_at_budget else "running"

        try:
            applied = await db_tasks.update_task_status(
                task.task_id, next_status, planner_id=planner.agent_id, keep_ended=True,
            )
            if applied is False:
                if self._planners.get(task.task_id) is planner:
                    self._planners.pop(task.task_id, None)
                try:
                    await planner.stop()
                except Exception:
                    logger.warning("task %s: its Planner did not stop after DB refused assign", task.task_id)
                row = await db_tasks.get_task(task.task_id)
                if row:
                    task.status = str(row["status"])
                return
        except Exception:
            logger.exception("failed to persist assign for task %s", task.task_id)
        if task.status in _TERMINAL_STATUSES or self._planners.get(task.task_id) is not planner:
            if self._planners.get(task.task_id) is planner:
                self._planners.pop(task.task_id, None)
            try:
                await planner.stop()
            except Exception:
                logger.warning("task %s: its Planner did not stop after the task ended during assign", task.task_id)
            return
        task.status = next_status

        await self._bus.publish(MessageEnvelope.create(
            source=TASK_ROUTER_ADDRESS,
            target=planner.agent_address,
            # A resumed task's Planner carries on with the plan it read at start; any other plans the task.
            message_type=(MessageType.TASK_RESUME if envelope.message_type is MessageType.TASK_RESUME
                          else MessageType.TASK_REQUEST),
            payload=envelope.payload,
            correlation_id=envelope.correlation_id,
            metadata=envelope.metadata,
        ))
        logger.info("task %s assigned to %s", task.task_id, planner.agent_id)

    async def _prepare_workspace(self, task: Task) -> str:
        """Where the task runs from now on: its worktree for a worktree task (``task_workspaces.prepare``)."""
        from ...db import projects as db_projects
        from ..project_execution import ProjectExecution, TaskWorkspaces

        if task.workspace_mode != TaskWorkspaces.WORKTREE.value:
            return task.work_dir
        project = await db_projects.get_task_project(task.task_id)

        async def note(kind: str, text: str) -> None:
            await db_activity.insert_activity(task_id=task.task_id, worker="planner", kind=kind, category=db_activity.ActivityCategory.PROGRESS, summary=text[:500])

        row = {"id": task.task_id, "project_id": (project or {}).get("id") or "", "work_dir": task.work_dir,
               "workspace_dir": task.workspace_dir, "workspace_mode": task.workspace_mode,
               "workspace_base": task.workspace_base}
        return await task_workspaces.prepare(row, runtime_root=self._runtime_root,
                                             links=ProjectExecution.from_row(project).link_paths, note=note)

    async def _workspace_failed(self, task: Task, envelope: MessageEnvelope, problem: str) -> None:
        """The task's worktree could not be made or used: the task fails with why, before any Planner runs."""
        logger.warning("task %s cannot start: %s", task.task_id, problem)
        if task.status in _TERMINAL_STATUSES:
            return
        await self._handle_planner_status(MessageEnvelope.create(
            source=TASK_ROUTER_ADDRESS, target=TASK_ROUTER_ADDRESS, message_type=MessageType.GOAL_STATUS,
            payload={"task_id": task.task_id, "goal_id": task.goal_id, "status": "failed",
                     "summary": f"The task could not start: {problem}",
                     "outcome_failure_kind": attempts.TaskFailure.ERROR.value},
            correlation_id=envelope.correlation_id, metadata=envelope.metadata,
        ))

    def _manager_for(self, task: Task | None) -> AgentAddress:
        """Where the task's reports go: its Manager while it runs, else the default Manager."""
        if task is None:
            return MANAGER_ADDRESS
        if self.manager_running is None or self.manager_running(task.manager_id):
            return manager_address(task.manager_id)
        if task.manager_id != MANAGER_ADDRESS.agent_id and task.task_id not in self._fallback_warned:
            self._fallback_warned.add(task.task_id)
            if task.status in _TERMINAL_STATUSES:
                logger.info(
                    "task %s (%s): Manager %s is not running; its report goes to the default Manager",
                    task.task_id, task.status, task.manager_id,
                )
            else:
                logger.warning(
                    "task %s: Manager %s is not running; its report goes to the default Manager",
                    task.task_id, task.manager_id,
                )
        return MANAGER_ADDRESS

    @staticmethod
    def _report_metadata(envelope: MessageEnvelope, task: Task | None) -> dict[str, Any]:
        """What the Manager needs to route a task's report: its web chat thread, title, original chat and message,
        and ``origin_group`` when it was asked for in a group chat, which is told only its end (``task_notice``)."""
        if task is None:
            return envelope.metadata
        return {**envelope.metadata, "origin_thread": task.origin_thread, "task_title": task.title,
                **({"reply_route": task.origin_reply_route} if task.origin_reply_route else {}),
                **({"origin_group": True} if task.notify is not None and task.notify.group else {})}

    async def _handle_task_accepted(self, envelope: MessageEnvelope) -> None:
        assert self._bus is not None
        task = self._tasks.get(envelope.payload.get("task_id", ""))
        await self._bus.publish(MessageEnvelope.create(
            source=TASK_ROUTER_ADDRESS,
            target=self._manager_for(task),
            message_type=MessageType.TASK_ACCEPTED,
            payload=envelope.payload,
            correlation_id=envelope.correlation_id,
            metadata=self._report_metadata(envelope, task),
        ))

    async def _handle_planner_status(self, envelope: MessageEnvelope) -> None:
        assert self._bus is not None
        task_id = envelope.payload.get("task_id", "")
        status = envelope.payload.get("status", "")
        task = self._tasks.get(task_id)
        if not task or ends_task(task.status) or task.status in ("stopped", "cancelled"):
            return  # an ended task's notice is its last message (``task_notice``); a stop is final too

        completed = status == "completed"
        run_no = envelope.payload.get("run_no")
        if completed and type(run_no) is not int:
            logger.info("task %s: discarded completion for invalid run %r", task_id, run_no)
            return
        if task.status == "awaiting_budget" and not ends_task(status):
            status = "awaiting_budget"
        if ends_task(status) and not completed:
            self._end_planner_token(task_id)
        summary = envelope.payload.get("summary") or None
        fail_kind = envelope.payload.get("fail_kind") if status == "failed" else None
        try:
            # The Planner's final summary is the task's result, or its error.
            applied = await db_tasks.update_task_status(
                task_id, status,
                result_summary=summary if status == "completed" else None,
                process_record=envelope.payload.get("process_record") if ends_task(status) else None,
                error=summary if status == "failed" else None,
                fail_kind=db_tasks.FailKind(fail_kind) if fail_kind else None,
                keep_ended=True,
                **({"expected_run_no": run_no, "notify": False} if completed else {}),
            )
            if completed and applied is not True:
                logger.info("task %s: discarded completion for run %r; conditional write was not applied",
                            task_id, run_no)
                return
            if applied is False:  # the row was stopped or cancelled elsewhere: keep it, and take it as the task's status
                row = await db_tasks.get_task(task_id)
                task.status = str(row["status"]) if row else task.status
                return
        except Exception:
            if completed:
                logger.exception("task %s: discarded completion for run %r; status write failed", task_id, run_no)
                return
            logger.exception("failed to persist status for task %s", task_id)

        branch_line = None
        if completed:
            self._end_planner_token(task_id)
            await db_tasks._task_ended(task_id)
            branch_line = await self._finish_workspace(task)
            from .. import mobile_push
            completed_name = db_tasks.task_name(
                title=task.title, goal_id=task.goal_id, requirement=task.requirement, task_id=task.task_id
            )
            mobile_push.schedule_notify(
                "task_completed",
                task_id,
                title="任务已完成",
                body=completed_name[:120],
            )

        activity_seq: int | None = None
        activity_summary = envelope.payload.get("summary", status)
        try:
            activity_seq = await db_activity.insert_activity(
                task_id=task_id,
                worker="planner",
                kind="phase", category=_STATUS_CATEGORY.get(status, db_activity.ActivityCategory.PROGRESS),
                summary=activity_summary,
            )
        except Exception:
            logger.exception("failed to record status activity for task %s", task_id)

        if self._broadcaster:
            published_event: dict[str, Any] = {
                "kind": "phase",
                "summary": activity_summary,
                "worker": "planner",
            }
            activity_row = (
                {
                    **published_event,
                    "seq": activity_seq,
                    "task_id": task_id,
                    "metadata": None,
                    "input_tokens": None,
                    "output_tokens": None,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                }
                if isinstance(activity_seq, int) and activity_seq > 0
                else None
            )
            self._broadcaster.publish(task_id, published_event, activity_row=activity_row)

        payload = envelope.payload
        if ends_task(status) and (notice := self._notice(
                task, status, summary, branch_line, delivery_summary=payload.get("delivery_summary"),
                evidence=acceptance_result.ResultEvidence.from_payload(payload.get("acceptance")))) is not None:
            from ..result_file_delivery import build_result_file_spec
            from ..task_notice import annotate_long_result_with_stored, chat_fact_link

            effective_run_no = run_no if completed else task.run_no
            text, stored_step_summary = await annotate_long_result_with_stored(
                notice.text, task_id, expected_run_no=effective_run_no,
                link=chat_fact_link(self._dashboard_url, task_id, notice.channel, group=notice.target.group))
            result_file = None
            if completed:
                name = db_tasks.task_name(title=task.title, goal_id=task.goal_id, requirement=task.requirement,
                                          task_id=task.task_id)
                result_file = build_result_file_spec(
                    task_id=task_id,
                    run_no=effective_run_no,
                    title=name,
                    result_summary=summary,
                    stored_step_summary=stored_step_summary,
                )
            notice = replace(notice, text=text, result_file=result_file)
            payload = {**payload, "notice": notice.payload()}
        if branch_line:  # where a worktree task's work is, for the Manager's completion turn (``completion_events``)
            payload = {**payload, "branch_line": branch_line}
        await self._bus.publish(MessageEnvelope.create(
            source=TASK_ROUTER_ADDRESS,
            target=self._manager_for(task),
            message_type=MessageType.GOAL_STATUS,
            payload=payload,
            correlation_id=envelope.correlation_id,
            metadata=self._report_metadata(envelope, task),
        ))

        if ends_task(status):
            await self._clear_failure_holds(task_id)
            budget = fail_kind == db_tasks.FailKind.TASK_BUDGET.value
            await attempts.close_attempts(
                task_id, failure_kind=attempts.FailureKind.TASK_BUDGET if budget else
                attempts.FailureKind.STOPPED if status in ("stopped", "cancelled") else None)
            outcome_failure = None
            if status == "failed":
                try:
                    outcome_failure = attempts.TaskFailure(envelope.payload.get("outcome_failure_kind"))
                except (TypeError, ValueError):
                    outcome_failure = attempts.TaskFailure.PLANNER_FAILED
            await attempts.record_outcome(
                task_id, attempts.TaskOutcome(status),
                attempts.StopCause.TASK_BUDGET if budget else attempts.StopCause.PLANNER_END,
                attempts.TaskFailure.TASK_BUDGET if budget else outcome_failure)
            task.status = status  # teardown persists this; it would default to "completed"
            await self._teardown_task(task_id, status_persisted=completed)
            await self._clear_network_pause(task_id)

    def _notice(self, task: Task, status: str, summary: str | None, branch_line: str | None = None, *,
                delivery_summary: str | None = None, evidence: acceptance_result.ResultEvidence | None = None) -> Notice | None:
        """The end notice of a Telegram or Lark task that recorded who to tell (``task_notice``); None for any
        other. The Manager sends it behind the task's progress. ``branch_line``: where a worktree task's work is."""
        channel = notify_channel(task.origin_channel_id)
        if channel is None or task.notify is None:
            return None
        if task.notify.group and research.is_research({"research": task.research}):
            return None
        name = db_tasks.task_name(title=task.title, goal_id=task.goal_id, requirement=task.requirement,
                                  task_id=task.task_id)
        text = notice_text(task.task_id, name, status, summary, channel=channel, dashboard_url=self._dashboard_url,
                           extra=branch_line, delivery_summary=delivery_summary, group=task.notify.group, evidence=evidence)
        return Notice(channel, task.notify, text, channel_id=task.origin_channel_id)

    async def _finish_workspace(self, task: Task) -> str | None:
        """A completed task's worktree goes, its branch stays: the notice's line about the branch, None without one."""
        finished = await self._finish_task_workspace(task.task_id, task.workspace_mode)
        return finished.branch_line

    async def _finish_task_workspace(self, task_id: str, workspace_mode: str | None, *,
                                     pool: Any = None) -> _WorkspaceFinish:
        """Commit a worktree task's leftovers and remove its worktree, as a Planner completion does.

        A ``TaskWorkspaceError`` is an error activity (and ``warning``); the task still ends and ``sweep`` finishes
        the worktree later. Any other failure is logged and returns neither line nor warning. ``pool`` keeps the
        writes on the caller's connection, so a row lock stays held across the finish.
        """
        from ..project_execution import TaskWorkspaces

        if workspace_mode != TaskWorkspaces.WORKTREE.value:
            return _WorkspaceFinish()
        try:
            worktree = await task_workspaces.finish(task_id, completed=True, pool=pool)
        except task_workspaces.TaskWorkspaceError as exc:
            await db_activity.insert_activity(task_id=task_id, worker="planner", kind="error", category=db_activity.ActivityCategory.PROGRESS,
                                              summary=f"Warning: {exc}"[:500], pool=pool)
            return _WorkspaceFinish(warning=str(exc))
        except Exception:
            logger.exception("cannot finish the worktree of task %s", task_id)
            return _WorkspaceFinish()
        if worktree is None or worktree.state is not task_workspaces.WorktreeState.REMOVED:
            return _WorkspaceFinish()
        await db_activity.insert_activity(
            task_id=task_id, worker="planner", kind="phase", category=db_activity.ActivityCategory.PROGRESS,
            summary=f"The task's work is on branch {worktree.branch} of {worktree.repo_dir}, "
                    f"at {(worktree.result_commit or '')[:12]}; its worktree is removed. Merge the branch "
                    "when you are ready: Looper does not"[:500], pool=pool)
        return _WorkspaceFinish(branch_line=task_workspaces.notice_line(worktree))

    async def complete_direct(self, task_id: str) -> DirectDone:
        """Complete a task the background is not working on. Does not run the task-end listener.

        The re-read, the worktree finish and the status write hold the task row (``FOR NO KEY UPDATE``). A start
        waits on that same lock when it updates the row. A restart takes it before re-reading eligibility,
        cleaning up or claiming the row, so neither can change the task while its worktree is being removed.
        A second call cannot commit again.
        """
        from .. import cost_guard, projects
        from ...db import connection as db_connection

        async with db_connection.transaction() as conn:
            task = await db_tasks.get_task(task_id, pool=conn, for_update=True)
            if task is None:
                raise projects.RequestError(projects.HTTP_404, "task not found")
            if db_tasks.interaction_mode(task["status"]) is db_tasks.InteractionMode.ORCHESTRATED:
                raise projects.RequestError(
                    projects.HTTP_409,
                    f"the background is working on task {task_id}: stop it or wait for it to end first")
            if task["status"] == "completed":
                return DirectDone("completed", changed=False)
            finished = await self._finish_task_workspace(task_id, task.get("workspace_mode"), pool=conn)
            await db_tasks.update_task_status(task_id, "completed", pool=conn, notify=False)
            summary = "Completed by the operator in direct mode"
            activity_seq = await db_activity.insert_activity(task_id=task_id, worker="operator", kind="phase", category=db_activity.ActivityCategory.PROGRESS, summary=summary,
                                                             pool=conn)
        loaded = self._tasks.get(task_id)
        if loaded is not None:
            loaded.status = "completed"
        await db_tasks._task_ended(task_id)
        if self._broadcaster is not None:
            published_event: dict[str, Any] = {"kind": "phase", "summary": summary, "worker": "operator"}
            activity_row = (
                {
                    **published_event,
                    "seq": activity_seq,
                    "task_id": task_id,
                    "metadata": None,
                    "input_tokens": None,
                    "output_tokens": None,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                }
                if isinstance(activity_seq, int) and activity_seq > 0
                else None
            )
            self._broadcaster.publish(task_id, published_event, activity_row=activity_row)
        await cost_guard.release_queued(task_id)
        return DirectDone("completed", True, branch_line=finished.branch_line, warning=finished.warning)

    async def _handle_cancel(self, envelope: MessageEnvelope) -> None:
        assert self._bus is not None
        task_id = envelope.payload.get("task_id", "")
        run_no = envelope.metadata.get(STOP_RUN_NO)
        task = self._tasks.get(task_id)
        if run_no is not None:
            row = await db_tasks.get_task(task_id)
            if row is None or row["status"] not in db_tasks.ACTIVE_STATUSES or row.get("run_no") != run_no:
                return
        elif task is None:
            row = await db_tasks.get_task(task_id)
            if row is None or row["status"] not in db_tasks.ACTIVE_STATUSES:
                return
        else:
            if ends_task(task.status) or task.status in ("stopped", "cancelled"):
                return
            row = await db_tasks.get_task(task_id)
            if row is not None and row["status"] not in db_tasks.ACTIVE_STATUSES:
                task.status = str(row["status"])
                return

        self._end_planner_token(task_id)
        cancel_run_no = row.get("run_no") if row is not None else (run_no if run_no is not None else getattr(task, "run_no", None))
        await self._stop_step("revoke_sends", task_id, self._revoke_send_authorization(task_id, cancel_run_no))
        await self._stop_step("cancel_consults", task_id, self._cancel_room_consults(task_id))
        await self._stop_step("clear_failure_holds", task_id, self._clear_failure_holds(task_id))
        from .. import cost_guard
        await self._stop_step("release_queued", task_id, cost_guard.release_queued(task_id))
        await attempts.close_attempts(task_id, failure_kind=attempts.FailureKind.STOPPED)
        await attempts.record_outcome(
            task_id, attempts.TaskOutcome.CANCELLED,
            attempts.StopCause.MANAGER_CANCEL if envelope.metadata.get("cancel_by") == CancelBy.MANAGER else
            attempts.StopCause.USER_CANCEL)
        if not task:
            try:
                await db_tasks.update_task_status(task_id, "cancelled")
            except Exception:
                logger.exception("failed to mark orphan task %s cancelled", task_id)
            await self._clear_network_pause(task_id)
            if self._broadcaster:
                self._broadcaster.close_task(task_id)
            await self._task_ended(task_id, "cancelled")
            return

        task.status = "cancelled"
        planner = self._planners.get(task_id)
        if planner:
            await self._stop_step("cancel_publish", task_id, self._bus.publish(MessageEnvelope.create(
                source=TASK_ROUTER_ADDRESS,
                target=planner.agent_address,
                message_type=MessageType.TASK_CANCEL,
                payload={"task_id": task_id},
                correlation_id=task.correlation_id,
            )))
        await self._teardown_task(task_id)
        await self._clear_network_pause(task_id)

    async def _handle_stop(self, envelope: MessageEnvelope) -> None:
        assert self._bus is not None
        task_id = envelope.payload.get("task_id", "")
        reply_requested = bool(envelope.metadata.get("reply_requested"))

        def _reply_stop(payload: dict[str, Any]) -> None:
            if reply_requested:
                self._bus.reply(MessageEnvelope.create(
                    source=TASK_ROUTER_ADDRESS,
                    target=envelope.source,
                    message_type=MessageType.TASK_STOP,
                    payload=payload,
                    reply_to=envelope.message_id,
                ))

        row: dict[str, Any] | None = None
        if (run_no := envelope.metadata.get(STOP_RUN_NO)) is not None:
            # The start may have been refused, or another stop/restart may already have ended or replaced this run.
            row = await db_tasks.get_task(task_id)
            if row is None or row["status"] not in db_tasks.ACTIVE_STATUSES or row.get("run_no") != run_no:
                reason = (
                    "run_changed"
                    if row is not None and row["status"] in db_tasks.ACTIVE_STATUSES and row.get("run_no") != run_no
                    else "not_active"
                )
                _reply_stop({
                    "task_id": task_id,
                    "stopped": False,
                    "reason": reason,
                    "current_run_no": row.get("run_no") if row is not None else None,
                    "status": row.get("status") if row is not None else None,
                })
                return
        # Its Planner's token stops working before the task can show as stopped: a turn still running gets nothing
        # done through it from here on.
        self._end_planner_token(task_id)
        stop_run_no = (row.get("run_no") if row is not None
                       else (run_no if run_no is not None else getattr(self._tasks.get(task_id), "run_no", None)))
        await self._stop_step("revoke_sends", task_id, self._revoke_send_authorization(task_id, stop_run_no))
        await self._stop_step("cancel_consults", task_id, self._cancel_room_consults(task_id))
        # Only the task's own Planner stops it at its model-request limit (``PlannerAgent._stop_at_request_cap``).
        at_request_cap = (envelope.payload.get("fail_kind") == db_tasks.FailKind.PLANNER_REQUEST_CAP.value
                          and envelope.source == planner_address(task_id))
        # A stop is the user's explicit end state: a failing cleanup step is logged and must not keep ``stopped`` unwritten
        # (the bus has already marked the message delivered, so nothing retries it).
        await self._stop_step("clear_failure_holds", task_id, self._clear_failure_holds(task_id))
        task = self._tasks.get(task_id)
        from .. import cost_guard
        await self._stop_step("release_queued", task_id, cost_guard.release_queued(task_id))
        await attempts.close_attempts(task_id, failure_kind=attempts.FailureKind.STOPPED)
        await attempts.record_outcome(task_id, attempts.TaskOutcome.STOPPED, attempts.StopCause.PLANNER_END
                                      if at_request_cap else attempts.StopCause.USER_STOP)
        if not task:
            stop_note = await self._stop_note(task_id, envelope.payload.get("stop_note"))
            persisted, fail_reason, fail_error, current_run_no = await self._persist_stop_status(
                task_id,
                stop_note=stop_note,
                expected_run_no=stop_run_no,
            )
            await self._clear_network_pause(task_id)
            if persisted:
                if self._broadcaster:
                    self._broadcaster.close_task(task_id)
                await self._task_ended(task_id, "stopped")
                _reply_stop({
                    "task_id": task_id,
                    "stopped": True,
                    "persisted": True,
                    "cleaned_up": True,
                    "run_no": stop_run_no,
                })
            else:
                _reply_stop({
                    "task_id": task_id,
                    "stopped": False,
                    "persisted": False,
                    "cleaned_up": True,
                    "reason": fail_reason or "persist_failed",
                    "error": fail_error,
                    "current_run_no": current_run_no,
                    "run_no": stop_run_no,
                })
            return

        task.status = "stopped"
        planner = self._planners.get(task_id)
        if planner:
            await self._stop_step("cancel_publish", task_id, self._bus.publish(MessageEnvelope.create(
                source=TASK_ROUTER_ADDRESS,
                target=planner.agent_address,
                message_type=MessageType.TASK_CANCEL,
                payload={"task_id": task_id},
                correlation_id=task.correlation_id,
            )))

        stop_note = await self._stop_note(task_id, envelope.payload.get("stop_note"))
        persisted, fail_reason, fail_error, current_run_no = await self._persist_stop_status(
            task_id,
            stop_note=stop_note,
            fail_kind=db_tasks.FailKind.PLANNER_REQUEST_CAP if at_request_cap else None,
            expected_run_no=stop_run_no,
        )

        if planner:
            await planner.stop()
            self._planners.pop(task_id, None)
        await self._clear_network_pause(task_id)
        if self._broadcaster:
            self._broadcaster.close_task(task_id)

        if persisted:
            logger.info("task %s stopped", task_id)
            await self._task_ended(task_id, "stopped")
            _reply_stop({
                "task_id": task_id,
                "stopped": True,
                "persisted": True,
                "cleaned_up": True,
                "run_no": stop_run_no,
            })
        else:
            logger.error("task %s cleaned up in memory but stop persistence failed (%s: %s)",
                         task_id, fail_reason, fail_error)
            if not reply_requested:
                await self._task_ended(task_id, "stopped")
            _reply_stop({
                "task_id": task_id,
                "stopped": False,
                "persisted": False,
                "cleaned_up": True,
                "reason": fail_reason or "persist_failed",
                "error": fail_error,
                "current_run_no": current_run_no,
                "run_no": stop_run_no,
            })

    async def _persist_stop_status(
        self,
        task_id: str,
        *,
        stop_note: str,
        fail_kind: db_tasks.FailKind | None = None,
        expected_run_no: int | None = None,
        max_attempts: int = 3,
        retry_delays: tuple[float, ...] = (0.05, 0.15),
    ) -> tuple[bool, str | None, str | None, int | None]:
        """Persist ``stopped`` for ``expected_run_no`` with bounded retries.

        Returns ``(persisted, reason, error_detail, current_run_no)``.
        """
        last_exc: Exception | None = None
        attempts = max(1, int(max_attempts))
        for attempt in range(1, attempts + 1):
            try:
                kwargs: dict[str, Any] = {"result_summary": stop_note}
                if fail_kind is not None:
                    kwargs["fail_kind"] = fail_kind
                if expected_run_no is not None:
                    kwargs["expected_run_no"] = expected_run_no
                updated = await db_tasks.update_task_status(task_id, "stopped", **kwargs)
                if updated:
                    return True, None, None, expected_run_no
                current = await db_tasks.get_task(task_id)
                cur_run = current.get("run_no") if current is not None else None
                reason = (
                    "run_changed"
                    if current is not None and current.get("status") in db_tasks.ACTIVE_STATUSES
                    and expected_run_no is not None and cur_run != expected_run_no
                    else "not_active"
                )
                return False, reason, None, cur_run
            except Exception as exc:
                last_exc = exc
                logger.exception(
                    "failed to persist stop for task %s (attempt %d/%d)",
                    task_id, attempt, attempts,
                )
                if attempt < attempts and retry_delays:
                    delay = retry_delays[min(attempt - 1, len(retry_delays) - 1)]
                    if delay > 0:
                        await asyncio.sleep(delay)
        detail = f"{type(last_exc).__name__}: {last_exc}" if last_exc is not None else "database update failed"
        return False, "persist_failed", detail, None

    def forget_task(self, task_id: str) -> None:
        """Drop an already stopped task after its database row has been deleted."""
        self._tasks.pop(task_id, None)

    @staticmethod
    async def _clear_failure_holds(task_id: str) -> None:
        from .. import failure_handling, failures

        service = failure_handling.get_service()
        if service is not None and service.mode is failures.FailureTyping.ACT:
            await service.cancel_task(task_id)

    @staticmethod
    async def _revoke_send_authorization(task_id: str, run_no: int | None = None) -> None:
        """Revoke in-process send authorization and retire unsent outbox rows for a stopped task."""
        from ...db import channel_outbox as db_channel_outbox
        from ...db.connection import PoolNotInitializedError
        from ..channels.outbound import revoke_send_authorization

        revoke_send_authorization(task_id, run_no)
        try:
            await db_channel_outbox.cancel_task_run(task_id, run_no)
        except PoolNotInitializedError:
            pass

    @staticmethod
    async def _clear_network_pause(task_id: str) -> None:
        from .. import network_pause_settings
        from ...db import network_pauses

        if (await network_pause_settings.load()).enabled:
            await network_pauses.clear(task_id, reason='stopped')

    @staticmethod
    async def _stop_note(task_id: str, reason: str | None = None) -> str:
        """A stopped task's closing note, from its saved plan: what its steps delivered and what is not done."""
        why = reason or "The task was stopped before it finished."
        try:
            saved = await db_plans.load(task_id)
        except Exception:
            logger.warning("cannot read the plan of stopped task %s", task_id, exc_info=True)
            saved = None
        steps = (saved or {}).get("steps") or []
        return closing_note(why, ((str(s.get("step_key") or s.get("id")), str(s.get("status")), s.get("result"))
                                  for s in steps))

    async def _handle_restart(self, envelope: MessageEnvelope) -> RestartRefusal | None:
        """Run a task again as its ``RestartMode`` says: continued from its saved plan (the default), planned anew,
        or continued at a raised spend cap.

        Eligibility, cleanup and the status claim hold the task row, the same lock ``/done`` holds across its
        worktree finish. A restart that waits out a winning ``/done`` reads ``completed`` and returns
        ``RestartRefusal.COMPLETED`` without changing the workspace or the plan. None means the restart claimed
        the task and started its Planner.
        """
        from ..scheduler import project_dispatch

        assert self._bus is not None
        task_id = envelope.payload.get("task_id", "")
        try:
            mode = RestartMode(envelope.payload.get("mode") or RestartMode.CONTINUE)
        except ValueError:
            logger.warning("task %s: unknown restart mode %r, not restarting it", task_id, envelope.payload.get("mode"))
            return None

        existing = self._tasks.get(task_id)
        if existing and existing.status in ("running", "assigned"):
            logger.warning("task %s already active, ignoring restart", task_id)
            return RestartRefusal.ACTIVE

        try:
            snapshot = await db_tasks.get_task(task_id)
        except Exception:
            logger.exception("failed to read task %s for restart", task_id)
            return None

        if not snapshot:
            logger.warning("task %s not found in DB, ignoring restart", task_id)
            return RestartRefusal.NOT_FOUND

        # Keep restart cleanup and Planner startup inside the same barrier as a ready start.
        async with project_dispatch(snapshot["project_id"], wait_for_delete=False) as allowed:
            if not allowed:
                return None
            try:
                claimed = await self._claim_restart(task_id, mode)
            except Exception:
                logger.exception("failed to reset task %s for restart", task_id)
                return None
            if isinstance(claimed, RestartRefusal):
                return claimed
            from ..ops import optional_capabilities
            from .. import projects as _projects

            await optional_capabilities.desktop_revoke_on_background(f"taskmgr:{task_id}")
            task, ended, fail_kind = claimed
            await _projects._notify_live_workers_task_started(
                _projects.current_live_workers(), task_id, run_no=task.run_no,
            )
            self._tasks[task_id] = task
            task_containers.on_task_restarted(task_id)  # queued for the container steward; never waits for Docker

            # The Planner plans the request, unless it carries on with the plan (``restart``) of a task that ran before
            # and ended as ``ended`` says.
            carry_on = mode is not RestartMode.START_OVER and ended != db_tasks.READY
            restart_envelope = MessageEnvelope.create(
                source=TASK_ROUTER_ADDRESS,
                target=TASK_ROUTER_ADDRESS,
                message_type=MessageType.TASK_REQUEST,
                payload={
                    "requirement": task.requirement,
                    "goal_id": task.goal_id,
                    "work_dir": task.work_dir,
                    "project_id": task.project_id,
                    **({"restart": mode.value, "ended": ended} if carry_on else {}),
                    # Planning stopped at the Planner's model-request limit: the Planner continues it.
                    **({"fail_kind": fail_kind} if carry_on and fail_kind == db_tasks.FailKind.PLANNER_REQUEST_CAP.value
                       else {}),
                },
                correlation_id=task.correlation_id,
            )
            await self._start(task, restart_envelope)
            return None

    async def _claim_restart(self, task_id: str, mode: RestartMode) -> tuple[Task, str, str | None] | RestartRefusal:
        """Re-read, clean up and claim ``task_id`` under its row lock. The ended status and its ``fail_kind`` are the
        ones that were claimed."""
        start_over = mode is RestartMode.START_OVER
        try:
            async with _task_transaction() as conn:
                row = await db_tasks.get_task(task_id, pool=conn, for_update=True)
                refusal = _restart_refusal(row)
                if refusal is not None:
                    _log_restart_refusal(task_id, row, refusal)
                    return refusal
                assert row is not None
                if start_over:
                    # Planned anew: the steps go, and so do their worktrees and branches, before the claim commits.
                    try:
                        await step_workspaces.remove_task(task_id, pool=conn)
                    except Exception:
                        logger.warning("could not remove the step worktrees of task %s", task_id, exc_info=True)
                    # And the sessions its runs kept for the room (its room goes with the steps).
                    await asyncio.to_thread(remove_run_sessions, self._runtime_root, task_id)
                await _close_restart_attempts(task_id, conn)
                claimed = await db_tasks.reset_task_for_restart(
                    task_id, keep_steps=not start_over, expected_status=str(row["status"]),
                    notify=False, pool=conn)
                if not claimed:
                    raise _RestartClaimLost()
                restarted = await db_tasks.get_task(task_id, pool=conn)
                assert restarted is not None
                task = Task.from_row(task_id, restarted)
                ended = str(row["status"])
                fail_kind = row.get("fail_kind")
        except _RestartClaimLost:
            logger.info("task %s changed before its restart claimed it", task_id)
            return RestartRefusal.LOST
        await db_tasks._task_ended(task_id)
        return task, ended, fail_kind

    async def _teardown_task(self, task_id: str, *, status_persisted: bool = False) -> None:
        await self._stop_step("cancel_consults", task_id, self._cancel_room_consults(task_id))
        planner = self._planners.get(task_id)
        if planner:
            await planner.stop()
            self._planners.pop(task_id, None)
            logger.info("task %s planner torn down", task_id)

        task = self._tasks.get(task_id)
        if task and task.status not in ("completed", "failed", "cancelled", "stopped"):
            task.status = "completed"

        if task:
            await attempts.close_attempts(
                task_id, failure_kind=attempts.FailureKind.STOPPED if task.status in ("stopped", "cancelled") else None)
            await attempts.record_outcome(task_id, attempts.TaskOutcome(task.status), attempts.StopCause.TEARDOWN)
            if not status_persisted:
                try:
                    await db_tasks.update_task_status(task_id, task.status)
                except Exception:
                    logger.exception("failed to persist teardown for task %s", task_id)
            await self._task_ended(task_id, task.status)

        if self._broadcaster:
            self._broadcaster.close_task(task_id)

    def _end_planner_token(self, task_id: str) -> None:
        """The task's Planner's token stops working (``PlannerOps.revoke_task``); called before anything shows the
        task as ended, so no request finds it ended with a token that still works."""
        if self.planner_ops is not None:
            self.planner_ops.revoke_task(task_id)

    async def _cancel_room_consults(self, task_id: str) -> None:
        """Cancel queued and in-flight room consults for ``task_id`` before teardown frees worker slots."""
        room = getattr(self.planner_ops, "room", None)
        consults = getattr(room, "consults", None)
        cancel = getattr(consults, "cancel_task", None)
        if cancel is not None:
            await cancel(task_id)

    async def _stop_step(self, step: str, task_id: str, step_call: Awaitable[Any]) -> None:
        """Run one cleanup step of a stop; a failure is logged and does not stop the rest."""
        try:
            await step_call
        except Exception:
            logger.warning("stop cleanup step %s failed for task %s", step, task_id, exc_info=True)

    async def _task_ended(self, task_id: str, status: str) -> None:
        from .. import cost_guard

        task_containers.on_task_ended(task_id, status)  # queued for the container steward; never waits for Docker

        await self._stop_step("release_queued", task_id, cost_guard.release_queued(task_id))
        if self._on_task_end is None:
            return
        try:
            await self._on_task_end(task_id, status)
        except Exception:
            logger.exception("the task-end listener failed for task %s", task_id)

