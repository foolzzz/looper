"""Task-owned Claude Code residents, separate from the operator's Manager."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from stat import S_ISREG
from typing import Any, Literal, Protocol

from ...db import activity, agent_sessions, projects, tasks
from .. import mid_turn_input, operator_mcp, outbound_hook, step_workspaces, task_budget, task_conversations_settings
from ..drain import DrainState
from .. import (task_manager_alerts, task_manager_runtime, task_manager_denials, task_manager_dirs, task_manager_edit,
                task_manager_network, task_manager_project_instructions, task_manager_readback, task_manager_refs,
                task_manager_safety, task_manager_sandbox, task_manager_settings, task_manager_tmpdir)
from .. import git_confinement, git_jail, task_workspaces
from ..agent_settings import Access, AgentType, Launch, filter_supported_kwargs
from .. import research
from ..claude_cli import ClaudeRunRecorder, ResidentClaude
from ..library import EMPTY_LIBRARY
from ..project_execution import ProjectExecution
from ..run_usage import Usage
from ..runtimes import ADAPTERS, Capability, MidTurnInput, RuntimeUnsupported, library_mcp_servers
from ..runtimes.cancel import TurnCancel
from ..runtimes.dsh_runner import READ_ONLY_TOOLS, RUN_TOOLS
from ..runtimes.runner.session import RunnerSession
from ..system_prompt import SystemPrompt
from ..task_manager_brief import brief, instructions
from ..task_commands import history_for_model
from ..supervisor import RECANCEL_SEC, cancel_tasks
from ..untrusted import Source, fence

logger = logging.getLogger(__name__)


async def brief_activity(task_id: str, *, pool=None) -> list[Any]:
    """The newest 20 activity summaries for a task Manager's brief, newest first. Denial and container records are
    for the operator: the model's brief is unchanged by them."""
    from ...db.connection import get_pool

    return await (pool or get_pool()).fetch(
        "SELECT summary FROM activity WHERE task_id=$1 AND kind <> ALL($2::text[]) ORDER BY seq DESC LIMIT 20",
        task_id, list(activity.BRIEF_EXCLUDED_KINDS))


class TaskManagerEvent(str, Enum):
    QUEUED = "queued"
    SESSION_FRESH = "session_fresh"
    TURN_SUMMARY = "turn_summary"
    REFUSED = "refused"
    STOPPED = "stopped"
    MODEL_SWITCHED = "model_switched"
    MODEL_SWITCH_REJECTED = "model_switch_rejected"
    SANDBOX_DENIAL = "sandbox_denial"
    REF_REPORT = "ref_report"
    SANDBOX_NOTICE = "sandbox_notice"


@dataclass(frozen=True)
class ToolRecord:
    tool_use_id: str
    name: str
    args: str
    result: str
    is_error: bool


class TurnSink(Protocol):
    async def delta(self, text: str) -> None: ...
    async def tool(self, record: ToolRecord) -> None: ...
    async def event(self, kind: TaskManagerEvent, payload: Mapping[str, Any]) -> None: ...
    async def final(self, text: str, outcome: str) -> None: ...


class RefuseReason(str, Enum):
    WORK_MODE_OFF = "work_mode_off"
    RUNTIME_UNSUPPORTED = "runtime_unsupported"
    SANDBOX_REQUIRED_RUNTIME_UNSUPPORTED = task_manager_runtime.SANDBOX_REQUIRED_REASON
    BUDGET = "budget"
    OUTBOUND_REVIEW_UNAVAILABLE = "outbound_review_unavailable"
    WORKSPACE = "workspace"
    SHUTTING_DOWN = "shutting_down"
    REVIEW_HOOK_DISABLED = "review_hook_disabled"
    CLI_UNVERIFIED = "cli_unverified"
    MANAGER_ANSWERS_OFF = "manager_answers_off"
    MCP_UNRESOLVED = "mcp_unresolved"
    # The direct session's sandbox boundary (``task_manager_sandbox``); other cards raise most of these.
    SANDBOX_UNAVAILABLE = "sandbox_unavailable"
    READBACK_UNAVAILABLE = "readback_unavailable"
    LAUNCH_SETTING_MISMATCH = "launch_setting_mismatch"
    MCP_SET_MISMATCH = "mcp_set_mismatch"
    MCP_LAUNCHER_UNSAFE = "mcp_launcher_unsafe"
    NETWORK_POLICY_INVALID = "network_policy_invalid"
    WORKSPACE_NOT_REPO_ROOT = "workspace_not_repo_root"
    WORKSPACE_IS_HOME = "workspace_is_home"
    WORKSPACE_CONTAINS_TRUSTED_CONFIG = "workspace_contains_trusted_config"
    WORKSPACE_IN_SYSTEM_DIR = "workspace_in_system_dir"
    WORKSPACE_OVERLAPS_SESSION = "workspace_overlaps_session"
    WORKSPACE_UNAVAILABLE = "workspace_unavailable"
    WORKTREE_UNSUPPORTED = "worktree_unsupported"
    HEAD_MOVED = "head_moved"
    HEAD_DETACHED = "head_detached"
    PRIVATE_TMPDIR_UNUSABLE = "private_tmpdir_unusable"
    REF_SYMLINK = "ref_symlink"
    # On a runtime that hosts the session in a runner (DSH): the manager_mcp servers it cannot load, and a runner that
    # did not set the session up with the tools and directories Looper asked for.
    MCP_UNSUPPORTED_ON_RUNTIME = "mcp_unsupported_on_runtime"
    RUNNER_SETUP_MISMATCH = task_manager_safety.Reason.RUNNER_SETUP_MISMATCH.value
    OUTSIDE_MODEL_MODE = "outside_model_mode"


def _off_text(reason: RefuseReason) -> str:
    if reason is RefuseReason.MANAGER_ANSWERS_OFF:
        return task_conversations_settings.MANAGER_OFF_TEXT
    return "Task conversations are disabled (tasks.conversations.enabled is off)."


def _off_reason() -> RefuseReason | None:
    """Why no task Manager may start now: work mode, or its own switch (default off), is off."""
    if not task_conversations_settings.enabled():
        return RefuseReason.WORK_MODE_OFF
    if not task_conversations_settings.manager_answers():
        return RefuseReason.MANAGER_ANSWERS_OFF
    return None


def _visible_history_item(item: Any) -> str:
    if isinstance(item, str):
        return item
    visible = {key: value for key, value in dict(item).items() if key != "entry_kind"}
    return json.dumps(visible, ensure_ascii=False)


def resume_message(text: str, history: Sequence[Any]) -> str:
    """The text a fresh or rotating turn sends. Fixed commands and their code replies are matched and left out."""
    kept = history_for_model(history)[-20:]
    if not kept:
        return text
    rendered = "\n".join(_visible_history_item(item) for item in kept)
    return fence(rendered, source=Source.CHAT_HISTORY) + "\n\n" + text


class Refused(Exception):
    def __init__(self, reason: RefuseReason, text: str, kind: task_manager_dirs.Kind | None = None) -> None:
        super().__init__(text)
        self.reason = reason
        self.kind = kind


def _unlink_all(paths: list[Any]) -> None:
    for path in paths:
        Path(path).unlink(missing_ok=True)


class _Owned:
    """What every resident of a task Manager does for its owner: the token's turn window and the cleanup of what a
    session holds (token, generated MCP configs, directory lock, private temporary directory)."""

    owner: TaskManagerAgent

    async def run_turn(self, *args: Any, **kwargs: Any) -> Any:
        ops, token = self.owner.pool.ops, self.owner.token
        if ops is not None and token is not None:
            ops.begin_turn(token)
        try:
            return await super().run_turn(*args, **kwargs)  # type: ignore[misc]
        finally:
            if ops is not None and token is not None:
                ops.end_turn(token)

    async def stop(self, **kwargs: Any) -> None:
        try:
            await super().stop(**kwargs)  # type: ignore[misc]
        finally:
            if self.owner.token is not None:
                self.owner.pool.ops.revoke(self.owner.token)
                self.owner.token = None
            # They can hold server secrets: no file outlives its session or survives a replacement.
            files = list(self.owner.mcp_files)
            self.owner.mcp_files.clear()
            if files:
                await asyncio.shield(asyncio.to_thread(_unlink_all, files))
            lock, self.owner.dir_lock = self.owner.dir_lock, None
            if lock is not None:
                lock.release()
            tmp, self.owner.tmpdir = self.owner.tmpdir, None
            if tmp is not None:
                await asyncio.shield(asyncio.to_thread(tmp.remove))


class _TaskResident(_Owned, ResidentClaude):
    """Keep credentials aligned with every resident exit and every Looper-sent turn."""

    def __init__(self, owner: TaskManagerAgent) -> None:
        super().__init__(label=f"task-manager-{owner.task_id}")
        self.owner = owner


class _TaskRunnerResident(_Owned, RunnerSession):
    """The same, for a session the DSH runner hosts (``DshRunnerRuntime.resident_session``)."""

    def __init__(self, owner: TaskManagerAgent, runtime: Any) -> None:
        base = runtime.resident_session(f"task-manager-{owner.task_id}")
        super().__init__(base.label, base.supervisor, base.kind)
        self.owner = owner


class _DelegatedResident:
    """Thin delegation wrapper so ``_Owned`` can wrap any ``ResidentSession`` returned by a runtime adapter."""

    def __init__(self, inner: Any, runtime_type: str) -> None:
        self._inner = inner
        self.runtime_type = runtime_type
        self._in_turn = False

    @property
    def label(self) -> str:
        return self._inner.label

    @property
    def started(self) -> bool:
        return self._inner.started

    @property
    def idle(self) -> bool:
        return self._inner.idle

    @property
    def command(self) -> list[str]:
        return self._inner.command

    @property
    def pid(self) -> int | None:
        return self._inner.pid

    @property
    def totals(self) -> Usage:
        return self._inner.totals

    @property
    def shares_bridge(self) -> bool:
        return self._inner.shares_bridge

    @property
    def can_interrupt(self) -> bool:
        return self._inner.can_interrupt

    def stale(self, signature: Any) -> bool:
        return self._inner.stale(signature)

    async def start(self, *args: Any, **kwargs: Any) -> None:
        await self._inner.start(*args, **kwargs)

    async def run_turn(self, *args: Any, **kwargs: Any) -> Any:
        self._in_turn = True
        try:
            return await self._inner.run_turn(*args, **kwargs)
        finally:
            self._in_turn = False

    async def stop(self, **kwargs: Any) -> None:
        await self._inner.stop(**kwargs)

    async def try_stop_if_idle(self) -> bool:
        if not self.started or self._in_turn:
            return False
        if await self._inner.try_stop_if_idle():
            await self.stop()
            return True
        return False

    async def interrupt(self) -> Any:
        return await self._inner.interrupt()

    async def write_mid_turn(self, text: str, *, message_id: str) -> bool:
        if isinstance(self._inner, MidTurnInput):
            return await self._inner.write_mid_turn(text, message_id=message_id)
        return False


def _resident_supports_mid_turn(resident: Any) -> bool:
    if isinstance(resident, _DelegatedResident):
        return isinstance(resident._inner, MidTurnInput)
    return isinstance(resident, MidTurnInput)


async def _write_resident_mid_turn(resident: Any, text: str, *, message_id: str) -> bool:
    if not getattr(resident, "started", False) or not _resident_supports_mid_turn(resident):
        return False
    try:
        return bool(await resident.write_mid_turn(text, message_id=message_id))
    except Exception:
        logger.warning("task Manager mid-turn write failed for %s; falling back to priority queue",
                       message_id, exc_info=True)
        return False


async def _settle_merged_steers(steers: Sequence[_Request], outcome: str) -> None:
    reply_text = mid_turn_input.MERGED_REPLY if outcome == "answered" else ""
    ephemeral = outcome == "answered"
    for merged in steers:
        try:
            try:
                await merged.sink.final(reply_text, outcome, ephemeral=ephemeral)
            except TypeError:
                await merged.sink.final(reply_text, outcome)
        except Exception:
            logger.warning("could not settle merged steer %s", merged.message_id, exc_info=True)


class _TaskRuntimeResident(_Owned, _DelegatedResident):
    """A non-hosted, non-Claude-Code runtime resident session (e.g. Agy ACP)."""

    def __init__(self, owner: TaskManagerAgent, runtime: Any) -> None:
        super().__init__(runtime.resident_session(f"task-manager-{owner.task_id}"), runtime.type)
        self.owner = owner

    async def try_stop_if_idle(self) -> bool:
        """Stop an idle delegated resident and release owner-held resources via ``_Owned.stop()``.

        ``AcpResidentSession.try_stop_if_idle`` always returns False because ACP v1 has no
        background-work quiescence acknowledgement; a task Manager on ACP runs no background
        subagents, so ``started and not owner.busy and not _in_turn`` is idle and safe to evict
        while keeping ``agent_sessions`` intact for ``session/load`` resume.
        """
        if not self.started or self.owner.busy or self._in_turn:
            return False
        if getattr(self._inner, "_done", None) is not None:
            return False
        await self.stop()
        return True


@dataclass(frozen=True)
class Submitted:
    state: Literal["started", "queued", "refused"]
    reason: RefuseReason | None = None
    kind: task_manager_dirs.Kind | None = None  # the directory refusal's sub-type, typed; not on the event payload


@dataclass
class _Request:
    task_id: str
    text: str
    message_id: str
    sink: TurnSink
    history: Sequence[Mapping[str, Any] | str]
    admitted: asyncio.Future[Submitted]
    cancel: TurnCancel = field(default_factory=TurnCancel)
    delivery: str | None = None
    accepting_steers: bool = True
    pending_steers: dict[str, asyncio.Event] = field(default_factory=dict)
    merged_steers: list[_Request] = field(default_factory=list)
    final_outcome: str = "answered"


class _InitMismatch(Exception):
    """A turn's ``system/init`` lists other tools or another permission mode than the verified launch has."""

    def __init__(self, mismatches: list[task_manager_readback.Mismatch], *, alert: bool = True) -> None:
        super().__init__("init mismatch")
        self.mismatches, self.alert = mismatches, alert


class _ResumeFailed(Exception):
    pass


class _TurnStopped(Exception):
    """The turn's ``TurnCancel`` was requested before a model turn began."""


def _check_cancel(cancel: TurnCancel | None) -> None:
    if cancel is not None and cancel.requested:
        raise _TurnStopped()


RESUME_EXIT_GRACE_SEC = 2.0  # how long a resume whose stdin closed may take to be seen as exited
_DIGEST_FILE = 1 << 20  # a file larger than this is never hashed
_DIGEST_BUDGET = 8 << 20  # total bytes one decision may hash


async def _files(cwd: str) -> dict[str, tuple[Any, ...]]:
    """Status plus file metadata distinguishes another edit without reading large files. A staged rename is one
    change of two paths: both are recorded, each naming the other as its partner (second field)."""
    status = await step_workspaces._git(cwd, "status", "--porcelain", "-z", "--untracked-files=all", check=False)
    if status.returncode:
        return {}

    def snapshot() -> dict[str, tuple[Any, ...]]:
        found = {}
        entries = iter(status.stdout.decode("utf-8", "surrogateescape").split("\0"))
        for entry in entries:
            if not entry:
                continue
            name = entry[3:]
            origin = next(entries, "") if "R" in entry[:2] or "C" in entry[:2] else ""
            pairs = ((name, origin), (origin, name)) if "R" in entry[:2] else ((name, ""),)
            for path, partner in pairs:
                try:
                    stat = (Path(cwd) / path).lstat()
                    value = (stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
                except OSError:
                    value = ()
                found[path] = (entry[:2], partner, *value)
        return found

    return await asyncio.to_thread(snapshot)


async def _digests(cwd: str, names: Sequence[str]) -> tuple[dict[str, str], set[str]]:
    """Content hashes of the non-empty regular files among ``names``, at most ``_DIGEST_BUDGET`` bytes in all and
    ``_DIGEST_FILE`` each; the second value holds the files that were skipped for size or budget (unknown content)."""
    def hashed() -> tuple[dict[str, str], set[str]]:
        found, unknown, spent = {}, set(), 0
        for name in sorted(names):
            try:
                path = Path(cwd) / name
                stat = path.lstat()
                if not S_ISREG(stat.st_mode) or not stat.st_size:
                    continue
                if stat.st_size > _DIGEST_FILE or spent + stat.st_size > _DIGEST_BUDGET:
                    unknown.add(name)
                    continue
                found[name] = hashlib.sha1(path.read_bytes()).hexdigest()
                spent += stat.st_size
            except OSError:
                continue
        return found, unknown
    return await asyncio.to_thread(hashed)


async def _own_paths(cwd: str, files: Sequence[str], before: Mapping[str, tuple[Any, ...]],
                     after: Mapping[str, tuple[Any, ...]], before_digests: Mapping[str, str],
                     before_unknown: set[str]) -> tuple[list[str], list[str], list[str]]:
    """Split the turn's changed ``files`` into the paths it owns (safe to commit), the ones that were the user's
    before it began, and the ones whose owner could not be settled within the hashing budget (never committed)."""
    def partner(snapshot: Mapping[str, tuple[Any, ...]], name: str) -> str:
        return snapshot[name][1] if name in snapshot else ""
    theirs = [name for name in files if name in before or partner(after, name) in before]
    rest = [name for name in files if name not in theirs]
    # An unstaged rename shows as a deletion plus a new file: a new file holding the content of a path that was
    # dirty before the turn, and is gone now, is that path's, moved.
    vanished = [name for name in before if name not in after or "D" in after[name][0]]
    candidates = [name for name in rest if "?" in after[name][0] or "A" in after[name][0]] if vanished else []
    unverified: list[str] = []
    if candidates:
        now, now_unknown = await _digests(cwd, candidates)
        moved = {before_digests[name] for name in vanished if name in before_digests}
        theirs += [name for name in candidates if now.get(name) in moved]
        if now_unknown or any(name in before_unknown for name in vanished):
            unverified = [name for name in candidates if name not in theirs and (
                name in now_unknown or any(v in before_unknown for v in vanished))]
    return ([name for name in rest if name not in theirs and name not in unverified], theirs, unverified)


class TaskManagerAgent:
    def __init__(self, pool: TaskManagerPool, task_id: str) -> None:
        self.pool, self.task_id = pool, task_id
        self.token: str | None = None
        self.resident = _TaskResident(self)
        self.last_used = pool.clock()
        self.busy = False
        self.session_id: str | None = None
        self.totals = Usage()
        self.loaded = False
        self.context_rotation_pending = False
        self.running: asyncio.Task[None] | None = None
        self.mcp_fingerprints: dict[str, str] = {}  # of the allowed servers launched, to compare with what ran
        self.mcp_files: set[str] = set()  # generated configs holding the operator's server definitions
        # What the direct session's launch command carries (``task_manager_sandbox``): the network allowlist (set by
        # the network policy, empty until then) and the read deny list. The readback builds its expected values
        # from these same two attributes, so the command and the readback cannot disagree.
        self.allowed_domains: tuple[str, ...] = ()
        self.read_deny: tuple[str, ...] = ()
        self.init_tools: frozenset[str] | None = None  # the MCP tools the readback saw: what a turn's init must list
        self.started_for_turn: Literal["launch", "resume"] | None = None  # what the turn's ``prepare`` started
        self.work_dir = ""
        self.hosted = False  # the session runs in a runner (DSH), not a CLI process of Looper's
        self.runtime_resident = False  # non-hosted, non-Claude-Code runtime resident (e.g. Agy ACP)
        self.dir_lock: task_manager_dirs.DirectoryLock | None = None
        # The running direct launch's private temporary directory: the one source of ``CLAUDE_CODE_TMPDIR`` for the
        # process environment and for the readback's expected write set.
        self.tmpdir: task_manager_tmpdir.PrivateTmpdir | None = None
        # The project instruction files the last direct launch could not read, and the set last reported to the user.
        self.instructions_skipped: tuple[task_manager_project_instructions.Skipped, ...] = ()
        self.instructions_notified: frozenset[tuple[str, str]] = frozenset()
        self._sticky_pool_account_id: str | None = None

    def _cli_environment(self, launch: Launch) -> dict[str, str]:
        """The CLI's environment, with the running direct launch's temporary directory once it has one."""
        env = launch.runtime.environment(launch)
        if self.tmpdir is not None:
            env[task_manager_tmpdir.ENV_NAME] = self.tmpdir.path
        return env

    def _writes_allowed(self, env: Mapping[str, str]) -> frozenset[str]:
        return task_manager_readback.writes_allowed(
            env.get("HOME") or str(Path.home()), os.getuid(), env.get(task_manager_tmpdir.ENV_NAME), self.read_deny)

    def _process_environment(self, launch: Launch, work_dir: str) -> dict[str, str]:
        direct = self.mode == "direct"
        if self.hosted or self.runtime_resident:
            # No CLI sandbox inputs (``looper-edit``, private temporary directory): the runner or ACP runtime
            # applies this environment to its tools. A direct session's unrestricted shell gets the same dropped
            # variables as a CLI one (the SSH agent socket, credentials, and profile variables the runtime does
            # not need).
            return task_manager_safety.environment(
                launch, self.task_id, drop=task_manager_sandbox.dropped_env(launch) if direct else ())
        env = task_manager_safety.environment(
            launch, self.task_id, drop=task_manager_sandbox.dropped_env(launch) if direct else (),
            edit_dir=self._edit_dir(launch, work_dir) if direct else None)
        if direct and self.tmpdir is not None:
            env[task_manager_tmpdir.ENV_NAME] = self.tmpdir.path
        return env

    def _edit_dir(self, launch: Launch, work_dir: str) -> Path:
        """The private looper-edit directory for a direct launch; never where the sandbox writes or cannot read."""
        cli = self._cli_environment(launch)
        # The sandbox's write set: ``.`` is the task directory, the device files are no directories.
        writable = sorted(self._writes_allowed(cli) - {".", *task_manager_sandbox.DEVICE_WRITE_PATHS})
        return task_manager_edit.edit_bin(cli, forbidden=(work_dir, *writable, *self.read_deny))

    async def _notice_skipped(self, sink: TurnSink, message_id: str) -> None:
        """Tell the user which project instruction files were not read, when that set changes; never in a model's input."""
        current = frozenset((item.name, item.reason.value) for item in self.instructions_skipped)
        if current and current != self.instructions_notified:
            await sink.event(TaskManagerEvent.SANDBOX_NOTICE, {
                "notice": task_manager_project_instructions.SKIPPED_NOTICE,
                "detail": "; ".join(f"{name}: {reason}" for name, reason in sorted(current)),
                "message_id": message_id})
        self.instructions_notified = current

    def _mcp_cwd(self) -> Path:
        return self.pool.runtime_root / "task-managers" / self.task_id / "mcp-cwd"

    async def prepare(self, *, sink: TurnSink | None = None,
                      cancel: TurnCancel | None = None) -> tuple[Mapping[str, Any], Any, Launch, SystemPrompt]:
        """Read configuration afresh; no launch bypasses the direct-mode review checks."""
        try:
            return await self._prepare(sink=sink, cancel=cancel)
        except RuntimeUnsupported as exc:
            if not (self.hosted or self.runtime_resident):
                raise
            await self.resident.stop(kill=True)
            raise Refused(RefuseReason.RUNTIME_UNSUPPORTED, str(exc)) from exc
        except Refused:
            await self.resident.stop(kill=True)
            raise
        except BaseException:
            if not self.resident.started:
                await self.resident.stop(kill=True)
            raise

    async def _prepare(self, *, sink: TurnSink | None = None,
                       cancel: TurnCancel | None = None) -> tuple[Mapping[str, Any], Any, Launch, SystemPrompt]:
        _check_cancel(cancel)
        if (off := _off_reason()) is not None:
            raise Refused(off, _off_text(off))
        if self.pool.closing:
            raise Refused(RefuseReason.SHUTTING_DOWN, "The task Manager is shutting down.")
        if not self.loaded:
            saved = await agent_sessions.get_session(f"task-manager-{self.task_id}")
            if saved:
                self.session_id = saved["session_id"]
                self.totals = Usage.from_dict(saved["session_totals"])
                self.context_rotation_pending = saved.get("pending_handoff") == "context_bound"
            self.loaded = True
        task = await tasks.get_task(self.task_id)
        if task is None:
            raise Refused(RefuseReason.WORKSPACE, "The task no longer exists.")
        if not self.session_id:
            self._sticky_pool_account_id = None
        loader = task_manager_settings.load_task_manager_settings
        settings = await loader(
            task,
            **filter_supported_kwargs(
                loader,
                {
                    "new_session": not bool(self.session_id),
                    "sticky_account_id": self._sticky_pool_account_id if self.session_id else None,
                },
            ),
        )
        if settings.pool_account is not None:
            self._sticky_pool_account_id = settings.pool_account.account_id
        found = task_manager_runtime.problem(settings.profile.runtime.type)
        if found is task_manager_runtime.Problem.UNSUPPORTED:
            raise Refused(RefuseReason.RUNTIME_UNSUPPORTED,
                          task_manager_runtime.unsupported_text(settings.profile.name))
        if found is task_manager_runtime.Problem.SANDBOX_REQUIRED:
            # A process already running without a sandbox must not take another turn.
            await self.resident.stop(kill=True)
            task_manager_safety.record_refusal(task_manager_safety.Reason.SANDBOX_REQUIRED_RUNTIME_UNSUPPORTED,
                                               "resume" if self.session_id else "launch")
            raise Refused(RefuseReason.SANDBOX_REQUIRED_RUNTIME_UNSUPPORTED,
                          task_manager_runtime.sandbox_required_text(settings.profile.name))
        if settings.error or settings.profile_error:
            raise RuntimeError(settings.error or settings.profile_error)
        from ..mode_selection import ChoiceSource, OutsideModelMode, check_choice, source_for

        source = source_for(settings)
        if source in (ChoiceSource.PLANNER, ChoiceSource.ROLE):
            try:
                await check_choice("task_manager", settings.profile.id, source, task_id=self.task_id)
            except OutsideModelMode as exc:
                await self.resident.stop(kill=True)
                raise Refused(RefuseReason.OUTSIDE_MODEL_MODE, str(exc)) from exc
        await self._select_resident(ADAPTERS[settings.profile.runtime.type])
        hosted = self.hosted
        runtime_resident = self.runtime_resident
        sandboxed_cli = not hosted and not runtime_resident
        project = await projects.get_task_project(self.task_id)
        links = ProjectExecution.from_row(project).link_paths
        self.links = links

        async def note(kind: str, text: str) -> None:
            await activity.insert_activity(task_id=self.task_id, kind=kind, category=activity.ActivityCategory.PROGRESS, summary=text)

        try:
            reopened = await task_workspaces.reopen(task, runtime_root=self.pool.runtime_root, links=links, note=note)
        except task_workspaces.TaskWorkspaceError as exc:
            raise Refused(RefuseReason.WORKSPACE, str(exc)) from exc
        _check_cancel(cancel)
        # A research task's Manager never writes: it is always the orchestrated one, with research access.
        prev_mode = getattr(self, "mode", None)
        direct = (tasks.interaction_mode(task["status"]) is tasks.InteractionMode.DIRECT
                  and reopened.mode is task_workspaces.ReopenMode.WRITE and not research.is_research(task))
        self.mode = "direct" if direct else "orchestrated"
        if prev_mode == "direct" and not direct:
            from ..ops import optional_capabilities

            await optional_capabilities.desktop_revoke_on_background(f"taskmgr:{self.task_id}")
        phase: Literal["launch", "resume"] = "resume" if self.session_id else "launch"
        # The OS shell sandbox, its network allowlist and read denies are Claude Code launch inputs: a session a runner
        # or non-sandboxed runtime hosts has none of them.
        if direct and sandboxed_cli and (unsupported := await asyncio.to_thread(
                task_manager_sandbox.platform_problem)) is not None:
            task_manager_safety.record_refusal(task_manager_safety.Reason.SANDBOX_UNAVAILABLE, phase)
            raise Refused(RefuseReason.SANDBOX_UNAVAILABLE, unsupported)
        # Before any other git command or the CLI: a link in the repository's git directory refuses the turn.
        if direct and (refused := await task_manager_refs.ref_storage_refusal(self.task_id, reopened.work_dir,
                                                                              phase=phase)) is not None:
            raise refused
        self.project_id, self.allowed_domains = project["id"], ()
        if direct and sandboxed_cli:
            try:
                self.allowed_domains = await task_manager_network.allowed_domains(project["id"])
            except task_manager_network.PolicyInvalid as exc:
                task_manager_safety.record_refusal(task_manager_safety.Reason.NETWORK_POLICY_INVALID, phase)
                raise Refused(RefuseReason.NETWORK_POLICY_INVALID,
                              f"The project's task Manager network allowlist has an entry this version refuses "
                              f"({exc}). Fix it with projects.task_manager_sandbox_update.") from exc
        async def configure() -> Launch:
            library, hook = EMPTY_LIBRARY, None
            if hosted:
                return await self._configure_hosted(settings, direct)
            if self.pool.ops is not None:
                if self.token is None:
                    self.token = self.pool.ops.issue(self.task_id)
                library = await self.pool.ops.library_with_server(library, self.pool.runtime_root, self.token)
            if runtime_resident and outbound_hook.known_enabled() and not ADAPTERS[settings.profile.runtime.type].tool_hook:
                rt = ADAPTERS[settings.profile.runtime.type]
                raise Refused(RefuseReason.OUTBOUND_REVIEW_UNAVAILABLE,
                              f"The outbound review is on and {rt.label} has no tool hook for it.")
            # A direct session carries no Looper hook: the sandbox is its boundary (``task_manager_sandbox``).
            if not direct and outbound_hook.known_enabled():
                try:
                    hook = (self.pool.ops.tool_hook(self.token, self.task_id, self.pool.runtime_root,
                                                   self.pool.claude_bin, library) if self.pool.ops else None)
                except Exception as exc:
                    raise Refused(RefuseReason.OUTBOUND_REVIEW_UNAVAILABLE, "The outbound review hook is unavailable.") from exc
                if hook is None:
                    raise Refused(RefuseReason.OUTBOUND_REVIEW_UNAVAILABLE, "The outbound review hook is unavailable.")
            from ..ops import optional_capabilities

            tm_browser_on = (
                optional_capabilities.browser_v1_enabled()
                and optional_capabilities.runtime_supports_browser_path_deny(settings.profile.runtime.type)
                and await optional_capabilities.task_browser_allowed(self.task_id)
            )
            if self.pool.ops is not None and self.token is not None:
                if callable(getattr(self.pool.ops, "set_browser_access", None)):
                    self.pool.ops.set_browser_access(
                        self.token,
                        allowed=tm_browser_on,
                        vision=optional_capabilities.runtime_supports_vision(settings.profile.runtime.type),
                    )
                if callable(getattr(self.pool.ops, "set_direct", None)):
                    self.pool.ops.set_direct(self.token, direct)
            run = Launch(settings=settings, library=library, role=AgentType.TASK_MANAGER, use_id="task_manager",
                         access=(Access.FULL if direct else research.task_access(task, AgentType.TASK_MANAGER)
                                 or Access.READ_ONLY), tool_hook=hook)
            if tm_browser_on:
                run = replace(run, read_deny_paths=optional_capabilities.browser_profile_deny_paths(self.pool.runtime_root))
            if direct:
                allowed = task_conversations_settings.manager_mcp()
                try:
                    # Every stdio server, Looper's own included, starts through ``operator_mcp.wrap``.
                    run = replace(run, library=await operator_mcp.library_with_allowed(
                        library, self.pool.runtime_root, allowed,
                        environment=run.runtime.environment(run),
                        cwd=self._mcp_cwd()))
                except operator_mcp.UnresolvedServers as exc:
                    raise Refused(RefuseReason.MCP_UNRESOLVED, str(exc)) from exc
                except operator_mcp.UnsafeLauncher as exc:
                    task_manager_safety.record_refusal(task_manager_safety.Reason.MCP_LAUNCHER_UNSAFE, phase)
                    raise Refused(RefuseReason.MCP_LAUNCHER_UNSAFE, str(exc)) from exc
                if run.library.mcp_config and run.library.mcp_config != library.mcp_config:
                    self.mcp_files.add(run.library.mcp_config)
                mcp_cwd = self._mcp_cwd()
                self.mcp_fingerprints = await asyncio.to_thread(
                    lambda: operator_mcp.fingerprints(run.library, allowed, mcp_cwd.resolve()))
            else:
                self.mcp_fingerprints = {}
            return run
        # Direct mode: the directory admission runs before any file of that directory is read.
        launch = await configure()

        def live_direct() -> list[tuple[str, str]]:
            return [(agent.task_id, agent.work_dir) for agent in self.pool.agents.values()
                    if agent is not self and agent.resident.started and agent.mode == "direct"]

        if direct:
            _check_cancel(cancel)
            unconfined = await task_manager_dirs.unconfined_places()
            # Filesystem calls run in a thread so a slow mount does not stall the pool's event loop.
            problem, checked = await asyncio.to_thread(
                task_manager_dirs.inspect, task, reopened.work_dir, environment=launch.runtime.environment(launch),
                runtime_root=self.pool.runtime_root, live=live_direct(), unconfined=unconfined)
            _check_cancel(cancel)
            if problem is not None:
                task_manager_safety.record_refusal(task_manager_safety.Reason(problem.reason.value), phase)
                raise Refused(RefuseReason(problem.reason.value), problem.text, problem.kind)
            self.work_dir = reopened.work_dir
            # Recorded before any process of the session starts: from here on Looper's git there stays confined.
            await git_confinement.record_direct(reopened.work_dir, project["id"], self.task_id)
        # Query newest summaries directly, so a long-lived task never gets its oldest activity as its brief.
        recent = await brief_activity(self.task_id)
        # Direct mode reads the project's instruction files every turn; the orchestrated prompt stays as it was.
        loaded, skipped = task_manager_project_instructions.read(reopened.work_dir) if direct else ([], [])
        self.instructions_skipped = tuple(skipped)
        conventions = task_manager_project_instructions.section(loaded) if direct else ""
        prompt = SystemPrompt(instructions(self.mode, shell_sandbox=launch.runtime.shell_sandbox) + "\n\n" + brief(task, recent_activity=list(reversed(recent)),
                                                                    reopened=reopened)
                              + (f"\n\n{conventions}" if conventions else ""),
                              project_instructions=tuple(task_manager_project_instructions.record(loaded))
                              if direct else None)
        root = self.pool.runtime_root / "task-managers" / self.task_id
        prompt_file = prompt.write_file(root)

        executable = launch.executable(self.pool.claude_bin)

        def command_for(launch: Launch) -> list[str]:
            if hosted or runtime_resident:
                return launch.runtime.resident_command(executable, cwd=reopened.work_dir, prompt_file=prompt_file,
                                                       launch=launch)
            if direct:
                self.read_deny = task_manager_sandbox.read_deny_paths(launch.runtime.environment(launch),
                                                                      self.pool.runtime_root, self.pool.config_file)
                git_jail.add_session_denies(self.read_deny)  # Looper's git is denied what this session is
            return (launch.runtime.operator_resident_command(executable, cwd=reopened.work_dir, prompt_file=prompt_file,
                                                             launch=launch, settings_dir=root / "settings",
                                                             allowed_domains=self.allowed_domains,
                                                             read_deny=self.read_deny)
                    if direct else launch.runtime.resident_command(executable, cwd=reopened.work_dir,
                                                                   prompt_file=prompt_file, launch=launch))

        command = await asyncio.to_thread(command_for, launch)
        # Fails a bad edit directory before any running process is replaced.
        env = self._process_environment(launch, reopened.work_dir)
        # The file's name is the SHA-256 of its content, so the signature covers the pinned values, the network
        # allowlist and the read deny list: a change in any of them restarts the session.
        settings_file = command[command.index("--settings") + 1] if "--settings" in command else ""
        signature = (self.mode, reopened.work_dir, launch.profile.id, launch.model, launch.effort, launch.profile.provider, prompt.sha256, settings_file,
                     task_conversations_settings.manager_mcp() if direct else ())
        async with self.pool._available:
            notified = False
            while not await self.pool._slot(self):
                _check_cancel(cancel)
                if self.pool.closing:
                    raise Refused(RefuseReason.SHUTTING_DOWN, "The task Manager is shutting down.")
                if sink is not None and not notified:
                    await sink.event(TaskManagerEvent.QUEUED, {"reason": "cap", "position": 1,
                                                              "active": self.pool.working_count()})
                    notified = True
                await self.pool._available.wait()
            _check_cancel(cancel)
            if self.pool.closing:
                raise Refused(RefuseReason.SHUTTING_DOWN, "The task Manager is shutting down.")
            restarting = not self.resident.started or self.resident.stale(signature)
            self.started_for_turn = None
            if restarting:
                self.started_for_turn = "resume" if self.session_id else "launch"
                await self.resident.stop()
                _check_cancel(cancel)
                if direct and not hosted:  # a fresh, empty start directory for the servers of the new process
                    await asyncio.to_thread(operator_mcp.reset_cwd, self._mcp_cwd())
                launch = await configure()
                command = await asyncio.to_thread(command_for, launch)
                if direct and sandboxed_cli:  # kept: Looper's git stays denied what this session is, whatever the profile says later
                    await git_confinement.record_denies(reopened.work_dir, project["id"], self.read_deny)
                if direct and sandboxed_cli:  # removed by ``_Owned.stop``, which every way a session ends goes through
                    try:
                        self.tmpdir = task_manager_tmpdir.create()
                    except task_manager_tmpdir.Unusable as exc:
                        task_manager_safety.record_refusal(task_manager_safety.Reason.PRIVATE_TMPDIR_UNUSABLE, phase)
                        await self.resident.stop(kill=True)
                        raise Refused(RefuseReason.PRIVATE_TMPDIR_UNUSABLE, str(exc)) from exc
                env = self._process_environment(launch, reopened.work_dir)
                if direct and sandboxed_cli and (warning := task_manager_sandbox.credential_warning(env)):
                    logger.warning("task Manager %s: %s", self.task_id, warning)
                settings_file = command[command.index("--settings") + 1] if "--settings" in command else ""
                if direct and sandboxed_cli:
                    _check_cancel(cancel)
                    problem = await task_manager_safety.gate(executable, cwd=reopened.work_dir, environment=self._cli_environment(launch),
                        phase=phase, settings_file=Path(settings_file), review_hook=False)
                    _check_cancel(cancel)
                    if problem is not None:
                        await self.resident.stop(kill=True)
                        raise Refused(RefuseReason(problem.reason.value), problem.notice)
                if direct:
                    _check_cancel(cancel)
                    if self.dir_lock is not None:
                        self.dir_lock.release()
                        self.dir_lock = None
                    # The lock is taken first; then the directory the lock was taken on must be the checked one, and
                    # the whole check runs again (including the live-session overlap). The process is then started
                    # from the path: a same-user writer swapping the path after this point is not detected (RFC 25.5).
                    lock, problem = await task_manager_dirs.admit_off_loop(
                        task, reopened.work_dir, self.task_id, environment=launch.runtime.environment(launch),
                        runtime_root=self.pool.runtime_root, live=live_direct(), expected=checked,
                        unconfined=unconfined)
                    if problem is not None:
                        task_manager_safety.record_refusal(task_manager_safety.Reason(problem.reason.value), phase)
                        await self.resident.stop(kill=True)
                        raise Refused(RefuseReason(problem.reason.value), problem.text, problem.kind)
                    self.dir_lock = lock
                _check_cancel(cancel)
                if hosted or runtime_resident:
                    if self.session_id:
                        command += launch.runtime.resume_args(self.session_id)
                    await self.resident.start(command, cwd=reopened.work_dir, signature=signature, env=env,
                                              totals=self.totals, price=launch.price)
                else:
                    if self.session_id:
                        command += ["--resume", self.session_id]
                    await self.resident.start(command, cwd=reopened.work_dir, signature=signature, env=env,
                                              totals=self.totals, price=launch.price, capture_stderr=True)
            self.last_used = self.pool.clock()
        return task, reopened, launch, prompt

    async def _select_resident(self, runtime: Any) -> None:
        """The resident of the profile's runtime: a runner-hosted session on a runtime that hosts runs, a
        runtime-provided resident session on a non-Claude-Code runtime that supports task_manager_launch, else
        Claude Code's. A change of runtime ends the old session first."""
        hosted = bool(runtime.hosts_runs)
        runtime_resident = (not hosted and runtime.type != "claude-code" and bool(runtime.task_manager_launch))
        if hosted:
            if not isinstance(self.resident, _TaskRunnerResident) or self.resident.supervisor is not runtime.supervisor:
                await self.resident.stop(kill=True)
                self.resident = _TaskRunnerResident(self, runtime)
        elif runtime_resident:
            if not isinstance(self.resident, _TaskRuntimeResident) or self.resident.runtime_type != runtime.type:
                await self.resident.stop(kill=True)
                self.resident = _TaskRuntimeResident(self, runtime)
        else:
            if not isinstance(self.resident, _TaskResident):
                await self.resident.stop(kill=True)
                self.resident = _TaskResident(self)
        self.hosted = hosted
        self.runtime_resident = runtime_resident

    async def _configure_hosted(self, settings: Any, direct: bool) -> Launch:
        """The launch of a runner-hosted session: no MCP configuration, no hook, the task's own token for its tools.
        Its file tools reach the task directory only: the project's links are paths relative to the source checkout,
        which a task directory holds as links, and are not directories the runner may add."""
        runtime = ADAPTERS[settings.profile.runtime.type]
        if outbound_hook.known_enabled() and not runtime.tool_hook:
            # The review hooks every tool call; a runtime it cannot hook does not run the task Manager while it is on.
            raise Refused(RefuseReason.OUTBOUND_REVIEW_UNAVAILABLE,
                          f"The outbound review is on and {runtime.label} has no tool hook for it.")
        if direct and task_conversations_settings.manager_mcp():
            raise Refused(RefuseReason.MCP_UNSUPPORTED_ON_RUNTIME,
                          f"{runtime.label} loads no MCP server, and the direct session has some configured "
                          "(manager_mcp): remove them or choose a Claude Code profile.")
        if self.pool.ops is None:
            raise Refused(RefuseReason.RUNTIME_UNSUPPORTED, "The task Manager's tools are unavailable on this server.")
        if self.token is None:
            self.token = self.pool.ops.issue(self.task_id)
        # Hosted runtimes do not receive Claude Code path-deny rules, so browser tools stay closed.
        from ..ops import optional_capabilities

        if callable(getattr(self.pool.ops, "set_browser_access", None)):
            self.pool.ops.set_browser_access(
                self.token,
                allowed=False,
                vision=optional_capabilities.runtime_supports_vision(settings.profile.runtime.type),
            )
        if callable(getattr(self.pool.ops, "set_direct", None)):
            self.pool.ops.set_direct(self.token, direct)
        self.mcp_fingerprints = {}
        task = await tasks.get_task(self.task_id)
        return Launch(settings=settings, library=EMPTY_LIBRARY, role=AgentType.TASK_MANAGER, use_id="task_manager",
                      access=Access.FULL if direct else (
                          research.task_access(task, AgentType.TASK_MANAGER) or Access.READ_ONLY))

    def _expected_tools(self) -> list[str]:
        return sorted(RUN_TOOLS if self.mode == "direct" else READ_ONLY_TOOLS)

    async def _arm_runner_turn(self, launch: Launch) -> None:
        """Before a prompt: the task tools, the budget, and the check of the tools the runner admits for it."""
        from ..ops.task_manager import TaskManagerTurnTools

        tools = TaskManagerTurnTools(self.pool.ops, self.token)
        expected = sorted({*self._expected_tools(), *(spec.name for spec in await tools.specs())})
        self.resident.set_turn_tools(tools)
        self.resident.set_turn_budget(provider_id=launch.profile.provider.id, model=launch.model, price=launch.price,
                                      limits=self._runner_limits)
        self.resident.set_turn_check(lambda admitted: None if admitted == expected else
                                     f"the runner admitted tools {admitted}, expected {expected}")

    async def _runner_limits(self) -> Any:
        settings = await task_manager_settings.load_task_manager_settings(await tasks.get_task(self.task_id))
        if settings.error or settings.profile_error:
            raise RuntimeError(settings.error or settings.profile_error)
        gate = await task_budget.gate(self.task_id)
        return {"run_cap": settings.max_budget_usd, "task_cap": gate.cap, "task_spent": gate.spent}

    async def _refuse_runner(self, item: str, phase: str) -> None:
        """The runner set the session up differently from what Looper asked for: end it and refuse."""
        task_manager_safety.record_refusal(task_manager_safety.Reason.RUNNER_SETUP_MISMATCH, phase)  # type: ignore[arg-type]
        logger.error("task Manager %s: runner setup mismatch: %s", self.task_id, item)
        await self.resident.stop(kill=True)
        raise Refused(RefuseReason.RUNNER_SETUP_MISMATCH,
                      "The runner did not set this session up with the tools and directories Looper asked for, so "
                      "it was stopped.")

    async def _verify_runner(self, reopened: Any) -> None:
        """The runner's startup report must name exactly the built-in tools and the directories Looper asked for; a
        runner that reports nothing (an older one) does not pass."""
        report = self.resident.startup_report
        roots = [await asyncio.to_thread(os.path.realpath, reopened.work_dir)]
        if (not isinstance(report, Mapping) or list(report.get("tools") or ()) != self._expected_tools()
                or list(report.get("roots") or ()) != roots):
            await self._refuse_runner(f"tools/roots report {report!r} does not match {self._expected_tools()} {roots}",
                                      self.started_for_turn or "turn")

    async def _verify(self, launch: Launch, reopened: Any, *, cancel: TurnCancel | None = None) -> None:
        """Read back the CLI's effective settings before the turn's user message is written (direct sessions): any
        difference from what the launch injected, or a readback that cannot be done, refuses the turn and ends the
        process. At a launch or resume it is the first thing after the process starts."""
        _check_cancel(cancel)
        if self.hosted:
            await self._verify_runner(reopened)
            _check_cancel(cancel)
            return
        if self.runtime_resident:
            return
        if self.mode != "direct":
            return
        phase = self.started_for_turn or "turn"
        env = self._cli_environment(launch)
        if self.tmpdir is None:  # a direct process is only ever started with one
            raise RuntimeError("the direct session has no private temporary directory")
        work_dir = Path(reopened.work_dir)
        shared = task_manager_sandbox.shared_write_roots(env)
        private_dir = await asyncio.to_thread(
            (self.pool.runtime_root / "task-managers" / self.task_id / "mcp-cwd").resolve)  # as launch wrapped it
        expected = task_manager_readback.Expected(
            private_dir=private_dir,
            pins=task_manager_sandbox.pins(work_dir, allowed_domains=self.allowed_domains, read_deny=self.read_deny,
                                           write_deny=shared),
            fs_allow_write=frozenset(),
            writes_allowed=self._writes_allowed(env),
            temp_root=self.tmpdir.write_root, shared_writes=frozenset(shared), uid=os.getuid(),
            mcp=task_manager_readback.expected_mcp(library_mcp_servers(launch.library), private_dir),
            known_tools=task_manager_readback.KNOWN_BUILTIN_TOOLS[task_manager_safety.VERIFIED_CLI_VERSION])
        self.init_tools = None
        try:
            read_task = asyncio.create_task(task_manager_readback.read(self.resident, phase))
            unregister = cancel.on_request(read_task.cancel) if cancel is not None else (lambda: None)
            try:
                if cancel is not None and cancel.requested:
                    read_task.cancel()
                readback = await read_task
            except asyncio.CancelledError:
                if cancel is not None and cancel.requested:
                    # Readback was interrupted mid-protocol; end the resident so no half-read stream survives.
                    await self.resident.stop(kill=True)
                    raise _TurnStopped() from None
                raise
            finally:
                unregister()
                if not read_task.done():
                    read_task.cancel()
                    await asyncio.gather(read_task, return_exceptions=True)
            _check_cancel(cancel)
            mismatches = task_manager_readback.compare(readback, expected)
        except task_manager_readback.ReadbackUnavailable as exc:
            _check_cancel(cancel)
            if phase == "resume" and await self.resident.gone(RESUME_EXIT_GRACE_SEC):
                return  # a resume that exited at once is the turn's own ``_ResumeFailed`` (a fresh session follows)
            mismatches = [task_manager_readback.Mismatch(task_manager_safety.Reason.READBACK_UNAVAILABLE, exc.item,
                                                         None, None, task_manager_readback.Source.UNKNOWN)]
        if not mismatches:
            self.init_tools = task_manager_readback.mcp_tool_names(readback)
            return
        await self._refuse(mismatches, phase)

    async def _refuse(self, mismatches: Sequence[task_manager_readback.Mismatch], phase: str, *,
                      alert: bool = True) -> None:
        """End the process, count and alert, and refuse with the first mismatch's reason."""
        reason = mismatches[0].reason
        task_manager_safety.record_refusal(reason, phase, task_manager_safety.VERIFIED_CLI_VERSION)
        await self.resident.stop(kill=True)
        if alert and reason is not task_manager_safety.Reason.SANDBOX_UNAVAILABLE:
            await task_manager_alerts.invariant_violation(self.task_id, reason.value, mismatches[0].item)
        raise Refused(RefuseReason(reason.value),
                      task_manager_readback.notice(mismatches, task_manager_safety.VERIFIED_CLI_VERSION))

    async def _prepare_turn(self, *, cancel: TurnCancel | None = None) -> tuple[Mapping[str, Any], Any, Launch, SystemPrompt]:
        """``prepare`` for a turn. A direct session of a worktree task is refused here too, after the directory check
        (``task_manager_dirs.check``) that refuses it before any launch: the turn's ref guard and end-of-turn commit
        were not reviewed for that combination."""
        prepared = await self.prepare(cancel=cancel)
        if self.mode == "direct" and prepared[0].get("workspace_mode") == "worktree":
            task_manager_safety.record_refusal(task_manager_safety.Reason.WORKTREE_UNSUPPORTED, "turn")
            await self.resident.stop(kill=True)
            raise Refused(RefuseReason.WORKTREE_UNSUPPORTED,
                          "The task Manager's direct mode does not run a task that works in its own worktree. Use the "
                          "background (orchestrated) mode for it, or open the task in place on a repository.",
                          task_manager_dirs.Kind.WORKSPACE_MODE)
        return prepared

    async def turn(self, request: _Request) -> None:
        _check_cancel(request.cancel)
        try:
            gate = await task_budget.gate(self.task_id)
        except Exception:
            logger.warning("task Manager %s: budget_unverifiable; allowing this turn", self.task_id, exc_info=True)
            await activity.insert_activity(task_id=self.task_id, kind="error", category=activity.ActivityCategory.PROGRESS,
                summary="budget_unverifiable: cannot read task costs; allowing this task Manager turn")
            gate = None
        _check_cancel(request.cancel)
        if gate is not None and not gate.allowed:
            raise Refused(RefuseReason.BUDGET, "这个任务已到花费上限，提高上限后再说")
        if gate is not None and gate.unknown_models:
            await activity.insert_activity(task_id=self.task_id, kind="error", category=activity.ActivityCategory.PROGRESS,
                summary="Warning: task Manager cost is unknown for " + ", ".join(gate.unknown_models))
        task, reopened, launch, prompt = await self._prepare_turn(cancel=request.cancel)
        await self._verify(launch, reopened, cancel=request.cancel)
        _check_cancel(request.cancel)
        # A worktree task never gets here in direct mode (``_prepare_turn``), so the worktree conditions below are
        # unreachable in v1.
        # An in-place direct session writes the real checkout: record its branches and tags and settle the task branch
        # (a detached or moved HEAD refuses here, before the message is admitted).
        ref_warnings: list = []  # what the git directory is only warned about, before and after the turn
        refs_before, task_branch = ((await task_manager_refs.begin_turn(task, reopened.work_dir, sink=request.sink, phase="turn",
                                                                       warnings=ref_warnings))
                                    if self.mode == "direct" and task.get("workspace_mode") != "worktree" else (None, ""))
        _check_cancel(request.cancel)
        if not request.admitted.done():
            request.admitted.set_result(Submitted("started"))
        # After the readback and every gate that can refuse the turn: a refused turn does not use up the notice.
        await self._notice_skipped(request.sink, request.message_id)
        rotating = self.context_rotation_pending
        if rotating:
            await request.sink.event(TaskManagerEvent.SESSION_FRESH,
                                     {"reason": "context_bound", "detail": "The task session reached its context bound."})
        elif reopened.reason and not self.session_id:
            await request.sink.event(TaskManagerEvent.SESSION_FRESH,
                                     {"reason": "read_only_open", "detail": reopened.reason})
        before = await _files(reopened.work_dir)
        before_digests, before_unknown = await _digests(reopened.work_dir, list(before))
        text, outcome = "", "failed"
        written = False
        record_id = None
        try:
            for attempt in range(2):
                resuming = ("--session" if self.hosted else "--resume") in self.resident.command
                expected = self.session_id if resuming else None
                initialized = False
                listed: frozenset[str] | None = None  # the tools of this turn's passing ``system/init`` (direct)
                pieces: list[str] = []
                tools: dict[str, ToolRecord] = {}
                inputs: dict[str, Any] = {}
                observer = task_manager_denials.Observer(self.task_id, self.project_id, request.message_id,
                                                         self.allowed_domains, request.sink)

                async def on_event(event: dict[str, Any]) -> None:
                    nonlocal initialized, listed
                    await recorder.record(event)
                    gated = self.mode == "direct" and self.init_tools is not None
                    if event.get("type") == "system" and event.get("subtype") == "init":
                        if gated and (bad := task_manager_readback.check_init(event, self.init_tools)):
                            raise _InitMismatch(bad)  # before anything of this turn is delivered
                        listed = frozenset(name for name in event.get("tools") or () if isinstance(name, str))
                    elif gated and listed is None and event.get("type") in ("assistant", "stream_event", "result"):
                        raise _InitMismatch(task_manager_readback.init_missing())  # nothing before a passing init
                    block = ((event.get("event") or {}).get("content_block") or {}
                             if event.get("type") == "stream_event"
                             and (event.get("event") or {}).get("type") == "content_block_start" else {})
                    if gated and listed is not None and isinstance(block, dict) and block.get("type") == "tool_use" and (
                            bad := task_manager_readback.unlisted_tool(str(block.get("name") or ""), listed)):
                        raise _InitMismatch(bad)  # a tool call that starts as a partial message of the stream
                    if gated and listed is not None and event.get("type") == "assistant":
                        for block in (event.get("message") or {}).get("content") or ():
                            if isinstance(block, dict) and block.get("type") == "tool_use" and (
                                    bad := task_manager_readback.unlisted_tool(str(block.get("name") or ""), listed)):
                                raise _InitMismatch(bad)  # a tool the init did not list
                    if event.get("type") == "system" and event.get("subtype") == "init":
                        if expected and event.get("session_id") != expected:
                            raise _ResumeFailed("Claude Code resumed a different session")
                        initialized = True
                        session_id = event.get("session_id") or self.session_id
                        await agent_sessions.save_session(f"task-manager-{self.task_id}", session_id,
                            self.resident.totals.to_dict(), runtime_type=launch.runtime.type,
                            profile_id=launch.profile.id, provider_id=launch.profile.provider.id)
                        self.session_id = session_id
                    if event.get("parent_tool_use_id") is not None:
                        return
                    delta = (event.get("event") or {}).get("delta") or {}
                    if delta.get("type") == "text_delta":
                        chunk = str(delta.get("text") or "")
                        pieces.append(chunk)
                        await request.sink.delta(chunk)
                    content = (event.get("message") or {}).get("content") or []
                    for block in content if isinstance(content, list) else []:
                        if not isinstance(block, dict):
                            continue
                        if block.get("type") == "tool_use" and event.get("type") == "assistant":
                            name = str(block.get("name") or "")
                            record = ToolRecord(str(block.get("id") or ""), name,
                                (name + " " + json.dumps(block.get("input"), ensure_ascii=False))[:200], "", False)
                            tools[record.tool_use_id] = record
                            inputs[record.tool_use_id] = block.get("input")
                            await request.sink.tool(record)
                        elif block.get("type") == "tool_result" and block.get("tool_use_id") in tools:
                            record = replace(tools[block["tool_use_id"]],
                                result=json.dumps(block.get("content"), ensure_ascii=False)[:200],
                                is_error=bool(block.get("is_error")))
                            await request.sink.tool(record)
                            if self.mode == "direct" and record.name == "Bash":
                                await observer.observe(record.tool_use_id, inputs.get(record.tool_use_id),
                                                       block.get("content"), record.is_error,
                                                       event.get("tool_result_meta"))

                message = request.text
                if (attempt or rotating) and request.history:
                    message = resume_message(request.text, request.history)
                retry_detail = ""
                async with ClaudeRunRecorder(agent_id=f"task-manager-{self.task_id}", task_id=self.task_id,
                    command=self.resident.command, cwd=reopened.work_dir, input_text=message,
                    session_id=self.session_id, system_prompt=prompt, launch=launch,
                    pid_of=lambda: self.resident.pid) as recorder:
                    try:
                        if self.hosted:
                            await self._arm_runner_turn(launch)
                        turn_started_fn = getattr(request.sink, "turn_started", None)
                        if callable(turn_started_fn):
                            can_steer_now = (
                                mid_turn_input.enabled(f"task-manager-{self.task_id}")
                                and Capability.MID_TURN_INPUT in launch.runtime.capabilities
                                and _resident_supports_mid_turn(self.resident)
                            )
                            await turn_started_fn(can_stop=True, can_steer=can_steer_now)
                        try:
                            from .. import session_prompts as _session_prompts

                            _rt_obj = getattr(launch, "runtime", None)
                            _rt_type = getattr(_rt_obj, "type", None) if _rt_obj is not None else None
                            _d_mode, _ = _session_prompts.resolve_prompt_delivery_mode(
                                _rt_type,
                                system_prompt_mode=getattr(launch, "system_prompt_mode", None),
                                native_system_prompt_sent=getattr(self.resident, "_native_system_prompt_sent", None),
                            )
                            _is_turn_1 = (
                                not resuming
                                and self.session_id is None
                                and not getattr(self, "_prompt_turn1_dispatched", False)
                                and not request.cancel.requested
                            )
                            await _session_prompts.record_session_prompt_snapshot(
                                session_key=f"task-manager-{self.task_id}",
                                session_kind="coordinator",
                                task_id=self.task_id,
                                bot_id=None,
                                agent_id=f"task-manager-{self.task_id}",
                                runtime_type=_rt_type,
                                model=getattr(launch, "model", None),
                                delivery_mode=_d_mode,
                                system_prompt=getattr(prompt, "text", None),
                                system_prompt_sections=getattr(prompt, "sections", None),
                                first_user_prompt=message if _is_turn_1 else None,
                                turn_index=1 if _is_turn_1 else 2,
                            )
                        except Exception:
                            logger.debug("could not record session prompt snapshot for task-manager %s", self.task_id, exc_info=True)
                        if not request.cancel.requested:
                            self._prompt_turn1_dispatched = True
                        result = await self.resident.run_turn(message, on_event, tag=request,
                                                              stop=recorder.cap_stop, cancel=request.cancel)
                        if self.hosted and self.resident.turn_mismatch is not None:
                            await self._refuse_runner(self.resident.turn_mismatch, "turn")
                        if self.hosted and resuming and self.resident.resume_lost:
                            raise _ResumeFailed("the runner could not resume the saved session")
                        written |= result.prompt_sent
                        if (self.mode == "direct" and self.init_tools is not None and listed is None
                                and result.prompt_sent and request.cancel.requested):
                            raise _InitMismatch(task_manager_readback.init_missing(), alert=False)  # stopped before init
                        if resuming and not initialized and not request.cancel.requested:
                            retry_detail = result.stderr or (
                                "" if (self.hosted or self.runtime_resident) else await self.resident.stderr_tail())
                            raise _ResumeFailed(retry_detail or "Claude Code exited before init")
                    except _InitMismatch as exc:
                        await self._refuse(exc.mismatches, "turn", alert=exc.alert)
                    except _ResumeFailed as exc:
                        if attempt or request.cancel.requested:
                            raise
                        await self.resident.stop(kill=True)
                        self.session_id, self.totals = None, Usage()
                        await request.sink.event(TaskManagerEvent.SESSION_FRESH,
                                                {"reason": "resume_failed", "detail": str(exc)})
                        # Re-run all configuration and review gates before the one fresh attempt.
                        task, reopened, launch, prompt = await self._prepare_turn(cancel=request.cancel)
                        await self._verify(launch, reopened, cancel=request.cancel)
                        await self._notice_skipped(request.sink, request.message_id)
                        continue
                    text = str((result.result_event or {}).get("result") or "".join(pieces))
                    outcome = ("stopped" if result.stopped else "success"
                               if (result.result_event or {}).get("subtype") == "success" else "failed")
                    self.totals = self.resident.totals
                    record_id = recorder.record_id
                    self.context_rotation_pending = False
                    await recorder.finish(output_text=text, result_event=result.result_event,
                                          usage=result.usage, outcome=outcome)
                if result.stopped:
                    await request.sink.event(TaskManagerEvent.STOPPED, {"method": result.stopped.value})
                break
        finally:
            if self.session_id:
                await agent_sessions.save_session(f"task-manager-{self.task_id}", self.session_id, self.totals.to_dict(),
                    runtime_type=launch.runtime.type, profile_id=launch.profile.id,
                    provider_id=launch.profile.provider.id)
            # Again, before any git command reads what the turn left: while refused there is no summary or report.
            linked = (await task_manager_refs.ref_storage_refusal(self.task_id, reopened.work_dir, phase="turn",
                                                                  after_turn=True, message_id=request.message_id,
                                                                  warnings=ref_warnings)
                      if self.mode == "direct" else None)
            after = {} if linked else await _files(reopened.work_dir)
            files = [] if linked else sorted(name for name in before.keys() | after.keys()
                                             if before.get(name) != after.get(name))
            commit, summary = None, {}
            if not linked and written and task.get("workspace_mode") == "worktree" and self.mode == "direct":
                # A path that already had uncommitted changes when the turn began belongs to the user: it is never
                # committed here, even when this turn edited it too.
                own, theirs, unverified = await _own_paths(reopened.work_dir, files, before, after,
                                                           before_digests, before_unknown)
                if kept := [name for name in theirs if name in after]:
                    summary["uncommitted"] = kept
                if unverified:
                    summary["unverified"] = unverified
                if own:
                    commit = await step_workspaces.commit_paths(Path(reopened.work_dir), own, self.links,
                        f"looper: task Manager turn of task {self.task_id}\n\nLooper-Task: {self.task_id}")
            if not linked:
                await request.sink.event(TaskManagerEvent.TURN_SUMMARY, {"files": files, "commit": commit, "mode": self.mode, **summary})
            if not linked and refs_before is not None:
                try:
                    await task_manager_refs.end_turn(task, reopened.work_dir, refs_before, task_branch, sink=request.sink,
                                                     message_id=request.message_id)
                except Exception as exc:  # the turn's own outcome stands; the missing report is recorded
                    logger.warning("task Manager %s: ref report failed", self.task_id, exc_info=True)
                    await activity.insert_activity(task_id=self.task_id, kind="error", category=activity.ActivityCategory.PROGRESS,
                        summary=f"Ref report failed: {type(exc).__name__}: {exc}"[:300])
        if linked:  # the reply stands; the turn ends as refused, with why
            raise Refused(linked.reason, "\n\n".join(part for part in (text, str(linked)) if part))
        from . import task_manager_context
        await task_manager_context.maintain(self, request, reopened, launch, prompt, record_id)
        if ref_warnings:
            text = "\n\n".join(part for part in (text, task_manager_refs.ref_storage_warning(ref_warnings)) if part)
        request.final_outcome = "stopped" if outcome == "stopped" else ("answered" if outcome == "success" else "failed")
        await request.sink.final(text, outcome)


_pool: TaskManagerPool | None = None


def current_pool() -> TaskManagerPool | None:
    return _pool


class TaskManagerPool:
    def __init__(self, runtime_root: Path, claude_bin: str, *, ops: Any = None,
                 max_resident: Callable[[], int], clock: Callable[[], float] = time.monotonic,
                 config_file: Path | None = None) -> None:
        global _pool
        self.runtime_root, self.claude_bin, self.ops = runtime_root, claude_bin, ops
        self.config_file = config_file  # Looper's ops file when it lives outside the runtime root (read deny list)
        self.max_resident, self.clock = max_resident, clock
        self.agents: dict[str, TaskManagerAgent] = {}
        self.closing = False
        self._lock = asyncio.Lock()
        self._available = asyncio.Condition(self._lock)
        self._pending: list[_Request] = []
        self._active: dict[str, _Request] = {}
        self._closing_tasks: set[str] = set()
        self._close_tasks: dict[str, asyncio.Task[None]] = {}
        self._forgetting: set[str] = set()
        self._drain: DrainState | None = None
        self._drain_wake_tasks: set[asyncio.Task[None]] = set()
        self._starting: int = 0
        self._ticker = asyncio.create_task(self._tick(), name="task-manager-reclaim")
        _pool = self

    def set_drain_state(self, drain: DrainState | None) -> None:
        self._drain = drain
        if drain is not None:
            drain.add_waker(self._on_drain_cancelled)

    def _is_draining(self) -> bool:
        drain = getattr(self, "_drain", None)
        return drain is not None and drain.draining

    def _on_drain_cancelled(self) -> None:
        if self.closing or not self._pending:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._dispatch_locked(), name="task-manager-drain-wake")
        self._drain_wake_tasks.add(task)
        task.add_done_callback(self._drain_wake_tasks.discard)

    async def _dispatch_locked(self) -> None:
        async with self._lock:
            await self._dispatch()

    def drain_snapshot(self) -> dict[str, Any]:
        turns = sorted(
            {f"task-manager-{task_id}" for task_id in self._active}
            | {
                f"task-manager-{task_id}"
                for task_id, agent in self.agents.items()
                if agent.busy or (agent.running is not None and not agent.running.done())
            }
        )
        return {"manager_turns": turns, "starting": getattr(self, "_starting", 0)}

    def agent(self, task_id: str) -> TaskManagerAgent:
        if task_id not in self.agents:
            self.agents[task_id] = TaskManagerAgent(self, task_id)
        return self.agents[task_id]

    def in_turn(self, task_id: str) -> bool:
        agent = self.agents.get(task_id)
        return bool(agent and agent.busy)

    def working_count(self) -> int:
        return sum(agent.busy for agent in self.agents.values())

    async def _slot(self, agent: TaskManagerAgent) -> bool:
        """Called under the pool gate; an idle eviction never races a turn admission."""
        if agent.resident.started:
            return True
        live = sum(a.resident.started or a.busy for a in self.agents.values() if a is not agent)
        if live < self.max_resident():
            return True
        for other in sorted(self.agents.values(), key=lambda a: a.last_used):
            if not other.busy and await other.resident.try_stop_if_idle():
                return True
        return False

    async def _refuse(self, request: _Request, reason: RefuseReason, text: str,
                      kind: task_manager_dirs.Kind | None = None) -> None:
        if not request.admitted.done():
            request.admitted.set_result(Submitted("refused", reason, kind))
        await request.sink.event(TaskManagerEvent.REFUSED, {"reason": reason})
        await request.sink.final(text, "refused")

    async def submit(self, task_id: str, text: str, *, message_id: str, sink: TurnSink,
                     history: Sequence[Mapping[str, Any] | str] = (), delivery: str | None = None) -> Submitted:
        request = _Request(task_id, text, message_id, sink, history, asyncio.get_running_loop().create_future(),
                           delivery=delivery)
        steer_target: tuple[_Request, Any, asyncio.Event] | None = None
        async with self._lock:
            reason = (RefuseReason.SHUTTING_DOWN if self.closing or task_id in self._closing_tasks
                      else _off_reason())
            if reason is None:
                active = self._active.get(task_id)
                agent = self.agents.get(task_id)
                if (delivery == "steer" and not self._is_draining()
                        and active is not None and active.accepting_steers
                        and agent is not None and agent.busy
                        and mid_turn_input.enabled(f"task-manager-{task_id}")
                        and _resident_supports_mid_turn(agent.resident)
                        and message_id not in active.pending_steers
                        and len(active.merged_steers) + len(active.pending_steers) < mid_turn_input.MAX_MERGED):
                    steer_settled = asyncio.Event()
                    active.pending_steers[message_id] = steer_settled
                    steer_target = (active, agent.resident, steer_settled)
                else:
                    self._enqueue_request(request)
                    await self._dispatch()
                    if request in self._pending:
                        busy = self.in_turn(task_id)
                        position = self._queue_position(request, busy)
                        phase_fn = getattr(sink, "phase", None)
                        if delivery == "steer" and callable(phase_fn):
                            await phase_fn("已排队", steer="queued")
                        await sink.event(TaskManagerEvent.QUEUED, {"reason": "turn" if busy else "cap", "position": position,
                                                                  "active": self.working_count()})
                        return Submitted("queued")
        if steer_target is not None:
            active, resident, steer_settled = steer_target
            steer_msg = (
                "[Looper] Another message from the user arrived while you were working. "
                f"Answer it in this same reply.\n{text}"
            )
            written = False
            try:
                written = await _write_resident_mid_turn(resident, steer_msg, message_id=message_id)
            except BaseException:
                async with self._lock:
                    if active.pending_steers.get(message_id) is steer_settled:
                        active.pending_steers.pop(message_id, None)
                    steer_settled.set()
                raise
            settled_outside_turn = False
            async with self._lock:
                try:
                    if written:
                        if self._active.get(task_id) is active:
                            active.merged_steers.append(request)
                        else:
                            settled_outside_turn = True
                        if not request.admitted.done():
                            request.admitted.set_result(Submitted("started"))
                    else:
                        if self.closing or task_id in self._closing_tasks:
                            reason = RefuseReason.SHUTTING_DOWN
                        else:
                            # Fallback only when the mid-turn write was not accepted: enqueue at priority front.
                            self._enqueue_request(request)
                            await self._dispatch()
                            if request in self._pending:
                                busy = self.in_turn(task_id)
                                position = self._queue_position(request, busy)
                                phase_fn = getattr(sink, "phase", None)
                                if callable(phase_fn):
                                    await phase_fn("已排队", steer="queued")
                                await sink.event(TaskManagerEvent.QUEUED, {
                                    "reason": "turn" if busy else "cap",
                                    "position": position,
                                    "active": self.working_count(),
                                })
                                return Submitted("queued")
                finally:
                    if active.pending_steers.get(message_id) is steer_settled:
                        active.pending_steers.pop(message_id, None)
                    steer_settled.set()
            if written:
                phase_fn = getattr(sink, "phase", None)
                if callable(phase_fn):
                    await phase_fn("已并入当前回复", steer="merged")
                if settled_outside_turn:
                    await _settle_merged_steers((request,), active.final_outcome)
                return Submitted("started")
        if reason is not None:
            await self._refuse(request, reason, "The task Manager is shutting down." if reason is RefuseReason.SHUTTING_DOWN
                               else _off_text(reason))
            return request.admitted.result()
        return await asyncio.shield(request.admitted)

    def _enqueue_request(self, request: _Request) -> None:
        if request.delivery != "steer":
            self._pending.append(request)
            return
        # Priority front for this task: jump ahead of queued non-steer items while preserving FIFO among consecutive steers.
        for index, existing in enumerate(self._pending):
            if existing.task_id == request.task_id and existing.delivery != "steer":
                self._pending.insert(index, request)
                return
        if not any(existing.task_id == request.task_id for existing in self._pending):
            for index, existing in enumerate(self._pending):
                if existing.delivery != "steer":
                    self._pending.insert(index, request)
                    return
        self._pending.append(request)

    def _queue_position(self, request: _Request, busy: bool) -> int:
        if busy:
            same_task = [r for r in self._pending if r.task_id == request.task_id]
            return same_task.index(request) + 1
        return self._pending.index(request) + 1

    async def _dispatch(self) -> None:
        if self.closing or self._is_draining():
            return
        for request in list(self._pending):
            if self.closing or self._is_draining():
                return
            if request.task_id in self._closing_tasks or request not in self._pending:
                continue
            agent = self.agent(request.task_id)
            if agent.busy:
                continue
            self._starting += 1
            try:
                if not await self._slot(agent):
                    continue
                if (self.closing or self._is_draining() or request not in self._pending
                        or request.task_id in self._closing_tasks or agent.busy):
                    continue
                self._pending.remove(request)
                agent.busy = True
                self._active[request.task_id] = request
                agent.running = asyncio.create_task(self._drive(agent, request), name=f"task-manager-{request.task_id}")
            finally:
                self._starting -= 1

    async def _drive(self, agent: TaskManagerAgent, request: _Request) -> None:
        outcome = "answered"
        try:
            if (off := _off_reason()) is not None:
                raise Refused(off, _off_text(off))
            await agent.turn(request)
            outcome = request.final_outcome
        except _TurnStopped:
            outcome = "stopped"
            if not agent.resident.started or agent.started_for_turn is not None:
                await agent.resident.stop(kill=True)
            if not request.admitted.done():
                request.admitted.set_result(Submitted("started"))
            await request.sink.event(TaskManagerEvent.STOPPED, {"method": "kill"})
            await request.sink.final("", "stopped")
        except Refused as exc:
            outcome = "refused"
            await agent.resident.stop(kill=True)
            await self._refuse(request, exc.reason, str(exc), exc.kind)
        except asyncio.CancelledError:
            outcome = "stopped"
            await agent.resident.stop(kill=True)
            if not request.admitted.done():
                request.admitted.set_result(Submitted("refused", RefuseReason.SHUTTING_DOWN))
            raise  # Interrupted turns are not replayed on restart.
        except Exception:
            outcome = "failed"
            logger.exception("task Manager turn failed for %s", request.task_id)
            await agent.resident.stop(kill=True)
            if not request.admitted.done():
                request.admitted.set_result(Submitted("started"))
            await request.sink.final("The task Manager turn failed; inspect its run record before retrying.", "failed")
        finally:
            async with self._lock:
                request.accepting_steers = False
                pending_steers = tuple(request.pending_steers.values())
            if pending_steers:
                await asyncio.gather(*(asyncio.shield(event.wait()) for event in pending_steers),
                                     return_exceptions=True)
            if request.merged_steers:
                await _settle_merged_steers(tuple(request.merged_steers), outcome)
            task_manager_refs.close_turn(request.task_id)  # a turn that failed before its ref report
            async with self._lock:
                agent.busy, agent.running, agent.started_for_turn, agent.last_used = False, None, None, self.clock()
                self._active.pop(request.task_id, None)
                self._available.notify_all()
                await self._dispatch()

    async def stop_current(self, task_id: str) -> bool:
        """Stop the turn running for ``task_id``. A turn that is only queued stays queued."""
        active = self._active.get(task_id)
        if active is None:
            return False
        return await self.stop_turn(task_id, active.message_id)

    async def stop_by_message(self, message_id: str) -> bool:
        """Stop the running or queued turn whose message id this is."""
        for task_id, active in list(self._active.items()):
            if active.message_id == message_id:
                return await self.stop_turn(task_id, message_id)
        queued = next((request for request in self._pending if request.message_id == message_id), None)
        if queued is None:
            return False
        return await self.stop_turn(queued.task_id, message_id)

    async def stop_turn(self, task_id: str, message_id: str) -> bool:
        active = self._active.get(task_id)
        if active and active.message_id == message_id:
            active.cancel.request()
            async with self._lock:
                self._available.notify_all()
            return True
        async with self._lock:
            queued = next((r for r in self._pending if r.task_id == task_id and r.message_id == message_id), None)
            if queued is None:
                return False
            self._pending.remove(queued)
        await queued.sink.event(TaskManagerEvent.STOPPED, {"method": "kill"})
        await queued.sink.final("", "stopped")
        return True

    async def reclaim(self) -> None:
        async with self._lock:
            for agent in self.agents.values():
                if not agent.busy and self.clock() - agent.last_used >= 1800:
                    await agent.resident.try_stop_if_idle()
            self._available.notify_all()

    async def _tick(self) -> None:
        while True:
            await asyncio.sleep(60)
            await self.reclaim()

    async def close(self, task_id: str, *, forget: bool = False) -> None:
        async with self._lock:
            if forget:
                self._forgetting.add(task_id)
            cleanup = self._close_tasks.get(task_id)
            if cleanup is None:
                self._closing_tasks.add(task_id)
                queued = [r for r in self._pending if r.task_id == task_id]
                self._pending = [r for r in self._pending if r.task_id != task_id]
                cleanup = asyncio.create_task(self._finish_close(task_id, queued), name=f"task-manager-close-{task_id}")
                self._close_tasks[task_id] = cleanup
        # A driver needs the gate in its finally block; never wait for it while holding that gate.
        await asyncio.shield(cleanup)

    async def _finish_close(self, task_id: str, queued: list[_Request]) -> None:
        try:
            for request in queued:
                await self._refuse(request, RefuseReason.SHUTTING_DOWN, "The task Manager was closed.")
            agent = self.agents.get(task_id)
            if agent:
                running = agent.running
                if running:
                    running.cancel()
                await agent.resident.stop(kill=True)
                if running:
                    await asyncio.gather(running, return_exceptions=True)
            async with self._lock:
                if task_id in self._forgetting:
                    from ...db.connection import get_pool
                    await get_pool().execute("DELETE FROM agent_sessions WHERE agent_id=$1", f"task-manager-{task_id}")
                    self.agents.pop(task_id, None)
        finally:
            async with self._lock:
                self._forgetting.discard(task_id)
                self._closing_tasks.discard(task_id)
                self._close_tasks.pop(task_id, None)
                self._available.notify_all()
                await self._dispatch()

    async def forget(self, task_id: str) -> None:
        await self.close(task_id, forget=True)

    async def shutdown(self) -> None:
        global _pool
        async with self._lock:
            self.closing = True
            queued, self._pending = self._pending, []
            running = [a.running for a in self.agents.values() if a.running]
            closing = list(self._close_tasks.values())
            self._available.notify_all()
        for request in queued:
            await self._refuse(request, RefuseReason.SHUTTING_DOWN, "The task Manager is shutting down.")
        await cancel_tasks([self._ticker, *getattr(self, "_drain_wake_tasks", ())])
        # The runs are cancelled in the gather. A cancel here as well would land while that turn's cleanup runs.
        await asyncio.gather(
            cancel_tasks(running, again_after=RECANCEL_SEC),
            *(a.resident.stop(kill=True) for a in list(self.agents.values())),
        )
        if closing:
            await asyncio.gather(*closing, return_exceptions=True)
        if _pool is self:
            _pool = None
