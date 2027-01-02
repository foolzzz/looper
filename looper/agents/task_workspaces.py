"""Task workspaces: a task runs in a git worktree of the directory the user named, on a branch of its own.

The design is the task workspaces RFC (``docs/architecture/rfcs/task-workspaces-v0``):

- a task names a workspace (``tasks.workspace_dir``, else its project's
  directory) and runs in it in place or in a worktree of it
  (``tasks.workspace_mode``, chosen at creation by ``resolve_mode``);
- before its Planner starts, the TaskRouter calls ``prepare``: a worktree
  task gets ``<runtime_root>/task-worktrees/<task_id>`` on branch
  ``looper/<task_id>/task`` from its base (``tasks.workspace_base``, else the
  workspace's commit), with the project's ``workspace_links``, and its
  ``work_dir`` becomes the workspace's place in it; a later start uses the
  same worktree, made again from its branch when the directory was lost; a
  workspace outside git runs in place;
- ``finish`` commits what the task left uncommitted on its branch (as Looper,
  never the links) and removes the worktree when the task completes or is
  deleted; the branch stays in the user's repository and is never merged. A
  failed, stopped or cancelled task keeps its worktree;
- ``check`` says, before a task is created, what its workspace is and warns
  (never refuses): outside git, uncommitted changes left out, other tasks on
  the same repository, a large checkout.

Every git command goes through ``step_workspaces``' runner: no hooks, no
prompts, a time limit, Looper's identity for its commits.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from enum import Enum
from pathlib import Path
from time import monotonic
from typing import Any

from . import git_jail, git_safe, workspace_hooks
from ..db.tasks import TaskFilter
from . import step_workspaces as ws
from .operator_notes import notes_key, notes_view
from .project_execution import TaskWorkspaces

logger = logging.getLogger(__name__)

TASK_WORKTREES_DIR = "task-worktrees"
FILES_SHOWN = 10
CHECKOUT_WORKERS = 4
TRASH_PREFIX = ".looper-trash-"
PREPARED_DIR_NAME = ".looper-prepared"
COW_TEMPLATE_DIR_NAME = ".looper-templates"
_INTERNAL_DIR_PREFIXES = (TRASH_PREFIX, PREPARED_DIR_NAME, COW_TEMPLATE_DIR_NAME)


class TaskWorkspaceError(Exception):
    """A task's worktree cannot be made or used; the message says why."""


class BranchUnavailable(Exception):
    """A removed worktree's branch cannot be checked out. ``reason`` is ``branch_gone`` or ``branch_checked_out``."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class WarningKind(str, Enum):
    NOT_GIT = "not_git"  # a worktree (asked for, or the default) cannot be made: the workspace is not in git
    UNCOMMITTED = "uncommitted"  # the workspace has changes its worktree will not have
    SHARED = "shared"  # other tasks in progress work on the same repository
    LARGE_CHECKOUT = "large_checkout"  # each worktree checks out this much


class WorktreeState(str, Enum):
    ACTIVE = "active"
    REMOVED = "removed"  # its directory is gone; its branch stays


class ReopenMode(str, Enum):
    WRITE = "write"          # the task Manager may write here
    READ_ONLY = "read_only"  # only reading: the work cannot be brought back


@dataclass(frozen=True)
class Reopened:
    mode: ReopenMode
    work_dir: str
    reason: str | None = None  # "branch_gone", "branch_checked_out", "workspace_missing"


def task_branch(task_id: str) -> str:
    """The task's branch: not ``looper/<task_id>``, which git could not have beside its steps' branches
    ``looper/<task_id>/<key>-<n>``."""
    return f"looper/{task_id}/task"


@dataclass(frozen=True)
class TaskWorktree:
    task_id: str
    repo_dir: str  # the workspace's repository's top level
    subdir: str  # the workspace relative to repo_dir, '' at its top level
    path: str  # the worktree's top level
    branch: str
    base_commit: str
    links: tuple[str, ...] = ()  # relative to the workspace
    state: WorktreeState = WorktreeState.ACTIVE
    result_commit: str | None = None  # the branch's tip when the worktree was removed
    removed_at: datetime | None = None

    @property
    def work_dir(self) -> str:
        """Where the task runs: the workspace's place in the worktree."""
        return str(Path(self.path) / self.subdir) if self.subdir else self.path

    @property
    def workspace(self) -> str:
        return str(Path(self.repo_dir) / self.subdir) if self.subdir else self.repo_dir

    def row(self) -> dict[str, Any]:
        return {"task_id": self.task_id, "repo_dir": self.repo_dir, "subdir": self.subdir, "path": self.path,
                "branch": self.branch, "base_commit": self.base_commit, "links": list(self.links),
                "state": self.state.value, "result_commit": self.result_commit, "removed_at": self.removed_at}

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> TaskWorktree:
        return cls(task_id=str(row["task_id"]), repo_dir=str(row["repo_dir"]), subdir=str(row.get("subdir") or ""),
                   path=str(row["path"]), branch=str(row["branch"]), base_commit=str(row["base_commit"]),
                   links=tuple(row.get("links") or ()), state=WorktreeState(row["state"]),
                   result_commit=row.get("result_commit"), removed_at=row.get("removed_at"))

    def view(self) -> dict[str, Any]:
        """As the task page shows it, with the commands that take the work over (run in the workspace)."""
        return {"branch": self.branch, "base_commit": self.base_commit, "path": self.path,
                "repository": self.repo_dir, "links": list(self.links), "state": self.state.value,
                "result_commit": self.result_commit, "removed_at": self.removed_at,
                "commands": branch_commands(self)}


def branch_commands(worktree: TaskWorktree) -> list[dict[str, str]]:
    """What the user runs in the workspace to see, take or drop the task's work; Looper never merges it."""
    q = shlex.quote
    branch, base = q(worktree.branch), worktree.base_commit
    commands = [
        {"what": "See the task's commits", "command": f"git log --oneline {base}..{branch}"},
        {"what": "See its changes", "command": f"git diff {base}...{branch}"},
        {"what": "Merge it into the branch you have checked out", "command": f"git merge {branch}"},
    ]
    if worktree.state is WorktreeState.REMOVED:
        commands.append({"what": "Delete the branch, once merged or to drop the work",
                         "command": f"git branch -D {branch}"})
    return commands


def notice_line(worktree: TaskWorktree) -> str:
    """The line a completed task's notice adds (飞书、Telegram): where its work is, and that the user merges it."""
    return (f"结果在分支 {worktree.branch}（{worktree.workspace} 所在的仓库），确认后自己合并："
            f"git merge {worktree.branch}")


def same_directory(a: str, b: str) -> bool:
    return bool(a) and bool(b) and os.path.realpath(a) == os.path.realpath(b)


def resolve_mode(*, requested: str | None, named: str, project_dir: str,
                 project_mode: TaskWorkspaces) -> TaskWorkspaces:
    """How a new task runs (the RFC's W1): as asked; in a worktree when it names a workspace other than its
    project's directory; else as its project says. Raises ``ValueError`` for a mode that is not one."""
    if requested:
        try:
            return TaskWorkspaces(requested)
        except ValueError:
            choices = ", ".join(mode.value for mode in TaskWorkspaces)
            raise ValueError(f"workspace_mode must be one of {choices}") from None
    if named and not same_directory(named, project_dir):
        return TaskWorkspaces.WORKTREE
    return project_mode


# --- The workspace's repository ---


@dataclass(frozen=True)
class _Repository:
    toplevel: str
    subdir: str
    head: str
    branch: str  # refs/heads/<name>, '' on a detached HEAD


async def _repository(workspace: str) -> _Repository | None:
    """The workspace's repository, None only outside a git work tree; inspection failures raise."""
    if not await asyncio.to_thread(Path(workspace).is_dir):
        return None  # nothing there is no repository; the task runs in place (not_git)
    try:
        try:
            where = await ws._git(workspace, "rev-parse", "--show-toplevel", "--show-prefix", check=False,
                                  env={"GIT_DISCOVERY_ACROSS_FILESYSTEM": "1"})
        except ws.GitError as exc:
            if exc.reason == "repository_refused:sandbox_denied" and await asyncio.to_thread(_outside_git, workspace):
                return None
            raise
        if where.returncode != 0:
            # Only complete discovery proves there is no parent repository; a mount-point stop does not. An invalid
            # explicit git directory ("not a git repository: ...") is still an error.
            if where.stderr.startswith((b"fatal: not a git repository (or any of the parent directories):",
                                        b"fatal: this operation must be run in a work tree")):
                return None
            raise ws.GitError("git repository inspection failed: "
                              f"{git_safe.GitFailure.of(('rev-parse',), where.returncode)}")
        lines = where.stdout.decode("utf-8", "surrogateescape").split("\n")
        toplevel, subdir = lines[0], (lines[1] if len(lines) > 1 else "").rstrip("/")
        head = await ws._git(toplevel, "rev-parse", "--verify", "-q", "HEAD^{commit}", check=False)
        if head.returncode != 0:
            raise ws.GitError("git HEAD inspection failed: the repository has no readable commit "
                              f"({git_safe.GitFailure.of(('rev-parse',), head.returncode)})")
        branch = await ws._git(toplevel, "symbolic-ref", "-q", "HEAD", check=False)
        if branch.returncode != 0 and not (branch.returncode == 1 and not branch.stdout and not branch.stderr):
            # symbolic-ref -q exits 1 without output for a detached HEAD.
            raise ws.GitError("git branch inspection failed: "
                              f"{git_safe.GitFailure.of(('symbolic-ref',), branch.returncode)}")
    except (ws.GitError, OSError, asyncio.TimeoutError) as exc:
        raise TaskWorkspaceError(f"cannot inspect the workspace {workspace}: {exc}") from None
    return _Repository(toplevel, subdir, head.text, branch.text if branch.returncode == 0 else "")


def _outside_git(workspace: str) -> bool:
    """Whether ``workspace`` is a directory in Looper's own locations with no ``.git`` in it or around it: the jail
    keeps git from looking there, and there is no repository whose directories it could be let read."""
    here = Path(os.path.realpath(workspace))
    return (git_jail.in_looper_location(str(here))
            and not any(os.path.lexists(place / ".git") for place in (here, *here.parents)))


# What a task base may be. The error names these; anything else is refused and is not passed to git.
_BASE_ACCEPTED = (
    "Accepted: a branch name, refs/heads/<name>, a tag name, refs/tags/<name>, HEAD, "
    "or a hex commit id that names one object (a full id is 40 hex digits in a SHA-1 "
    "repository and 64 in a SHA-256 repository)"
)


def _base_refused(base: str, toplevel: str) -> str:
    return f"the base {base!r} is not a branch, tag or commit of {toplevel}. {_BASE_ACCEPTED}"


def _base_unchecked(base: str, toplevel: str, *, format_read: bool = False) -> str:
    reason = ("git did not finish checking that name" if format_read
              else "the repository's object format could not be read")
    return (f"could not check whether the base {base!r} is a branch, tag or commit of {toplevel}: {reason}")


async def _base_commit(repo: _Repository, base: str) -> str:
    """The commit ``base`` names: a full object id, ``HEAD``, or the object id of a branch or tag.

    A short name is never passed to git. Git would read a file of that name in the git directory before the
    branch, so the revision is the unambiguous form (``HEAD`` is the branch it names, or the detached commit;
    a branch or tag is the object id ``show-ref --verify`` prints) and ``--end-of-options`` comes before it.
    Raises ``TaskWorkspaceError`` when ``base`` is not one of those. A different error, starting with
    "could not check", is raised when the object format could not be read, and when a git call that names
    the revision times out after it was read, including the final ``rev-parse`` of the resolved name and the
    repository check that runs before that command: git did not say the name is absent. Only the format-unread
    case says the object format could not be read. Any other ``GitError`` from that rev-parse, including a
    repository this helper refuses, is re-raised with its reason unchanged.
    """
    if not base:
        return repo.head
    try:
        revision = await asyncio.to_thread(git_safe.unambiguous_revision, repo.toplevel, base)
    except git_safe.ObjectFormatUnread as exc:
        raise TaskWorkspaceError(
            _base_unchecked(base, repo.toplevel, format_read=exc.format_read)) from None
    if revision is None:
        raise TaskWorkspaceError(_base_refused(base, repo.toplevel))
    try:
        run = await ws._git(repo.toplevel, "rev-parse", "--verify", "-q", "--end-of-options",
                            f"{revision}^{{commit}}", check=False)
    except ws.GitError as exc:
        if str(exc).startswith("git rev-parse timed out"):
            raise TaskWorkspaceError(_base_unchecked(base, repo.toplevel, format_read=True)) from None
        raise
    if run.returncode != 0:
        raise TaskWorkspaceError(_base_refused(base, repo.toplevel))
    return run.text


def _files(paths: Sequence[str]) -> str:
    shown = ", ".join(paths[:FILES_SHOWN])
    return shown + (f" (+{len(paths) - FILES_SHOWN} more)" if len(paths) > FILES_SHOWN else "")


FOREIGN_TASK = "another task is running in this directory"


async def _shared(workspace: str, besides: str | None, visible_to: str | None = None,
                  *, task_filter: TaskFilter | None = None, pool: Any = None) -> list[dict[str, Any]]:
    """The tasks in progress whose workspace is on the same repository (its main checkout) as ``workspace``. With
    ``visible_to`` or ``task_filter``, an out-of-scope task is anonymous: no id, name or status,
    and ``foreign`` is true."""
    from ..db import tasks as db_tasks

    key = await asyncio.to_thread(notes_key, workspace)
    shared = []
    for task in await db_tasks.active_workspaces(besides=besides, **({"pool": pool} if pool is not None else {})):
        if task["workspace"] and await asyncio.to_thread(notes_key, task["workspace"]) == key:
            mode = task.get("workspace_mode") or TaskWorkspaces.IN_PLACE.value
            if ((visible_to is not None and task.get("manager_id") != visible_to)
                    or (task_filter is not None and not task_filter.admits(task))):
                shared.append({"task_id": None, "name": FOREIGN_TASK, "status": None, "mode": mode, "foreign": True})
            else:
                shared.append({"task_id": task["id"], "name": task["name"], "status": task["status"], "mode": mode})
    return shared


def shared_names(shared: Sequence[Mapping[str, Any]]) -> str:
    """The shared tasks as a warning names them: the first 5 in scope, then an anonymous conflict count."""
    own = [task for task in shared if not task.get("foreign")]
    foreign = len(shared) - len(own)
    names = ", ".join(f"{task['name']} ({task['status']})" for task in own[:5])
    if foreign:
        names += (", " if names else "") + f"{foreign} other task(s) running in this directory"
    return names


def overwrites(mode: TaskWorkspaces | str, shared: Sequence[Mapping[str, Any]]) -> bool:
    """Whether a task running as ``mode`` works in the same files as one of the ``shared`` tasks: both in place."""
    return TaskWorkspaces(mode) is TaskWorkspaces.IN_PLACE and any(
        task.get("mode") == TaskWorkspaces.IN_PLACE.value for task in shared)


@git_safe.attributed
async def check(workspace: str, *, mode: TaskWorkspaces, base: str = "", besides: str | None = None,
                asked: bool = True, visible_to: str | None = None, task_filter: TaskFilter | None = None,
                pool: Any = None) -> dict[str, Any]:
    """What a task in ``workspace`` would run in, and the warnings (the RFC's W5); outside git a worktree task runs
    in place, said only when the worktree was ``asked`` for (not when it is just the project's default). Raises
    ``TaskWorkspaceError`` for a base the repository does not have."""
    repo = await _repository(workspace)
    warnings: list[dict[str, Any]] = []
    effective = mode
    git: dict[str, Any] | None = None
    if repo is None:
        if mode is TaskWorkspaces.WORKTREE:
            effective = TaskWorkspaces.IN_PLACE
            # Also when the worktree is only the project's default: the user did not ask for it, so the wording is softer.
            text = ("The workspace is not in a git repository with a commit: the task runs in place, in the "
                    "directory itself." if asked else
                    "This project runs tasks in a worktree by default, but the workspace is not in a git repository "
                    "with a commit, so the task runs in place, in the directory itself.")
            warnings.append({"kind": WarningKind.NOT_GIT.value, "text": text})
    else:
        git = {"repository": repo.toplevel, "branch": ws.short_branch(repo.branch) or None, "head": repo.head}
        if mode is TaskWorkspaces.WORKTREE:
            git["base_commit"] = await _base_commit(repo, base)
            try:
                pending = await ws._pending(repo.toplevel, repo.subdir or ".")
                size = await ws.checkout_size(repo.toplevel)
            except ws.GitError:  # a warning git cannot say is left out, not the check
                logger.warning("cannot read the state of %s", repo.toplevel, exc_info=True)
                pending, size = [], 0
            if pending:
                warnings.append({"kind": WarningKind.UNCOMMITTED.value, "files": pending[:50],
                                 "text": f"{len(pending)} uncommitted change(s) in the workspace will not be in the "
                                         f"task's worktree: {_files(pending)}. Commit them first if the task "
                                         "needs them."})
            if size > ws.CHECKOUT_LIMIT_BYTES:
                warnings.append({"kind": WarningKind.LARGE_CHECKOUT.value, "bytes": size,
                                 "text": f"The checkout is {ws._size_text(size)}: the task's worktree is a copy of "
                                         "it."})
    shared = await _shared(workspace, besides, visible_to, task_filter=task_filter,
                           **({"pool": pool} if pool is not None else {}))
    if shared:
        names = shared_names(shared)
        if overwrites(effective, shared):
            text = (f"Also in progress on this repository: {names}. Tasks in place work in the same files and "
                    "may overwrite each other's changes.")
        else:
            text = (f"Also in progress on this repository: {names}. A task in a worktree works on a branch of its "
                    "own, so they do not get in each other's way; their work may conflict when you merge it.")
        warnings.append({"kind": WarningKind.SHARED.value, "tasks": shared, "text": text})
    return {"workspace": workspace, "mode": effective.value, "requested_mode": mode.value, "git": git,
            "warnings": warnings, "notes": await asyncio.to_thread(notes_view, workspace)}


# --- A task's worktree ---

Note = Callable[[str, str], Awaitable[None]]  # (kind, text) into the task's activity


def _worktree_path(runtime_root: Path, task_id: str) -> Path:
    git_jail.add_workspace_root(runtime_root)
    return runtime_root / TASK_WORKTREES_DIR / task_id


async def _save(worktree: TaskWorktree, *, pool: Any = None) -> None:
    from ..db import task_worktrees as db_task_worktrees

    await db_task_worktrees.save(worktree.row(), pool=pool)


def _link(worktree: TaskWorktree, relative: str) -> str:
    return ws.link_path(Path(worktree.workspace) / relative, Path(worktree.work_dir) / relative, Path(worktree.path),
                        missing="the workspace has none")


def _link_worktree_paths(worktree: TaskWorktree, links: Sequence[str]) -> tuple[list[str], list[str]]:
    linked: list[str] = []
    skipped: list[str] = []
    for relative in links:
        if problem := _link(worktree, relative):
            skipped.append(f"{relative}: {problem}")
        else:
            linked.append(relative)
    return linked, skipped


def _rmtree_if_exists(path: Path, *, ignore_errors: bool = True) -> None:
    if path.exists():
        shutil.rmtree(path, ignore_errors=ignore_errors)


def _remove_worktree_dir(path: Path, *, ignore_errors: bool = True) -> None:
    _rmtree_if_exists(path, ignore_errors=ignore_errors)
    ws._remove_empty(path.parent)


def _trash_rename_sync(path: Path) -> tuple[Path | None, bool]:
    """Atomically move ``path`` to a same-volume sibling ``.looper-trash-<uuid>`` (<1ms O(1)).

    Returns ``(trash_path, True)`` on success, ``(None, False)`` if ``path`` does not exist,
    or ``(path, False)`` if cross-device or permission errors prevent renaming.
    """
    if not os.path.lexists(path):
        return None, False
    trash = path.parent / f"{TRASH_PREFIX}{uuid.uuid4().hex[:12]}"
    try:
        os.rename(path, trash)
        return trash, True
    except OSError:
        return path, False


def _find_trash_dirs_sync(root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    found: list[Path] = []
    try:
        for entry in sorted(root.iterdir()):
            if entry.name.startswith(TRASH_PREFIX):
                found.append(entry)
    except OSError:
        return found
    return found


def _remove_trash_entry_sync(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        with contextlib.suppress(OSError):
            path.unlink()
    elif path.exists():
        shutil.rmtree(path, ignore_errors=True)
    ws._remove_empty(path.parent)


class WorktreeTrashReaper:
    """Bounded asynchronous background reaper for O(1) trash-renamed worktree directories."""

    def __init__(self, *, max_pending: int = 512) -> None:
        self._max_pending = max(1, max_pending)
        self._pending: deque[Path] = deque()
        self._worker_task: asyncio.Task[None] | None = None
        self._worker_loop: asyncio.AbstractEventLoop | None = None
        self._idle_event: asyncio.Event | None = None
        self._reaped_count = 0
        self._active = False

    @property
    def pending_count(self) -> int:
        return len(self._pending) + (1 if self._active else 0)

    @property
    def reaped_count(self) -> int:
        return self._reaped_count

    def _ensure_worker(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._worker_task is not None and not self._worker_task.done() and self._worker_loop is loop:
            return
        self._worker_loop = loop
        self._idle_event = asyncio.Event()
        if not self._pending and not self._active:
            self._idle_event.set()
        self._worker_task = loop.create_task(self._run(), name="worktree-trash-reaper")

    def enqueue(self, trash_path: Path) -> None:
        """Schedule ``trash_path`` for background removal without blocking the caller."""
        if len(self._pending) >= self._max_pending:
            logger.warning("worktree trash reaper queue at capacity (%d); dropping oldest reference", self._max_pending)
            self._pending.popleft()
        self._pending.append(trash_path)
        if self._idle_event is not None:
            self._idle_event.clear()
        self._ensure_worker()

    async def _run(self) -> None:
        try:
            while self._pending:
                target = self._pending.popleft()
                self._active = True
                try:
                    await asyncio.to_thread(_remove_trash_entry_sync, target)
                    self._reaped_count += 1
                except Exception:
                    logger.debug("worktree trash reaper failed to remove %s", target, exc_info=True)
                finally:
                    self._active = False
        except asyncio.CancelledError:
            return
        finally:
            if not self._pending and not self._active and self._idle_event is not None:
                self._idle_event.set()

    async def drain(self, *, timeout: float = 30.0) -> int:
        """Wait until all queued trash directories have been removed."""
        before = self._reaped_count
        if not self._pending and not self._active:
            return 0
        self._ensure_worker()
        task = self._worker_task
        if task is not None and not task.done():
            async with asyncio.timeout(timeout):
                await task
        return self._reaped_count - before

    async def sweep_dir(self, root: Path) -> int:
        """Find leftover ``.looper-trash-*`` directories under ``root`` and enqueue them for cleanup."""
        found = await asyncio.to_thread(_find_trash_dirs_sync, root)
        for item in found:
            self.enqueue(item)
        return len(found)


_TRASH_REAPER = WorktreeTrashReaper()


def get_trash_reaper() -> WorktreeTrashReaper:
    return _TRASH_REAPER


def _is_safe_worktree_removal_target_sync(repo_dir: str, path: Path) -> bool:
    """Refuse to rename or delete filesystem roots, ``repo_dir`` itself, or any ancestor of ``repo_dir``."""
    if path.name in ("", ".", ".."):
        return False
    try:
        resolved = path.resolve()
    except OSError:
        return False
    if resolved == resolved.parent:
        return False
    if repo_dir:
        try:
            repo_resolved = Path(repo_dir).resolve()
        except OSError:
            return False
        if resolved == repo_resolved or resolved in repo_resolved.parents:
            return False
    return True


async def _fast_remove_worktree(repo_dir: str, path: Path, *, repo_exists: bool) -> None:
    """Remove ``path`` off the hot path via O(1) same-volume trash rename + fast worktree forget.

    Moves ``path`` aside in <1ms before forgetting git's worktree metadata so neither ``git worktree remove``
    nor ``shutil.rmtree`` blocks the caller or any enclosing DB transaction. Falls back to threaded ``rmtree``
    only if atomic rename fails (e.g. cross-device).
    """
    if not await asyncio.to_thread(_is_safe_worktree_removal_target_sync, repo_dir, path):
        logger.warning("refusing to remove unsafe worktree path %s for repo %s", path, repo_dir)
        return
    trash_path, renamed = await asyncio.to_thread(_trash_rename_sync, path)
    if repo_exists:
        await ws.forget_worktree(repo_dir, path)
    if renamed and trash_path is not None:
        _TRASH_REAPER.enqueue(trash_path)
    elif trash_path is not None:
        await asyncio.to_thread(_remove_worktree_dir, path, ignore_errors=True)


# --- 3-layer worktree creation acceleration ---


_APFS_CLONE_SUPPORT: dict[int, bool] = {}


def _supports_apfs_clone_sync(directory: Path) -> bool:
    """Return True if ``directory`` is on macOS APFS supporting ``/bin/cp -c`` CoW clones."""
    if sys.platform != "darwin":
        return False
    if not Path("/bin/cp").is_file():
        return False
    try:
        directory.mkdir(parents=True, exist_ok=True)
        dev = os.stat(directory).st_dev
    except OSError:
        return False
    cached = _APFS_CLONE_SUPPORT.get(dev)
    if cached is not None:
        return cached
    supported = False
    probe_dir: Path | None = None
    try:
        probe_dir = Path(tempfile.mkdtemp(prefix=".looper-apfs-probe-", dir=directory))
        src = probe_dir / "src"
        dst = probe_dir / "dst"
        src.write_bytes(b"looper-cow-probe")
        res = subprocess.run(
            ["/bin/cp", "-c", str(src), str(dst)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
        supported = res.returncode == 0 and dst.is_file()
    except (OSError, subprocess.SubprocessError):
        supported = False
    finally:
        if probe_dir is not None:
            shutil.rmtree(probe_dir, ignore_errors=True)
    _APFS_CLONE_SUPPORT[dev] = supported
    return supported


def _same_device_sync(a: Path, b: Path) -> bool:
    try:
        return os.stat(a).st_dev == os.stat(b).st_dev
    except OSError:
        return False


def _template_dir_sync(runtime_root: Path, repo_dir: str, commit: str) -> Path:
    repo_hash = hashlib.sha256(os.path.realpath(repo_dir).encode("utf-8", "surrogateescape")).hexdigest()[:16]
    return runtime_root / TASK_WORKTREES_DIR / COW_TEMPLATE_DIR_NAME / f"{repo_hash}-{commit[:16]}"


def _list_non_git_entries_sync(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    return [entry for entry in sorted(directory.iterdir()) if entry.name != ".git"]


def _prepare_template_staging_sync(templates_root: Path, template_dir: Path) -> tuple[Path | None, list[Path]]:
    """Create a staging directory beside ``template_dir`` and return stale sibling templates for the same repo."""
    templates_root.mkdir(parents=True, exist_ok=True)
    if template_dir.is_dir():
        return None, []
    staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=templates_root))
    repo_prefix = template_dir.name.split("-", 1)[0] + "-"
    stale = [
        item for item in templates_root.iterdir()
        if item.is_dir() and item.name.startswith(repo_prefix) and item.name != template_dir.name
    ]
    return staging, stale


def _finalize_template_sync(staging: Path, template_dir: Path) -> bool:
    try:
        os.rename(staging, template_dir)
        return True
    except OSError:
        shutil.rmtree(staging, ignore_errors=True)
        return template_dir.is_dir()


async def _clone_tree_cow(src_dir: Path, dst_dir: Path) -> bool:
    """Copy all non-.git entries from ``src_dir`` into ``dst_dir`` via macOS ``/bin/cp -cRP``."""
    entries = await asyncio.to_thread(_list_non_git_entries_sync, src_dir)
    if not entries:
        return True
    try:
        proc = await asyncio.create_subprocess_exec(
            "/bin/cp",
            "-cRP",
            *[str(entry) for entry in entries],
            str(dst_dir),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        async with asyncio.timeout(30.0):
            rc = await proc.wait()
        return rc == 0
    except (OSError, TimeoutError):
        return False


async def _populate_cow_template(src_worktree: Path, runtime_root: Path, repo_dir: str, commit: str) -> bool:
    """Cache a clean CoW template copy of ``src_worktree`` for future APFS worktrees at ``commit``."""
    if sys.platform != "darwin" or not commit:
        return False
    template_dir = await asyncio.to_thread(_template_dir_sync, runtime_root, repo_dir, commit)
    templates_root = template_dir.parent
    if not await asyncio.to_thread(_supports_apfs_clone_sync, templates_root):
        return False
    if not await asyncio.to_thread(_same_device_sync, src_worktree, templates_root):
        return False
    staging, stale = await asyncio.to_thread(_prepare_template_staging_sync, templates_root, template_dir)
    if staging is None:
        return True
    ok = await _clone_tree_cow(src_worktree, staging)
    if not ok:
        await asyncio.to_thread(_rmtree_if_exists, staging, ignore_errors=True)
        return False
    finalized = await asyncio.to_thread(_finalize_template_sync, staging, template_dir)
    for old_tpl in stale:
        trash, renamed = await asyncio.to_thread(_trash_rename_sync, old_tpl)
        if renamed and trash is not None:
            _TRASH_REAPER.enqueue(trash)
    return finalized


async def _try_apfs_cow_worktree(
    repo_dir: str,
    path: Path,
    branch: str,
    base: str,
    *,
    create_branch: bool,
    runtime_root: Path,
) -> bool:
    """Create a worktree at ``path`` using ``--no-checkout`` + macOS APFS CoW template clone + index refresh.

    Returns True on success, or False (after cleaning up any partial state) to fall back to cold checkout.
    """
    if sys.platform != "darwin" or not base:
        return False
    template_dir = await asyncio.to_thread(_template_dir_sync, runtime_root, repo_dir, base)
    if not await asyncio.to_thread(template_dir.is_dir):
        return False
    if not await asyncio.to_thread(_same_device_sync, template_dir, path.parent):
        return False
    if not await asyncio.to_thread(_supports_apfs_clone_sync, path.parent):
        return False
    try:
        if create_branch:
            await ws._git(repo_dir, "worktree", "add", "--no-checkout", "-q", "-b", branch, str(path), base)
        else:
            await ws._git(repo_dir, "worktree", "add", "--no-checkout", "-q", str(path), branch)
        if not await _clone_tree_cow(template_dir, path):
            raise OSError("APFS CoW clone failed")
        await ws._git(path, "reset", "--mixed", "-q", "HEAD")
        return True
    except (ws.GitError, OSError, TimeoutError):
        await _fast_remove_worktree(repo_dir, path, repo_exists=True)
        if create_branch:
            await ws._git(repo_dir, "branch", "-D", branch, check=False)
        return False


@dataclass
class _PreparedWorktree:
    path: Path
    repo_dir: str
    commit: str
    created_at: float


class WorktreePreparationPool:
    """Optional lightweight per-repo background pool of clean detached worktrees.

    Holds up to ``max_prepared`` (default 2) detached checkouts per ``(repo, runtime_root)``,
    evicts idle entries past ``idle_timeout_sec``, and cleans up safely on ``shutdown()``.
    """

    def __init__(
        self,
        *,
        max_prepared: int = 2,
        idle_timeout_sec: float = 300.0,
        auto_refill: bool = False,
    ) -> None:
        self._max_prepared = max(1, max_prepared)
        self._idle_timeout_sec = idle_timeout_sec
        self._auto_refill = auto_refill
        self._entries: dict[tuple[str, str], deque[_PreparedWorktree]] = {}
        self._refill_tasks: dict[tuple[str, str], asyncio.Task[None]] = {}
        self._reaper_task: asyncio.Task[None] | None = None
        self._reaper_loop: asyncio.AbstractEventLoop | None = None
        self._claimed_count = 0

    @property
    def max_prepared(self) -> int:
        return self._max_prepared

    @property
    def claimed_count(self) -> int:
        return self._claimed_count

    @property
    def auto_refill(self) -> bool:
        return self._auto_refill

    def set_auto_refill(self, enabled: bool) -> None:
        self._auto_refill = enabled

    def _arm_reaper(self) -> None:
        if self._idle_timeout_sec <= 0:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._reaper_task is not None and not self._reaper_task.done() and self._reaper_loop is loop:
            return
        self._reaper_loop = loop
        self._reaper_task = loop.create_task(self._reaper_run(), name="worktree-prep-pool-reaper")

    async def _reaper_run(self) -> None:
        try:
            while True:
                interval = max(0.05, min(self._idle_timeout_sec / 2.0, 30.0))
                await asyncio.sleep(interval)
                await self.evict_idle()
                if not any(self._entries.values()):
                    return
        except asyncio.CancelledError:
            return

    async def _key(self, repo_dir: str, runtime_root: Path) -> tuple[str, str]:
        return (
            await asyncio.to_thread(os.path.realpath, repo_dir),
            await asyncio.to_thread(os.path.realpath, str(runtime_root)),
        )

    async def _create_detached(self, repo_dir: str, commit: str, runtime_root: Path) -> _PreparedWorktree:
        git_jail.add_workspace_root(runtime_root)
        prep_root = runtime_root / TASK_WORKTREES_DIR / PREPARED_DIR_NAME
        await asyncio.to_thread(prep_root.mkdir, parents=True, exist_ok=True)
        prep_path = prep_root / f"prep-{uuid.uuid4().hex[:12]}"
        await ws._git(
            repo_dir,
            "-c",
            f"checkout.workers={CHECKOUT_WORKERS}",
            "worktree",
            "add",
            "--detach",
            "-q",
            str(prep_path),
            commit,
        )
        return _PreparedWorktree(path=prep_path, repo_dir=repo_dir, commit=commit, created_at=monotonic())

    async def warm(self, repo_dir: str, commit: str, runtime_root: Path, *, count: int = 1) -> int:
        """Pre-create up to ``count`` clean detached worktrees for ``(repo_dir, commit)``."""
        key = await self._key(repo_dir, runtime_root)
        bucket = self._entries.setdefault(key, deque())
        # Discard entries for older commits before warming the new HEAD.
        stale: list[_PreparedWorktree] = []
        matching: deque[_PreparedWorktree] = deque()
        while bucket:
            item = bucket.popleft()
            if item.commit == commit and await asyncio.to_thread((item.path / ".git").exists):
                matching.append(item)
            else:
                stale.append(item)
        self._entries[key] = matching
        for item in stale:
            await _fast_remove_worktree(item.repo_dir, item.path, repo_exists=True)

        target = min(max(0, count), self._max_prepared - len(matching))
        created = 0
        for _ in range(target):
            try:
                entry = await self._create_detached(repo_dir, commit, runtime_root)
            except (ws.GitError, OSError):
                logger.debug("worktree preparation failed for %s at %s", repo_dir, commit[:12], exc_info=True)
                break
            matching.append(entry)
            created += 1
        if matching:
            self._arm_reaper()
        return created

    def schedule_warm(self, repo_dir: str, commit: str, runtime_root: Path) -> None:
        """Trigger a deduplicated background warm-up up to ``max_prepared``."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task_key = (repo_dir, str(runtime_root))
        existing = self._refill_tasks.get(task_key)
        if existing is not None and not existing.done():
            return

        async def _run() -> None:
            try:
                await self.warm(repo_dir, commit, runtime_root, count=1)
            except Exception:
                logger.debug("background worktree warm failed for %s", repo_dir, exc_info=True)
            finally:
                self._refill_tasks.pop(task_key, None)

        self._refill_tasks[task_key] = loop.create_task(_run(), name="worktree-prep-warm")

    async def claim(
        self,
        repo_dir: str,
        commit: str,
        runtime_root: Path,
        dest_path: Path,
        branch: str,
    ) -> bool:
        """Claim a ready detached worktree matching ``commit``, move it to ``dest_path``, and attach ``branch``."""
        key = await self._key(repo_dir, runtime_root)
        bucket = self._entries.get(key)
        if not bucket:
            return False

        claimed: _PreparedWorktree | None = None
        stale: list[_PreparedWorktree] = []
        kept: deque[_PreparedWorktree] = deque()
        while bucket:
            item = bucket.popleft()
            if claimed is None and item.commit == commit and await asyncio.to_thread((item.path / ".git").exists):
                claimed = item
            elif item.commit != commit or not await asyncio.to_thread((item.path / ".git").exists):
                stale.append(item)
            else:
                kept.append(item)
        if kept:
            self._entries[key] = kept
        else:
            self._entries.pop(key, None)

        for item in stale:
            await _fast_remove_worktree(item.repo_dir, item.path, repo_exists=True)

        if claimed is None:
            return False

        try:
            await ws._git(repo_dir, "worktree", "move", str(claimed.path), str(dest_path))
            await ws._git(dest_path, "checkout", "-q", "-b", branch)
            self._claimed_count += 1
            if self._auto_refill:
                self.schedule_warm(repo_dir, commit, runtime_root)
            return True
        except (ws.GitError, OSError):
            await _fast_remove_worktree(repo_dir, claimed.path, repo_exists=True)
            await _fast_remove_worktree(repo_dir, dest_path, repo_exists=True)
            await ws._git(repo_dir, "branch", "-D", branch, check=False)
            return False

    async def evict_idle(self) -> int:
        """Remove prepared worktrees older than ``idle_timeout_sec``."""
        now = monotonic()
        evicted = 0
        for key, bucket in list(self._entries.items()):
            kept: deque[_PreparedWorktree] = deque()
            while bucket:
                item = bucket.popleft()
                if (now - item.created_at) >= self._idle_timeout_sec or not await asyncio.to_thread((item.path / ".git").exists):
                    await _fast_remove_worktree(item.repo_dir, item.path, repo_exists=True)
                    evicted += 1
                else:
                    kept.append(item)
            if kept:
                self._entries[key] = kept
            else:
                self._entries.pop(key, None)
        return evicted

    async def shutdown(self) -> int:
        """Cancel pending warm tasks and cleanly remove all prepared worktrees."""
        reaper = self._reaper_task
        self._reaper_task = None
        if reaper is not None and not reaper.done():
            reaper.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reaper
        refills = list(self._refill_tasks.values())
        self._refill_tasks.clear()
        for task in refills:
            if not task.done():
                task.cancel()
        if refills:
            await asyncio.gather(*refills, return_exceptions=True)

        removed = 0
        for bucket in list(self._entries.values()):
            while bucket:
                item = bucket.popleft()
                await _fast_remove_worktree(item.repo_dir, item.path, repo_exists=True)
                removed += 1
        self._entries.clear()
        return removed


_PREPARATION_POOL = WorktreePreparationPool(auto_refill=False)


def get_preparation_pool() -> WorktreePreparationPool:
    return _PREPARATION_POOL


async def create_worktree(
    repo_dir: str,
    path: Path,
    branch: str,
    base: str,
    *,
    runtime_root: Path,
    create_branch: bool = True,
    prep_pool: WorktreePreparationPool | None = None,
) -> str:
    """Create a worktree at ``path`` using 3-layer acceleration:

    1. Claim a matching clean detached checkout from ``prep_pool`` when available;
    2. Otherwise use macOS APFS CoW template clone + index refresh when cached on the same APFS volume;
    3. Otherwise run cold ``git -c checkout.workers=4 worktree add`` (and cache an APFS CoW template).

    Returns which layer succeeded: ``"prepared"``, ``"apfs_cow"``, or ``"cold"``.
    """
    pool = prep_pool if prep_pool is not None else _PREPARATION_POOL
    if create_branch:
        if await pool.claim(repo_dir, base, runtime_root, path, branch):
            return "prepared"
        if await _try_apfs_cow_worktree(repo_dir, path, branch, base, create_branch=True, runtime_root=runtime_root):
            if pool.auto_refill:
                pool.schedule_warm(repo_dir, base, runtime_root)
            return "apfs_cow"
        await ws._git(
            repo_dir,
            "-c",
            f"checkout.workers={CHECKOUT_WORKERS}",
            "worktree",
            "add",
            "-q",
            "-b",
            branch,
            str(path),
            base,
        )
        # Best-effort CoW template population for subsequent worktrees at the same commit.
        with contextlib.suppress(Exception):
            await _populate_cow_template(path, runtime_root, repo_dir, base)
        if pool.auto_refill:
            pool.schedule_warm(repo_dir, base, runtime_root)
        return "cold"

    await ws._git(
        repo_dir,
        "-c",
        f"checkout.workers={CHECKOUT_WORKERS}",
        "worktree",
        "add",
        "-q",
        str(path),
        branch,
    )
    return "cold"


def _has_git_and_repo(path: Path, repo_dir: Path) -> bool:
    return (path / ".git").exists() and repo_dir.is_dir()


def _still_links_in_top(work_dir: Path, top: Path, links: Sequence[str]) -> list[str]:
    return [str(top / p) for p in links if (work_dir / p).is_symlink()]


def _resolve_paths(paths: Sequence[str]) -> set[Path]:
    return {Path(p).resolve() for p in paths}


def _find_orphan_task_worktrees(root: Path, known: set[Path]) -> list[Path]:
    if not root.is_dir():
        return []
    return [
        path for path in sorted(p for p in root.iterdir() if p.is_dir())
        if not path.name.startswith(_INTERNAL_DIR_PREFIXES) and path.resolve() not in known
    ]


def _recover_orphan_links(path: Path, candidate_fields: Sequence[str], sources: Sequence[Path]) -> list[str]:
    return [
        name for name in dict.fromkeys(candidate_fields)
        if name and (path / name).is_symlink()
        and any(os.readlink(path / name) == str(source / name) for source in sources)
    ]


async def _load_workspace_env(project_id: str | None, *, pool: Any = None) -> dict[str, Any] | None:
    if not project_id:
        return None
    from ..db import workspace_env as db_workspace_env

    try:
        return await db_workspace_env.get_project_env(str(project_id), pool=pool)
    except Exception:
        logger.debug("workspace_env lookup skipped for project %s", project_id, exc_info=True)
        return None


async def _load_task_workspace_env(task_id: str, *, pool: Any = None) -> tuple[str, dict[str, Any] | None]:
    from ..db import tasks as db_tasks

    try:
        task_row = await db_tasks.get_task(task_id, pool=pool)
    except Exception:
        logger.debug("task lookup skipped during workspace teardown for %s", task_id, exc_info=True)
        return "", None
    project_id = str((task_row or {}).get("project_id") or "")
    if not project_id:
        return "", None
    return project_id, await _load_workspace_env(project_id, pool=pool)


async def resolve_task_execution_target(
    task: Mapping[str, Any],
    *,
    on_host: str | None = None,
    project_default_host_id: str | None = None,
    require_enabled: bool = True,
    require_broker: bool = True,
    admit_run_id: str | None = None,
    slot_ttl_seconds: int | None = None,
    pool: Any = None,
):
    """Resolve the execution host for a task via ``--on <host>`` / task / project / local priority.

    When ``admit_run_id`` is provided, atomically enforces the host's ``max_concurrent_runs`` limit.
    """
    from . import remote_exec

    task_host = str(task.get("execution_host") or task.get("execution_host_id") or "").strip() or None
    if task_host is None:
        raw_config = task.get("config")
        if isinstance(raw_config, str) and raw_config.strip():
            try:
                raw_config = json.loads(raw_config)
            except ValueError:
                raw_config = None
        if isinstance(raw_config, Mapping):
            task_host = (
                str(raw_config.get("execution_host") or raw_config.get("execution_host_id") or "").strip() or None
            )
    kwargs: dict[str, Any] = {
        "on_host": on_host,
        "task_host_id": task_host,
        "project_default_host_id": project_default_host_id,
        "require_enabled": require_enabled,
        "require_broker": require_broker,
        "admit_run_id": admit_run_id,
        "pool": pool,
    }
    if slot_ttl_seconds is not None:
        kwargs["slot_ttl_seconds"] = slot_ttl_seconds
    return await remote_exec.resolve_execution_host(**kwargs)


async def release_task_execution_slot(host_id: str | None, run_id: str, *, pool: Any = None) -> bool:
    """Release an execution host run slot claimed during task dispatch."""
    from . import remote_exec

    return await remote_exec.release_execution_slot(host_id, run_id, pool=pool)


@git_safe.attributed
async def prepare(task: Mapping[str, Any], *, runtime_root: Path, links: Sequence[str], note: Note,
                  create_branch: bool = True, workspace_env: Mapping[str, Any] | None = None) -> str:
    """Where the task runs from now on (its ``work_dir``): for a worktree task its worktree, made now the first time
    and again from its branch when its directory was lost. Raises ``TaskWorkspaceError``.

    ``create_branch`` is false when a removed worktree is reopened. The branch must already exist: a missing or
    checked-out branch raises ``BranchUnavailable`` and is not replaced from the base.
    """
    from ..db import task_worktrees as db_task_worktrees, tasks as db_tasks

    task_id, work_dir = str(task["id"]), str(task.get("work_dir") or "")
    if task.get("workspace_mode") != TaskWorkspaces.WORKTREE.value:
        return work_dir
    row = await db_task_worktrees.get(task_id)
    if row is not None and row["state"] == WorktreeState.ACTIVE.value:
        worktree = TaskWorktree.from_row(row)
        if not await asyncio.to_thread((Path(worktree.path) / ".git").exists):
            await _restore(worktree)
            await note("phase", f"The task's worktree was gone: made again from its branch {worktree.branch}")
        await db_tasks.set_work_dir(task_id, worktree.work_dir)
        return worktree.work_dir
    workspace = str(task.get("workspace_dir") or work_dir)
    repo = await _repository(workspace)
    if repo is None:
        await note("phase", "The workspace is not in a git repository with a commit: the task runs in place, in "
                            f"{workspace}")
        return work_dir
    base = await _base_commit(repo, str(task.get("workspace_base") or ""))
    branch = task_branch(task_id)
    path = _worktree_path(runtime_root, task_id)
    refused: str | None = None
    try:
        await ws._git(repo.toplevel, "worktree", "remove", "--force", str(path), check=False)  # a stale record
        await asyncio.to_thread(path.parent.mkdir, parents=True, exist_ok=True)
        if await ws.branch_exists(repo.toplevel, branch):  # made before a restart cut this off
            await create_worktree(repo.toplevel, path, branch, base, runtime_root=runtime_root, create_branch=False)
        elif create_branch:
            await create_worktree(repo.toplevel, path, branch, base, runtime_root=runtime_root, create_branch=True)
        else:
            refused = "branch_gone"  # reopen checks out the branch it had; it does not start another from the base
    except (ws.GitError, OSError) as exc:
        if not create_branch:
            refused = await _refused_checkout(repo.toplevel, branch)
        if refused is None:
            raise TaskWorkspaceError(f"cannot make the task's worktree of {workspace}: {exc}") from None
    if refused is not None:
        await ws._git(repo.toplevel, "worktree", "remove", "--force", str(path), check=False)
        await asyncio.to_thread(_rmtree_if_exists, path, ignore_errors=True)
        raise BranchUnavailable(refused)
    worktree = TaskWorktree(task_id=task_id, repo_dir=repo.toplevel, subdir=repo.subdir, path=str(path),
                            branch=branch, base_commit=base)
    await _save(worktree)
    linked, skipped = await asyncio.to_thread(_link_worktree_paths, worktree, links) if links else ([], [])
    if linked:
        worktree = replace(worktree, links=tuple(linked))
        await _save(worktree)
    await asyncio.to_thread(Path(worktree.work_dir).mkdir, parents=True, exist_ok=True)
    project_id = str(task.get("project_id") or "")
    env_cfg = workspace_env if workspace_env is not None else await _load_workspace_env(project_id)
    if env_cfg and bool(env_cfg.get("hooks_enabled")):
        try:
            setup_outcome = await workspace_hooks.run_setup(
                worktree.workspace,
                worktree.work_dir,
                db_config=env_cfg,
                project_id=project_id,
                task_id=task_id,
            )
        except workspace_hooks.WorkspaceHookError as exc:
            raise TaskWorkspaceError(f"workspace setup hook failed: {exc}") from None
        if setup_outcome.copy and setup_outcome.copy.copied:
            await note("phase", f"Workspace hook copied: {', '.join(setup_outcome.copy.copied)}"[:500])
        if setup_outcome.copy and setup_outcome.copy.skipped:
            await note("phase", f"Workspace hook skipped missing files: {', '.join(setup_outcome.copy.skipped)}"[:500])
        if setup_outcome.hook is not None and not setup_outcome.hook.ok:
            detail = (setup_outcome.hook.stderr or setup_outcome.hook.stdout).strip()[:300]
            reason = "timed out" if setup_outcome.hook.timed_out else f"exit code {setup_outcome.hook.exit_code}"
            raise TaskWorkspaceError(
                f"workspace setup command failed ({reason})" + (f": {detail}" if detail else "")
            )
    await db_tasks.set_work_dir(task_id, worktree.work_dir)
    started = str(task.get("workspace_base") or "") or ws.short_branch(repo.branch) or "a detached HEAD"
    await note("phase", f"The task works in a worktree of {workspace}: branch {branch}, from {started} at "
                        f"{base[:12]}" + (f"; linked {', '.join(linked)}" if linked else ""))
    if skipped:
        await note("phase", f"The task's worktree did not link {'; '.join(skipped)}"[:500])
    try:
        pending = await ws._pending(repo.toplevel, repo.subdir or ".")
    except ws.GitError:
        pending = []  # only a note goes without it
    if pending:
        await note("phase", f"{len(pending)} uncommitted change(s) in the workspace are not in the task's worktree: "
                            f"{_files(pending)}"[:500])
    return worktree.work_dir


async def _restore(worktree: TaskWorktree) -> None:
    """Make a lost worktree again from its branch, with its links; its branch must still be there."""
    if not await ws.branch_exists(worktree.repo_dir, worktree.branch):
        raise TaskWorkspaceError(f"the task's branch {worktree.branch} is gone from {worktree.repo_dir}, and with it "
                                 "the task's commits: start the task over in a new task")
    try:
        await ws._git(worktree.repo_dir, "worktree", "remove", "--force", worktree.path, check=False)
        await asyncio.to_thread(Path(worktree.path).parent.mkdir, parents=True, exist_ok=True)
        await ws._git(
            worktree.repo_dir,
            "-c",
            f"checkout.workers={CHECKOUT_WORKERS}",
            "worktree",
            "add",
            "-q",
            worktree.path,
            worktree.branch,
        )
    except (ws.GitError, OSError) as exc:
        raise TaskWorkspaceError(f"cannot make the task's worktree again: {exc}") from None
    if worktree.links:
        await asyncio.to_thread(_link_worktree_paths, worktree, worktree.links)


@git_safe.attributed
async def finish(task_id: str, *, completed: bool = False, deleted: bool = False,
                 pool: Any = None, workspace_env: Mapping[str, Any] | None = None) -> TaskWorktree | None:
    """At the task's end: when it completed or is deleted, commit what it left uncommitted on its branch and remove
    its worktree (the branch stays); a stopped or failed task keeps it. The worktree as it is now, None without one.
    Raises ``TaskWorkspaceError`` when what was left cannot be committed (the worktree then stays)."""
    from ..db import task_worktrees as db_task_worktrees

    row = await db_task_worktrees.get(task_id, pool=pool)
    if row is None:
        return None
    worktree = TaskWorktree.from_row(row)
    if worktree.state is not WorktreeState.ACTIVE or not (completed or deleted):
        return worktree
    path = Path(worktree.path)
    if await asyncio.to_thread(Path(worktree.work_dir).is_dir):
        if workspace_env is not None:
            project_id, env_cfg = str(workspace_env.get("project_id") or ""), workspace_env
        else:
            project_id, env_cfg = await _load_task_workspace_env(task_id, pool=pool)
        if env_cfg and bool(env_cfg.get("hooks_enabled")):
            try:
                teardown_res = await workspace_hooks.run_teardown(
                    worktree.workspace,
                    worktree.work_dir,
                    db_config=env_cfg,
                    project_id=project_id,
                    task_id=task_id,
                )
                if teardown_res is not None and not teardown_res.ok:
                    logger.warning(
                        "workspace teardown hook failed for task %s (exit=%s, timed_out=%s): %s",
                        task_id,
                        teardown_res.exit_code,
                        teardown_res.timed_out,
                        (teardown_res.stderr or teardown_res.stdout).strip()[:300],
                    )
            except Exception:
                logger.warning("workspace teardown hook raised for task %s", task_id, exc_info=True)
    if await asyncio.to_thread(_has_git_and_repo, path, Path(worktree.repo_dir)):
        head = await ws._git(path, "symbolic-ref", "-q", "HEAD", check=False)
        if head.text != f"refs/heads/{worktree.branch}":
            raise TaskWorkspaceError(f"the task's worktree {worktree.path} is no longer on its branch "
                                     f"{worktree.branch}; it is left as it is")
        top = Path(worktree.subdir) if worktree.subdir else Path()
        still = await asyncio.to_thread(_still_links_in_top, Path(worktree.work_dir), top, worktree.links)
        try:
            await ws.commit_pending(path, still, f"looper: commit what task {task_id} left uncommitted"
                                                 f"\n\nLooper-Task: {task_id}")
        except ws.GitError as exc:
            raise TaskWorkspaceError(f"cannot commit what the task left in its worktree: {exc}") from None
    tip = None
    repo_exists = await asyncio.to_thread(Path(worktree.repo_dir).is_dir)
    if repo_exists:
        found = await ws._git(worktree.repo_dir, "rev-parse", "--verify", "-q",
                              f"refs/heads/{worktree.branch}^{{commit}}", check=False)
        tip = found.text if found.returncode == 0 else None
    await _fast_remove_worktree(worktree.repo_dir, path, repo_exists=repo_exists)
    worktree = replace(worktree, state=WorktreeState.REMOVED, result_commit=tip, removed_at=ws.now())
    await _save(worktree, pool=pool)
    return worktree


async def sweep(runtime_root: Path) -> int:
    """At startup: finish the worktrees of tasks that completed meanwhile, and remove the directories no task has
    (committing what they hold on their branch first). Returns how many were removed."""
    from ..db import task_worktrees as db_task_worktrees

    removed = 0
    rows = await db_task_worktrees.list_active()
    known = await asyncio.to_thread(_resolve_paths, [row["path"] for row in rows])
    for row in rows:
        if row.get("task_status") == "completed":
            try:
                await finish(str(row["task_id"]), completed=True)
                removed += 1
            except (TaskWorkspaceError, ws.GitError, OSError, asyncio.TimeoutError):  # one does not stop the others
                logger.warning("cannot finish the worktree of task %s", row["task_id"], exc_info=True)
    root = runtime_root / TASK_WORKTREES_DIR
    await _TRASH_REAPER.sweep_dir(root)
    await _TRASH_REAPER.sweep_dir(root / COW_TEMPLATE_DIR_NAME)
    await _TRASH_REAPER.sweep_dir(root / PREPARED_DIR_NAME)
    for path in await asyncio.to_thread(_find_orphan_task_worktrees, root, known):
        try:
            if not await asyncio.to_thread((path / ".git").is_file):
                raise ws.GitError("not a verifiable git worktree")
            branch = await ws._git(path, "symbolic-ref", "-q", "HEAD")
            if branch.text != f"refs/heads/{task_branch(path.name)}":
                raise ws.GitError("the orphan is no longer on its task branch")
            common = await ws._git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
            # With no row left, recover workspace links by their targets in the repository's other checkouts.
            checkouts = await ws._git(path, "worktree", "list", "--porcelain", "-z")
            sources = [Path(field.removeprefix("worktree ")) for field in checkouts.fields
                       if field.startswith("worktree ") and field != f"worktree {path}"]
            candidates = await ws._git(path, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
            repo = Path(common.text).parent
            links = await asyncio.to_thread(_recover_orphan_links, path, candidates.fields, sources)
            await ws.commit_pending(path, links, f"looper: commit what task {path.name} left uncommitted"
                                                 f"\n\nLooper-Task: {path.name}")
            await ws.forget_worktree(str(repo), path)
        except (ws.GitError, OSError, asyncio.TimeoutError):
            logger.warning("cannot verify or commit what %s holds; leaving it", path, exc_info=True)
            continue
        await asyncio.to_thread(_remove_worktree_dir, path, ignore_errors=False)
        removed += 1
    return removed


def _nearest_existing(path: Path) -> Path:
    current = path
    while not current.exists():
        parent = current.parent
        if parent == current:
            return current
        current = parent
    return current


async def _refused_checkout(repo: str, branch: str) -> str | None:
    """Why checking out ``branch`` must not start a new one, or None when the failure is something else."""
    try:
        if not await ws.branch_exists(repo, branch):
            return "branch_gone"
        if await ws.branch_checked_out(repo, branch):
            return "branch_checked_out"
    except ws.GitError:
        return None
    return None


@git_safe.attributed
async def reopen(task: Mapping[str, Any], *, runtime_root: Path, links: Sequence[str], note: Note) -> Reopened:
    """The directory the task Manager works in. Never changes ``tasks.status``.

    A removed worktree is rebuilt only by checking out its existing branch. A branch that is gone or checked out
    elsewhere, including when that changes after the pre-check, is read-only. Reopen does not start a new branch
    from the base.
    """
    if task.get("workspace_mode") != TaskWorkspaces.WORKTREE.value:
        work_dir = str(task.get("work_dir") or "")
        if work_dir and await asyncio.to_thread(Path(work_dir).exists):
            return Reopened(ReopenMode.WRITE, work_dir)
        place = Path(work_dir) if work_dir else Path(".")
        return Reopened(ReopenMode.READ_ONLY, str(await asyncio.to_thread(_nearest_existing, place)), "workspace_missing")

    from ..db import task_worktrees as db_task_worktrees

    task_id = str(task["id"])
    row = await db_task_worktrees.get(task_id)
    if row is None or row["state"] == WorktreeState.ACTIVE.value:
        return Reopened(ReopenMode.WRITE, await prepare(task, runtime_root=runtime_root, links=links, note=note))
    repo = str(task.get("workspace_dir") or row["repo_dir"])
    branch = str(row["branch"])
    if not await ws.branch_exists(repo, branch):
        return Reopened(ReopenMode.READ_ONLY, repo, "branch_gone")
    if await ws.branch_checked_out(repo, branch):
        return Reopened(ReopenMode.READ_ONLY, repo, "branch_checked_out")
    try:
        work_dir = await prepare(task, runtime_root=runtime_root, links=links, note=note, create_branch=False)
    except BranchUnavailable as exc:
        return Reopened(ReopenMode.READ_ONLY, repo, exc.reason)
    return Reopened(ReopenMode.WRITE, work_dir)
