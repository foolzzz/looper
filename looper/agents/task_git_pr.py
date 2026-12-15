"""Task Git & PR / CI inspector and safe commit/push/PR operations.

Reuses the repository and worktree resolution boundary of ``task_changes`` without preparing or
reopening a workspace. All local git invocations run through ``git_safe.spawn`` (argv-only, no
shell interpolation, bounded timeout via ``asyncio.timeout``). All GitHub CLI (``gh``) invocations
run argv-only with an allowlisted environment and bounded timeout.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from ..db import tasks, task_worktrees
from . import git_safe, task_changes
from .projects import HTTP_404, RequestError

logger = logging.getLogger(__name__)

CMD_TIMEOUT_SEC = 15.0
LOG_SNIPPET_TIMEOUT_SEC = 5.0
MAX_STATUS_FILES = 200
MAX_RECENT_COMMITS = 10
MAX_COMMIT_PATHS = 200
MAX_COMMIT_MESSAGE_CHARS = 4000
MAX_PR_TITLE_CHARS = 256
MAX_PR_BODY_CHARS = 65536
MAX_FAILING_LOG_CHECKS = 3
MAX_LOG_SNIPPET_BYTES = 2048
MAX_REVIEW_COMMENTS = 50
MAX_COMMENT_BODY_CHARS = 4000

PROTECTED_BRANCHES = frozenset({"main", "master"})

_BLOCKED_EXACT_NAMES = frozenset({
    ".env",
    "uv.lock",
    "id_rsa",
    "id_ed25519",
    "credentials.json",
    ".npmrc",
    ".pypirc",
})
_BLOCKED_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".jks")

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

_GH_ENV_PASSTHROUGH = frozenset({
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "TMPDIR",
    "LANG",
    "LANGUAGE",
    "XDG_CONFIG_HOME",
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_HOST",
    "GH_CONFIG_DIR",
    "GH_ENTERPRISE_TOKEN",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
    "SSH_AUTH_SOCK",
})

_ACTIONS_RUN_RE = re.compile(r"/actions/runs/(\d+)")
_GITHUB_PR_URL_RE = re.compile(r"https?://[^/]+/([^/]+)/([^/]+)/pull/(\d+)(?:[/?#].*)?$")
_PR_NUMBER_URL_RE = re.compile(r"/pull/(\d+)(?:[/?#].*)?$")
_FAILING_STATES = frozenset({"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE"})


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


@dataclass(frozen=True)
class _ResolvedRepo:
    top: Path
    subdir: str
    row: Mapping[str, Any] | None


class _GitCommandError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _GhUnavailableError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _gh_env() -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key in _GH_ENV_PASSTHROUGH or key.startswith("LC_")
    }
    env["GH_PROMPT_DISABLED"] = "1"
    env["NO_COLOR"] = "1"
    return env


def _short_error(text: str, fallback: str) -> str:
    cleaned = " ".join(line.strip() for line in text.splitlines() if line.strip())
    if not cleaned:
        return fallback
    return cleaned[:400]


def _tail_utf8(raw: bytes, max_bytes: int = MAX_LOG_SNIPPET_BYTES) -> str:
    if not raw:
        return ""
    if len(raw) <= max_bytes:
        return raw.decode("utf-8", "replace").strip()
    sliced = raw[-max_bytes:]
    # Drop any broken leading UTF-8 continuation bytes.
    while sliced and (sliced[0] & 0xC0) == 0x80:
        sliced = sliced[1:]
    return sliced.decode("utf-8", "replace").strip()


async def _run_git(
    cwd: str | Path,
    *args: str,
    env: Mapping[str, str] | None = None,
    timeout: float = CMD_TIMEOUT_SEC,
) -> _CmdResult:
    if not await asyncio.to_thread(Path(cwd).is_dir):
        raise _GitCommandError("workspace_missing")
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
        raise _GitCommandError("git_not_installed") from None
    except git_safe.RepositoryRefused as exc:
        raise _GitCommandError(f"repository_refused:{exc.reason}") from None
    except (TimeoutError, subprocess.TimeoutExpired):
        raise _GitCommandError("git_timeout") from None
    try:
        async with asyncio.timeout(timeout):
            stdout, stderr = await process.communicate()
    except TimeoutError:
        process.kill()
        await process.wait()
        raise _GitCommandError("git_timeout") from None
    try:
        await git_safe.recheck_async(process)
    except git_safe.RepositoryRefused as exc:
        raise _GitCommandError(f"repository_refused:{exc.reason}") from None
    return _CmdResult(process.returncode or 0, stdout, stderr)


async def _run_gh(
    cwd: str | Path,
    *args: str,
    timeout: float = CMD_TIMEOUT_SEC,
) -> _CmdResult:
    if not await asyncio.to_thread(Path(cwd).is_dir):
        raise _GitCommandError("workspace_missing")
    try:
        process = await asyncio.create_subprocess_exec(
            "gh",
            *args,
            cwd=str(cwd),
            env=_gh_env(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        raise _GhUnavailableError("gh_not_installed") from None
    try:
        async with asyncio.timeout(timeout):
            stdout, stderr = await process.communicate()
    except TimeoutError:
        process.kill()
        await process.wait()
        raise _GitCommandError("gh_timeout") from None
    return _CmdResult(process.returncode or 0, stdout, stderr)


async def _resolve_task_repo(task_id: str) -> tuple[_ResolvedRepo | None, str | None]:
    """Resolve the active task checkout using the exact same boundary as ``task_changes``."""
    task = await tasks.get_task(task_id)
    if task is None:
        raise RequestError(HTTP_404, "task not found")
    row = await task_worktrees.get(task_id)
    if row is None and task.get("workspace_mode") == "worktree":
        return None, "workspace_missing"
    if row is not None and row.get("state") == "removed":
        return None, "workspace_missing"
    directory = row["path"] if row else (task.get("workspace_dir") or task.get("work_dir"))
    if not directory or not await asyncio.to_thread(Path(directory).is_dir):
        return None, "workspace_missing"
    try:
        detected = await _run_git(directory, "rev-parse", "--show-toplevel", env=_GIT_READ_ENV)
    except _GitCommandError as exc:
        return None, exc.reason
    if detected.returncode != 0:
        return None, "not_git" if detected.returncode == 128 else "git_error"
    top_raw = detected.stdout.decode("utf-8", "surrogateescape").removesuffix("\n")
    row_subdir = str(row.get("subdir") or "") if row else None
    try:
        top, subdir, ok = await asyncio.to_thread(
            task_changes._resolve_repo_subdir, top_raw, directory, row_subdir, bool(row),
        )
    except (OSError, ValueError):
        return None, "workspace_missing"
    if not ok:
        return None, "workspace_missing"
    return _ResolvedRepo(top=top, subdir=subdir, row=row), None


def is_blocked_secret_or_lock_path(rel_path: str) -> str | None:
    """Return a human-readable reason if ``rel_path`` matches a blocked secret or lock pattern."""
    parts = PurePosixPath(rel_path).parts
    if ".git" in parts:
        return f"refused to stage internal git path '{rel_path}'"
    name = PurePosixPath(rel_path).name.lower()
    if name == ".env" or name.startswith(".env."):
        return f"refused to stage secret file '{rel_path}'"
    if name in _BLOCKED_EXACT_NAMES:
        return f"refused to stage blocked secret or lock file '{rel_path}'"
    if any(name.endswith(suffix) for suffix in _BLOCKED_SUFFIXES):
        return f"refused to stage secret key/certificate file '{rel_path}'"
    return None


def _validate_stage_paths_sync(
    top: Path,
    subdir: str,
    raw_paths: Sequence[str],
) -> tuple[list[str] | None, str | None]:
    """Validate explicit relative paths against traversal, symlinks escaping root, and blocked patterns."""
    if not raw_paths:
        return None, "at least one explicit file path is required"
    if len(raw_paths) > MAX_COMMIT_PATHS:
        return None, f"at most {MAX_COMMIT_PATHS} file paths may be staged at once"
    root = (top / subdir).resolve() if subdir else top.resolve()
    validated: list[str] = []
    seen: set[str] = set()
    for raw in raw_paths:
        if not isinstance(raw, str) or not raw or "\x00" in raw or "\\" in raw:
            return None, f"invalid file path: {raw!r}"
        if raw.startswith("/") or raw.startswith("~"):
            return None, f"absolute path is not allowed: {raw}"
        posix = PurePosixPath(raw)
        if posix.is_absolute() or ".." in posix.parts or str(posix) in ("", "."):
            return None, f"path traversal or wildcard root is not allowed: {raw}"
        norm = posix.as_posix()
        if norm in ("*", ".", "-A", "--all"):
            return None, f"wildcard path is not allowed: {raw}"
        blocked = is_blocked_secret_or_lock_path(norm)
        if blocked is not None:
            return None, blocked
        # Check every prefix component and target itself for symlinks escaping ``root``.
        current = root
        for part in posix.parts:
            current = current / part
            if current.is_symlink():
                try:
                    resolved_link = current.resolve(strict=False)
                except OSError:
                    return None, f"cannot resolve symlink for path '{norm}'"
                if not resolved_link.is_relative_to(root):
                    return None, f"symlink escapes repository boundary: {norm}"
        try:
            final_resolved = (root / norm).resolve(strict=False)
        except OSError:
            return None, f"cannot resolve path '{norm}'"
        if not final_resolved.is_relative_to(root):
            return None, f"path escapes repository boundary: {norm}"
        repo_rel = f"{subdir}/{norm}" if subdir else norm
        if repo_rel not in seen:
            seen.add(repo_rel)
            validated.append(repo_rel)
    return validated, None


def _parse_porcelain_files(data: bytes, subdir: str, *, limit: int = MAX_STATUS_FILES) -> list[dict[str, Any]]:
    """Parse ``git status --porcelain=v1 -z`` entries into ``{path, status, staged}`` inside ``subdir``."""
    statuses = {
        "A": "added",
        "M": "modified",
        "D": "deleted",
        "R": "renamed",
        "C": "copied",
        "T": "type_changed",
        "U": "conflicted",
        "?": "untracked",
    }

    def relative(path: str) -> str | None:
        parts = PurePosixPath(path)
        if not path or parts.is_absolute() or ".." in parts.parts:
            return None
        try:
            rel = parts.relative_to(subdir) if subdir else parts
        except ValueError:
            return None
        text = rel.as_posix()
        return text if text != "." else None

    fields: list[str] = []
    start = 0
    while start < len(data):
        end = data.find(b"\0", start)
        if end < 0:
            break
        fields.append(data[start:end].decode("utf-8", "surrogateescape"))
        start = end + 1

    out: dict[str, dict[str, Any]] = {}
    idx = 0
    while idx < len(fields):
        record = fields[idx]
        idx += 1
        if len(record) < 4:
            continue
        xy, raw_path = record[:2], record[3:]
        if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
            # porcelain -z appends the original path as the next NUL record.
            idx += 1
        rel = relative(raw_path)
        if rel is None:
            continue
        if xy == "??":
            status, staged = "untracked", False
        elif "U" in xy or xy in ("AA", "DD"):
            status, staged = "conflicted", False
        else:
            staged = xy[0] not in (" ", "?")
            code = next((c for c in xy if c in "RC"), None) or xy.strip()[:1]
            status = statuses.get(code, "unknown")
        if rel not in out:
            out[rel] = {"path": rel, "status": status, "staged": staged}
            if len(out) >= limit:
                break
    return list(out.values())


async def _detect_current_branch(top: Path) -> str | None:
    res = await _run_git(top, "symbolic-ref", "--quiet", "--short", "HEAD", env=_GIT_READ_ENV)
    if res.returncode == 0 and res.text:
        return res.text
    return None


async def _detect_base_branch(top: Path, current_branch: str | None) -> str | None:
    origin_head = await _run_git(
        top, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD", env=_GIT_READ_ENV,
    )
    if origin_head.returncode == 0 and origin_head.text:
        return origin_head.text.removeprefix("origin/")
    for candidate in ("main", "master"):
        for ref in (f"refs/remotes/origin/{candidate}", f"refs/heads/{candidate}"):
            check = await _run_git(top, "show-ref", "--verify", "--quiet", "--", ref, env=_GIT_READ_ENV)
            if check.returncode == 0:
                return candidate
    return current_branch


async def _compute_ahead_behind(top: Path, branch: str | None, base_branch: str | None) -> tuple[int, int]:
    """Return ``(ahead, behind)`` against upstream if configured, else against ``base_branch``."""
    upstream = await _run_git(
        top, "rev-list", "--left-right", "--count", "@{upstream}...HEAD", env=_GIT_READ_ENV,
    )
    if upstream.returncode == 0:
        parts = upstream.text.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            return int(parts[1]), int(parts[0])
    if base_branch and branch and branch != base_branch:
        for base_ref in (f"refs/remotes/origin/{base_branch}", f"refs/heads/{base_branch}"):
            exists = await _run_git(top, "show-ref", "--verify", "--quiet", "--", base_ref, env=_GIT_READ_ENV)
            if exists.returncode != 0:
                continue
            counts = await _run_git(
                top, "rev-list", "--left-right", "--count", f"{base_ref}...HEAD", env=_GIT_READ_ENV,
            )
            if counts.returncode == 0:
                parts = counts.text.split()
                if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                    return int(parts[1]), int(parts[0])
            break
    return 0, 0


async def _read_recent_commits(top: Path, limit: int = MAX_RECENT_COMMITS) -> list[dict[str, str]]:
    res = await _run_git(
        top, "log", f"-n{limit}", "--format=%H%x1f%s%x1f%an%x1f%aI", env=_GIT_READ_ENV,
    )
    if res.returncode != 0 or not res.stdout:
        return []
    commits: list[dict[str, str]] = []
    for line in res.stdout.decode("utf-8", "replace").splitlines():
        parts = line.split("\x1f")
        if len(parts) != 4:
            continue
        commits.append({
            "sha": parts[0].strip(),
            "subject": parts[1].strip(),
            "author": parts[2].strip(),
            "at": parts[3].strip(),
        })
    return commits


@git_safe.attributed
async def read_git_status(task_id: str) -> dict[str, Any]:
    """Read branch, base branch, ahead/behind, porcelain file list, and recent commits for a task."""
    unavailable = {
        "task_id": task_id,
        "kind": "unavailable",
        "branch": None,
        "base_branch": None,
        "ahead": 0,
        "behind": 0,
        "files": [],
        "commits": [],
        "reason": "workspace_missing",
    }
    repo, reason = await _resolve_task_repo(task_id)
    if repo is None:
        return {**unavailable, "reason": reason or "workspace_missing"}
    try:
        branch = await _detect_current_branch(repo.top)
        base_branch = await _detect_base_branch(repo.top, branch)
        ahead, behind = await _compute_ahead_behind(repo.top, branch, base_branch)
        pathspec = f":(top,literal){repo.subdir}" if repo.subdir else ":(top)"
        status_res = await _run_git(
            repo.top, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--", pathspec,
            env=_GIT_READ_ENV,
        )
        if status_res.returncode != 0:
            return {**unavailable, "reason": "git_error"}
        files = _parse_porcelain_files(status_res.stdout, repo.subdir, limit=MAX_STATUS_FILES)
        commits = await _read_recent_commits(repo.top, limit=MAX_RECENT_COMMITS)
        return {
            "task_id": task_id,
            "kind": "ok",
            "branch": branch,
            "base_branch": base_branch,
            "ahead": ahead,
            "behind": behind,
            "files": files,
            "commits": commits,
            "reason": None,
        }
    except _GitCommandError as exc:
        return {**unavailable, "reason": exc.reason}


@git_safe.attributed
async def commit_and_push(
    task_id: str,
    *,
    paths: list[str],
    message: str,
    push: bool = False,
) -> dict[str, Any]:
    """Stage explicit validated paths, commit, and optionally push the current non-protected branch."""
    fail = {"ok": False, "commit_sha": None, "branch": None, "pushed": False, "error": None}
    clean_message = message.strip() if isinstance(message, str) else ""
    if not clean_message or "\x00" in clean_message:
        return {**fail, "error": "commit message must not be empty"}
    if len(clean_message) > MAX_COMMIT_MESSAGE_CHARS:
        return {**fail, "error": f"commit message exceeds {MAX_COMMIT_MESSAGE_CHARS} characters"}

    repo, reason = await _resolve_task_repo(task_id)
    if repo is None:
        return {**fail, "error": f"task repository is unavailable ({reason or 'workspace_missing'})"}

    try:
        branch = await _detect_current_branch(repo.top)
        if not branch:
            return {**fail, "error": "refused to commit or push on a detached HEAD"}
        if push and branch in PROTECTED_BRANCHES:
            return {**fail, "branch": branch, "error": f"refused to push directly to protected branch '{branch}'"}

        repo_paths, path_error = await asyncio.to_thread(
            _validate_stage_paths_sync, repo.top, repo.subdir, paths,
        )
        if path_error is not None or not repo_paths:
            return {**fail, "branch": branch, "error": path_error or "no valid paths to stage"}

        add_res = await _run_git(repo.top, "add", "--", *repo_paths, env=_GIT_WRITE_ENV)
        if add_res.returncode != 0:
            return {
                **fail,
                "branch": branch,
                "error": _short_error(add_res.err_text, f"git add failed (exit {add_res.returncode})"),
            }

        commit_res = await _run_git(repo.top, "commit", "-m", clean_message, env=_GIT_WRITE_ENV)
        if commit_res.returncode != 0:
            detail = _short_error(commit_res.err_text or commit_res.text, f"git commit failed (exit {commit_res.returncode})")
            return {**fail, "branch": branch, "error": detail}

        sha_res = await _run_git(repo.top, "rev-parse", "HEAD", env=_GIT_READ_ENV)
        commit_sha = sha_res.text if sha_res.returncode == 0 and sha_res.text else None

        pushed = False
        if push:
            push_res = await _run_git(repo.top, "push", "-u", "origin", branch, env=_GIT_WRITE_ENV)
            if push_res.returncode != 0:
                detail = _short_error(push_res.err_text, f"git push failed (exit {push_res.returncode})")
                return {
                    "ok": False,
                    "commit_sha": commit_sha,
                    "branch": branch,
                    "pushed": False,
                    "error": detail,
                }
            pushed = True

        return {
            "ok": True,
            "commit_sha": commit_sha,
            "branch": branch,
            "pushed": pushed,
            "error": None,
        }
    except _GitCommandError as exc:
        return {**fail, "error": f"git command failed ({exc.reason})"}


def _is_failing_check(check: Mapping[str, Any]) -> bool:
    bucket = str(check.get("bucket") or "").lower()
    if bucket == "fail":
        return True
    state = str(check.get("state") or "").upper()
    return state in _FAILING_STATES


def _normalize_bucket(raw_bucket: Any, raw_state: Any) -> str:
    bucket = str(raw_bucket or "").strip().lower()
    if bucket in ("pass", "fail", "pending", "skipping", "cancel"):
        return bucket
    state = str(raw_state or "").strip().upper()
    if state in ("SUCCESS", "NEUTRAL", "PASS"):
        return "pass"
    if state in _FAILING_STATES:
        return "fail"
    if state in ("PENDING", "IN_PROGRESS", "QUEUED", "EXPECTED", "WAITING", "REQUESTED"):
        return "pending"
    if state == "SKIPPED":
        return "skipping"
    return "unknown"


def _parse_review_comments(
    pr_data: Mapping[str, Any],
    inline_comments: Sequence[Mapping[str, Any]] = (),
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    def _add(entry: dict[str, Any]) -> None:
        if len(items) >= MAX_REVIEW_COMMENTS:
            return
        cid = entry["id"]
        if cid in seen_ids:
            return
        seen_ids.add(cid)
        items.append(entry)

    for idx, rev in enumerate(pr_data.get("reviews") or ()):
        if not isinstance(rev, Mapping):
            continue
        state = str(rev.get("state") or "").upper() or None
        if state == "DISMISSED":
            continue
        body = str(rev.get("body") or "").strip()
        if not body:
            continue
        author_obj = rev.get("author")
        author = str(author_obj.get("login") if isinstance(author_obj, Mapping) else author_obj or "unknown")
        raw_line = rev.get("line")
        line = int(raw_line) if isinstance(raw_line, int) and not isinstance(raw_line, bool) else None
        _add({
            "id": str(rev.get("id") or f"review-{idx}"),
            "author": author,
            "body": body[:MAX_COMMENT_BODY_CHARS],
            "path": str(rev["path"]) if rev.get("path") else None,
            "line": line,
            "state": state,
            "url": str(rev["url"]) if rev.get("url") else None,
            "created_at": str(rev.get("submittedAt") or rev.get("createdAt") or "") or None,
            "resolved": bool(rev.get("isResolved", False)),
        })

    for idx, comment in enumerate(pr_data.get("comments") or ()):
        if not isinstance(comment, Mapping):
            continue
        body = str(comment.get("body") or "").strip()
        if not body:
            continue
        author_obj = comment.get("author")
        author = str(author_obj.get("login") if isinstance(author_obj, Mapping) else author_obj or "unknown")
        raw_line = comment.get("line")
        line = int(raw_line) if isinstance(raw_line, int) and not isinstance(raw_line, bool) else None
        _add({
            "id": str(comment.get("id") or f"comment-{idx}"),
            "author": author,
            "body": body[:MAX_COMMENT_BODY_CHARS],
            "path": str(comment["path"]) if comment.get("path") else None,
            "line": line,
            "state": str(comment.get("state") or "COMMENTED"),
            "url": str(comment["url"]) if comment.get("url") else None,
            "created_at": str(comment.get("createdAt") or "") or None,
            "resolved": bool(comment.get("isResolved", False)),
        })

    for idx, inline in enumerate(inline_comments):
        if not isinstance(inline, Mapping):
            continue
        body = str(inline.get("body") or "").strip()
        if not body:
            continue
        user_obj = inline.get("user")
        author = str(user_obj.get("login") if isinstance(user_obj, Mapping) else user_obj or "unknown")
        raw_line = inline.get("line") or inline.get("original_line")
        line = int(raw_line) if isinstance(raw_line, int) and not isinstance(raw_line, bool) else None
        _add({
            "id": str(inline.get("node_id") or inline.get("id") or f"inline-{idx}"),
            "author": author,
            "body": body[:MAX_COMMENT_BODY_CHARS],
            "path": str(inline["path"]) if inline.get("path") else None,
            "line": line,
            "state": "REVIEW_COMMENT",
            "url": str(inline.get("html_url") or "") or None,
            "created_at": str(inline.get("created_at") or "") or None,
            "resolved": False,
        })

    return items


@git_safe.attributed
async def read_pr_status(task_id: str) -> dict[str, Any]:
    """Read PR metadata, CI checks (with bounded failing log tails), and review comments via ``gh``."""
    base = {
        "task_id": task_id,
        "kind": "unavailable",
        "pr": None,
        "checks": [],
        "review_comments": [],
        "reason": "workspace_missing",
    }
    repo, reason = await _resolve_task_repo(task_id)
    if repo is None:
        return {**base, "reason": reason or "workspace_missing"}

    try:
        view_res = await _run_gh(
            repo.top,
            "pr",
            "view",
            "--json",
            "number,url,title,state,mergeStateStatus,headRefName,baseRefName,reviews,comments",
        )
    except _GhUnavailableError as exc:
        return {**base, "kind": "gh_unavailable", "reason": exc.reason}
    except _GitCommandError as exc:
        return {**base, "kind": "unavailable", "reason": exc.reason}

    if view_res.returncode != 0:
        err_lower = view_res.err_text.lower()
        if any(marker in err_lower for marker in ("gh auth login", "not logged into", "authentication")):
            return {**base, "kind": "gh_unavailable", "reason": "gh_auth_required"}
        if any(marker in err_lower for marker in (
            "no pull requests found",
            "could not resolve to a pullrequest",
            "no open pull requests",
        )):
            return {**base, "kind": "no_pr", "reason": "no_pr_for_branch"}
        return {**base, "kind": "unavailable", "reason": "gh_error"}

    try:
        pr_data = json.loads(view_res.stdout.decode("utf-8", "replace"))
        if not isinstance(pr_data, dict):
            return {**base, "kind": "unavailable", "reason": "gh_parse_error"}
    except (ValueError, UnicodeDecodeError):
        return {**base, "kind": "unavailable", "reason": "gh_parse_error"}

    pr_info = {
        "number": int(pr_data.get("number") or 0),
        "url": str(pr_data.get("url") or ""),
        "title": str(pr_data.get("title") or ""),
        "state": str(pr_data.get("state") or "UNKNOWN"),
        "merge_state_status": str(pr_data["mergeStateStatus"]) if pr_data.get("mergeStateStatus") else None,
        "head_ref": str(pr_data.get("headRefName") or ""),
        "base_ref": str(pr_data.get("baseRefName") or ""),
    }

    checks: list[dict[str, Any]] = []
    try:
        checks_res = await _run_gh(
            repo.top,
            "pr",
            "checks",
            "--json",
            "name,state,bucket,link,description",
        )
        # Note: ``gh pr checks`` returns exit code 8 when checks are pending and 1 when checks fail.
        if checks_res.stdout.strip():
            raw_checks = json.loads(checks_res.stdout.decode("utf-8", "replace"))
            if isinstance(raw_checks, list):
                run_log_cache: dict[str, str | None] = {}
                fetched_logs = 0
                for item in raw_checks[:100]:
                    if not isinstance(item, Mapping):
                        continue
                    name = str(item.get("name") or "")
                    state = str(item.get("state") or "UNKNOWN")
                    bucket = _normalize_bucket(item.get("bucket"), state)
                    link = str(item["link"]) if item.get("link") else None
                    description = str(item.get("description") or "")
                    log_snippet: str | None = None
                    if _is_failing_check({"bucket": bucket, "state": state}) and fetched_logs < MAX_FAILING_LOG_CHECKS:
                        run_match = _ACTIONS_RUN_RE.search(link or "")
                        if run_match:
                            run_id = run_match.group(1)
                            if run_id not in run_log_cache:
                                fetched_logs += 1
                                try:
                                    log_res = await _run_gh(
                                        repo.top,
                                        "run",
                                        "view",
                                        run_id,
                                        "--log-failed",
                                        timeout=LOG_SNIPPET_TIMEOUT_SEC,
                                    )
                                    snippet = _tail_utf8(log_res.stdout, MAX_LOG_SNIPPET_BYTES) if log_res.returncode == 0 else ""
                                    run_log_cache[run_id] = snippet or None
                                except (_GhUnavailableError, _GitCommandError):
                                    run_log_cache[run_id] = None
                            log_snippet = run_log_cache.get(run_id)
                    checks.append({
                        "name": name,
                        "state": state,
                        "bucket": bucket,
                        "link": link,
                        "description": description,
                        "log_snippet": log_snippet,
                    })
    except (_GhUnavailableError, _GitCommandError, ValueError):
        logger.debug("task_git_pr: failed to read gh pr checks for %s", task_id, exc_info=True)

    inline_comments: list[Mapping[str, Any]] = []
    pr_url_match = _GITHUB_PR_URL_RE.match(pr_info["url"])
    if pr_url_match:
        owner, repo_name, pr_num = pr_url_match.groups()
        try:
            inline_res = await _run_gh(
                repo.top,
                "api",
                f"repos/{owner}/{repo_name}/pulls/{pr_num}/comments",
                timeout=LOG_SNIPPET_TIMEOUT_SEC,
            )
            if inline_res.returncode == 0 and inline_res.stdout.strip():
                parsed_inline = json.loads(inline_res.stdout.decode("utf-8", "replace"))
                if isinstance(parsed_inline, list):
                    inline_comments = [c for c in parsed_inline if isinstance(c, Mapping)]
        except (_GhUnavailableError, _GitCommandError, ValueError):
            logger.debug("task_git_pr: inline PR comments unavailable for %s", task_id, exc_info=True)

    review_comments = _parse_review_comments(pr_data, inline_comments)
    return {
        "task_id": task_id,
        "kind": "ok",
        "pr": pr_info,
        "checks": checks,
        "review_comments": review_comments,
        "reason": None,
    }


@git_safe.attributed
async def create_pr(
    task_id: str,
    *,
    title: str,
    body: str = "",
    draft: bool = False,
    push_first: bool = True,
) -> dict[str, Any]:
    """Optionally push the current feature branch and create a pull request via ``gh pr create``."""
    fail = {"ok": False, "url": None, "number": None, "error": None}
    clean_title = title.strip() if isinstance(title, str) else ""
    if not clean_title or "\x00" in clean_title:
        return {**fail, "error": "PR title must not be empty"}
    if len(clean_title) > MAX_PR_TITLE_CHARS:
        return {**fail, "error": f"PR title exceeds {MAX_PR_TITLE_CHARS} characters"}
    clean_body = body if isinstance(body, str) else ""
    if "\x00" in clean_body or len(clean_body) > MAX_PR_BODY_CHARS:
        return {**fail, "error": f"PR body is invalid or exceeds {MAX_PR_BODY_CHARS} characters"}

    repo, reason = await _resolve_task_repo(task_id)
    if repo is None:
        return {**fail, "error": f"task repository is unavailable ({reason or 'workspace_missing'})"}

    try:
        branch = await _detect_current_branch(repo.top)
        if not branch:
            return {**fail, "error": "refused to create a PR from a detached HEAD"}
        if branch in PROTECTED_BRANCHES:
            return {**fail, "error": f"refused to create a PR from protected branch '{branch}'"}

        if push_first:
            push_res = await _run_git(repo.top, "push", "-u", "origin", branch, env=_GIT_WRITE_ENV)
            if push_res.returncode != 0:
                detail = _short_error(push_res.err_text, f"git push failed (exit {push_res.returncode})")
                return {**fail, "error": detail}

        gh_args = ["pr", "create", "--title", clean_title, "--body", clean_body]
        if draft:
            gh_args.append("--draft")
        create_res = await _run_gh(repo.top, *gh_args)
    except _GhUnavailableError as exc:
        return {**fail, "error": f"gh CLI is unavailable ({exc.reason})"}
    except _GitCommandError as exc:
        return {**fail, "error": f"command failed ({exc.reason})"}

    if create_res.returncode != 0:
        detail = _short_error(create_res.err_text or create_res.text, f"gh pr create failed (exit {create_res.returncode})")
        return {**fail, "error": detail}

    url: str | None = None
    for line in reversed(create_res.text.splitlines()):
        candidate = line.strip()
        if candidate.startswith("http://") or candidate.startswith("https://"):
            url = candidate
            break
    number: int | None = None
    if url:
        match = _PR_NUMBER_URL_RE.search(url)
        if match:
            number = int(match.group(1))
    return {"ok": True, "url": url, "number": number, "error": None}
