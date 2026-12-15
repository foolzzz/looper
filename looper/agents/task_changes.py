"""Bounded file metadata for a task; every command uses the shared read-only git runner."""

import asyncio
from collections.abc import Iterator
from itertools import chain
from pathlib import Path, PurePosixPath

from . import git_safe
from ..db import tasks, task_worktrees
from . import step_workspaces as git
from .projects import HTTP_404, RequestError


def _entries(data: bytes, subdir: str, *, porcelain: bool = False,
             untracked: bool = False) -> Iterator[dict]:
    """Parse NUL records lazily, keeping rename pairs together and paths inside the task."""
    def fields():
        start = 0
        while start < len(data):
            end = data.find(b"\0", start)
            if end < 0:
                raise git.GitError("incomplete git path record")
            yield data[start:end].decode("utf-8", "surrogateescape")
            start = end + 1

    def relative(path):
        parts = PurePosixPath(path)
        if not path or parts.is_absolute() or ".." in parts.parts:
            return None
        try:
            value = parts.relative_to(subdir) if subdir else parts
        except ValueError:
            return None
        return str(value) if str(value) != "." else None

    records = iter(fields())
    statuses = {"A": "added", "M": "modified", "D": "deleted", "R": "renamed", "C": "copied",
                "T": "type_changed", "U": "conflicted", "?": "untracked"}
    for record in records:
        old = None
        if untracked:
            status, path = "untracked", record
        elif porcelain:
            xy, path = record[:2], record[3:]
            code = next((c for c in xy if c in "RC"), None)
            if code:
                old = next(records, None)  # porcelain -z puts the destination first
                if old is None:
                    raise git.GitError("incomplete git rename")
            if "U" in xy or xy in ("AA", "DD"):
                status = "conflicted"
            else:
                status = statuses.get(code or xy.strip()[:1], "unknown")
        else:
            code, path = record[:1], next(records, None)
            if path is None:
                raise git.GitError("incomplete git change")
            status = statuses.get(code, "unknown")
            if code in ("R", "C"):
                old, path = path, next(records, None)
                if path is None:
                    raise git.GitError("incomplete git rename")
        path, old_path = relative(path), relative(old) if old is not None else None
        if old is not None and path is None and old_path is not None and status == "renamed":
            path, old_path, status = old_path, None, "deleted"
        elif old is not None and path is not None and old_path is None:
            status = "added"
        if path is not None:
            yield {"path": path, "status": status, "old_path": old_path}


def _resolve_repo_subdir(
    top_raw: str, directory: str, row_subdir: str | None, check_dir: bool,
) -> tuple[Path, str, bool]:
    top = Path(top_raw).resolve()
    subdir = row_subdir if row_subdir is not None else Path(directory).resolve().relative_to(top).as_posix()
    if subdir == ".":
        subdir = ""
    if PurePosixPath(subdir).is_absolute() or ".." in PurePosixPath(subdir).parts:
        return top, subdir, False
    if check_dir and not (top / subdir).is_dir():
        return top, subdir, False
    return top, subdir, True


@git_safe.attributed
async def read(task_id: str, *, limit: int = 100) -> dict:
    """Read at most limit files (hard maximum 200); never prepare or reopen a workspace.

    The shared runner still buffers stdout. Only parsed/returned entries are bounded.
    """
    if type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError("limit must be an integer from 1 to 200")
    task = await tasks.get_task(task_id)
    if task is None:
        raise RequestError(HTTP_404, "task not found")
    row = await task_worktrees.get(task_id)
    unavailable = {"task_id": task_id, "kind": "unavailable", "scope": None, "files": [],
                   "truncated": False, "reason": "workspace_missing"}
    if row is None and task.get("workspace_mode") == "worktree":
        return unavailable
    removed = row is not None and row["state"] == "removed"
    directory = (row["repo_dir"] if removed else row["path"]) if row else (
        task.get("workspace_dir") or task.get("work_dir"))
    if not directory or not await asyncio.to_thread(Path(directory).is_dir):
        return unavailable
    # Disable optional index refreshes for status; inherited repository redirects are cleared by _git.
    env = {"GIT_OPTIONAL_LOCKS": "0", "GIT_LITERAL_PATHSPECS": "0", "GIT_GLOB_PATHSPECS": "0",
           "GIT_NOGLOB_PATHSPECS": "0", "GIT_ICASE_PATHSPECS": "0"}
    try:
        detected = await git._git(directory, "rev-parse", "--show-toplevel", check=False, env=env)
        if detected.returncode:
            return {**unavailable, "reason": "not_git" if detected.returncode == 128 else "git_error"}
        top_raw = detected.stdout.decode("utf-8", "surrogateescape").removesuffix("\n")
        row_subdir = str(row.get("subdir") or "") if row else None
        top, subdir, ok = await asyncio.to_thread(
            _resolve_repo_subdir, top_raw, directory, row_subdir, bool(row and not removed))
        if not ok:
            return unavailable
        pathspec = f":(top,literal){subdir}" if subdir else ":(top)"
        if row:
            ref = "refs/heads/" + row["branch"].removeprefix("refs/heads/")
            tip = await git._git(top, "rev-parse", "--verify", "--quiet", "--end-of-options",
                                 f"{ref}^{{commit}}", check=False, env=env)
            if tip.returncode:
                return {**unavailable, "reason": "branch_missing" if tip.returncode == 1 else "git_error"}
            if not removed:
                attached = await git._git(top, "symbolic-ref", "--quiet", "HEAD", check=False, env=env)
                if attached.returncode not in (0, 1):
                    raise git.GitError("cannot read HEAD branch")
                head = await git._git(top, "rev-parse", "--verify", "HEAD^{commit}", env=env)
                if (attached.returncode == 0 and attached.text != ref) or (
                        attached.returncode == 1 and head.text != tip.text):
                    return {**unavailable, "reason": "branch_changed"}
            base = await git._git(top, "rev-parse", "--verify", "--end-of-options",
                                  f"{row['base_commit']}^{{commit}}", env=env)
            diff = await git._git(top, "diff", "--no-ext-diff", "--no-textconv", "--name-status", "-z",
                                  "--find-renames", base.text, *((tip.text,) if removed else ()),
                                  "--", pathspec, env=env)
            entries = _entries(diff.stdout, subdir)
            if not removed:
                conflicts = await git._git(top, "diff", "--no-ext-diff", "--no-textconv", "--name-status", "-z",
                                           "--diff-filter=U", "--", pathspec, env=env)
                others = await git._git(top, "ls-files", "--others", "--exclude-standard", "-z",
                                        "--", pathspec, env=env)
                # Diff against a commit reports conflicted paths as M; preserve the index's U before deduplication.
                entries = chain(_entries(conflicts.stdout, subdir), entries,
                                _entries(others.stdout, subdir, untracked=True))
            scope = "task_branch"
        else:
            pending = await git._git(top, "status", "--porcelain=v1", "-z", "--untracked-files=all",
                                     "--", pathspec, env=env)
            entries, scope = _entries(pending.stdout, subdir, porcelain=True), "working_tree"
        files = {}
        for entry in entries:
            files.setdefault(entry["path"], entry)
            if len(files) > limit:
                break
        return {"task_id": task_id, "kind": "ok", "scope": scope, "files": list(files.values())[:limit],
                "truncated": len(files) > limit, "reason": None}
    except (git.GitError, OSError, ValueError):
        return {**unavailable, "reason": "git_error"}


MAX_DIFF_FILES = 50
MAX_FILE_PATCH_BYTES = 64 * 1024
MAX_TOTAL_PATCH_BYTES = 256 * 1024


def _normalize_rel_path(raw: str) -> str | None:
    if not raw or "\x00" in raw:
        return None
    parts = PurePosixPath(raw)
    if parts.is_absolute() or ".." in parts.parts or str(parts) == ".":
        return None
    return parts.as_posix()


def _repo_rel_path(subdir: str, rel_path: str) -> str:
    return f"{subdir}/{rel_path}" if subdir else rel_path


def _count_patch_lines(patch: str) -> tuple[int, int]:
    additions = 0
    deletions = 0
    for line in patch.splitlines():
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("+"):
            additions += 1
        elif line.startswith("-"):
            deletions += 1
    return additions, deletions


def _is_binary_patch(patch: str) -> bool:
    for line in patch.splitlines()[:12]:
        if line.startswith("Binary files ") or line == "GIT binary patch":
            return True
    return False


def _read_untracked_file_diff(top: Path, subdir: str, rel_path: str, max_bytes: int) -> tuple[str, bool, bool, int, int]:
    """Read an untracked file strictly inside ``top / subdir`` and synthesize a unified diff."""
    root = (top / subdir).resolve() if subdir else top.resolve()
    candidate = root / rel_path
    try:
        resolved = candidate.resolve(strict=True)
        resolved.relative_to(root)
    except (OSError, ValueError):
        return "", False, False, 0, 0
    if not resolved.is_file():
        return "", False, False, 0, 0
    with resolved.open("rb") as handle:
        raw = handle.read(max_bytes + 1)
    truncated = len(raw) > max_bytes
    if truncated:
        raw = raw[:max_bytes]
    if b"\x00" in raw[:8192]:
        return "", True, False, 0, 0
    text = raw.decode("utf-8", "replace")
    lines = text.splitlines()
    header = f"--- /dev/null\n+++ b/{rel_path}\n@@ -0,0 +1,{len(lines)} @@\n" if lines else f"--- /dev/null\n+++ b/{rel_path}\n"
    body = "\n".join(f"+{line}" for line in lines)
    patch = f"{header}{body}\n" if body else header
    return patch, False, truncated, len(lines), 0


@git_safe.attributed
async def read_diff(task_id: str, *, path: str | None = None, context_lines: int = 3) -> dict:
    """Read bounded unified diffs for a task's changed files, reusing the same repository boundaries as ``read``."""
    if type(context_lines) is not int or not 0 <= context_lines <= 20:
        raise ValueError("context_lines must be an integer from 0 to 20")
    normalized_path: str | None = None
    if path is not None:
        normalized_path = _normalize_rel_path(path)
        if normalized_path is None:
            raise ValueError("path must be a relative path inside the task repository")

    meta = await read(task_id, limit=200)
    if meta["kind"] != "ok":
        return {"task_id": task_id, "kind": "unavailable", "scope": None, "files": [],
                "truncated": False, "reason": meta["reason"]}

    task = await tasks.get_task(task_id)
    if task is None:
        raise RequestError(HTTP_404, "task not found")
    row = await task_worktrees.get(task_id)
    removed = row is not None and row["state"] == "removed"
    directory = (row["repo_dir"] if removed else row["path"]) if row else (
        task.get("workspace_dir") or task.get("work_dir"))
    unavailable = {"task_id": task_id, "kind": "unavailable", "scope": None, "files": [],
                   "truncated": False, "reason": "workspace_missing"}
    if not directory or not await asyncio.to_thread(Path(directory).is_dir):
        return unavailable

    env = {"GIT_OPTIONAL_LOCKS": "0", "GIT_LITERAL_PATHSPECS": "0", "GIT_GLOB_PATHSPECS": "0",
           "GIT_NOGLOB_PATHSPECS": "0", "GIT_ICASE_PATHSPECS": "0"}
    try:
        detected = await git._git(directory, "rev-parse", "--show-toplevel", check=False, env=env)
        if detected.returncode:
            return {**unavailable, "reason": "not_git" if detected.returncode == 128 else "git_error"}
        top_raw = detected.stdout.decode("utf-8", "surrogateescape").removesuffix("\n")
        row_subdir = str(row.get("subdir") or "") if row else None
        top, subdir, ok = await asyncio.to_thread(
            _resolve_repo_subdir, top_raw, directory, row_subdir, bool(row and not removed))
        if not ok:
            return unavailable

        base_args: tuple[str, ...]
        if row:
            ref = "refs/heads/" + row["branch"].removeprefix("refs/heads/")
            tip = await git._git(top, "rev-parse", "--verify", "--quiet", "--end-of-options",
                                 f"{ref}^{{commit}}", check=False, env=env)
            if tip.returncode:
                return {**unavailable, "reason": "branch_missing" if tip.returncode == 1 else "git_error"}
            base = await git._git(top, "rev-parse", "--verify", "--end-of-options",
                                  f"{row['base_commit']}^{{commit}}", env=env)
            base_args = (base.text, tip.text) if removed else (base.text,)
        else:
            has_head = await git._git(top, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", check=False, env=env)
            base_args = ("HEAD",) if has_head.returncode == 0 else ()

        candidates = [entry for entry in meta["files"]
                      if normalized_path is None or entry["path"] == normalized_path]
        truncated_overall = bool(meta["truncated"]) or len(candidates) > MAX_DIFF_FILES
        selected = candidates[:MAX_DIFF_FILES]

        diff_files: list[dict] = []
        total_bytes = 0
        for entry in selected:
            rel_path = entry["path"]
            remaining_budget = MAX_TOTAL_PATCH_BYTES - total_bytes
            if remaining_budget <= 0:
                truncated_overall = True
                break
            file_limit = min(MAX_FILE_PATCH_BYTES, remaining_budget)
            if entry["status"] == "untracked" and not removed:
                patch, binary, file_truncated, adds, dels = await asyncio.to_thread(
                    _read_untracked_file_diff, top, subdir, rel_path, file_limit)
            else:
                repo_paths = [f":(top,literal){_repo_rel_path(subdir, rel_path)}"]
                if entry.get("old_path"):
                    repo_paths.append(f":(top,literal){_repo_rel_path(subdir, entry['old_path'])}")
                res = await git._git(
                    top, "diff", "--no-ext-diff", "--no-textconv", f"-U{context_lines}", "--find-renames",
                    *base_args, "--", *repo_paths, env=env)
                raw = res.stdout
                file_truncated = len(raw) > file_limit
                if file_truncated:
                    raw = raw[:file_limit]
                patch = raw.decode("utf-8", "replace")
                binary = _is_binary_patch(patch)
                if binary:
                    patch = ""
                    adds, dels = 0, 0
                else:
                    adds, dels = _count_patch_lines(patch)
            total_bytes += len(patch.encode("utf-8", "ignore"))
            if file_truncated:
                truncated_overall = True
            diff_files.append({
                "path": rel_path,
                "status": entry["status"],
                "old_path": entry.get("old_path"),
                "binary": binary,
                "truncated": file_truncated,
                "additions": adds,
                "deletions": dels,
                "patch": patch,
            })

        return {
            "task_id": task_id,
            "kind": "ok",
            "scope": meta["scope"],
            "files": diff_files,
            "truncated": truncated_overall,
            "reason": None,
        }
    except (git.GitError, OSError, ValueError):
        return {**unavailable, "reason": "git_error"}
