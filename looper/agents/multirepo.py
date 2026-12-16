"""Multi-repo workspace groups: persistence, validation, atomic worktree provisioning,
cross-repo status aggregation, and dirty-safe cleanup.

Workspace group configurations are stored under ``system_settings["projects.workspace_groups"]``
keyed by ``project_id`` so no destructive schema migration is needed.

All local git invocations run through ``git_safe.spawn`` (argv-only, safe config overrides,
allowlisted environment, bounded with ``asyncio.timeout``). All filesystem checks and directory
operations run in worker threads via ``asyncio.to_thread`` so the event loop is never blocked.
"""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import re
import shutil
import stat
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from ..db import system_settings
from . import git_safe

logger = logging.getLogger(__name__)

SETTINGS_KEY = "projects.workspace_groups"
MAX_COMPANION_REPOS = 8
MAX_ROLE_CHARS = 32
MAX_DIFF_FILES = 50
CMD_TIMEOUT_SEC = 20.0
AGGREGATE_CONCURRENCY = 6

PRIMARY_ALIAS = "primary"
PROTECTED_BRANCHES = frozenset({"main", "master"})
_SYSTEM_ROOT_SYMLINKS = frozenset({"/tmp", "/var", "/etc"})

ALIAS_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
TASK_SLUG_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
BRANCH_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._/-]{0,127}$")
ROLE_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9 _.-]{0,31}$")

_GIT_READ_ENV = {
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_LITERAL_PATHSPECS": "0",
    "GIT_GLOB_PATHSPECS": "0",
    "GIT_NOGLOB_PATHSPECS": "0",
    "GIT_ICASE_PATHSPECS": "0",
}
_GIT_WRITE_ENV = {
    "GIT_MERGE_AUTOEDIT": "no",
    "GIT_LITERAL_PATHSPECS": "0",
    "GIT_GLOB_PATHSPECS": "0",
    "GIT_NOGLOB_PATHSPECS": "0",
    "GIT_ICASE_PATHSPECS": "0",
}


class MultiRepoError(ValueError):
    """Raised when multi-repo configuration, paths, or git arguments fail validation."""


@dataclass(frozen=True)
class _CmdResult:
    returncode: int
    stdout: bytes
    stderr: bytes

    @property
    def text(self) -> str:
        return self.stdout.decode("utf-8", "replace").strip()

    @property
    def err_text(self) -> str:
        return self.stderr.decode("utf-8", "replace").strip()


class _GitCmdError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _short_error(text: str, fallback: str) -> str:
    cleaned = " ".join(line.strip() for line in text.splitlines() if line.strip())
    return cleaned[:400] if cleaned else fallback


# ---------------------------------------------------------------------------
# Synchronous filesystem & validation helpers (invoked via asyncio.to_thread)
# ---------------------------------------------------------------------------


def validate_alias(raw: Any) -> str:
    if not isinstance(raw, str):
        raise MultiRepoError("repository alias must be a string")
    alias = raw.strip()
    if not ALIAS_RE.fullmatch(alias):
        raise MultiRepoError(
            f"invalid repository alias {raw!r}: must match ^[a-z0-9][a-z0-9_-]{{0,31}}$"
        )
    if alias == PRIMARY_ALIAS:
        raise MultiRepoError("'primary' is reserved for the project's primary repository")
    return alias


def validate_task_slug(raw: Any) -> str:
    if not isinstance(raw, str):
        raise MultiRepoError("task_slug must be a string")
    slug = raw.strip()
    if not TASK_SLUG_RE.fullmatch(slug) or ".." in slug or "/" in slug or "\\" in slug:
        raise MultiRepoError(
            f"invalid task_slug {raw!r}: must match ^[a-zA-Z0-9][a-zA-Z0-9._-]{{0,63}}$ without '..'"
        )
    return slug


def validate_branch_name(raw: Any, *, allow_protected: bool = True) -> str:
    if not isinstance(raw, str):
        raise MultiRepoError("branch name must be a string")
    branch = raw.strip()
    if (
        not branch
        or not BRANCH_RE.fullmatch(branch)
        or ".." in branch
        or "@{" in branch
        or "//" in branch
        or branch.endswith("/")
        or branch.endswith(".")
        or branch.endswith(".lock")
        or "/." in branch
    ):
        raise MultiRepoError(f"invalid branch name: {raw!r}")
    if not allow_protected and branch in PROTECTED_BRANCHES:
        raise MultiRepoError(f"refused to use protected branch '{branch}' for task worktrees")
    return branch


def validate_role(raw: Any) -> str:
    if raw is None:
        return "companion"
    if not isinstance(raw, str):
        raise MultiRepoError("role must be a string")
    role = raw.strip()
    if not role:
        return "companion"
    if len(role) > MAX_ROLE_CHARS or not ROLE_RE.fullmatch(role):
        raise MultiRepoError(f"invalid repository role: {raw!r}")
    return role


def _check_path_syntax(raw: Any, *, label: str) -> str:
    if not isinstance(raw, str):
        raise MultiRepoError(f"{label} must be a string")
    text = raw.strip()
    if not text:
        raise MultiRepoError(f"{label} must not be empty")
    if "\x00" in text or "\n" in text or "\r" in text:
        raise MultiRepoError(f"{label} contains control characters")
    expanded = os.path.expanduser(text)
    if not os.path.isabs(expanded):
        raise MultiRepoError(f"{label} must be an absolute path")
    if ".." in Path(expanded).parts:
        raise MultiRepoError(f"{label} must not contain '..' segments")
    return expanded


def _check_no_user_symlinks_sync(path_str: str, *, label: str, require_exists: bool) -> str:
    """Reject symlink targets (``O_NOFOLLOW``) and non-system intermediate symlinks."""
    normalized = os.path.normpath(path_str)
    parts = Path(normalized).parts
    current = Path(parts[0])
    for idx, part in enumerate(parts[1:], start=1):
        current = current / part
        current_str = str(current)
        if not os.path.lexists(current_str):
            if require_exists:
                raise MultiRepoError(f"{label} does not exist: {normalized}")
            break
        if os.path.islink(current_str):
            # On macOS, /tmp, /var, /etc are OS root symlinks into /private/*.
            # Any symlink at the final component or deeper than OS root links is refused.
            is_final = idx == len(parts) - 1
            if is_final or current_str not in _SYSTEM_ROOT_SYMLINKS:
                raise MultiRepoError(f"{label} must not be or traverse a symlink: {normalized}")

    if require_exists:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_DIRECTORY", 0)
        try:
            fd = os.open(normalized, flags)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise MultiRepoError(f"{label} must not be a symlink: {normalized}") from None
            if exc.errno == errno.ENOTDIR:
                raise MultiRepoError(f"{label} is not a directory: {normalized}") from None
            if exc.errno == errno.ENOENT:
                raise MultiRepoError(f"{label} does not exist: {normalized}") from None
            raise MultiRepoError(f"cannot open {label}: {exc.strerror or exc}") from None
        try:
            info = os.fstat(fd)
            if not stat.S_ISDIR(info.st_mode):
                raise MultiRepoError(f"{label} is not a directory: {normalized}")
        finally:
            os.close(fd)

        dot_git = os.path.join(normalized, ".git")
        if os.path.lexists(dot_git) and os.path.islink(dot_git):
            raise MultiRepoError(f"{label} has a symlinked .git entry: {normalized}")

    return os.path.realpath(normalized)


def _validate_repo_dir_sync(raw_path: Any) -> str:
    expanded = _check_path_syntax(raw_path, label="repository path")
    return _check_no_user_symlinks_sync(expanded, label="repository path", require_exists=True)


def _validate_worktree_base_sync(raw_path: Any) -> str:
    expanded = _check_path_syntax(raw_path, label="worktree_base")
    return _check_no_user_symlinks_sync(expanded, label="worktree_base", require_exists=False)


def _ensure_dir_no_symlink_sync(path: Path, boundary: Path) -> None:
    real_boundary = Path(os.path.realpath(boundary))
    real_boundary.mkdir(parents=True, exist_ok=True)
    resolved_target = Path(os.path.realpath(path))
    if resolved_target != real_boundary and not resolved_target.is_relative_to(real_boundary):
        raise MultiRepoError(f"target path escapes worktree_base boundary: {path}")
    # Check each existing component between boundary and target for symlinks.
    rel = path.relative_to(boundary) if path.is_relative_to(boundary) else None
    if rel is not None:
        cur = real_boundary
        for part in rel.parts:
            cur = cur / part
            if os.path.lexists(cur) and os.path.islink(cur):
                raise MultiRepoError(f"refused to traverse symlink inside worktree_base: {cur}")
    path.mkdir(parents=True, exist_ok=True)


def _path_exists_sync(path: Path) -> bool:
    return os.path.lexists(path)


def _path_is_dir_sync(path: Path) -> bool:
    return path.is_dir() and not path.is_symlink()


def _realpath_sync(path: str | Path) -> str:
    return os.path.realpath(path)


def _remove_tree_sync(path: Path) -> None:
    if os.path.lexists(path):
        shutil.rmtree(path, ignore_errors=True)


def _remove_dir_if_empty_sync(path: Path) -> None:
    try:
        if path.is_dir() and not any(path.iterdir()):
            path.rmdir()
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Safe async git subprocess runner
# ---------------------------------------------------------------------------


async def _run_git(
    cwd: str | Path,
    *args: str,
    env: Mapping[str, str] | None = None,
    timeout: float = CMD_TIMEOUT_SEC,
) -> _CmdResult:
    if not await asyncio.to_thread(_path_is_dir_sync, Path(cwd)):
        raise _GitCmdError("directory_missing")
    try:
        process = await git_safe.spawn(
            cwd,
            *args,
            extra_env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        raise _GitCmdError("git_not_installed") from None
    except git_safe.RepositoryRefused as exc:
        raise _GitCmdError(f"repository_refused:{exc.reason}") from None
    except (TimeoutError, subprocess.TimeoutExpired):
        raise _GitCmdError("git_timeout") from None
    try:
        async with asyncio.timeout(timeout):
            stdout, stderr = await process.communicate()
    except TimeoutError:
        process.kill()
        await process.wait()
        raise _GitCmdError("git_timeout") from None
    try:
        await git_safe.recheck_async(process)
    except git_safe.RepositoryRefused as exc:
        raise _GitCmdError(f"repository_refused:{exc.reason}") from None
    return _CmdResult(process.returncode or 0, stdout, stderr)


async def _verify_git_repo_root(canonical_path: str) -> None:
    """Confirm ``canonical_path`` is a valid git repository top-level directory."""
    try:
        res = await _run_git(canonical_path, "rev-parse", "--show-toplevel", env=_GIT_READ_ENV)
    except _GitCmdError as exc:
        raise MultiRepoError(f"not a valid git repository ({exc.reason}): {canonical_path}") from None
    if res.returncode != 0 or not res.text:
        raise MultiRepoError(f"not a valid git repository: {canonical_path}")
    top_real = await asyncio.to_thread(_realpath_sync, res.text)
    if top_real != canonical_path:
        raise MultiRepoError(
            f"path must be the git repository root, not a subdirectory: {canonical_path}"
        )


async def _detect_current_branch(repo_path: str | Path) -> str | None:
    res = await _run_git(repo_path, "symbolic-ref", "--quiet", "--short", "HEAD", env=_GIT_READ_ENV)
    if res.returncode == 0 and res.text:
        return res.text
    return None


async def _detect_default_branch(repo_path: str | Path) -> str:
    origin_head = await _run_git(
        repo_path, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD", env=_GIT_READ_ENV
    )
    if origin_head.returncode == 0 and origin_head.text:
        return origin_head.text.removeprefix("origin/")
    for candidate in ("main", "master"):
        for ref in (f"refs/heads/{candidate}", f"refs/remotes/origin/{candidate}"):
            check = await _run_git(
                repo_path, "show-ref", "--verify", "--quiet", "--", ref, env=_GIT_READ_ENV
            )
            if check.returncode == 0:
                return candidate
    current = await _detect_current_branch(repo_path)
    return current or "main"


async def _compute_ahead_behind(
    repo_path: str | Path,
    branch: str | None,
    base_branch: str | None,
) -> tuple[int, int]:
    upstream = await _run_git(
        repo_path, "rev-list", "--left-right", "--count", "@{upstream}...HEAD", env=_GIT_READ_ENV
    )
    if upstream.returncode == 0:
        parts = upstream.text.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            return int(parts[1]), int(parts[0])
    if base_branch and branch and branch != base_branch:
        for base_ref in (f"refs/remotes/origin/{base_branch}", f"refs/heads/{base_branch}"):
            exists = await _run_git(
                repo_path, "show-ref", "--verify", "--quiet", "--", base_ref, env=_GIT_READ_ENV
            )
            if exists.returncode != 0:
                continue
            counts = await _run_git(
                repo_path, "rev-list", "--left-right", "--count", f"{base_ref}...HEAD", env=_GIT_READ_ENV
            )
            if counts.returncode == 0:
                parts = counts.text.split()
                if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                    return int(parts[1]), int(parts[0])
            break
    return 0, 0


def _parse_porcelain_status(data: bytes, *, limit: int = MAX_DIFF_FILES) -> dict[str, Any]:
    """Parse ``git status --porcelain=v1 -z`` into dirty counts and a bounded file list."""
    code_map = {
        "A": "added",
        "M": "modified",
        "D": "deleted",
        "R": "renamed",
        "C": "copied",
        "T": "type_changed",
        "U": "conflicted",
        "?": "untracked",
    }
    fields: list[str] = []
    start = 0
    while start < len(data):
        end = data.find(b"\0", start)
        if end < 0:
            break
        fields.append(data[start:end].decode("utf-8", "surrogateescape"))
        start = end + 1

    staged_count = 0
    unstaged_count = 0
    untracked_count = 0
    files: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    idx = 0
    while idx < len(fields):
        record = fields[idx]
        idx += 1
        if len(record) < 4:
            continue
        xy, raw_path = record[:2], record[3:]
        if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
            idx += 1
        posix = PurePosixPath(raw_path)
        if not raw_path or posix.is_absolute() or ".." in posix.parts:
            continue
        rel = posix.as_posix()
        if xy == "??":
            untracked_count += 1
            status, staged = "untracked", False
        elif "U" in xy or xy in ("AA", "DD"):
            unstaged_count += 1
            status, staged = "conflicted", False
        else:
            has_staged = xy[0] not in (" ", "?")
            has_unstaged = xy[1] not in (" ", "?")
            if has_staged:
                staged_count += 1
            if has_unstaged:
                unstaged_count += 1
            staged = has_staged
            code = next((c for c in xy if c in "RC"), None) or xy.strip()[:1]
            status = code_map.get(code, "unknown")
        if rel not in seen_paths:
            seen_paths.add(rel)
            if len(files) < limit:
                files.append({"path": rel, "status": status, "staged": staged})

    dirty_count = len(seen_paths)
    return {
        "staged_count": staged_count,
        "unstaged_count": unstaged_count,
        "untracked_count": untracked_count,
        "dirty_count": dirty_count,
        "clean": dirty_count == 0,
        "files": files,
    }


# ---------------------------------------------------------------------------
# Persistence in system_settings["projects.workspace_groups"]
# ---------------------------------------------------------------------------


def _parse_store(raw: str | None) -> dict[str, dict[str, Any]]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for pid, entry in parsed.items():
        if not isinstance(pid, str) or not isinstance(entry, dict):
            continue
        repos_raw = entry.get("companion_repos")
        repos: list[dict[str, str]] = []
        if isinstance(repos_raw, list):
            for item in repos_raw:
                if not isinstance(item, dict):
                    continue
                alias = str(item.get("alias") or "").strip()
                path = str(item.get("path") or "").strip()
                default_branch = str(item.get("default_branch") or "main").strip() or "main"
                role = str(item.get("role") or "companion").strip() or "companion"
                if alias and path:
                    repos.append({
                        "alias": alias,
                        "path": path,
                        "default_branch": default_branch,
                        "role": role,
                    })
        wt_base = entry.get("worktree_base")
        out[pid] = {
            "companion_repos": repos,
            "worktree_base": str(wt_base).strip() if isinstance(wt_base, str) and wt_base.strip() else None,
        }
    return out


async def get_workspace_group(
    project_id: str,
    *,
    project_work_dir: str | None = None,
    pool: Any = None,
) -> dict[str, Any]:
    """Read a project's configured companion repositories from ``system_settings``."""
    stored = await system_settings.get_settings([SETTINGS_KEY], pool=pool)
    groups = _parse_store(stored.get(SETTINGS_KEY))
    entry = groups.get(project_id) or {"companion_repos": [], "worktree_base": None}
    return {
        "project_id": project_id,
        "primary_work_dir": str(project_work_dir) if project_work_dir else None,
        "companion_repos": list(entry["companion_repos"]),
        "worktree_base": entry.get("worktree_base"),
    }


@git_safe.attributed
async def set_workspace_group(
    project_id: str,
    companion_repos: Sequence[Mapping[str, Any]],
    *,
    worktree_base: str | None = None,
    project_work_dir: str | None = None,
    pool: Any = None,
) -> dict[str, Any]:
    """Validate and persist a project's multi-repo workspace group."""
    if not isinstance(companion_repos, Sequence) or isinstance(companion_repos, (str, bytes)):
        raise MultiRepoError("companion_repos must be a list")
    if len(companion_repos) > MAX_COMPANION_REPOS:
        raise MultiRepoError(f"at most {MAX_COMPANION_REPOS} companion repositories are allowed")

    primary_real: str | None = None
    if project_work_dir and str(project_work_dir).strip():
        if await asyncio.to_thread(_path_exists_sync, Path(project_work_dir)):
            primary_real = await asyncio.to_thread(_realpath_sync, project_work_dir)

    validated_base: str | None = None
    if worktree_base is not None and str(worktree_base).strip():
        validated_base = await asyncio.to_thread(_validate_worktree_base_sync, worktree_base)

    seen_aliases: set[str] = set()
    seen_paths: set[str] = set()
    normalized_repos: list[dict[str, str]] = []

    for item in companion_repos:
        if not isinstance(item, Mapping):
            raise MultiRepoError("each companion repository entry must be an object")
        alias = validate_alias(item.get("alias"))
        if alias in seen_aliases:
            raise MultiRepoError(f"duplicate repository alias: '{alias}'")
        canonical_path = await asyncio.to_thread(_validate_repo_dir_sync, item.get("path"))
        if primary_real is not None and canonical_path == primary_real:
            raise MultiRepoError(
                f"companion repository '{alias}' duplicates the project's primary directory"
            )
        if canonical_path in seen_paths:
            raise MultiRepoError(f"duplicate repository path: {canonical_path}")

        await _verify_git_repo_root(canonical_path)

        raw_branch = item.get("default_branch")
        if raw_branch is not None and str(raw_branch).strip():
            default_branch = validate_branch_name(raw_branch, allow_protected=True)
        else:
            default_branch = await _detect_default_branch(canonical_path)

        role = validate_role(item.get("role"))

        seen_aliases.add(alias)
        seen_paths.add(canonical_path)
        normalized_repos.append({
            "alias": alias,
            "path": canonical_path,
            "default_branch": default_branch,
            "role": role,
        })

    def _updater(current_raw: str | None) -> str | None:
        store = _parse_store(current_raw)
        if not normalized_repos and validated_base is None:
            store.pop(project_id, None)
        else:
            store[project_id] = {
                "companion_repos": normalized_repos,
                "worktree_base": validated_base,
            }
        return json.dumps(store, sort_keys=True) if store else None

    await system_settings.update_setting(SETTINGS_KEY, _updater, pool=pool)
    return {
        "project_id": project_id,
        "primary_work_dir": str(project_work_dir) if project_work_dir else None,
        "companion_repos": normalized_repos,
        "worktree_base": validated_base,
    }


# ---------------------------------------------------------------------------
# Worktree base resolution & repo target assembly
# ---------------------------------------------------------------------------


async def _resolve_worktree_base(
    explicit_base: str | None,
    group_base: str | None,
    *,
    runtime_root: str | Path | None = None,
    project_work_dir: str | None = None,
) -> Path:
    candidate = explicit_base if (explicit_base and explicit_base.strip()) else group_base
    if candidate:
        resolved = await asyncio.to_thread(_validate_worktree_base_sync, candidate)
        return Path(resolved)
    if runtime_root:
        root_real = await asyncio.to_thread(_realpath_sync, str(runtime_root))
        return Path(root_real) / "worktrees" / "groups"
    if project_work_dir:
        proj_real = await asyncio.to_thread(_realpath_sync, project_work_dir)
        return Path(proj_real).parent / ".looper-worktrees"
    raise MultiRepoError("worktree_base is required when neither runtime_root nor project_work_dir is set")


async def _build_repo_targets(
    project_id: str,
    *,
    include_primary: bool,
    project_work_dir: str | None,
    pool: Any = None,
) -> tuple[list[dict[str, Any]], str | None]:
    group = await get_workspace_group(project_id, project_work_dir=project_work_dir, pool=pool)
    targets: list[dict[str, Any]] = []
    if include_primary and project_work_dir and str(project_work_dir).strip():
        if await asyncio.to_thread(_path_is_dir_sync, Path(project_work_dir)):
            primary_real = await asyncio.to_thread(_realpath_sync, project_work_dir)
            try:
                await _verify_git_repo_root(primary_real)
                primary_branch = await _detect_default_branch(primary_real)
                targets.append({
                    "alias": PRIMARY_ALIAS,
                    "path": primary_real,
                    "default_branch": primary_branch,
                    "role": "primary",
                    "is_primary": True,
                })
            except MultiRepoError:
                # Primary project directory might not be a git root; skip primary if non-git.
                pass
    for repo in group["companion_repos"]:
        targets.append({
            "alias": repo["alias"],
            "path": repo["path"],
            "default_branch": repo["default_branch"],
            "role": repo["role"],
            "is_primary": False,
        })
    return targets, group.get("worktree_base")


# ---------------------------------------------------------------------------
# Atomic aligned worktree provisioning with rollback
# ---------------------------------------------------------------------------


async def _rollback_provisioned(
    created: Sequence[Mapping[str, Any]],
    slug_dir: Path,
) -> tuple[list[str], list[str]]:
    rolled_back: list[str] = []
    rollback_errors: list[str] = []
    for entry in reversed(created):
        alias = str(entry["alias"])
        repo_path = str(entry["repo_path"])
        wt_path = Path(str(entry["worktree_path"]))
        branch = str(entry["branch"])
        created_branch = bool(entry["created_branch"])
        entry_ok = True
        try:
            rm = await _run_git(repo_path, "worktree", "remove", "--force", str(wt_path), env=_GIT_WRITE_ENV)
            if rm.returncode != 0 and await asyncio.to_thread(_path_exists_sync, wt_path):
                await asyncio.to_thread(_remove_tree_sync, wt_path)
            await _run_git(repo_path, "worktree", "prune", env=_GIT_WRITE_ENV)
            if created_branch:
                br = await _run_git(repo_path, "branch", "-D", branch, env=_GIT_WRITE_ENV)
                if br.returncode != 0:
                    entry_ok = False
                    rollback_errors.append(
                        f"{alias}: failed to delete branch '{branch}': {_short_error(br.err_text, 'git branch -D failed')}"
                    )
        except _GitCmdError as exc:
            entry_ok = False
            await asyncio.to_thread(_remove_tree_sync, wt_path)
            rollback_errors.append(f"{alias}: rollback git error ({exc.reason})")
        if entry_ok:
            rolled_back.append(alias)
    await asyncio.to_thread(_remove_dir_if_empty_sync, slug_dir)
    return rolled_back, rollback_errors


@git_safe.attributed
async def provision_task_worktrees(
    project_id: str,
    *,
    task_slug: str,
    branch: str | None = None,
    worktree_base: str | None = None,
    include_primary: bool = True,
    project_work_dir: str | None = None,
    runtime_root: str | Path | None = None,
    pool: Any = None,
) -> dict[str, Any]:
    """Atomically provision aligned git worktrees across all repos in a workspace group.

    Worktrees are placed under ``<worktree_base>/<task_slug>/<alias>`` on branch
    ``branch`` (default ``codex/<task_slug>``). If ANY repository fails to provision,
    every worktree and branch created earlier in this call is rolled back cleanly.
    """
    slug = validate_task_slug(task_slug)
    target_branch = (
        validate_branch_name(branch, allow_protected=False)
        if branch and branch.strip()
        else validate_branch_name(f"codex/{slug}", allow_protected=False)
    )
    targets, group_base = await _build_repo_targets(
        project_id,
        include_primary=include_primary,
        project_work_dir=project_work_dir,
        pool=pool,
    )
    if not targets:
        raise MultiRepoError("no git repositories configured in this project's workspace group")

    base_dir = await _resolve_worktree_base(
        worktree_base,
        group_base,
        runtime_root=runtime_root,
        project_work_dir=project_work_dir,
    )
    slug_dir = base_dir / slug
    await asyncio.to_thread(_ensure_dir_no_symlink_sync, slug_dir, base_dir)

    created: list[dict[str, Any]] = []

    for repo in targets:
        alias = str(repo["alias"])
        repo_path = str(repo["path"])
        default_branch = str(repo["default_branch"] or "")
        role = str(repo["role"])
        wt_path = slug_dir / alias

        fail_reason: str | None = None
        created_branch = False

        if await asyncio.to_thread(_path_exists_sync, wt_path):
            fail_reason = f"worktree path already exists: {wt_path}"
        else:
            try:
                # Re-verify repo directory is still a valid, non-symlinked git repo.
                canonical = await asyncio.to_thread(_validate_repo_dir_sync, repo_path)
                await _verify_git_repo_root(canonical)

                branch_check = await _run_git(
                    canonical,
                    "show-ref",
                    "--verify",
                    "--quiet",
                    "--",
                    f"refs/heads/{target_branch}",
                    env=_GIT_READ_ENV,
                )
                if branch_check.returncode == 0:
                    add_res = await _run_git(
                        canonical, "worktree", "add", str(wt_path), target_branch, env=_GIT_WRITE_ENV
                    )
                    if add_res.returncode != 0:
                        fail_reason = _short_error(
                            add_res.err_text, f"git worktree add failed (exit {add_res.returncode})"
                        )
                else:
                    base_ref: str | None = None
                    if default_branch:
                        for candidate_ref in (
                            f"refs/heads/{default_branch}",
                            f"refs/remotes/origin/{default_branch}",
                        ):
                            ref_res = await _run_git(
                                canonical,
                                "show-ref",
                                "--verify",
                                "--quiet",
                                "--",
                                candidate_ref,
                                env=_GIT_READ_ENV,
                            )
                            if ref_res.returncode == 0:
                                base_ref = candidate_ref
                                break
                        if base_ref is None:
                            fail_reason = f"base branch '{default_branch}' not found in repository '{alias}'"
                    else:
                        base_ref = "HEAD"

                    if fail_reason is None and base_ref is not None:
                        add_res = await _run_git(
                            canonical,
                            "worktree",
                            "add",
                            "-b",
                            target_branch,
                            str(wt_path),
                            base_ref,
                            env=_GIT_WRITE_ENV,
                        )
                        if add_res.returncode != 0:
                            fail_reason = _short_error(
                                add_res.err_text, f"git worktree add failed (exit {add_res.returncode})"
                            )
                        else:
                            created_branch = True
            except (MultiRepoError, _GitCmdError) as exc:
                fail_reason = str(exc)

        if fail_reason is not None:
            rolled_back, rollback_errors = await _rollback_provisioned(created, slug_dir)
            return {
                "ok": False,
                "project_id": project_id,
                "task_slug": slug,
                "branch": target_branch,
                "worktree_base": str(base_dir),
                "worktrees": [],
                "failed_alias": alias,
                "error": f"{alias}: {fail_reason}",
                "rolled_back": rolled_back,
                "rollback_errors": rollback_errors,
            }

        created.append({
            "alias": alias,
            "repo_path": repo_path,
            "worktree_path": str(wt_path),
            "branch": target_branch,
            "default_branch": default_branch or "main",
            "role": role,
            "created_branch": created_branch,
        })

    return {
        "ok": True,
        "project_id": project_id,
        "task_slug": slug,
        "branch": target_branch,
        "worktree_base": str(base_dir),
        "worktrees": created,
        "failed_alias": None,
        "error": None,
        "rolled_back": [],
        "rollback_errors": [],
    }


# ---------------------------------------------------------------------------
# Cross-repo aggregated git status & diff summary
# ---------------------------------------------------------------------------


async def _inspect_single_repo(
    repo: Mapping[str, Any],
    *,
    slug_dir: Path | None,
    sem: asyncio.Semaphore,
) -> dict[str, Any]:
    alias = str(repo["alias"])
    repo_path = str(repo["path"])
    default_branch = str(repo["default_branch"] or "main")
    role = str(repo["role"])
    is_primary = bool(repo.get("is_primary", False))

    worktree_path: str | None = None
    worktree_active = False
    active_path = repo_path

    if slug_dir is not None:
        candidate = slug_dir / alias
        if await asyncio.to_thread(_path_is_dir_sync, candidate):
            worktree_path = str(candidate)
            worktree_active = True
            active_path = worktree_path

    base_entry: dict[str, Any] = {
        "alias": alias,
        "role": role,
        "is_primary": is_primary,
        "repo_path": repo_path,
        "active_path": active_path,
        "worktree_path": worktree_path,
        "worktree_active": worktree_active,
        "ok": False,
        "error": None,
        "branch": None,
        "default_branch": default_branch,
        "staged_count": 0,
        "unstaged_count": 0,
        "untracked_count": 0,
        "dirty_count": 0,
        "clean": True,
        "ahead": 0,
        "behind": 0,
        "diff_summary": "",
        "files": [],
    }

    async with sem:
        try:
            branch = await _detect_current_branch(active_path)
            ahead, behind = await _compute_ahead_behind(active_path, branch, default_branch)
            status_res = await _run_git(
                active_path,
                "status",
                "--porcelain=v1",
                "-z",
                "--untracked-files=all",
                env=_GIT_READ_ENV,
            )
            if status_res.returncode != 0:
                return {**base_entry, "error": _short_error(status_res.err_text, "git status failed")}
            parsed = _parse_porcelain_status(status_res.stdout, limit=MAX_DIFF_FILES)

            diff_res = await _run_git(active_path, "diff", "--shortstat", "HEAD", env=_GIT_READ_ENV)
            if diff_res.returncode != 0:
                diff_res = await _run_git(active_path, "diff", "--shortstat", env=_GIT_READ_ENV)
            diff_summary = diff_res.text if diff_res.returncode == 0 else ""

            return {
                **base_entry,
                "ok": True,
                "branch": branch,
                "staged_count": parsed["staged_count"],
                "unstaged_count": parsed["unstaged_count"],
                "untracked_count": parsed["untracked_count"],
                "dirty_count": parsed["dirty_count"],
                "clean": parsed["clean"],
                "ahead": ahead,
                "behind": behind,
                "diff_summary": diff_summary,
                "files": parsed["files"],
            }
        except _GitCmdError as exc:
            return {**base_entry, "error": exc.reason}


@git_safe.attributed
async def aggregate_status(
    project_id: str,
    *,
    task_slug: str | None = None,
    worktree_base: str | None = None,
    project_work_dir: str | None = None,
    runtime_root: str | Path | None = None,
    pool: Any = None,
) -> dict[str, Any]:
    """Concurrently gather git branch, dirty counts, ahead/behind, and diff summaries across all repos."""
    slug: str | None = validate_task_slug(task_slug) if task_slug and task_slug.strip() else None
    targets, group_base = await _build_repo_targets(
        project_id,
        include_primary=True,
        project_work_dir=project_work_dir,
        pool=pool,
    )
    resolved_base: Path | None = None
    if slug is not None:
        try:
            resolved_base = await _resolve_worktree_base(
                worktree_base,
                group_base,
                runtime_root=runtime_root,
                project_work_dir=project_work_dir,
            )
        except MultiRepoError:
            resolved_base = None
    elif worktree_base or group_base:
        try:
            resolved_base = await _resolve_worktree_base(
                worktree_base,
                group_base,
                runtime_root=runtime_root,
                project_work_dir=project_work_dir,
            )
        except MultiRepoError:
            resolved_base = None

    slug_dir = (resolved_base / slug) if (resolved_base is not None and slug is not None) else None
    sem = asyncio.Semaphore(AGGREGATE_CONCURRENCY)
    repos = list(
        await asyncio.gather(
            *(_inspect_single_repo(repo, slug_dir=slug_dir, sem=sem) for repo in targets)
        )
    )

    ok_branches = {r["branch"] for r in repos if r["ok"] and r["branch"]}
    ok_count = sum(1 for r in repos if r["ok"])
    branch_aligned = ok_count > 0 and len(ok_branches) == 1 and all(
        r["branch"] is not None for r in repos if r["ok"]
    )
    dirty_repos = sum(1 for r in repos if r["ok"] and not r["clean"])
    provisioned_count = sum(1 for r in repos if r["worktree_active"])

    return {
        "project_id": project_id,
        "task_slug": slug,
        "worktree_base": str(resolved_base) if resolved_base is not None else None,
        "branch_aligned": branch_aligned,
        "dirty_repos": dirty_repos,
        "total_repos": len(repos),
        "provisioned_count": provisioned_count,
        "repos": repos,
    }


# ---------------------------------------------------------------------------
# Safe worktree cleanup with dirty protection
# ---------------------------------------------------------------------------


@git_safe.attributed
async def cleanup_task_worktrees(
    project_id: str,
    *,
    task_slug: str,
    force: bool = False,
    delete_branch: bool = False,
    branch: str | None = None,
    worktree_base: str | None = None,
    include_primary: bool = True,
    project_work_dir: str | None = None,
    runtime_root: str | Path | None = None,
    pool: Any = None,
) -> dict[str, Any]:
    """Safely remove provisioned task worktrees across a workspace group.

    Refuses to remove any worktree with uncommitted/untracked changes unless ``force=True``.
    Always runs ``git worktree prune`` after removal and reports per-repo status.
    """
    slug = validate_task_slug(task_slug)
    expected_branch = (
        validate_branch_name(branch, allow_protected=False)
        if branch and branch.strip()
        else validate_branch_name(f"codex/{slug}", allow_protected=False)
    )
    targets, group_base = await _build_repo_targets(
        project_id,
        include_primary=include_primary,
        project_work_dir=project_work_dir,
        pool=pool,
    )
    base_dir = await _resolve_worktree_base(
        worktree_base,
        group_base,
        runtime_root=runtime_root,
        project_work_dir=project_work_dir,
    )
    slug_dir = base_dir / slug

    results: list[dict[str, Any]] = []
    all_ok = True

    for repo in targets:
        alias = str(repo["alias"])
        repo_path = str(repo["path"])
        wt_path = slug_dir / alias

        if not await asyncio.to_thread(_path_exists_sync, wt_path):
            try:
                await _run_git(repo_path, "worktree", "prune", env=_GIT_WRITE_ENV)
            except _GitCmdError:
                pass
            results.append({
                "alias": alias,
                "worktree_path": str(wt_path),
                "status": "not_found",
                "dirty_count": 0,
                "branch_deleted": False,
                "error": None,
            })
            continue

        try:
            # Verify worktree path is not a symlink escape before operating on it.
            await asyncio.to_thread(_check_no_user_symlinks_sync, str(wt_path), label="worktree path", require_exists=True)

            status_res = await _run_git(
                wt_path,
                "status",
                "--porcelain=v1",
                "-z",
                "--untracked-files=all",
                env=_GIT_READ_ENV,
            )
            if status_res.returncode != 0:
                all_ok = False
                results.append({
                    "alias": alias,
                    "worktree_path": str(wt_path),
                    "status": "error",
                    "dirty_count": 0,
                    "branch_deleted": False,
                    "error": _short_error(status_res.err_text, "failed to inspect worktree cleanliness"),
                })
                continue

            parsed = _parse_porcelain_status(status_res.stdout, limit=1)
            dirty_count = int(parsed["dirty_count"])
            if dirty_count > 0 and not force:
                all_ok = False
                results.append({
                    "alias": alias,
                    "worktree_path": str(wt_path),
                    "status": "refused_dirty",
                    "dirty_count": dirty_count,
                    "branch_deleted": False,
                    "error": f"worktree has {dirty_count} uncommitted change(s); pass force=true to remove",
                })
                continue

            current_branch = await _detect_current_branch(wt_path)
            rm_args = ["worktree", "remove"]
            if force:
                rm_args.append("--force")
            rm_args.append(str(wt_path))
            rm_res = await _run_git(repo_path, *rm_args, env=_GIT_WRITE_ENV)
            if rm_res.returncode != 0:
                all_ok = False
                results.append({
                    "alias": alias,
                    "worktree_path": str(wt_path),
                    "status": "error",
                    "dirty_count": dirty_count,
                    "branch_deleted": False,
                    "error": _short_error(rm_res.err_text, f"git worktree remove failed (exit {rm_res.returncode})"),
                })
                continue

            await _run_git(repo_path, "worktree", "prune", env=_GIT_WRITE_ENV)

            branch_deleted = False
            if delete_branch and current_branch == expected_branch and current_branch not in PROTECTED_BRANCHES:
                flag = "-D" if force else "-d"
                br_res = await _run_git(repo_path, "branch", flag, current_branch, env=_GIT_WRITE_ENV)
                branch_deleted = br_res.returncode == 0

            results.append({
                "alias": alias,
                "worktree_path": str(wt_path),
                "status": "removed",
                "dirty_count": dirty_count,
                "branch_deleted": branch_deleted,
                "error": None,
            })
        except (MultiRepoError, _GitCmdError) as exc:
            all_ok = False
            results.append({
                "alias": alias,
                "worktree_path": str(wt_path),
                "status": "error",
                "dirty_count": 0,
                "branch_deleted": False,
                "error": str(exc),
            })

    await asyncio.to_thread(_remove_dir_if_empty_sync, slug_dir)
    return {
        "ok": all_ok,
        "project_id": project_id,
        "task_slug": slug,
        "worktree_base": str(base_dir),
        "force": force,
        "results": results,
    }
