"""Containers a stopped task clearly owns: paused when the task stops, unpaused when it restarts.

A Worker's ``docker compose run`` client dies with the task, but the container it started lives in Docker's own
machine, outside the agent's process tree, and keeps using CPU. Behind an operator-only switch (default off) a stop
pauses the containers the task strongly owns, remembers which, and a restart unpauses exactly those.

Ownership comes only from what Docker records about a container (its compose working directory and its one-off
flag), never from a label an agent could set:

* ``STRONG``: a one-off compose container whose working directory is the task's own worktree or inside it. Paused.
* ``WEAK``: anything else that sits in the task's worktree or work directory (a long-lived stack, or any container
  of a task that has no worktree). Listed to the operator in the task's activity, never touched.
* ``NONE``: everything else.

Docker itself is reached through an injectable ``Runner`` so tests never touch a real daemon. When the daemon cannot
be read the result is ``UNAVAILABLE``, never a guess.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum

from .. import child_env
from ..db import activity as db_activity
from ..db import system_settings

logger = logging.getLogger(__name__)

ENABLED_KEY = "task_containers.guard.enabled"
PAUSED_KEY_PREFIX = "task_containers.paused."
DOCKER_TIMEOUT_SEC = 15.0
_ONEOFF_LABEL = "com.docker.compose.oneoff"
_WORKING_DIR_LABEL = "com.docker.compose.project.working_dir"
_PROJECT_LABEL = "com.docker.compose.project"
_SEP = "\t"
_LIST_FORMAT = _SEP.join(("{{.ID}}", "{{.Names}}", "{{.State}}", f'{{{{.Label "{_PROJECT_LABEL}"}}}}',
                          f'{{{{.Label "{_WORKING_DIR_LABEL}"}}}}', f'{{{{.Label "{_ONEOFF_LABEL}"}}}}'))


class Ownership(StrEnum):
    STRONG = "strong"
    WEAK = "weak"
    NONE = "none"


class PauseOutcome(StrEnum):
    PAUSED = "paused"
    SKIPPED_WEAK = "skipped_weak"  # listed to the operator, not touched
    UNAVAILABLE = "unavailable"  # Docker could not be read: nothing was done
    FAILED = "failed"  # Docker refused this container's pause


class DockerUnavailable(Exception):
    """The Docker daemon could not be read (no client, no daemon, a timeout or a failing listing)."""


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
class Report:
    outcome: PauseOutcome
    paused: tuple[ContainerView, ...] = ()
    weak: tuple[ContainerView, ...] = ()
    failed: tuple[ContainerView, ...] = field(default=())


async def docker_runner(argv: Sequence[str]) -> RunResult:
    """Run the Docker client with ``argv``; an unusable client, or one that does not answer in time, is unavailable."""
    try:
        process = await asyncio.create_subprocess_exec(
            "docker", *argv, env=child_env.backup(), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    except OSError as exc:
        raise DockerUnavailable(str(exc)) from None
    try:
        async with asyncio.timeout(DOCKER_TIMEOUT_SEC):
            stdout, _ = await process.communicate()
    except TimeoutError:
        process.kill()
        await process.wait()
        raise DockerUnavailable("the docker client did not answer in time") from None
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


def _real(path: str) -> str:
    return os.path.normpath(os.path.realpath(path)) if path else ""


def _inside(path: str, root: str) -> bool:
    """``path`` is ``root`` or below it, compared by whole path components (``task-1`` is not in ``task-12``)."""
    if not path or not root or root == os.sep:
        return False
    return path == root or path.startswith(root + os.sep)


def owner_of(view: ContainerView, *, worktree_path: str | None, work_dir: str | None) -> Ownership:
    directory = _real(view.working_dir)
    worktree = _real(worktree_path or "")
    if worktree and _inside(directory, worktree) and view.oneoff:
        return Ownership.STRONG
    if _inside(directory, worktree) or _inside(directory, _real(work_dir or "")):
        return Ownership.WEAK
    return Ownership.NONE


def _paused_key(task_id: str) -> str:
    return PAUSED_KEY_PREFIX + task_id


async def _remembered(task_id: str) -> set[str]:
    stored = (await system_settings.get_settings([_paused_key(task_id)])).get(_paused_key(task_id))
    if not stored:
        return set()
    try:
        return {str(i) for i in json.loads(stored)}
    except (ValueError, TypeError):
        return set()


async def pause_task_containers(task_id: str, *, worktree_path: str | None, work_dir: str | None,
                                runner: Runner) -> Report:
    """Pause the task's strongly owned running containers and remember them; list the weakly owned ones."""
    try:
        containers = await list_containers(runner)
    except DockerUnavailable:
        logger.warning("task %s: docker is unreadable; no container was paused", task_id, exc_info=True)
        return Report(PauseOutcome.UNAVAILABLE)
    paused, weak, failed = [], [], []
    for view in containers:
        ownership = owner_of(view, worktree_path=worktree_path, work_dir=work_dir)
        if ownership is Ownership.WEAK:
            weak.append(view)
        elif ownership is Ownership.STRONG and view.state == "running":
            try:
                result = await runner(["pause", view.id])
            except (DockerUnavailable, OSError, asyncio.TimeoutError):
                failed.append(view)
                continue
            (paused if result.returncode == 0 else failed).append(view)
    if paused:
        # Merge with what an earlier stop paused and a restart could not release: those ids must not be forgotten.
        ids = sorted(await _remembered(task_id) | {v.id for v in paused})
        await system_settings.put_settings({_paused_key(task_id): json.dumps(ids)})
    if failed:
        outcome = PauseOutcome.FAILED
    elif paused:
        outcome = PauseOutcome.PAUSED
    else:
        outcome = PauseOutcome.SKIPPED_WEAK
    return Report(outcome, tuple(paused), tuple(weak), tuple(failed))


@dataclass(frozen=True)
class Unpaused:
    resumed: tuple[ContainerView, ...] = ()
    failed: tuple[ContainerView, ...] = ()  # still paused; their ids stay in the record


async def unpause_task_containers(task_id: str, *, runner: Runner) -> Unpaused:
    """Unpause exactly the containers a stop of this task paused, those still there and still paused.

    An id leaves the record only when it was resumed, is gone, or is no longer paused; one whose unpause failed
    stays so the next restart tries again."""
    remembered = await _remembered(task_id)
    if not remembered:
        return Unpaused()
    try:
        containers = await list_containers(runner)
    except DockerUnavailable:
        logger.warning("task %s: docker is unreadable; its paused containers stay paused", task_id, exc_info=True)
        return Unpaused()  # the record stays, the next restart tries again
    resumed, failed = [], []
    for view in containers:
        if view.id in remembered and view.state == "paused":
            try:
                ok = (await runner(["unpause", view.id])).returncode == 0
            except (DockerUnavailable, OSError, asyncio.TimeoutError):
                logger.warning("task %s: could not unpause container %s", task_id, view.name, exc_info=True)
                ok = False
            (resumed if ok else failed).append(view)
    keep = sorted(v.id for v in failed)
    await system_settings.put_settings({_paused_key(task_id): json.dumps(keep) if keep else None})
    return Unpaused(tuple(resumed), tuple(failed))


async def enabled(*, pool=None) -> bool:
    """The operator's switch; off when unset or unreadable."""
    try:
        stored = await system_settings.get_settings([ENABLED_KEY], pool=pool)
    except Exception:
        logger.warning("Could not read the task container switch; it is off", exc_info=True)
        return False
    return stored.get(ENABLED_KEY) == "true"


def checked(values: Mapping[str, object]) -> dict[str, str | None]:
    if set(values) != {"enabled"}:
        raise ValueError("provide enabled; unknown task container setting")
    value = values["enabled"]
    if value is not None and type(value) is not bool:
        raise ValueError("enabled must be true, false or null")
    return {ENABLED_KEY: None if value is None else str(value).lower()}


async def update(values: Mapping[str, object], *, pool=None) -> bool:
    await system_settings.put_settings(checked(values), pool=pool)
    return await enabled(pool=pool)


def _names(views: Sequence[ContainerView]) -> str:
    return ", ".join(sorted(v.name for v in views))


async def _note(task_id: str, summary: str, views: Sequence[ContainerView]) -> None:
    await db_activity.insert_activity(
        task_id=task_id, worker="looper", kind="containers", category=db_activity.ActivityCategory.PROGRESS,
        summary=summary[:500], metadata={"containers": [v.id for v in views]})


async def on_stop(task_id: str, *, worktree_path: str | None, work_dir: str | None,
                  runner: Runner | None = None) -> Report | None:
    """A task stopped: with the switch off nothing happens, not even a Docker call."""
    if not await enabled():
        return None
    report = await pause_task_containers(task_id, worktree_path=worktree_path, work_dir=work_dir,
                                         runner=runner or docker_runner)
    if report.outcome is PauseOutcome.UNAVAILABLE:
        await _note(task_id, "Docker could not be read when this task stopped; no container was paused.", ())
    if report.paused:
        await _note(task_id, f"Paused {len(report.paused)} container(s) left by this task: "
                             f"{_names(report.paused)}. They resume when the task restarts.", report.paused)
    if report.failed:
        await _note(task_id, f"Could not pause {len(report.failed)} container(s) of this task: "
                             f"{_names(report.failed)}.", report.failed)
    if report.weak:
        await _note(task_id, f"{len(report.weak)} container(s) near this task's directory were left running "
                             f"because they may not be the task's: {_names(report.weak)}. The operator decides.",
                    report.weak)
    return report


async def on_restart(task_id: str, *, runner: Runner | None = None) -> tuple[ContainerView, ...]:
    """A task restarted: unpause what its stop paused. A switch turned off since still releases them."""
    result = await unpause_task_containers(task_id, runner=runner or docker_runner)
    if result.resumed:
        await _note(task_id, f"Resumed {len(result.resumed)} paused container(s): {_names(result.resumed)}.",
                    result.resumed)
    if result.failed:
        await _note(task_id, f"Could not resume {len(result.failed)} paused container(s) of this task: "
                             f"{_names(result.failed)}. They stay paused and the next restart tries again.",
                    result.failed)
    return result.resumed
