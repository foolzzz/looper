"""Containers a task clearly owns: a registry, and a steward that pauses, stops, caps and (optionally) removes them.

A Worker's ``docker compose run`` client dies with the task, but the container it started lives in Docker's own
machine, outside the agent's process tree, and keeps using CPU and memory. Behind an operator-only switch (default
off) a stop pauses the containers the task strongly owns, a task that stays stopped has them stopped after a grace
period, and a task that ends for good has them stopped at once. A task that reached a terminal state has its stopped
containers removed after a configurable number of days (seven by default; zero keeps them forever).

A newly registered container also gets a default memory cap, applied through ``docker update --memory`` right after
registration: the Docker machine's total memory minus a reserve for the live database, headroom and the limits of
the other long-running containers, floored at 512 MiB. A project may set an explicit byte limit or disable the cap
(``none``). When the machine's total memory cannot be read no cap is guessed: the outcome is recorded as a typed
warning on the container's registry row. Before the limit is applied the container's current usage is read
(read-only ``docker stats``): a container already using 90 % of the planned cap or more is left uncapped, because on
cgroup v2 lowering the limit below current usage can OOM-kill the running workload, and an unreadable usage is
treated the same way.

Ownership comes only from what Docker records about a container (its compose working directory and its one-off
flag), never from a label an agent could set:

* ``STRONG``: a one-off compose container whose working directory is the task's own worktree, one of its step
  worktrees, or inside them. The only kind that is ever paused, stopped, capped or removed.
* ``WEAK``: anything else that sits in those directories or in the task's work directory (a long-lived stack, or any
  container of a task that has no worktree). Listed to the operator in the task's activity, never touched.
* ``NONE``: everything else.

Every lifecycle change goes through one single-writer coroutine, the ``Steward``: stop, restart, a task's end and a
task's deletion only put an event on its bounded queue and return, so the router's message loop never waits for
Docker. Docker itself is reached through an injectable ``Runner`` so tests never touch a real daemon. When the
daemon cannot be read nothing is done and the operator is told, never a guess.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path

from .. import child_env
from ..db import activity as db_activity
from ..db import projects as db_projects
from ..db import system_settings
from ..db import task_containers as db_task_containers
from ..db import task_worktrees as db_task_worktrees
from ..db import tasks as db_tasks

logger = logging.getLogger(__name__)

ENABLED_KEY = "task_containers.guard.enabled"
STOP_AFTER_KEY = "task_containers.guard.stop_after_hours"
REMOVE_AFTER_KEY = "task_containers.guard.remove_after_days"
DEFAULT_STOP_AFTER_HOURS = 24
DEFAULT_REMOVE_AFTER_DAYS = 7
MAX_STOP_AFTER_HOURS = 24 * 365
MAX_REMOVE_AFTER_DAYS = 3650
DEFAULT_DB_RESERVE_BYTES = 2 * 1024 ** 3  # memory guaranteed to the live database
DEFAULT_HEADROOM_BYTES = 1024 ** 3  # everything else on the machine that is not a limited container
MIN_CAP_BYTES = 512 * 1024 ** 2
MAX_CAP_BYTES = 2 ** 54
# A cap is applied only while the container's current usage stays below this share of it: at or above the line the
# limit could sit below what the workload already uses, which cgroup v2 may answer with an OOM kill.
USAGE_GUARD_PERCENT = 90
DOCKER_TIMEOUT_SEC = 15.0
EVENT_DEADLINE_SEC = 20.0  # reading the container list for one event
POLL_SECONDS = 30.0
SWEEP_DEADLINE_SEC = 600.0
QUEUE_SIZE = 256
STOP_GRACE_SECONDS = 10
STOP_MARGIN_SECONDS = 10.0  # on top of the grace: a stop needs the whole grace on a paused or SIGTERM-deaf container
TASK_WORKTREES_DIR = "task-worktrees"  # == task_workspaces.TASK_WORKTREES_DIR
STEP_WORKTREES_DIR = "worktrees"  # == step_workspaces.WORKTREES_DIR
_ONEOFF_LABEL = "com.docker.compose.oneoff"
_WORKING_DIR_LABEL = "com.docker.compose.project.working_dir"
_PROJECT_LABEL = "com.docker.compose.project"
_SEP = "\t"
_LIST_FORMAT = _SEP.join(("{{.ID}}", "{{.Names}}", "{{.State}}", f'{{{{.Label "{_PROJECT_LABEL}"}}}}',
                          f'{{{{.Label "{_WORKING_DIR_LABEL}"}}}}', f'{{{{.Label "{_ONEOFF_LABEL}"}}}}'))
_DELETED_STATUS = "deleted"
# ``docker stats`` is read-only and served by the daemon from the container's cgroup, so the same call works on a
# native Linux daemon and on Docker Desktop (whose VM cgroup filesystem is not reachable from the host).
_STATS_USAGE_FORMAT = "{{.MemUsage}}"

# A task in one of these states runs no more: only its stopped containers may be removed by the age-based cleanup.
TERMINAL_STATUSES = frozenset(("completed", "failed", "cancelled"))


class Ownership(StrEnum):
    STRONG = "strong"
    WEAK = "weak"
    NONE = "none"


class State(StrEnum):
    """Where a registered container is: ``running``, then ``pausing`` (the pause was started, not confirmed),
    ``paused``, ``stopped``, and ``removed`` (only when the operator turned removal on)."""

    RUNNING = "running"
    PAUSING = "pausing"
    PAUSED = "paused"
    STOPPED = "stopped"
    REMOVED = "removed"


class Event(StrEnum):
    SEEN = "seen"  # a container of a running task was found
    STOP = "stop"  # the operator stopped the task
    RESTART = "restart"
    ENDED = "ended"  # completed, failed or cancelled for good
    DELETED = "deleted"
    TICK = "tick"  # time passed: check the task against its real state and the grace periods


class Action(StrEnum):
    NOTHING = "nothing"
    REGISTER = "register"
    PAUSE = "pause"
    UNPAUSE = "unpause"
    STOP = "stop"
    REMOVE = "remove"


class LimitOutcome(StrEnum):
    """What happened when a newly registered container was to get its memory cap; kept on the registry row."""

    APPLIED = "applied"  # a ``docker update --memory`` succeeded
    NO_CAP = "no-cap"  # the project explicitly runs the container without a cap
    UNKNOWN_TOTAL = "unknown-total"  # the machine's total memory could not be read: nothing was guessed
    SKIPPED_OVER_USAGE = "skipped-over-usage"  # current usage is at/above 90 % of the cap: capping could OOM-kill it
    UNKNOWN_USAGE = "unknown-usage"  # current usage could not be read: a limit below an unknown usage is never set
    FAILED = "failed"  # the update call failed or did not answer in time


class DockerUnavailable(Exception):
    """The Docker daemon could not be read (no client, no daemon, a timeout or a failing listing)."""


class DockerTimeout(DockerUnavailable):
    """The client was started and did not answer in time (and was killed): what the call did is unknown."""


@dataclass(frozen=True)
class RunResult:
    returncode: int
    stdout: str = ""


Runner = Callable[[Sequence[str]], Awaitable[RunResult]]


@dataclass(frozen=True)
class ContainerView:
    id: str
    name: str
    state: str
    project: str
    working_dir: str
    oneoff: bool


@dataclass(frozen=True)
class Config:
    """The operator's settings. ``remove_after_days`` 0 keeps every stopped container forever."""

    enabled: bool = False
    stop_after_hours: int = DEFAULT_STOP_AFTER_HOURS
    remove_after_days: int = DEFAULT_REMOVE_AFTER_DAYS

    def view(self) -> dict[str, object]:
        return {"enabled": self.enabled, "stop_after_hours": self.stop_after_hours,
                "remove_after_days": self.remove_after_days}


@dataclass(frozen=True)
class Step:
    action: Action
    to: State | None = None


NOTHING = Step(Action.NOTHING)
# What each (state, event) does to a strongly owned container. Anything not listed does nothing. ``None`` is a
# container the registry has not seen yet. The time-based rows (``TICK``) are in ``plan``.
_TABLE: dict[tuple[State | None, Event], Step] = {
    (None, Event.SEEN): Step(Action.REGISTER, State.RUNNING),
    (None, Event.STOP): Step(Action.PAUSE, State.PAUSED),
    (None, Event.ENDED): Step(Action.STOP, State.STOPPED),
    (None, Event.DELETED): Step(Action.STOP, State.STOPPED),
    (State.RUNNING, Event.STOP): Step(Action.PAUSE, State.PAUSED),
    (State.RUNNING, Event.ENDED): Step(Action.STOP, State.STOPPED),
    (State.RUNNING, Event.DELETED): Step(Action.STOP, State.STOPPED),
    (State.PAUSING, Event.STOP): Step(Action.PAUSE, State.PAUSED),
    (State.PAUSING, Event.TICK): Step(Action.PAUSE, State.PAUSED),
    (State.PAUSING, Event.RESTART): Step(Action.UNPAUSE, State.RUNNING),
    (State.PAUSING, Event.ENDED): Step(Action.STOP, State.STOPPED),
    (State.PAUSING, Event.DELETED): Step(Action.STOP, State.STOPPED),
    (State.PAUSED, Event.RESTART): Step(Action.UNPAUSE, State.RUNNING),
    (State.PAUSED, Event.ENDED): Step(Action.STOP, State.STOPPED),
    (State.PAUSED, Event.DELETED): Step(Action.STOP, State.STOPPED),
}


def plan(state: State | None, ownership: Ownership, event: Event, *, age_hours: float = 0.0,
         config: Config = Config(), task_terminal: bool = False) -> Step:
    """What to do to one container. Only a strongly owned container is ever acted on. A stopped container is removed
    on a tick only when its task has reached a terminal state and the age-based cleanup is enabled."""
    if ownership is not Ownership.STRONG:
        return NOTHING
    if event is Event.TICK:
        if state is State.PAUSED and age_hours >= config.stop_after_hours:
            return Step(Action.STOP, State.STOPPED)
        if (state is State.STOPPED and task_terminal and config.remove_after_days > 0
                and age_hours >= config.remove_after_days * 24):
            return Step(Action.REMOVE, State.REMOVED)
    if event is Event.DELETED and state is State.STOPPED and config.remove_after_days > 0:
        return Step(Action.REMOVE, State.REMOVED)  # a deleted task has no grace period
    return _TABLE.get((state, event), NOTHING)


def call_deadline(argv: Sequence[str]) -> float:
    """How long one Docker call may take: a stop is given its whole grace period plus a margin."""
    return DOCKER_TIMEOUT_SEC if not argv or argv[0] != "stop" else max(DOCKER_TIMEOUT_SEC,
                                                                        STOP_GRACE_SECONDS + STOP_MARGIN_SECONDS)


async def docker_runner(argv: Sequence[str]) -> RunResult:
    """Run the Docker client with ``argv``; an unusable client, or one that does not answer in time, is unavailable.
    The client process never outlives its call: it is killed on a timeout and when the call is cancelled."""
    try:
        process = await asyncio.create_subprocess_exec(
            "docker", *argv, env=child_env.backup(), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    except OSError as exc:
        raise DockerUnavailable(str(exc)) from None
    try:
        async with asyncio.timeout(call_deadline(argv)):
            stdout, _ = await process.communicate()
    except TimeoutError:
        process.kill()
        await process.wait()
        raise DockerTimeout("the docker client did not answer in time") from None
    except BaseException:  # cancelled from outside: do not leave the client running
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        raise
    return RunResult(process.returncode or 0, stdout.decode("utf-8", "replace"))


def _parse(stdout: str) -> list[ContainerView]:
    views = []
    for line in stdout.splitlines():
        parts = line.split(_SEP)
        if len(parts) != 6 or not parts[0]:
            continue
        views.append(ContainerView(id=parts[0], name=parts[1], state=parts[2].lower(), project=parts[3],
                                   working_dir=parts[4], oneoff=parts[5].strip().lower() == "true"))
    return views


async def list_containers(runner: Runner) -> list[ContainerView]:
    """Every compose container Docker knows, running or not. Raises ``DockerUnavailable`` when it cannot say."""
    try:
        result = await runner(["ps", "-a", "--no-trunc", "--filter", f"label={_PROJECT_LABEL}",
                               "--format", _LIST_FORMAT])
    except (OSError, asyncio.TimeoutError) as exc:
        raise DockerUnavailable(str(exc)) from None
    if result.returncode != 0:
        raise DockerUnavailable(f"docker ps exited {result.returncode}")
    return _parse(result.stdout)


# --- memory: the machine total, the other containers' limits and the default cap --------------------------------

# A size Docker prints either as raw bytes or, on older daemons, in a human-readable form ("7.7GiB", "512MB").
_SIZE_UNITS = {
    "": 1, "b": 1,
    "k": 1024, "kb": 1024, "ki": 1024, "kib": 1024,
    "m": 1024 ** 2, "mb": 1024 ** 2, "mi": 1024 ** 2, "mib": 1024 ** 2,
    "g": 1024 ** 3, "gb": 1024 ** 3, "gi": 1024 ** 3, "gib": 1024 ** 3,
    "t": 1024 ** 4, "tb": 1024 ** 4, "ti": 1024 ** 4, "tib": 1024 ** 4,
}
_SIZE_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([a-z]*)\s*$", re.IGNORECASE)


def parse_bytes(text: str | None) -> int | None:
    """Parse Docker's byte output (raw bytes or ``7.7GiB``); None for empty, zero or unreadable output."""
    if text is None:
        return None
    match = _SIZE_RE.match(text.strip())
    if match is None:
        return None
    number, unit = match.groups()
    factor = _SIZE_UNITS.get(unit.lower())
    if factor is None:
        return None
    value = int(float(number) * factor) if "." in number else int(number) * factor
    return value or None


async def docker_total_memory(runner: Runner) -> int | None:
    """The Docker machine's total memory in bytes; None when it cannot be read. Never guesses."""
    try:
        result = await runner(["info", "--format", "{{.MemTotal}}"])
    except (OSError, asyncio.TimeoutError) as exc:
        raise DockerUnavailable(str(exc)) from None
    if result.returncode != 0:
        raise DockerUnavailable(f"docker info exited {result.returncode}")
    return parse_bytes(result.stdout)


async def container_memory_usage(runner: Runner, container_id: str) -> int | None:
    """The container's current memory usage in bytes, read without touching it. The stats line is
    ``"<used> / <limit>"`` in raw bytes or a human-readable form (``1.5GiB / 16GiB``); only the used side is parsed.
    None when the call fails or its output cannot be parsed; a dead or timed-out client raises DockerUnavailable."""
    try:
        result = await runner(["stats", "--no-stream", "--format", _STATS_USAGE_FORMAT, container_id])
    except (OSError, asyncio.TimeoutError) as exc:
        raise DockerUnavailable(str(exc)) from None
    if result.returncode != 0:
        return None
    used = result.stdout.split(" / ", 1)[0]
    return parse_bytes(used)


async def other_limited_memory(runner: Runner, views: Sequence[ContainerView], *,
                               exclude: str | None = None) -> int:
    """The sum of the memory limits of the other long-running (non one-off) containers. Unlimited containers and
    one-off task containers add nothing; only a container with a positive limit reserves memory."""
    ids = [view.id for view in views if not view.oneoff and view.id != exclude]
    if not ids:
        return 0
    try:
        result = await runner(["inspect", *ids, "--format", "{{.HostConfig.Memory}}"])
    except (OSError, asyncio.TimeoutError) as exc:
        raise DockerUnavailable(str(exc)) from None
    if result.returncode != 0:
        raise DockerUnavailable(f"docker inspect exited {result.returncode}")
    total = 0
    for line in result.stdout.splitlines():
        try:
            limit = int(line.strip())
        except ValueError:
            continue
        if limit > 0:
            total += limit
    return total


def default_cap(total: int | None, other_limits: int, *, db_reserve: int = DEFAULT_DB_RESERVE_BYTES,
                headroom: int = DEFAULT_HEADROOM_BYTES) -> int | None:
    """The default cap: total minus the database reserve, headroom and the other limited containers, never below
    the floor. An unreadable (or non-positive) total means no cap, never a guess."""
    if not total or total <= 0:
        return None
    return max(MIN_CAP_BYTES, total - db_reserve - headroom - other_limits)


def checked_cap(value: object) -> str | None:
    """Validate and serialize a project's cap override: null inherits the default, ``none`` removes the cap and a
    whole number of bytes within the allowed range is stored as a digit string."""
    if value is None:
        return None
    if type(value) is str and value == "none":
        return "none"
    if type(value) is int and MIN_CAP_BYTES <= value <= MAX_CAP_BYTES:
        return str(value)
    raise ValueError(f"task_container_memory_cap must be a whole number of bytes from {MIN_CAP_BYTES} to "
                     f"{MAX_CAP_BYTES}, the string \"none\", or null")


async def resolve_cap(task_id: str, runner: Runner, views: Sequence[ContainerView], *,
                      pool=None) -> tuple[int | None, LimitOutcome]:
    """The cap for a newly registered container and why. A project override (a byte limit or ``none``) wins and
    needs no Docker read; otherwise the cap is computed from the machine, and an unreadable total yields no cap with
    the typed ``unknown-total`` outcome."""
    project = await db_projects.get_task_project(task_id, pool=pool)
    override = project.get("task_container_memory_cap") if project else None
    if override is not None:
        if override == "none":
            return None, LimitOutcome.NO_CAP
        return int(override), LimitOutcome.APPLIED
    try:
        total = await docker_total_memory(runner)
        if total is None:
            return None, LimitOutcome.UNKNOWN_TOTAL
        other_limits = await other_limited_memory(runner, views)
    except (DockerUnavailable, OSError, asyncio.TimeoutError):
        logger.warning("task %s: the Docker machine's total memory could not be read", task_id, exc_info=True)
        return None, LimitOutcome.UNKNOWN_TOTAL
    cap = default_cap(total, other_limits)
    if cap is None:
        return None, LimitOutcome.UNKNOWN_TOTAL
    return cap, LimitOutcome.APPLIED


def _real(path: str) -> str:
    return os.path.normpath(os.path.realpath(path)) if path else ""


def _inside(path: str, root: str) -> bool:
    """``path`` is ``root`` or below it, compared by whole path components (``task-1`` is not in ``task-12``)."""
    if not path or not root or root == os.sep:
        return False
    return path == root or path.startswith(root + os.sep)


@dataclass(frozen=True)
class Roots:
    """The directories a task owns: its task worktree and its step worktrees. ``work_dir`` is only ever weak."""

    owned: tuple[str, ...] = ()
    work_dir: str | None = None


def roots_for(task_id: str, runtime_root: Path | str | None, *, worktree_path: str | None = None,
              work_dir: str | None = None) -> Roots:
    """A task's owned directories: the recorded task worktree, and the per-task directories under the runtime root
    (where the task worktree and the step worktrees are made)."""
    owned = [worktree_path] if worktree_path else []
    if runtime_root is not None and task_id:
        owned += [str(Path(runtime_root) / TASK_WORKTREES_DIR / task_id),
                  str(Path(runtime_root) / STEP_WORKTREES_DIR / task_id)]
    return Roots(tuple(dict.fromkeys(owned)), work_dir)


def owner_of(view: ContainerView, *, roots: Roots) -> Ownership:
    directory = _real(view.working_dir)
    inside_owned = any(_inside(directory, _real(root)) for root in roots.owned)
    if inside_owned and view.oneoff:
        return Ownership.STRONG
    if inside_owned or _inside(directory, _real(roots.work_dir or "")):
        return Ownership.WEAK
    return Ownership.NONE


# --- settings --------------------------------------------------------------------------------------------------

async def config(*, pool=None) -> Config:
    """The operator's settings; off, with the defaults, when unset or unreadable."""
    try:
        stored = await system_settings.get_settings([ENABLED_KEY, STOP_AFTER_KEY, REMOVE_AFTER_KEY], pool=pool)
    except Exception:
        logger.warning("Could not read the task container settings; the guard is off", exc_info=True)
        return Config()
    return Config(enabled=stored.get(ENABLED_KEY) == "true",
                  stop_after_hours=_number(stored.get(STOP_AFTER_KEY), MAX_STOP_AFTER_HOURS, minimum=1)
                  or DEFAULT_STOP_AFTER_HOURS,
                  remove_after_days=_days(stored.get(REMOVE_AFTER_KEY)))


def _number(stored: str | None, most: int, *, minimum: int) -> int | None:
    try:
        value = int(stored) if stored is not None else None
    except ValueError:
        return None
    return value if value is not None and minimum <= value <= most else None


def _days(stored: str | None) -> int:
    """The cleanup age in days; 0 disables it. Garbage falls back to the seven-day default."""
    value = _number(stored, MAX_REMOVE_AFTER_DAYS, minimum=0)
    return DEFAULT_REMOVE_AFTER_DAYS if value is None else value


async def enabled(*, pool=None) -> bool:
    return (await config(pool=pool)).enabled


_FIELDS = {"enabled", "stop_after_hours", "remove_after_days"}


def checked(values: Mapping[str, object]) -> dict[str, str | None]:
    """The rows to write for the fields given; a field that is not given is left as it is. Null restores a default."""
    if not values or set(values) - _FIELDS:
        raise ValueError("provide at least one of enabled, stop_after_hours, remove_after_days; "
                         "unknown task container setting")
    rows: dict[str, str | None] = {}
    if "enabled" in values:
        value = values["enabled"]
        if value is not None and type(value) is not bool:
            raise ValueError("enabled must be true, false or null")
        rows[ENABLED_KEY] = None if value is None else str(value).lower()
    for name, key, most, minimum in (("stop_after_hours", STOP_AFTER_KEY, MAX_STOP_AFTER_HOURS, 1),
                                     ("remove_after_days", REMOVE_AFTER_KEY, MAX_REMOVE_AFTER_DAYS, 0)):
        if name in values:
            value = values[name]
            if value is not None and (type(value) is not int or not minimum <= value <= most):
                raise ValueError(f"{name} must be a whole number from {minimum} to {most}, or null")
            rows[key] = None if value is None else str(value)
    return rows


async def update(values: Mapping[str, object], *, pool=None) -> dict[str, object]:
    await system_settings.put_settings(checked(values), pool=pool)
    return (await config(pool=pool)).view()


# --- the steward -----------------------------------------------------------------------------------------------

@dataclass
class Outcome:
    paused: list[ContainerView] = field(default_factory=list)
    resumed: list[ContainerView] = field(default_factory=list)
    stopped: list[ContainerView] = field(default_factory=list)
    removed: list[ContainerView] = field(default_factory=list)
    capped: list[tuple[ContainerView, int]] = field(default_factory=list)
    # (view, outcome, detail): detail carries cap_bytes/usage_bytes for the usage-guard outcomes, else is empty
    cap_warnings: list[tuple[ContainerView, LimitOutcome, dict[str, int | None]]] = field(default_factory=list)
    failed: list[tuple[Action, ContainerView]] = field(default_factory=list)
    weak: list[ContainerView] = field(default_factory=list)
    unknown: list[tuple[Action, ContainerView]] = field(default_factory=list)  # the call went out, no answer in time
    unavailable: bool = False


def _names(views: Sequence[ContainerView]) -> str:
    return ", ".join(sorted(v.name for v in views))


async def _note(task_id: str, summary: str, views: Sequence[ContainerView]) -> None:
    await db_activity.insert_activity(
        task_id=task_id, worker="looper", kind="containers", category=db_activity.ActivityCategory.PROGRESS,
        summary=summary[:500], metadata={"containers": [v.id for v in views]})


async def _notes(task_id: str, event: Event, out: Outcome) -> None:
    if out.unavailable and event in (Event.STOP, Event.ENDED, Event.RESTART):  # a poll only logs
        await _note(task_id, "Docker could not be read; no container of this task was changed.", ())
    if out.paused:
        await _note(task_id, f"Paused {len(out.paused)} container(s) left by this task: {_names(out.paused)}. "
                             "They resume when the task restarts.", out.paused)
    if out.resumed:
        await _note(task_id, f"Resumed {len(out.resumed)} paused container(s): {_names(out.resumed)}.", out.resumed)
    if out.stopped:
        await _note(task_id, f"Stopped {len(out.stopped)} container(s) of this task: {_names(out.stopped)}. "
                             "A stopped container does not come back when the task restarts.", out.stopped)
    if out.removed:
        await _note(task_id, f"Removed {len(out.removed)} stopped container(s) of this task: {_names(out.removed)}.",
                    out.removed)
    for view, cap in out.capped:
        await _note(task_id, f"Applied a memory cap of {cap} bytes to container {view.name}.", [view])
    for view, outcome, detail in out.cap_warnings:
        if outcome is LimitOutcome.UNKNOWN_TOTAL:
            await _note(task_id, f"Container {view.name} runs without a memory cap because the Docker machine's "
                                 "total memory could not be read. No value was guessed.", [view])
        elif outcome is LimitOutcome.SKIPPED_OVER_USAGE:
            await _note(task_id, f"Container {view.name} was left without a memory cap: it already uses "
                                 f"{detail['usage_bytes']} bytes, at least {USAGE_GUARD_PERCENT}% of the planned "
                                 f"{detail['cap_bytes']}-byte cap, so applying it could OOM-kill its running "
                                 "workload. It keeps running uncapped.", [view])
        elif outcome is LimitOutcome.UNKNOWN_USAGE:
            await _note(task_id, f"Container {view.name} runs without a memory cap because its current memory "
                                 f"usage could not be read; the planned {detail['cap_bytes']}-byte cap is never "
                                 "applied below an unknown usage.", [view])
        elif outcome is LimitOutcome.FAILED:
            await _note(task_id, f"Could not apply the memory cap to container {view.name}. It keeps running "
                                 "without the cap.", [view])
    for action, views in _by_action(out.failed):
        await _note(task_id, f"Could not {action.value} {len(views)} container(s) of this task: {_names(views)}. "
                             "The next pass tries again.", views)
    for action, views in _by_action(out.unknown):
        await _note(task_id, f"Docker did not confirm in time whether it could {action.value} {len(views)} "
                             f"container(s) of this task: {_names(views)}. They are checked again on the next pass.",
                    views)
    if out.weak and event in (Event.STOP, Event.ENDED):
        await _note(task_id, f"{len(out.weak)} container(s) near this task's directory were left running "
                             f"because they may not be the task's: {_names(out.weak)}. The operator decides.",
                    out.weak)


def _by_action(failed: Sequence[tuple[Action, ContainerView]]) -> list[tuple[Action, list[ContainerView]]]:
    grouped: dict[Action, list[ContainerView]] = {}
    for action, view in failed:
        grouped.setdefault(action, []).append(view)
    return list(grouped.items())


@dataclass(frozen=True)
class _Item:
    event: Event
    task_id: str | None  # None: every task with a registered container
    roots: Roots | None = None  # given when the task row is about to disappear


def _event_for(status: str | None) -> Event:
    """The event a task in ``status`` stands for when its real state is read (a sweep or a tick)."""
    if status is None:
        return Event.DELETED
    if status in db_tasks.ACTIVE_STATUSES:
        return Event.RESTART
    if status == "stopped":
        return Event.STOP
    if status in TERMINAL_STATUSES:
        return Event.ENDED
    return Event.TICK  # a draft or other not-yet-started task: only the grace periods apply


class Steward:
    """The one writer of the registry and the only caller of Docker's mutating verbs."""

    def __init__(self, *, runtime_root: Path | str | None, runner: Runner | None = None,
                 clock: Callable[[], datetime] | None = None, poll_seconds: float = POLL_SECONDS,
                 queue_size: int = QUEUE_SIZE) -> None:
        self._runtime_root = runtime_root
        self._runner = runner
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._poll_seconds = poll_seconds
        self._queue: asyncio.Queue[_Item] = asyncio.Queue(maxsize=queue_size)
        self._resweep = False  # an event was dropped because the queue was full: read every task's real state
        self._worker: asyncio.Task[None] | None = None
        self._idle = asyncio.Event()
        self._idle.set()

    @property
    def runner(self) -> Runner:
        return self._runner or docker_runner

    def submit(self, event: Event, task_id: str | None, *, roots: Roots | None = None) -> bool:
        """Queue an event and return at once; a full queue is remembered as a sweep, never waited on."""
        try:
            self._queue.put_nowait(_Item(event, task_id, roots))
        except asyncio.QueueFull:
            self._resweep = True
            logger.warning("the container steward's queue is full; every task is checked on its next turn")
            return False
        self._idle.clear()
        return True

    def start(self) -> None:
        if self._worker is None or self._worker.done():
            self._worker = asyncio.get_running_loop().create_task(self._loop(), name="task-container-steward")

    async def stop(self) -> None:
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    async def drain(self) -> None:
        """Wait until every queued event was handled (tests, and an orderly stop)."""
        await self._idle.wait()

    async def _loop(self) -> None:
        while True:
            try:
                async with asyncio.timeout(self._poll_seconds):  # unlike wait_for, never loses an item to a race
                    item = await self._queue.get()
            except TimeoutError:
                await self._guarded(self._poll)
                continue
            try:
                if self._resweep:
                    self._resweep = False
                    await self._guarded(lambda: self.handle(Event.TICK, None), seconds=SWEEP_DEADLINE_SEC)
                await self._guarded(lambda: self.handle(item.event, item.task_id, roots=item.roots),
                                    seconds=SWEEP_DEADLINE_SEC)
            finally:
                if self._queue.empty():
                    self._idle.set()

    async def _guarded(self, work: Callable[[], Awaitable[None]], *, seconds: float = EVENT_DEADLINE_SEC * 3) -> None:
        try:
            async with asyncio.timeout(seconds):
                await work()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("the container steward failed on one event; the next one carries on", exc_info=True)

    async def _poll(self) -> None:
        """Every 30 s while the switch is on and a task runs: register what the running tasks' containers are."""
        if not (await config()).enabled:
            return
        await self.handle(Event.SEEN, None)

    async def handle(self, event: Event, task_id: str | None, *, roots: Roots | None = None) -> None:
        """Bring the containers of ``task_id`` (every task when None) in line with ``event``."""
        cfg = await config()
        task_ids = [task_id] if task_id is not None else await _tasks_to_handle(event)
        if event is Event.RESTART:
            # Only what an earlier stop paused: a restart with nothing recorded makes no Docker call.
            task_ids = [tid for tid in task_ids if await _paused_rows(tid)]
        if not cfg.enabled:
            # Off means hands off: no Docker call. A restart still releases what an earlier stop paused.
            if event is Event.RESTART:
                cfg = Config(enabled=True)
            else:
                if event is Event.DELETED:
                    for tid in task_ids:
                        await db_task_containers.forget(tid)
                return
        if not task_ids:
            return
        try:
            async with asyncio.timeout(EVENT_DEADLINE_SEC):
                views = await list_containers(self.runner)
        except (DockerUnavailable, TimeoutError):
            logger.warning("docker could not be read; no container was changed", exc_info=True)
            for tid in task_ids:
                await self._tell(tid, event, Outcome(unavailable=True))
            return
        for tid in task_ids:
            # No deadline over the whole task: every Docker call has its own (``call_deadline``), so a task with
            # several slow stops is not cut off half way and nothing already done goes unrecorded.
            await self._settle(tid, event, views, cfg, roots)

    async def _tell(self, task_id: str, event: Event, out: Outcome) -> None:
        if event is Event.DELETED:
            return  # the task's activity is gone with it
        try:
            await _notes(task_id, event, out)
        except Exception:
            logger.warning("task %s: could not write its container note", task_id, exc_info=True)

    async def _roots(self, task_id: str) -> tuple[Roots, str | None]:
        worktree = await db_task_worktrees.get(task_id)
        row = await db_tasks.get_task(task_id)
        return (roots_for(task_id, self._runtime_root, worktree_path=worktree["path"] if worktree else None,
                          work_dir=row["work_dir"] if row else None),
                row["status"] if row else None)

    async def _settle(self, task_id: str, event: Event, views: Sequence[ContainerView], cfg: Config,
                      given: Roots | None) -> None:
        roots, status = await self._roots(task_id)
        if given is not None:
            roots = Roots(tuple(dict.fromkeys(roots.owned + given.owned)), roots.work_dir or given.work_dir)
        # A tick reads the task's real state: the grace periods first, then what its status calls for.
        # A task that runs takes only its restart rows: its grace periods do not apply to it.
        events = (Event.TICK, _event_for(status)) if event is Event.TICK else (event,)
        if event is Event.TICK and status in db_tasks.ACTIVE_STATUSES:
            events = (Event.RESTART,)
        task_terminal = status in TERMINAL_STATUSES
        out = Outcome()
        rows = {r["container_id"]: r for r in await db_task_containers.list_for_task(task_id)}
        try:
            now = self._clock()
            for view in views:
                ownership = owner_of(view, roots=roots)
                if ownership is Ownership.WEAK:
                    out.weak.append(view)
                if ownership is not Ownership.STRONG:
                    continue
                row = rows.get(view.id)
                state = State(row["state"]) if row else None
                since = (row["stopped_at"] if state is State.STOPPED else row["paused_at"]) if row else None
                step = NOTHING
                for each in events:
                    step = plan(state, ownership, each, age_hours=db_task_containers.age_hours(since, now),
                                config=cfg, task_terminal=task_terminal)
                    if each is Event.SEEN and status not in db_tasks.ACTIVE_STATUSES:
                        step = NOTHING  # only the containers of a running task are registered by looking
                    if step.action is not Action.NOTHING:
                        break
                await self._apply(task_id, view, state, step, out, views,
                                  remove_too=Event.DELETED in events and cfg.remove_after_days > 0)
            present = {view.id for view in views}
            for container_id, row in rows.items():
                if container_id not in present and row["state"] != State.REMOVED:
                    # Gone from Docker (removed by someone else): the registry has nothing left to track.
                    await db_task_containers.forget(task_id, [container_id])
            if Event.DELETED in events:
                # A deleted task is no longer tracked; one whose container could not be stopped stays for the next pass.
                await db_task_containers.forget(task_id, [v.id for v in views if v.id in rows
                                                          and all(v.id != f.id for _, f in out.failed + out.unknown)])
        finally:  # whatever was done is recorded, also when the task's handling is cut short
            await self._tell(task_id, event, out)

    async def _apply(self, task_id: str, view: ContainerView, state: State | None, step: Step, out: Outcome,
                     views: Sequence[ContainerView], *, remove_too: bool = False) -> None:
        action = step.action
        if action is Action.NOTHING or step.to is None:
            return
        if action is Action.REGISTER:
            await db_task_containers.register(task_id, view.id, ownership=Ownership.STRONG, state=State.RUNNING)
            await self._limit(task_id, view, views, out)
            return
        if action is Action.PAUSE:
            if view.state != "running":
                await db_task_containers.register(task_id, view.id, ownership=Ownership.STRONG,
                                                  state=State.PAUSED if view.state == "paused" else State.STOPPED)
                return
            await db_task_containers.register(task_id, view.id, ownership=Ownership.STRONG, state=State.PAUSING)
            await self._run(task_id, view, action, ["pause", view.id], step.to, out.paused, out)
        elif action is Action.UNPAUSE:
            if view.state != "paused":
                await db_task_containers.register(task_id, view.id, ownership=Ownership.STRONG,
                                                  state=State.RUNNING if view.state == "running" else State.STOPPED)
                return
            await self._run(task_id, view, action, ["unpause", view.id], step.to, out.resumed, out)
        elif action is Action.STOP:
            if view.state in ("running", "paused"):
                await self._run(task_id, view, action, ["stop", "-t", str(STOP_GRACE_SECONDS), view.id], step.to,
                                out.stopped, out)
            else:
                await db_task_containers.register(task_id, view.id, ownership=Ownership.STRONG, state=State.STOPPED)
            if remove_too and all(view.id != failed.id for _, failed in out.failed + out.unknown):
                # A deleted task has no grace period: with removal on, what it left is removed at once.
                await self._remove(task_id, view, out)
        elif action is Action.REMOVE:
            if view.state in ("running", "paused"):
                return  # it was started again: not ours to remove while it runs
            await self._remove(task_id, view, out)

    async def _remove(self, task_id: str, view: ContainerView, out: Outcome) -> None:
        """The one place a container is removed. Never with ``-v`` or ``-f``: its volumes are the operator's data,
        and a running container is not removed."""
        await self._run(task_id, view, Action.REMOVE, ["rm", view.id], State.REMOVED, out.removed, out)

    async def _run(self, task_id: str, view: ContainerView, action: Action, argv: list[str], to: State,
                   done: list[ContainerView], out: Outcome) -> None:
        try:
            async with asyncio.timeout(call_deadline(argv)):
                ok = (await self.runner(argv)).returncode == 0
        except (TimeoutError, DockerTimeout):
            # The call went out and did not answer: what it did is unknown. The registry keeps its row, and the next
            # pass reads the container's real state from Docker.
            logger.warning("task %s: %s of container %s did not answer in time", task_id, action.value, view.name)
            out.unknown.append((action, view))
            return
        except (DockerUnavailable, OSError):
            logger.warning("task %s: could not %s container %s", task_id, action.value, view.name, exc_info=True)
            ok = False
        if not ok:
            out.failed.append((action, view))
            return
        done.append(view)
        await db_task_containers.register(task_id, view.id, ownership=Ownership.STRONG, state=to)

    async def _limit(self, task_id: str, view: ContainerView, views: Sequence[ContainerView], out: Outcome) -> None:
        """The cap seam: run once, right after a container's first registration. Looper never creates the container
        (the Worker's compose client does), so ``docker update --memory`` here is the only place a default cap can be
        applied. Every outcome is typed on the registry row."""
        try:
            cap, outcome = await resolve_cap(task_id, self.runner, views)
        except Exception:
            logger.warning("task %s: could not resolve the memory cap for container %s", task_id, view.name,
                           exc_info=True)
            cap, outcome = None, LimitOutcome.UNKNOWN_TOTAL
        if outcome is LimitOutcome.APPLIED and cap is not None:
            await self._update_memory(task_id, view, cap, out)
            return
        out.cap_warnings.append((view, outcome, {}))
        await db_task_containers.set_limit_outcome(task_id, view.id, outcome.value)

    async def _update_memory(self, task_id: str, view: ContainerView, cap: int, out: Outcome) -> None:
        # Never lower a limit under what the container already uses: on cgroup v2 that can OOM-kill the workload.
        # The read is read-only and goes through the daemon, so it works on Docker Desktop as well as native Linux.
        try:
            usage = await container_memory_usage(self.runner, view.id)
        except (DockerUnavailable, OSError, asyncio.TimeoutError):
            logger.warning("task %s: could not read container %s's current memory usage", task_id, view.name,
                           exc_info=True)
            usage = None
        if usage is None:
            await self._skip_for_usage(task_id, view, cap, None, LimitOutcome.UNKNOWN_USAGE, out)
            return
        if usage * 100 >= cap * USAGE_GUARD_PERCENT:
            await self._skip_for_usage(task_id, view, cap, usage, LimitOutcome.SKIPPED_OVER_USAGE, out)
            return
        # Pin --memory-swap to the same value: Docker otherwise defaults memory-swap to twice the memory limit, so
        # the container could keep allocating up to two caps through swap and the cap would not mean what it says.
        argv = ["update", "--memory", str(cap), "--memory-swap", str(cap), view.id]
        try:
            async with asyncio.timeout(call_deadline(argv)):
                ok = (await self.runner(argv)).returncode == 0
        except (TimeoutError, DockerTimeout):
            logger.warning("task %s: the memory cap update for container %s did not answer in time",
                           task_id, view.name)
            ok = False
        except (DockerUnavailable, OSError):
            logger.warning("task %s: could not update the memory cap of container %s", task_id, view.name,
                           exc_info=True)
            ok = False
        outcome = LimitOutcome.APPLIED if ok else LimitOutcome.FAILED
        if ok:
            out.capped.append((view, cap))
        else:
            out.cap_warnings.append((view, outcome, {}))
        await db_task_containers.set_limit_outcome(task_id, view.id, outcome.value)

    async def _skip_for_usage(self, task_id: str, view: ContainerView, cap: int, usage: int | None,
                              outcome: LimitOutcome, out: Outcome) -> None:
        """No ``docker update`` is made: the registry row and the task activity record why, with the numbers."""
        detail = {"cap_bytes": cap, "usage_bytes": usage}
        out.cap_warnings.append((view, outcome, detail))
        await db_task_containers.set_limit_outcome(task_id, view.id, outcome.value, detail=detail)


async def _paused_rows(task_id: str) -> list[dict]:
    return [r for r in await db_task_containers.list_for_task(task_id)
            if r["state"] in (State.PAUSED, State.PAUSING)]


async def _active_task_ids() -> list[str]:
    from ..db.connection import get_pool

    rows = await get_pool().fetch("SELECT id FROM tasks WHERE status = ANY($1::text[])",
                                  list(db_tasks.ACTIVE_STATUSES))
    return [row["id"] for row in rows]


async def _tasks_to_handle(event: Event) -> list[str]:
    """Every task a sweep covers: those with a registered container, and (when looking) those that run."""
    ids = set(await db_task_containers.task_ids())
    if event is Event.SEEN:
        ids = set(await _active_task_ids())
    return sorted(ids)


# --- the process-wide steward ----------------------------------------------------------------------------------

_steward: Steward | None = None


def install(steward: Steward | None) -> None:
    global _steward
    _steward = steward


def current() -> Steward | None:
    return _steward


def submit(event: Event, task_id: str | None, *, roots: Roots | None = None) -> bool:
    """Queue ``event`` for the steward and return at once; with no steward (not serving) nothing happens."""
    steward = _steward
    return steward.submit(event, task_id, roots=roots) if steward is not None else False


def on_task_ended(task_id: str, status: str) -> None:
    """A task stopped or ended: ``stopped`` pauses its containers, completed, failed or cancelled stops them."""
    submit(Event.STOP if status == "stopped" else Event.ENDED, task_id)


def on_task_restarted(task_id: str) -> None:
    submit(Event.RESTART, task_id)


async def capture_roots(task_id: str, runtime_root: Path | str | None) -> Roots:
    """A task's owned directories, read while its rows still exist (before a delete)."""
    worktree = await db_task_worktrees.get(task_id)
    row = await db_tasks.get_task(task_id)
    return roots_for(task_id, runtime_root, worktree_path=worktree["path"] if worktree else None,
                     work_dir=row["work_dir"] if row else None)


def on_task_deleted(task_id: str, roots: Roots) -> None:
    submit(Event.DELETED, task_id, roots=roots)


async def sweep() -> None:
    """At start: read every task's real state and carry the registry to it (a stop the last server never saw, a
    task deleted meanwhile, grace periods that ran on)."""
    submit(Event.TICK, None)


def advance() -> None:
    """Hourly: the same read, so grace periods that ran out take effect."""
    submit(Event.TICK, None)
