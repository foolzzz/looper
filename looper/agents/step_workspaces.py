"""Step workspaces: a git worktree for each step that runs alongside others, merged into the task's branch.

A project with ``step_workspaces`` set to ``worktree`` (``project_execution``)
runs a step in a worktree of its own when other steps of the task are in
flight, or start in the same round, and the task directory is a git checkout
on a branch (``inspect``). Its Worker and Reviewer work there. The design is
the step workspaces RFC (``docs/architecture/rfcs/step-workdir-isolation-v0``):

- the round's steps start from a commit on the task directory's branch: the
  branch's tip, or a checkpoint commit of the task directory's pending changes
  (``checkpoint``);
- a step's worktree is on a branch of its own, ``looper/<task>/<key>-<id>``,
  under ``<runtime_root>/worktrees`` (``ensure_worktree``), with the project's
  links back to the task directory's ignored local state (``link``);
- when the step is accepted, ``merge`` uses its frozen review result, or commits
  what its Worker left uncommitted if no result was frozen. It computes the
  merge with the branch in memory, writes a merge commit and fast-forwards
  the branch, its index and working tree to it. A
  merge that cannot be made leaves the task directory as it was and says why
  (``MergeError``). A link is never part of a step's result;
- Looper's own commits have the ``Looper`` identity and ``Looper-Task`` and
  ``Looper-Step`` trailers, are not signed, and no git command Looper runs
  runs a hook.

A task directory whose checkout is larger than ``CHECKOUT_LIMIT_BYTES`` has
none. A workspace's state changes only along ``ALLOWED_TRANSITIONS``
(``StepWorkspace.moved``); the rows are ``db.step_workspaces``'. The task page
shows them with the commands that undo what the task did (``undo_commands``),
and the user may discard one a stopped task keeps (``discard``).
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shlex
import shutil
import subprocess
import tempfile
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from . import git_jail, git_safe
from .reported_files import prompt_name

logger = logging.getLogger(__name__)

GIT_MIN_VERSION = (2, 40)
# Every git command Looper runs has this time limit.
GIT_TIMEOUT_SEC = 120
# How often a merge is computed again when the branch moves between computing it and moving the branch.
MERGE_ATTEMPTS = 3
LOOPER_NAME = "Looper"
LOOPER_EMAIL = "looper@localhost"
_IDENTITY = {"GIT_AUTHOR_NAME": LOOPER_NAME, "GIT_AUTHOR_EMAIL": LOOPER_EMAIL,
             "GIT_COMMITTER_NAME": LOOPER_NAME, "GIT_COMMITTER_EMAIL": LOOPER_EMAIL}
# Looper's commands run through ``git_safe``: none of the repository's hooks, drivers or programs run; the Worker's
# own git commands run the repository's.
# The files whose presence means the user is in the middle of an operation in the repository.
_IN_PROGRESS = {"MERGE_HEAD": "a merge", "CHERRY_PICK_HEAD": "a cherry-pick", "REVERT_HEAD": "a revert",
                "rebase-merge": "a rebase", "rebase-apply": "a rebase", "BISECT_LOG": "a bisect"}
WORKTREES_DIR = "worktrees"
# A checkout larger than this (its files at HEAD) gets no step worktrees: each would be a copy of it.
CHECKOUT_LIMIT_BYTES = 1 << 30


class StepWorkspaceState(str, Enum):
    ACTIVE = "active"  # the step works in it
    MERGING = "merging"  # the step was accepted; its branch is being merged
    MERGED = "merged"
    UNMERGED = "unmerged"  # the merge could not be made (merge_error says why)
    DISCARDED = "discarded"  # dropped without a merge


ALLOWED_TRANSITIONS: dict[StepWorkspaceState, frozenset[StepWorkspaceState]] = {
    StepWorkspaceState.ACTIVE: frozenset({StepWorkspaceState.MERGING, StepWorkspaceState.DISCARDED}),
    StepWorkspaceState.MERGING: frozenset({StepWorkspaceState.MERGED, StepWorkspaceState.UNMERGED}),
    StepWorkspaceState.UNMERGED: frozenset({StepWorkspaceState.DISCARDED}),
    StepWorkspaceState.MERGED: frozenset(),
    StepWorkspaceState.DISCARDED: frozenset(),
}


class MergeError(str, Enum):
    """Why an accepted step's branch could not be merged."""

    CONFLICT = "conflict"  # its changes conflict with the branch's
    LOCAL_CHANGES = "local_changes"  # uncommitted changes in the task directory are in the way
    BRANCH_CHANGED = "branch_changed"  # the task directory left the branch, or the branch lost the step's start
    STEP_BRANCH_CHANGED = "step_branch_changed"  # the step's checkout left its branch, or the branch was rewritten
    GIT_FAILED = "git_failed"  # another git error


class IllegalTransition(ValueError):
    """A workspace state change that ``ALLOWED_TRANSITIONS`` does not allow."""


class GitError(Exception):
    """A git command failed or timed out. The message never has git's output: a failed command is its
    ``git_safe.GitFailure``. ``reason`` is ``repository_refused:<code>`` (the codes of ``git_safe.RepositoryRefused``)
    when Looper would not run git in the directory, else None."""

    def __init__(self, message: str, reason: str | None = None):
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class StepWorkspace:
    """One worktree of one step (a retry reuses it; a retry after a failed merge gets a new one)."""

    id: int
    task_id: str
    step_id: str
    repo_dir: str  # the repository's top level: the task directory, or a directory above it
    subdir: str  # the task directory relative to repo_dir, '' when it is the top level
    target_branch: str  # the task directory's branch, refs/heads/<name>
    path: str  # the worktree's top level
    branch: str  # the step's branch, looper/<task_id>/<key>-<id>
    base_commit: str  # where the step's branch starts
    checkpoint: bool = False  # base_commit is the checkpoint of the round the step started in
    result_commit: str | None = None  # the frozen review result, or the step's branch when it was merged
    merge_commit: str | None = None  # written before the branch moves to it
    state: StepWorkspaceState = StepWorkspaceState.ACTIVE
    merge_error: MergeError | None = None  # set when state is unmerged
    detail: str = ""  # the conflicting or blocking files, or why git failed (never git's output)
    removed_at: datetime | None = None  # its directory and branch are gone
    # The paths, relative to the task directory, linked back to the task directory's in it.
    links: tuple[str, ...] = ()
    merge_files: tuple[str, ...] = ()  # set when unmerged: the conflicting or blocking files

    @property
    def work_dir(self) -> str:
        """Where the step's Worker and Reviewer run: the task directory's place in the worktree."""
        return str(Path(self.path) / self.subdir) if self.subdir else self.path

    @property
    def target(self) -> str:
        return short_branch(self.target_branch)

    @property
    def task_dir(self) -> str:
        return str(Path(self.repo_dir) / self.subdir) if self.subdir else self.repo_dir

    @property
    def discardable(self) -> bool:
        """Whether the user may discard it: its directory or branch is still there, and it is not being or was not
        merged."""
        return self.removed_at is None and self.state not in (StepWorkspaceState.MERGING, StepWorkspaceState.MERGED)

    def moved(self, state: StepWorkspaceState, **changes: Any) -> StepWorkspace:
        """This workspace in ``state``; raises ``IllegalTransition`` for a change the table does not allow."""
        if state not in ALLOWED_TRANSITIONS[self.state]:
            raise IllegalTransition(f"step workspace {self.id} cannot go from {self.state.value} to {state.value}")
        return replace(self, state=state, **changes)

    def context(self) -> dict[str, str]:
        """What a Worker's or Reviewer's dispatch carries about it (``context.workspace``)."""
        return {"path": self.path, "branch": self.branch, "base_commit": self.base_commit,
                "target_branch": self.target}

    def row(self) -> dict[str, Any]:
        """As ``db.step_workspaces.save`` writes it."""
        return {"id": self.id, "task_id": self.task_id, "step_id": self.step_id, "repo_dir": self.repo_dir,
                "subdir": self.subdir, "target_branch": self.target_branch, "path": self.path,
                "branch": self.branch, "base_commit": self.base_commit, "checkpoint": self.checkpoint,
                "result_commit": self.result_commit, "merge_commit": self.merge_commit, "state": self.state.value,
                "merge_error": self.merge_error.value if self.merge_error else None, "detail": self.detail,
                "removed_at": self.removed_at, "links": list(self.links), "merge_files": list(self.merge_files)}

    def view(self) -> dict[str, Any]:
        """As the task page shows it (``GET /api/tasks/:id``'s ``step_workspaces``)."""
        return {"id": self.id, "step_id": self.step_id, "branch": self.branch, "target_branch": self.target,
                "base_commit": self.base_commit, "checkpoint": self.checkpoint, "result_commit": self.result_commit,
                "merge_commit": self.merge_commit, "state": self.state.value,
                "merge_error": self.merge_error.value if self.merge_error else None,
                "merge_files": list(self.merge_files), "detail": self.detail, "links": list(self.links),
                "path": self.path, "removed_at": self.removed_at, "discardable": self.discardable}

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> StepWorkspace:
        error = row.get("merge_error")
        return cls(
            id=int(row["id"]), task_id=str(row["task_id"]), step_id=str(row["step_id"]),
            repo_dir=str(row["repo_dir"]), subdir=str(row.get("subdir") or ""),
            target_branch=str(row["target_branch"]), path=str(row["path"]), branch=str(row["branch"]),
            base_commit=str(row["base_commit"]), checkpoint=bool(row.get("checkpoint")),
            result_commit=row.get("result_commit"), merge_commit=row.get("merge_commit"),
            state=StepWorkspaceState(row["state"]), merge_error=MergeError(error) if error else None,
            detail=str(row.get("detail") or ""), removed_at=row.get("removed_at"),
            links=tuple(row.get("links") or ()), merge_files=tuple(row.get("merge_files") or ()),
        )


def short_branch(ref: str) -> str:
    return ref.removeprefix("refs/heads/")


def now() -> datetime:
    return datetime.now(timezone.utc)


# --- Running git ---


@dataclass(frozen=True)
class _Run:
    returncode: int
    stdout: bytes
    stderr: bytes

    @property
    def text(self) -> str:
        return self.stdout.decode("utf-8", "replace").strip()

    @property
    def fields(self) -> list[str]:
        """The output's NUL-separated fields (of a ``-z`` command)."""
        return self.stdout.decode("utf-8", "surrogateescape").split("\0")


async def _git(cwd: str | Path, *args: str, identity: bool = False, check: bool = True,
               env: Mapping[str, str] | None = None, input: bytes | None = None, layout: bool = True) -> _Run:
    """Run one git command in ``cwd`` through ``git_safe`` (none of the repository's own code runs, no prompts), with
    the time limit; ``identity`` commits as Looper.

    Raises ``GitError`` when git is missing, ``cwd`` is a repository ``git_safe`` refuses, or the command times out
    or (with ``check``) fails. A timeout of the repository check before the command is the same error as that
    check's own wait: ``git <command> timed out checking the repository``, and the message has no path.
    """
    command_env = {"GIT_MERGE_AUTOEDIT": "no", **(env or {})}
    if identity:
        command_env.update(_IDENTITY)
    if not await asyncio.to_thread(Path(cwd).is_dir):
        raise GitError(f"cannot run git in {prompt_name(cwd)}: it is not a directory")
    try:
        process = await git_safe.spawn(
            cwd, *args, extra_env=command_env, layout=layout,
            stdin=asyncio.subprocess.PIPE if input is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise GitError(f"cannot run git in {prompt_name(cwd)}: {exc}") from None
    except git_safe.RepositoryRefused as exc:
        raise GitError(f"refused to run git in {prompt_name(cwd)}: {exc}",
                       reason=f"repository_refused:{exc.reason}") from None
    except (asyncio.TimeoutError, subprocess.TimeoutExpired):
        raise GitError(f"git {args[0]} timed out checking the repository") from None
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(input), GIT_TIMEOUT_SEC)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        raise GitError(f"git {args[0]} timed out after {GIT_TIMEOUT_SEC}s") from None
    try:
        await git_safe.recheck_async(process)
    except git_safe.RepositoryRefused as exc:
        raise GitError(f"refused to run git in {prompt_name(cwd)}: {exc}",
                       reason=f"repository_refused:{exc.reason}") from None
    run = _Run(process.returncode or 0, stdout, stderr)
    if check and run.returncode != 0:
        raise _failed(run, *args)
    return run


def _failed(run: _Run, *args: str) -> GitError:
    """The error for ``git args`` that ran and failed: its reason, none of its output."""
    return GitError(str(git_safe.GitFailure.of(args, run.returncode)))


async def _rev(cwd: str | Path, rev: str) -> str:
    return (await _git(cwd, "rev-parse", "--verify", "-q", f"{rev}^{{commit}}")).text


async def _is_ancestor(cwd: str | Path, ancestor: str, descendant: str) -> bool:
    run = await _git(cwd, "merge-base", "--is-ancestor", ancestor, descendant, check=False)
    if run.returncode not in (0, 1):
        raise _failed(run, "merge-base")
    return run.returncode == 0


async def _pending(cwd: str | Path, *pathspec: str) -> list[str]:
    """The paths with uncommitted changes or untracked, not ignored, files: ``git status``, every file listed."""
    run = await _git(cwd, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--", *pathspec)
    fields = [f for f in run.fields if f]
    paths: list[str] = []
    index = 0
    while index < len(fields):
        entry = fields[index]
        paths.append(entry[3:])
        if entry[:1] in ("R", "C"):  # a rename or copy: its source path follows
            index += 1
            paths.append(fields[index])
        index += 1
    return paths


async def _changed(cwd: str | Path, old: str, new: str) -> list[str]:
    return [f for f in (await _git(cwd, "diff", "--name-only", "-z", old, new)).fields if f]


def _stat_tree_entries(toplevel: Path, fields: Sequence[str], head_text: str) -> dict[str, str]:
    state = {"": head_text}
    index = 0
    while index < len(fields):
        entry, paths = fields[index], [fields[index][3:]]
        if entry[:1] in ("R", "C"):  # a rename or copy: its source path follows
            index += 1
            paths.append(fields[index])
        for path in paths:
            try:
                info = os.lstat(toplevel / path)
                state[path] = f"{entry[:2]} {info.st_size} {info.st_mtime_ns}"
            except OSError:
                state[path] = f"{entry[:2]} gone"
        index += 1
    return state


async def tree_state(cwd: str | Path) -> dict[str, str] | None:
    """What the git checkout of ``cwd`` holds now, to tell whether something changed it in between
    (``changed_between``): its ``HEAD`` (under the key ``""``) and each path ``git status`` lists, untracked ones too
    and ignored ones not, with its status, size and modification time. Reads only: git takes no optional lock and
    writes no index. None when ``cwd`` is in no git checkout or git fails."""
    if not str(cwd).strip() or not await asyncio.to_thread(_is_git_dir, Path(cwd)):
        return None
    try:
        toplevel = await _git(cwd, "rev-parse", "--show-toplevel", check=False)
        if toplevel.returncode != 0:
            return None
        head = await _git(cwd, "rev-parse", "-q", "--verify", "HEAD", check=False)
        status = await _git(cwd, "--no-optional-locks", "status", "--porcelain=v1", "-z", "--untracked-files=all")
    except GitError:
        return None
    fields = [f for f in status.fields if f]
    return await asyncio.to_thread(_stat_tree_entries, Path(toplevel.text), fields, head.text)


def changed_between(before: Mapping[str, str], after: Mapping[str, str]) -> list[str]:
    """The paths whose ``tree_state`` differs between ``before`` and ``after``, sorted; ``HEAD`` when the checkout's
    commit moved."""
    paths = sorted(path for path in set(before) | set(after) if before.get(path) != after.get(path))
    return ["HEAD" if path == "" else path for path in paths]


_version: tuple[int, int] | None = None


async def git_version() -> tuple[int, int] | None:
    """The installed git's (major, minor), None without git; read once."""
    global _version
    if _version is None:
        try:
            output = (await _git("/", "--version")).text
        except GitError:
            return None  # git is not installed
        match = re.search(r"(\d+)\.(\d+)", output)
        _version = (int(match.group(1)), int(match.group(2))) if match else (0, 0)
    return _version


# --- The task directory ---


@dataclass(frozen=True)
class Repo:
    """A task directory that can have step workspaces: a git checkout on a branch with a commit."""

    toplevel: str
    subdir: str  # the task directory relative to toplevel, '' at the top level
    branch: str  # refs/heads/<name>
    head: str


@dataclass(frozen=True)
class Unusable:
    """A task directory that cannot have step workspaces now, and why."""

    reason: str
    repository: bool  # it is in a git repository (False: steps share it, as without workspaces)


def _in_repository(directory: Path) -> bool:
    return any((candidate / ".git").exists() for candidate in (directory, *directory.parents))


def _is_git_dir(directory: Path) -> bool:
    return directory.is_dir() and _in_repository(directory)


def _find_in_progress(toplevel: Path, names: Sequence[str], git_paths: Sequence[str]) -> str | None:
    for name, path in zip(names, git_paths):
        if (toplevel / path).exists():
            return name
    return None


async def inspect(work_dir: str) -> Repo | Unusable:
    """Whether the task directory can have step workspaces (the RFC's D1), and its repository if it can."""
    if not work_dir or not work_dir.strip():
        return Unusable("the task directory is not in a git repository", repository=False)
    directory = Path(work_dir)
    if not await asyncio.to_thread(_is_git_dir, directory):
        return Unusable("the task directory is not in a git repository", repository=False)
    try:
        version = await git_version()
        if version is None:
            return Unusable("git is not installed", repository=True)
        if version < GIT_MIN_VERSION:
            return Unusable(f"git {version[0]}.{version[1]} is older than "
                            f"{GIT_MIN_VERSION[0]}.{GIT_MIN_VERSION[1]}", repository=True)
        where = await _git(directory, "rev-parse", "--show-toplevel", "--show-prefix", check=False)
        if where.returncode != 0:
            return Unusable("the task directory is not in a git work tree", repository=True)
        lines = where.stdout.decode("utf-8", "surrogateescape").split("\n")
        toplevel, subdir = lines[0], (lines[1] if len(lines) > 1 else "").rstrip("/")
        branch = await _git(toplevel, "symbolic-ref", "-q", "HEAD", check=False)
        if branch.returncode != 0:
            return Unusable("the task directory's HEAD is detached", repository=True)
        head = await _git(toplevel, "rev-parse", "--verify", "-q", "HEAD^{commit}", check=False)
        if head.returncode != 0:
            return Unusable(f"{prompt_name(short_branch(branch.text))} has no commit yet", repository=True)
        names = list(_IN_PROGRESS)
        paths = (await _git(toplevel, "rev-parse", *(arg for name in names for arg in ("--git-path", name)))).text
        active_op = await asyncio.to_thread(_find_in_progress, Path(toplevel), names, paths.split("\n"))
        if active_op is not None:
            return Unusable(f"{_IN_PROGRESS[active_op]} is in progress in the task directory", repository=True)
        size = await checkout_size(toplevel)
        if size > CHECKOUT_LIMIT_BYTES:
            return Unusable(f"the checkout is {_size_text(size)}, over the {_size_text(CHECKOUT_LIMIT_BYTES)} limit "
                            "for step worktrees", repository=True)
    except GitError as exc:
        return Unusable(str(exc), repository=True)
    return Repo(toplevel=toplevel, subdir=subdir, branch=branch.text, head=head.text)


_sizes: dict[str, int] = {}  # checkout sizes by tree, as checkout_size read them


async def checkout_size(toplevel: str) -> int:
    """How many bytes the files at HEAD take: what a worktree of it checks out (by HEAD's tree, read once)."""
    tree = await _rev_tree(toplevel)
    if tree not in _sizes:
        sizes = (await _git(toplevel, "ls-tree", "-r", "-z", "--format=%(objectsize)", tree)).fields
        if len(_sizes) >= 64:
            _sizes.clear()
        _sizes[tree] = sum(int(size) for size in sizes if size.isdigit())  # a submodule's is "-"
    return _sizes[tree]


async def _rev_tree(cwd: str) -> str:
    return (await _git(cwd, "rev-parse", "--verify", "-q", "HEAD^{tree}")).text


def _size_text(size: int) -> str:
    for unit, scale in (("GiB", 1 << 30), ("MiB", 1 << 20), ("KiB", 1 << 10)):
        if size >= scale:
            return f"{size / scale:.1f} {unit}".replace(".0 ", " ")
    return f"{size} B"


@dataclass(frozen=True)
class Round:
    """Which of the ready steps start now, and where."""

    start: int  # how many of the ready steps start now, in order
    isolate: bool  # they start in worktrees of their own
    note: str = ""  # why fewer start than are ready


def plan_round(*, in_flight: Sequence[bool], ready: Sequence[bool], repo: Repo | Unusable) -> Round:
    """The RFC's D2 for a project with step workspaces: steps that run together run in worktrees of their own.

    ``in_flight`` says, for each step in flight (running, awaiting a decision or in review), whether it works in
    a worktree; ``ready``, for each ready step, whether it has one already (a step that carries on). A step that
    starts alone while nothing else is in flight works in the task directory, and while one works there the
    others wait. A task directory outside git runs its steps as without step workspaces; one in git that cannot
    have workspaces now (``inspect``) runs them one at a time.
    """
    if isinstance(repo, Unusable) and not repo.repository:
        return Round(len(ready), False)
    if not in_flight and len(ready) <= 1 and not any(ready):
        return Round(len(ready), False)
    if isinstance(repo, Unusable):
        return Round(0 if in_flight else 1, False, f"Steps run one at a time: {repo.reason}")
    if not all(in_flight):
        return Round(0, True, "A step works in the task directory: the steps ready to run wait until it ends")
    return Round(len(ready), True)


def _trailers(task_id: str, step_key: str = "") -> str:
    return f"\n\nLooper-Task: {task_id}" + (f"\nLooper-Step: {step_key}" if step_key else "")


@git_safe.attributed
async def checkpoint(repo: Repo, *, task_id: str) -> tuple[str, int]:
    """The commit a round of steps starts from: the branch's tip, or, when the task directory has pending changes,
    a checkpoint commit of all of them on the branch (the user's own included). Returns it and how many files the
    checkpoint took (0: no checkpoint). Changes outside the task directory are left alone."""
    spec = repo.subdir or "."
    pending = await _pending(repo.toplevel, spec)
    if pending:
        await _git(repo.toplevel, "add", "-A", "--", spec)
        await _git(repo.toplevel, "commit", "-q", "--no-verify", "--no-gpg-sign",
                   "-m", "looper: checkpoint before parallel steps" + _trailers(task_id), "--", spec, identity=True)
    return await _rev(repo.toplevel, "HEAD"), len(pending)


# --- A step's worktree ---


def _ref_component(text: str) -> str:
    """``text`` as one component of a branch name."""
    name = re.sub(r"\.{2,}", ".", re.sub(r"[^A-Za-z0-9._-]+", "-", text)).strip(".-")
    return name[:40] or "step"


def new_workspace(repo: Repo, *, runtime_root: Path, workspace_id: int, task_id: str, step_id: str,
                  step_key: str, base: str, checkpointed: bool) -> StepWorkspace:
    """The workspace a step gets, before its worktree exists."""
    name = f"{_ref_component(step_key)}-{workspace_id}"
    git_jail.add_workspace_root(runtime_root)
    return StepWorkspace(
        id=workspace_id, task_id=task_id, step_id=step_id, repo_dir=repo.toplevel, subdir=repo.subdir,
        target_branch=repo.branch, path=str(runtime_root / WORKTREES_DIR / task_id / name),
        branch=f"looper/{task_id}/{name}", base_commit=base, checkpoint=checkpointed,
    )


def _link_all(workspace: StepWorkspace, links: Sequence[str]) -> None:
    for relative in links:
        _link_one(workspace, relative)


@git_safe.attributed
async def ensure_worktree(workspace: StepWorkspace) -> None:
    """Make the workspace's worktree exist: from its start the first time, from its branch after it was lost."""
    path = Path(workspace.path)
    if not await asyncio.to_thread((path / ".git").exists):
        # Only this worktree's stale record, if git still has one; the user's other worktrees are left alone.
        await _git(workspace.repo_dir, "worktree", "remove", "--force", str(path), check=False)
        await asyncio.to_thread(path.parent.mkdir, parents=True, exist_ok=True)
        branch = await _git(workspace.repo_dir, "rev-parse", "--verify", "-q", f"refs/heads/{workspace.branch}",
                            check=False)
        if branch.returncode == 0:
            await _git(workspace.repo_dir, "worktree", "add", "-q", str(path), workspace.branch)
        else:
            await _git(workspace.repo_dir, "worktree", "add", "-q", "-b", workspace.branch, str(path),
                       workspace.base_commit)
        if workspace.links:
            await asyncio.to_thread(_link_all, workspace, workspace.links)  # a lost worktree gets its links back
    await asyncio.to_thread(Path(workspace.work_dir).mkdir, parents=True, exist_ok=True)


def _in_worktree(workspace: StepWorkspace, relative: str) -> str:
    """A path relative to the task directory, relative to the worktree's top level."""
    return f"{workspace.subdir}/{relative}" if workspace.subdir else relative


def _link_one(workspace: StepWorkspace, relative: str) -> str:
    """Link ``relative`` in the worktree to the task directory's; '' when linked, else why not."""
    return link_path(Path(workspace.task_dir) / relative, Path(workspace.work_dir) / relative, Path(workspace.path),
                     missing="the task directory has none")


def link_path(source: Path, target: Path, top: Path, *, missing: str) -> str:
    """Link ``target``, in the worktree whose top level is ``top``, to ``source``; '' when linked, else why not
    (``missing`` when there is no ``source``)."""
    if not os.path.lexists(source):
        return missing
    parent = target.parent
    if not parent.resolve().is_relative_to(top.resolve()):
        return "its directory is outside the worktree"  # through a link the repository tracks
    if os.path.lexists(target):
        if target.is_symlink() and os.readlink(target) == str(source):
            return ""
        return "the repository tracks it"  # checked out: a link never replaces a file of the step's start
    try:
        parent.mkdir(parents=True, exist_ok=True)
        target.symlink_to(source)
    except OSError as exc:
        return f"cannot link it: {exc}"
    return ""


def link(workspace: StepWorkspace, paths: Sequence[str]) -> tuple[StepWorkspace, list[str]]:
    """Link the project's ``paths`` in a new worktree to the task directory's: the workspace with the ones linked,
    and a note for each one not linked (missing in the task directory, or tracked in the repository)."""
    linked: list[str] = []
    skipped: list[str] = []
    for relative in paths:
        problem = _link_one(workspace, relative)
        if problem:
            skipped.append(f"{relative}: {problem}")
        else:
            linked.append(relative)
    return replace(workspace, links=tuple(linked)), skipped


# --- Merging an accepted step ---


@dataclass(frozen=True)
class MergeResult:
    workspace: StepWorkspace  # merged or unmerged
    files: tuple[str, ...]  # merged: the files the merge changed; unmerged: the conflicting or blocking ones
    leftovers: str | None = None  # the commit of what the Worker left uncommitted, if it left anything
    # The linked paths the Worker replaced with files of its own: they are committed like its other changes.
    replaced_links: tuple[str, ...] = ()


class _Unmerged(Exception):
    def __init__(self, kind: MergeError, detail: str, files: Sequence[str] = ()) -> None:
        super().__init__(detail)
        self.kind = kind
        self.files = tuple(files)


def _files_detail(files: Sequence[str], limit: int = 20) -> str:
    shown = ", ".join(prompt_name(path) for path in files[:limit])
    return shown + (f" (+{len(files) - limit} more)" if len(files) > limit else "")


def _still_links(work_dir: Path, links: Sequence[str]) -> tuple[str, ...]:
    return tuple(p for p in links if (work_dir / p).is_symlink())


def _partition_links(work_dir: Path, links: Sequence[str]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    still = tuple(p for p in links if (work_dir / p).is_symlink())
    still_set = set(still)
    replaced = tuple(p for p in links if p not in still_set and os.path.lexists(work_dir / p))
    return still, replaced


def _prepare_snapshot_paths(
    toplevel: Path, paths_stdout: bytes, staged_stdout: bytes, pathspec: Path,
) -> tuple[bool, list[bytes]]:
    selected = set(paths_stdout.split(b"\0")) - {b""}
    missing = []
    for entry in staged_stdout.split(b"\0"):
        if not entry:
            continue
        _, path = entry.split(b"\t", 1)
        if path in selected or os.path.lexists(toplevel / os.fsdecode(path)):
            selected.add(path)
        else:
            # New staged files removed from disk cannot be added by pathspec.
            # Retain their staged blobs and modes after capturing the worktree.
            missing.append(entry)
    if selected:
        pathspec.write_bytes(b"\0".join(sorted(selected)) + b"\0")
    return bool(selected), missing


@git_safe.attributed
async def freeze_review(workspace: StepWorkspace, *, step_key: str) -> StepWorkspace:
    """Commit pending output before reviews start, retaining the active workspace and its reviewed HEAD."""
    still = await asyncio.to_thread(_still_links, Path(workspace.work_dir), workspace.links)
    try:
        frozen, _ = await _close_step_branch(workspace, step_key, still)
    except _Unmerged as exc:
        raise GitError(str(exc)) from None
    return frozen


@git_safe.attributed
async def snapshot_review(repo: Repo, *, task_id: str, step_key: str) -> str:
    """Freeze shared output without changing the workers' HEAD, index or working tree."""
    directory = await asyncio.to_thread(tempfile.mkdtemp, prefix="looper-review-index-")
    try:
        env = {"GIT_INDEX_FILE": str(Path(directory) / "index")}
        await _git(repo.toplevel, "read-tree", repo.head, env=env)
        # An explicitly named ignored directory makes `git add` fail, even when it
        # contains tracked files. Select tracked and non-ignored files first.
        paths = await _git(repo.toplevel, "ls-files", "-z", "--cached", "--others", "--exclude-standard",
                           "--", repo.subdir or ".", env=env)
        # The real index also tracks new files explicitly added under ignored paths.
        staged = await _git(repo.toplevel, "ls-files", "-z", "--stage", "--", repo.subdir or ".")
        pathspec = Path(directory) / "paths"
        has_selected, missing = await asyncio.to_thread(
            _prepare_snapshot_paths, Path(repo.toplevel), paths.stdout, staged.stdout, pathspec)
        if has_selected:
            # Force only this selected set so tracked files under ignored parents update too.
            await _git(repo.toplevel, "--literal-pathspecs", "add", "-A", "-f", "--pathspec-file-nul",
                       f"--pathspec-from-file={pathspec}", env=env)
        if missing:
            await _git(repo.toplevel, "update-index", "-z", "--index-info", env=env,
                       input=b"\0".join(missing) + b"\0")
        tree = (await _git(repo.toplevel, "write-tree", env=env)).text
    finally:
        await asyncio.to_thread(shutil.rmtree, directory, True)
    if tree == (await _git(repo.toplevel, "rev-parse", f"{repo.head}^{{tree}}")).text:
        return repo.head
    return (await _git(repo.toplevel, "commit-tree", "--no-gpg-sign", tree, "-p", repo.head,
                       "-m", f"looper: review snapshot for step {step_key}" + _trailers(task_id, step_key),
                       identity=True)).text


@git_safe.attributed
async def merge(workspace: StepWorkspace, *, step_key: str, title: str,
                save: Callable[[StepWorkspace], Awaitable[None]]) -> MergeResult:
    """Merge an accepted step's branch into the task directory's branch, with a merge commit of its own.

    ``workspace`` is active (just accepted) or merging (a merge a restart cut off; doing it again makes no
    second merge commit). Every change of the workspace goes through ``save`` before the next git step. A merge
    that cannot be made leaves the task directory's branch, index and working tree as they were, and the
    workspace unmerged with the reason.
    """
    if workspace.state is StepWorkspaceState.ACTIVE:
        workspace = workspace.moved(StepWorkspaceState.MERGING)
        await save(workspace)
    elif workspace.state is not StepWorkspaceState.MERGING:
        raise IllegalTransition(f"step workspace {workspace.id} is {workspace.state.value}; it cannot be merged")
    leftovers: str | None = None
    still, replaced = await asyncio.to_thread(_partition_links, Path(workspace.work_dir), workspace.links)
    try:
        if workspace.result_commit is not None:
            await _check_frozen_result(workspace)
        else:
            workspace, leftovers = await _close_step_branch(workspace, step_key, still)
        await save(workspace)
        workspace, files = await _merge_into_target(workspace, step_key, title, save)
    except _Unmerged as failure:
        workspace = workspace.moved(StepWorkspaceState.UNMERGED, merge_error=failure.kind, detail=str(failure),
                                    merge_files=failure.files[:50])
        await save(workspace)
        return MergeResult(workspace, failure.files, leftovers, replaced)
    except GitError as exc:
        workspace = workspace.moved(StepWorkspaceState.UNMERGED, merge_error=MergeError.GIT_FAILED,
                                    detail=str(exc))
        await save(workspace)
        return MergeResult(workspace, (), leftovers, replaced)
    workspace = workspace.moved(StepWorkspaceState.MERGED)
    await save(workspace)
    return MergeResult(workspace, files, leftovers, replaced)


async def _check_frozen_result(workspace: StepWorkspace) -> None:
    """Keep review checkouts untouched, and reject a HEAD or index that no longer matches the reviewed result."""
    assert workspace.result_commit is not None
    tip = await _git(workspace.repo_dir, "rev-parse", "--verify", "-q", f"refs/heads/{workspace.branch}^{{commit}}",
                     check=False)
    if tip.returncode != 0 or tip.text != workspace.result_commit:
        raise _Unmerged(MergeError.STEP_BRANCH_CHANGED, "the step's branch no longer matches its frozen review result")
    path = Path(workspace.path)
    if await asyncio.to_thread((path / ".git").exists):
        head = await _git(path, "symbolic-ref", "-q", "HEAD", check=False)
        if head.text != f"refs/heads/{workspace.branch}":
            raise _Unmerged(MergeError.STEP_BRANCH_CHANGED,
                            f"the step's checkout is no longer on its branch {prompt_name(workspace.branch)}")
        staged = await _git(path, "diff", "--cached", "--quiet", workspace.result_commit, "--", check=False)
        if staged.returncode not in (0, 1):
            raise _failed(staged, "diff")
        if staged.returncode == 1:
            raise _Unmerged(MergeError.STEP_BRANCH_CHANGED,
                            "the step's index no longer matches its frozen review result")


async def commit_pending(path: Path, links: Sequence[str], message: str) -> str | None:
    """Commit everything pending in the checkout at ``path`` as Looper, but ``links`` (relative to its top level:
    the linked paths that are still links); the commit, or None when nothing was pending."""
    await _git(path, "add", "-A")
    if links:
        # A link is the local state of the directory it points to, never part of a result: not even one the Worker
        # committed (a directory-only ignore rule, such as node_modules/, does not match a link). One the Worker
        # replaced with files of its own is its change.
        await _git(path, "rm", "-r", "-q", "--cached", "--ignore-unmatch", "--", *(f":(literal){p}" for p in links))
    staged = await _git(path, "diff", "--cached", "--quiet", check=False)
    if staged.returncode not in (0, 1):
        raise _failed(staged, "diff")
    if staged.returncode == 0:
        return None
    await _git(path, "commit", "-q", "--no-verify", "--no-gpg-sign", "-m", message, identity=True)
    return await _rev(path, "HEAD")


def _existing_literal_paths(path: Path, chosen: Sequence[str]) -> list[str]:
    return [c for c in chosen if os.path.lexists(path / c[len(":(literal)"):])]


async def commit_paths(path: Path, paths: Sequence[str], links: Sequence[str], message: str) -> str | None:
    """Commit only ``paths`` (relative to the checkout's top level) as Looper, leaving every other change, staged or
    not, where it is; paths at or under ``links`` are never committed. The commit, or None when nothing changed."""
    linked = tuple(link.rstrip("/") for link in links)
    chosen = [f":(literal){p}" for p in paths if not any(p == link or p.startswith(f"{link}/") for link in linked)]
    if not chosen:
        return None
    # ``add`` refuses a path that is gone from both the working tree and the index (a staged rename's old path);
    # ``commit --only`` still records its removal.
    present = await asyncio.to_thread(_existing_literal_paths, path, chosen)
    if present:
        await _git(path, "add", "-A", "--", *present)
    staged = await _git(path, "diff", "--cached", "--quiet", "--", *chosen, check=False)
    if staged.returncode not in (0, 1):
        raise _failed(staged, "diff")
    if staged.returncode == 0:
        return None
    await _git(path, "commit", "-q", "--no-verify", "--no-gpg-sign", "--only", "-m", message, "--", *chosen,
               identity=True)
    return await _rev(path, "HEAD")


async def _close_step_branch(workspace: StepWorkspace, step_key: str,
                             links: Sequence[str]) -> tuple[StepWorkspace, str | None]:
    """Commit what the step's Worker left uncommitted, without ``links`` (the linked paths that are still links); the
    workspace with its result commit, and that commit."""
    path = Path(workspace.path)
    leftovers: str | None = None
    if await asyncio.to_thread((path / ".git").exists):
        head = await _git(path, "symbolic-ref", "-q", "HEAD", check=False)
        if head.text != f"refs/heads/{workspace.branch}":
            raise _Unmerged(MergeError.STEP_BRANCH_CHANGED,
                            f"the step's checkout is no longer on its branch {prompt_name(workspace.branch)}")
        leftovers = await commit_pending(path, [_in_worktree(workspace, p) for p in links],
                                         f"looper: commit what step {step_key} left uncommitted"
                                         + _trailers(workspace.task_id, step_key))
    tip = await _git(workspace.repo_dir, "rev-parse", "--verify", "-q", f"refs/heads/{workspace.branch}^{{commit}}",
                     check=False)
    if tip.returncode != 0:
        raise _Unmerged(MergeError.STEP_BRANCH_CHANGED, f"the step's branch {prompt_name(workspace.branch)} is gone")
    if not await _is_ancestor(workspace.repo_dir, workspace.base_commit, tip.text):
        raise _Unmerged(MergeError.STEP_BRANCH_CHANGED,
                        f"the step's branch {prompt_name(workspace.branch)} no longer contains its start "
                        f"{workspace.base_commit[:12]}: its commits were rewritten")
    return replace(workspace, result_commit=tip.text), leftovers


async def _merge_into_target(workspace: StepWorkspace, step_key: str, title: str,
                             save: Callable[[StepWorkspace], Awaitable[None]]) -> tuple[StepWorkspace, tuple[str, ...]]:
    repo, target, result = workspace.repo_dir, workspace.target, workspace.result_commit
    assert result is not None
    for _ in range(MERGE_ATTEMPTS):
        head_ref = await _git(repo, "symbolic-ref", "-q", "HEAD", check=False)
        if head_ref.text != workspace.target_branch:
            now_on = short_branch(head_ref.text) if head_ref.returncode == 0 else "a detached HEAD"
            raise _Unmerged(MergeError.BRANCH_CHANGED,
                            f"the task directory is on {prompt_name(now_on)}, not {prompt_name(target)}")
        head = await _rev(repo, "HEAD")
        if not await _is_ancestor(repo, workspace.base_commit, head):
            raise _Unmerged(MergeError.BRANCH_CHANGED,
                            f"{prompt_name(target)} no longer contains the step's start {workspace.base_commit[:12]}")
        if await _is_ancestor(repo, result, head):
            return workspace, ()  # nothing to merge: the step changed nothing, or its merge already landed
        computed = await _git(repo, "merge-tree", "--write-tree", "--name-only", "-z", head, result, check=False)
        fields = computed.fields
        if computed.returncode == 1:
            names: list[str] = []
            for name in fields[1:]:  # the conflicting paths, up to an empty field (messages follow)
                if not name:
                    break
                names.append(name)
            conflicts = list(dict.fromkeys(names))
            raise _Unmerged(MergeError.CONFLICT,
                            f"conflicts with {prompt_name(target)} in {_files_detail(conflicts)}", conflicts)
        if computed.returncode != 0:
            raise _failed(computed, "merge-tree")
        merge_commit = (await _git(
            repo, "commit-tree", "--no-gpg-sign", fields[0], "-p", head, "-p", result,
            "-m", f"looper: merge step {step_key}: {title}" + _trailers(workspace.task_id, step_key),
            identity=True)).text
        workspace = replace(workspace, merge_commit=merge_commit)
        await save(workspace)
        files = await _changed(repo, head, merge_commit)
        blocked = sorted(set(files) & set(await _pending(repo)))
        if blocked:
            raise _Unmerged(MergeError.LOCAL_CHANGES,
                            f"uncommitted changes in the task directory are in the way: {_files_detail(blocked)}",
                            blocked)
        moved = await _git(repo, "merge", "-q", "--ff-only", "--no-verify-signatures", merge_commit, check=False,
                           env={"GIT_REFLOG_ACTION": f"looper: merge step {step_key}"})
        if moved.returncode == 0:
            return workspace, tuple(files)
        if await _rev(repo, "HEAD") == head:
            raise _failed(moved, "merge")
        # The branch moved meanwhile: compute the merge again on its new tip.
    raise _Unmerged(MergeError.BRANCH_CHANGED, f"{prompt_name(target)} kept moving while the step was merged")


# --- Removing workspaces ---


def _remove_worktree_dir(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)
    _remove_empty(path.parent)


@git_safe.attributed
async def remove(workspace: StepWorkspace, *, keep_branch: bool = False) -> StepWorkspace:
    """Delete the workspace's worktree and, unless ``keep_branch``, its branch; removed when both are gone.

    A repository that no longer exists leaves only the directory to delete.
    """
    path = Path(workspace.path)
    if await asyncio.to_thread(Path(workspace.repo_dir).is_dir):
        await forget_worktree(workspace.repo_dir, path)
        if not keep_branch:
            await _git(workspace.repo_dir, "branch", "-D", workspace.branch, check=False)
    await asyncio.to_thread(_remove_worktree_dir, path)
    return workspace if keep_branch else replace(workspace, removed_at=now())


@git_safe.attributed
async def discard(workspace: StepWorkspace) -> StepWorkspace:
    """The user drops a workspace a task that is not running keeps: discarded, its directory and branch deleted.
    Raises ``IllegalTransition`` for one that is being or was merged, or is gone."""
    if not workspace.discardable:
        why = "gone" if workspace.removed_at is not None else workspace.state.value
        raise IllegalTransition(f"step workspace {workspace.id} is {why}; it cannot be discarded")
    if StepWorkspaceState.DISCARDED in ALLOWED_TRANSITIONS[workspace.state]:
        workspace = workspace.moved(StepWorkspaceState.DISCARDED)
    return await remove(workspace)


async def branch_exists(repo_dir: str, branch: str) -> bool:
    """Whether the repository still has the branch (``looper/…``, without ``refs/heads/``)."""
    try:
        run = await _git(repo_dir, "rev-parse", "--verify", "-q", f"refs/heads/{branch}", check=False)
    except GitError:
        return False
    return run.returncode == 0


async def branch_checked_out(repo_dir: str, branch: str) -> bool:
    """Whether a worktree has ``branch`` checked out (an exact ``branch refs/heads/…`` porcelain line).

    A failure is raised: treating it as free would let a caller add another worktree of the same branch.
    """
    run = await _git(repo_dir, "worktree", "list", "--porcelain", check=False)
    if run.returncode != 0:
        raise _failed(run, "worktree")
    needle = f"branch refs/heads/{branch}"
    return any(line == needle for line in run.text.splitlines())


def undo_commands(task_id: str, *, start_branch: str, start_commit: str,
                  merged: Sequence[tuple[str, str]]) -> list[dict[str, str]]:
    """The commands, run in the task directory, that undo what the task did to its branch (the RFC's section 8):
    ``merged`` is each merged step's label and merge commit, in order. Each one that changes a branch switches to the
    task's branch first, so it is right from whatever the task directory has checked out. Without the start, only
    the list and the steps'."""
    branch = short_branch(start_branch)
    q = shlex.quote
    on = f"git switch {q(branch)} && " if branch else ""
    commands = [{"what": f"List the task's commits on {branch or 'the branch'}",
                 "command": f"git log --first-parent --grep={q(f'^Looper-Task: {task_id}$')}"
                            + (f" {q(branch)}" if branch else "")}]
    commands += [{"what": f"Undo step {key}", "command": f"{on}git revert -m 1 {commit}"} for key, commit in merged]
    if start_commit and branch:
        commands += [
            {"what": "Undo the whole task, keeping its changes as uncommitted changes",
             "command": f"{on}git reset {start_commit}"},
            {"what": "Undo the whole task and drop its changes (and any other uncommitted change)",
             "command": f"{on}git reset --hard {start_commit}"},
            {"what": f"Move the task's commits to a new branch and put {branch} back where the task started",
             "command": f"git switch -c {q(f'{branch}-{task_id}')} {q(branch)} && "
                        f"git branch -f {q(branch)} {start_commit}"},
        ]
    return commands


def task_view(task_id: str, rows: Sequence[Mapping[str, Any]], *, start_branch: str, start_commit: str,
              step_keys: Mapping[str, str]) -> dict[str, Any]:
    """A task's workspaces as its page shows them: where its branch started (R), each workspace oldest first with
    its step's label, and the commands that undo the task's commits (``undo_commands``)."""
    found = [StepWorkspace.from_row(row) for row in rows]
    merged = [(step_keys.get(w.step_id) or w.step_id, w.merge_commit) for w in found
              if w.state is StepWorkspaceState.MERGED and w.merge_commit]
    return {
        "start": {"branch": short_branch(start_branch), "commit": start_commit} if start_commit else None,
        "workspaces": [{**w.view(), "step_key": step_keys.get(w.step_id) or ""} for w in found],
        "undo": undo_commands(task_id, start_branch=start_branch or (found[0].target_branch if found else ""),
                              start_commit=start_commit, merged=merged),
    }


async def forget_worktree(repo: str, path: Path) -> None:
    """Remove the worktree at ``path`` and the repository's record of it, even when its directory is already gone;
    not with ``git worktree prune``, which would also drop the records of the user's own worktrees whose
    directories are missing."""
    await _git(repo, "worktree", "remove", "--force", str(path), check=False)
    if await asyncio.to_thread(path.exists):  # git could not remove it: delete it, then the record it leaves
        await asyncio.to_thread(shutil.rmtree, path, ignore_errors=True)
        await _git(repo, "worktree", "remove", "--force", str(path), check=False)


def _remove_empty(directory: Path) -> None:
    try:
        directory.rmdir()
    except OSError:
        pass


async def remove_orphan(path: Path, *, keep_branch: bool = False) -> None:
    """Delete a worktree directory no row knows: through its repository when git still knows it, with its
    ``looper/`` branch unless ``keep_branch``."""
    if await asyncio.to_thread((path / ".git").is_file):
        common = await _git(path, "rev-parse", "--path-format=absolute", "--git-common-dir", check=False)
        branch = await _git(path, "symbolic-ref", "-q", "HEAD", check=False)
        if common.returncode == 0:
            repo = str(Path(common.text).parent)
            await forget_worktree(repo, path)
            if not keep_branch and branch.returncode == 0 and branch.text.startswith("refs/heads/looper/"):
                await _git(repo, "branch", "-D", short_branch(branch.text), check=False)
    await asyncio.to_thread(_remove_worktree_dir, path)


# --- A task's workspaces, and the sweep at startup ---


async def remove_task(task_id: str, *, pool: Any = None) -> int:
    """Remove every workspace of the task still there, branches included: the task completed, is deleted or is
    started over. Returns how many."""
    from ..db import step_workspaces as db_step_workspaces

    removed = 0
    for row in await db_step_workspaces.list_for_task(task_id, pool=pool):
        workspace = StepWorkspace.from_row(row)
        if workspace.removed_at is not None:
            continue
        if StepWorkspaceState.DISCARDED in ALLOWED_TRANSITIONS[workspace.state]:
            workspace = workspace.moved(StepWorkspaceState.DISCARDED)
        workspace = await remove(workspace)
        await db_step_workspaces.save(workspace.row(), pool=pool)
        removed += 1
    return removed


def _resolve_paths(paths: Sequence[str]) -> set[Path]:
    return {Path(p).resolve() for p in paths}


def _find_orphan_worktrees(root: Path, known: set[Path]) -> tuple[list[Path], list[Path]]:
    if not root.is_dir():
        return [], []
    orphans: list[Path] = []
    task_dirs: list[Path] = []
    for task_dir in sorted(p for p in root.iterdir() if p.is_dir()):
        task_dirs.append(task_dir)
        for path in sorted(p for p in task_dir.iterdir() if p.is_dir()):
            if path.resolve() not in known:
                orphans.append(path)
    return orphans, task_dirs


def _remove_empty_dirs(dirs: Sequence[Path]) -> None:
    for directory in dirs:
        _remove_empty(directory)


async def sweep(runtime_root: Path) -> int:
    """At startup: remove the workspaces no task keeps. A completed task keeps none; a running, stopped or failed
    one keeps those not merged (until it is started over or deleted); a directory no row knows goes. Returns how many
    were removed."""
    from ..db import step_workspaces as db_step_workspaces

    kept = await db_step_workspaces.list_kept()
    known = await asyncio.to_thread(_resolve_paths, [row["path"] for row in kept])
    removed = 0
    for row in kept:
        workspace = StepWorkspace.from_row(row)
        if row.get("task_status") == "completed":
            if StepWorkspaceState.DISCARDED in ALLOWED_TRANSITIONS[workspace.state]:
                workspace = workspace.moved(StepWorkspaceState.DISCARDED)
            workspace = await remove(workspace)
        elif workspace.state in (StepWorkspaceState.MERGED, StepWorkspaceState.DISCARDED) and \
                await asyncio.to_thread(Path(workspace.path).exists):
            # A merged one's commits are on the branch; a discarded one keeps its branch for its task.
            workspace = await remove(workspace, keep_branch=workspace.state is StepWorkspaceState.DISCARDED)
        else:
            continue
        await db_step_workspaces.save(workspace.row())
        removed += 1
    root = runtime_root / WORKTREES_DIR
    orphans, task_dirs = await asyncio.to_thread(_find_orphan_worktrees, root, known)
    for path in orphans:
        await remove_orphan(path)
        removed += 1
    if task_dirs:
        await asyncio.to_thread(_remove_empty_dirs, task_dirs)
    return removed
