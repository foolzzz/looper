"""Bounded file metadata and unified diffs for a task; every git command uses the shared read-only git runner."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import re
import stat as stat_mod
import time
from collections import OrderedDict, deque
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from itertools import chain
from pathlib import Path, PurePosixPath
from time import monotonic
from typing import Any

from . import git_safe
from ..db import tasks, task_worktrees
from . import step_workspaces as git
from .projects import HTTP_404, RequestError

logger = logging.getLogger(__name__)

MAX_DIFF_FILES = 50
MAX_FILE_PATCH_BYTES = 64 * 1024
MAX_TOTAL_PATCH_BYTES = 256 * 1024

RACY_GIT_MARGIN_SEC = 2.0
_RACY_HASH_MAX_BYTES = 64 * 1024
_STAMP_MAX_SCAN_FILES = 4000
_PARTIAL_STAMP_TTL_SEC = 2.0
_CACHE_MAX_ENTRIES = 128
_HEX_RE = re.compile(r"^[0-9a-fA-F]{40}$|^[0-9a-fA-F]{64}$")

_GIT_ENV = {
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_LITERAL_PATHSPECS": "0",
    "GIT_GLOB_PATHSPECS": "0",
    "GIT_NOGLOB_PATHSPECS": "0",
    "GIT_ICASE_PATHSPECS": "0",
}


# ---------------------------------------------------------------------------
# Bounded LRU cache + Zero-Git worktree input stamping
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _RepoLayout:
    top: Path
    subdir: str
    git_dir: Path
    common_dir: Path


@dataclass(frozen=True)
class _ReadContext:
    layout: _RepoLayout | None
    top: Path
    subdir: str
    base_args: tuple[str, ...]
    removed: bool
    stamp: str | None
    partial_stamp: bool
    scope_key: tuple[Any, ...]


class _BoundedLRU:
    """Small in-memory LRU cache with optional per-entry expiration."""

    def __init__(self, maxsize: int = _CACHE_MAX_ENTRIES) -> None:
        self._maxsize = maxsize
        self._data: OrderedDict[Any, tuple[Any, float | None]] = OrderedDict()

    def get(self, key: Any) -> Any:
        item = self._data.get(key)
        if item is None:
            return None
        value, expires_at = item
        if expires_at is not None and monotonic() >= expires_at:
            self._data.pop(key, None)
            return None
        self._data.move_to_end(key)
        return value

    def set(self, key: Any, value: Any, *, ttl: float | None = None) -> None:
        expires_at = (monotonic() + ttl) if ttl is not None else None
        self._data[key] = (value, expires_at)
        self._data.move_to_end(key)
        while len(self._data) > self._maxsize:
            self._data.popitem(last=False)

    def clear(self) -> None:
        self._data.clear()

    def __len__(self) -> int:
        return len(self._data)


_READ_CACHE = _BoundedLRU(_CACHE_MAX_ENTRIES)
_DIFF_CACHE = _BoundedLRU(_CACHE_MAX_ENTRIES)
# Remember last known changed paths per worktree to include them even on huge repos.
_LAST_DIRTY_PATHS: dict[str, tuple[str, ...]] = {}


def clear_caches() -> None:
    """Clear in-memory worktree metadata and diff caches."""
    _READ_CACHE.clear()
    _DIFF_CACHE.clear()
    _LAST_DIRTY_PATHS.clear()


def _copy_result(result: dict[str, Any]) -> dict[str, Any]:
    return {**result, "files": [dict(entry) for entry in result.get("files", ())]}


def _discover_repo_sync(directory: str, row_subdir: str | None, check_dir: bool) -> _RepoLayout | None:
    """Locate repository root, subdir, git_dir and common_dir without spawning git."""
    try:
        current = Path(directory).resolve(strict=True)
    except OSError:
        return None
    if not current.is_dir():
        return None

    probe = current
    top: Path | None = None
    dot_git: Path | None = None
    while True:
        candidate = probe / ".git"
        if os.path.lexists(candidate):
            top = probe
            dot_git = candidate
            break
        parent = probe.parent
        if parent == probe:
            return None
        probe = parent

    assert top is not None and dot_git is not None
    if dot_git.is_symlink():
        return None
    if dot_git.is_dir():
        git_dir = dot_git.resolve()
        common_dir = git_dir
    elif dot_git.is_file():
        try:
            raw = dot_git.read_text(encoding="utf-8", errors="surrogateescape").strip()
        except OSError:
            return None
        if not raw.startswith("gitdir:"):
            return None
        target = raw[len("gitdir:"):].strip()
        if not target:
            return None
        git_dir_path = Path(target)
        if not git_dir_path.is_absolute():
            git_dir_path = top / git_dir_path
        try:
            git_dir = git_dir_path.resolve(strict=True)
        except OSError:
            return None
        common_file = git_dir / "commondir"
        if common_file.is_file():
            try:
                rel_common = common_file.read_text(encoding="utf-8", errors="surrogateescape").strip()
                common_path = Path(rel_common)
                if not common_path.is_absolute():
                    common_path = git_dir / common_path
                common_dir = common_path.resolve(strict=True)
            except OSError:
                return None
        else:
            common_dir = git_dir
    else:
        return None

    try:
        subdir = row_subdir if row_subdir is not None else current.relative_to(top).as_posix()
    except ValueError:
        return None
    if subdir == ".":
        subdir = ""
    if PurePosixPath(subdir).is_absolute() or ".." in PurePosixPath(subdir).parts:
        return None
    if check_dir and not (top / subdir).is_dir():
        return None
    return _RepoLayout(top=top, subdir=subdir, git_dir=git_dir, common_dir=common_dir)


def _uses_reftable(common_dir: Path) -> bool:
    return (common_dir / "reftable").is_dir() or (common_dir / "refs").is_file()


def _resolve_ref_sync(
    git_dir: Path, common_dir: Path, ref_name: str, *, _depth: int = 0
) -> tuple[str | None, str | None, bool]:
    """Resolve a ref without git.

    Returns ``(sha, symbolic_target, definitive)``.
    ``symbolic_target`` is non-None when ``ref_name`` directly pointed to ``ref: <target>``.
    ``definitive`` is False when reftables or unreadable files require falling back to git.
    """
    if _depth > 4 or _uses_reftable(common_dir):
        return None, None, False

    if ref_name == "HEAD":
        loose = git_dir / "HEAD"
    elif "/" in ref_name and not ref_name.startswith("/") and ".." not in PurePosixPath(ref_name).parts:
        loose = common_dir / ref_name
    else:
        return None, None, False

    if loose.is_file() and not loose.is_symlink():
        try:
            text = loose.read_text(encoding="utf-8", errors="surrogateescape").strip()
        except OSError:
            return None, None, False
        if text.startswith("ref:"):
            target = text[4:].strip()
            sha, _, ok = _resolve_ref_sync(git_dir, common_dir, target, _depth=_depth + 1)
            return sha, target, ok
        if _HEX_RE.fullmatch(text):
            return text.lower(), None, True
        return None, None, False

    if ref_name == "HEAD":
        return None, None, False

    packed = common_dir / "packed-refs"
    if packed.is_file() and not packed.is_symlink():
        try:
            for line in packed.read_text(encoding="utf-8", errors="surrogateescape").splitlines():
                if not line or line.startswith("#") or line.startswith("^"):
                    continue
                parts = line.split(" ", 1)
                if len(parts) == 2 and parts[1] == ref_name and _HEX_RE.fullmatch(parts[0]):
                    return parts[0].lower(), None, True
        except OSError:
            return None, None, False

    return None, None, True


def _stat_token(path: Path) -> str:
    try:
        st = os.lstat(path)
    except OSError:
        return "missing"
    return f"{st.st_mode}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}"


def _read_small_bytes(path: Path, limit: int = 512) -> bytes:
    try:
        with path.open("rb") as handle:
            return handle.read(limit)
    except OSError:
        return b""


def _compute_worktree_stamp_sync(
    repo_root: Path,
    worktree_path: Path,
    *,
    git_dir: Path | None = None,
    common_dir: Path | None = None,
    subdir: str = "",
    branch_ref: str | None = None,
    base_commit: str = "",
    removed: bool = False,
    dirty_paths: Sequence[str] = (),
    now: float | None = None,
) -> tuple[str | None, bool]:
    """Compute a zero-git input fingerprint for ``worktree_path``.

    Reads ``.git/HEAD``, resolved loose ref / ``packed-refs`` stats, ``.git/index``
    mtime+size, and working-tree file stats (hashing small files inside the 2s
    racy-git safety window so same-tick overwrites invalidate immediately).

    Returns ``(hex_stamp, is_partial)``. ``is_partial`` is True when the tree
    exceeds ``_STAMP_MAX_SCAN_FILES`` so callers bound cache lifetime.
    """
    if git_dir is None or common_dir is None:
        layout = _discover_repo_sync(str(worktree_path), subdir if subdir else None, check_dir=False)
        if layout is None:
            return None, False
        git_dir = layout.git_dir
        common_dir = layout.common_dir

    if _uses_reftable(common_dir):
        return None, False

    current_time = time.time() if now is None else now
    hasher = hashlib.sha256()
    hasher.update(f"root={repo_root}\0wt={worktree_path}\0sub={subdir}\0base={base_commit}\0rem={int(removed)}\0".encode("utf-8", "surrogateescape"))

    # Config / attributes / packed-refs / merge state
    for meta_path in (
        common_dir / "packed-refs",
        common_dir / "config",
        git_dir / "config",
        common_dir / "info" / "attributes",
        git_dir / "info" / "attributes",
    ):
        hasher.update(f"m:{meta_path.name}:{_stat_token(meta_path)}\0".encode("utf-8", "surrogateescape"))

    if branch_ref:
        loose_branch = common_dir / branch_ref
        hasher.update(f"bref:{branch_ref}:{_stat_token(loose_branch)}:".encode("utf-8", "surrogateescape"))
        hasher.update(_read_small_bytes(loose_branch, 128))
        hasher.update(b"\0")

    if removed:
        return hasher.hexdigest(), False

    # HEAD and resolved symbolic ref
    head_path = git_dir / "HEAD"
    head_raw = _read_small_bytes(head_path, 256)
    hasher.update(b"head:" + _stat_token(head_path).encode("ascii") + b":" + head_raw + b"\0")
    head_text = head_raw.decode("utf-8", "surrogateescape").strip()
    if head_text.startswith("ref:"):
        target_ref = head_text[4:].strip()
        if "/" in target_ref and ".." not in PurePosixPath(target_ref).parts:
            target_path = common_dir / target_ref
            hasher.update(f"href:{target_ref}:{_stat_token(target_path)}:".encode("utf-8", "surrogateescape"))
            hasher.update(_read_small_bytes(target_path, 128))
            hasher.update(b"\0")

    # Index stat + in-progress state files
    index_path = git_dir / "index"
    index_mtime = 0.0
    try:
        idx_st = os.lstat(index_path)
        index_mtime = idx_st.st_mtime
        hasher.update(f"idx:{idx_st.st_ino}:{idx_st.st_size}:{idx_st.st_mtime_ns}:{idx_st.st_ctime_ns}\0".encode("ascii"))
    except OSError:
        hasher.update(b"idx:missing\0")

    for state_name in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD"):
        hasher.update(f"st:{state_name}:{_stat_token(git_dir / state_name)}\0".encode("ascii"))

    # Working tree file stats within scope
    scope_root = (worktree_path / subdir) if subdir else worktree_path
    if not scope_root.is_dir():
        return None, False

    seen_files = 0
    partial = False
    dirty_set = set(dirty_paths)

    def _hash_entry(rel_path: str, full_path: Path, st: os.stat_result) -> None:
        hasher.update(
            f"f:{rel_path}:{st.st_mode}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}".encode(
                "utf-8", "surrogateescape"
            )
        )
        # 2s racy-git safety margin: hash small regular files whose mtime sits near the index or wall clock.
        if (
            stat_mod.S_ISREG(st.st_mode)
            and st.st_size <= _RACY_HASH_MAX_BYTES
            and (
                abs(st.st_mtime - index_mtime) <= RACY_GIT_MARGIN_SEC
                or abs(current_time - st.st_mtime) <= RACY_GIT_MARGIN_SEC
            )
        ):
            try:
                with full_path.open("rb") as fh:
                    digest = hashlib.blake2b(fh.read(_RACY_HASH_MAX_BYTES), digest_size=16).digest()
                hasher.update(b":" + digest)
            except OSError:
                hasher.update(b":unreadable")
        hasher.update(b"\0")

    dirs_to_scan: deque[tuple[Path, str]] = deque([(scope_root, "")])
    scanned_paths: set[str] = set()
    while dirs_to_scan:
        cur_dir, rel_dir = dirs_to_scan.popleft()
        try:
            dir_st = os.lstat(cur_dir)
            hasher.update(f"d:{rel_dir}:{dir_st.st_mtime_ns}\0".encode("utf-8", "surrogateescape"))
            entries = sorted(os.scandir(cur_dir), key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            name = entry.name
            if name == ".git":
                continue
            rel = f"{rel_dir}/{name}" if rel_dir else name
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat_mod.S_ISDIR(st.st_mode):
                if seen_files < _STAMP_MAX_SCAN_FILES:
                    dirs_to_scan.append((Path(entry.path), rel))
                else:
                    partial = True
                continue
            seen_files += 1
            if seen_files > _STAMP_MAX_SCAN_FILES:
                partial = True
                break
            scanned_paths.add(rel)
            _hash_entry(rel, Path(entry.path), st)
        if partial:
            break

    # Always include previously known dirty files even if the repo exceeded the scan cap.
    for rel in sorted(dirty_set - scanned_paths):
        full = scope_root / rel
        try:
            st = os.lstat(full)
        except OSError:
            hasher.update(f"f:{rel}:missing\0".encode("utf-8", "surrogateescape"))
            continue
        _hash_entry(rel, full, st)

    return hasher.hexdigest(), partial


async def _compute_worktree_stamp(
    repo_root: Path,
    worktree_path: Path,
    *,
    git_dir: Path | None = None,
    common_dir: Path | None = None,
    subdir: str = "",
    branch_ref: str | None = None,
    base_commit: str = "",
    removed: bool = False,
    dirty_paths: Sequence[str] = (),
) -> tuple[str | None, bool]:
    """Async zero-git worktree stamp helper."""
    return await asyncio.to_thread(
        _compute_worktree_stamp_sync,
        repo_root,
        worktree_path,
        git_dir=git_dir,
        common_dir=common_dir,
        subdir=subdir,
        branch_ref=branch_ref,
        base_commit=base_commit,
        removed=removed,
        dirty_paths=dirty_paths,
    )


# ---------------------------------------------------------------------------
# Persistent bounded `git cat-file --batch` pool
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GitObject:
    sha: str
    obj_type: str
    size: int
    data: bytes


class _CatFileWorker:
    def __init__(self, repo_key: str, process: asyncio.subprocess.Process, loop: asyncio.AbstractEventLoop) -> None:
        self.repo_key = repo_key
        self.process = process
        self.loop = loop
        self.last_used = monotonic()

    @property
    def alive(self) -> bool:
        return (
            self.process.returncode is None
            and self.process.stdin is not None
            and not self.process.stdin.is_closing()
            and self.process.stdout is not None
        )

    async def query(self, spec: str, *, timeout: float) -> GitObject | None:
        if not self.alive:
            raise BrokenPipeError("git cat-file worker is not alive")
        if "\n" in spec or "\r" in spec or "\x00" in spec:
            raise ValueError("invalid git object spec")
        assert self.process.stdin is not None and self.process.stdout is not None
        async with asyncio.timeout(timeout):
            self.process.stdin.write((spec + "\n").encode("utf-8"))
            await self.process.stdin.drain()
            header_bytes = await self.process.stdout.readline()
            if not header_bytes:
                raise EOFError("git cat-file worker closed stdout")
            header = header_bytes.decode("utf-8", "surrogateescape").rstrip("\r\n")
            if header.endswith(" missing") or header.endswith(" ambiguous"):
                return None
            parts = header.split(" ")
            if len(parts) != 3:
                raise BrokenPipeError(f"unexpected git cat-file header: {header[:80]}")
            sha, obj_type, size_str = parts
            size = int(size_str)
            data = await self.process.stdout.readexactly(size)
            await self.process.stdout.readexactly(1)  # trailing LF
            self.last_used = monotonic()
            return GitObject(sha=sha, obj_type=obj_type, size=size, data=data)

    async def close(self) -> None:
        proc = self.process
        if proc.stdin is not None and not proc.stdin.is_closing():
            with contextlib.suppress(OSError):
                proc.stdin.close()
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.terminate()
            try:
                async with asyncio.timeout(1.5):
                    await proc.wait()
            except (TimeoutError, ProcessLookupError, OSError):
                with contextlib.suppress(ProcessLookupError, OSError):
                    proc.kill()
                with contextlib.suppress(Exception):
                    await proc.wait()


class _RepoCatFileState:
    def __init__(self, max_per_repo: int, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self.semaphore = asyncio.Semaphore(max_per_repo)
        self.idle: deque[_CatFileWorker] = deque()


class GitCatFileBatchPool:
    """Bounded pool of persistent ``git --no-optional-locks cat-file --batch`` workers per repo.

    Spawns through ``git_safe.spawn`` (which enforces ``core.fsmonitor=false`` and all safety overrides),
    caps concurrency at ``max_per_repo`` (default 4), evicts workers idle past ``idle_timeout_sec`` (default 60s),
    and recovers transparently on broken pipes or unexpected process exit.
    """

    def __init__(
        self,
        *,
        max_per_repo: int = 4,
        idle_timeout_sec: float = 60.0,
        read_timeout_sec: float = 10.0,
    ) -> None:
        if max_per_repo < 1:
            raise ValueError("max_per_repo must be >= 1")
        self._max_per_repo = max_per_repo
        self._idle_timeout_sec = idle_timeout_sec
        self._read_timeout_sec = read_timeout_sec
        self._repos: dict[str, _RepoCatFileState] = {}
        self._reaper_task: asyncio.Task[None] | None = None
        self._reaper_loop: asyncio.AbstractEventLoop | None = None
        self._spawn_count = 0
        self._reuse_count = 0
        self._recovery_count = 0

    @property
    def spawn_count(self) -> int:
        return self._spawn_count

    @property
    def reuse_count(self) -> int:
        return self._reuse_count

    @property
    def recovery_count(self) -> int:
        return self._recovery_count

    def stats(self) -> dict[str, int]:
        idle_count = sum(len(state.idle) for state in self._repos.values())
        return {
            "repos": len(self._repos),
            "idle_processes": idle_count,
            "spawn_count": self._spawn_count,
            "reuse_count": self._reuse_count,
            "recovery_count": self._recovery_count,
        }

    def _repo_state(self, repo_key: str, loop: asyncio.AbstractEventLoop) -> _RepoCatFileState:
        state = self._repos.get(repo_key)
        if state is None or state.loop is not loop:
            state = _RepoCatFileState(self._max_per_repo, loop)
            self._repos[repo_key] = state
        return state

    def _arm_reaper(self, loop: asyncio.AbstractEventLoop) -> None:
        if self._idle_timeout_sec <= 0:
            return
        if self._reaper_task is not None and not self._reaper_task.done() and self._reaper_loop is loop:
            return
        self._reaper_loop = loop
        self._reaper_task = loop.create_task(self._reaper_run(), name="git-cat-file-pool-reaper")

    async def _reaper_run(self) -> None:
        try:
            while True:
                interval = max(0.05, min(self._idle_timeout_sec / 2.0, 15.0))
                await asyncio.sleep(interval)
                await self.evict_idle()
                if not any(state.idle for state in self._repos.values()):
                    return
        except asyncio.CancelledError:
            return

    async def _spawn_worker(self, repo_root: Path, repo_key: str, loop: asyncio.AbstractEventLoop) -> _CatFileWorker:
        process = await git_safe.spawn(
            repo_root,
            "--no-optional-locks",
            "cat-file",
            "--batch",
            extra_env={"GIT_OPTIONAL_LOCKS": "0"},
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._spawn_count += 1
        return _CatFileWorker(repo_key, process, loop)

    async def get_object(self, repo_root: str | Path, spec: str) -> GitObject | None:
        """Read a git object (blob, commit, tree, tag) via the persistent batch pool."""
        resolved = await asyncio.to_thread(os.path.realpath, str(repo_root))
        loop = asyncio.get_running_loop()
        state = self._repo_state(resolved, loop)

        async with state.semaphore:
            worker: _CatFileWorker | None = None
            while state.idle:
                candidate = state.idle.popleft()
                if candidate.loop is loop and candidate.alive:
                    worker = candidate
                    self._reuse_count += 1
                    break
                await candidate.close()

            if worker is None:
                worker = await self._spawn_worker(Path(resolved), resolved, loop)

            try:
                result = await worker.query(spec, timeout=self._read_timeout_sec)
            except (BrokenPipeError, ConnectionResetError, EOFError, asyncio.IncompleteReadError, OSError, TimeoutError):
                await worker.close()
                self._recovery_count += 1
                worker = await self._spawn_worker(Path(resolved), resolved, loop)
                try:
                    result = await worker.query(spec, timeout=self._read_timeout_sec)
                except BaseException:
                    await worker.close()
                    raise
            except BaseException:
                await worker.close()
                raise

            if worker.alive:
                state.idle.append(worker)
                self._arm_reaper(loop)
            else:
                await worker.close()
            return result

    async def read_blob(self, repo_root: str | Path, spec: str) -> bytes | None:
        """Read a git blob's raw bytes via the persistent batch pool, or None if missing/non-blob."""
        obj = await self.get_object(repo_root, spec)
        if obj is None or obj.obj_type != "blob":
            return None
        return obj.data

    async def evict_idle(self) -> int:
        """Close and remove workers idle for at least ``idle_timeout_sec``."""
        now = monotonic()
        evicted = 0
        empty_keys: list[str] = []
        for repo_key, state in list(self._repos.items()):
            kept: deque[_CatFileWorker] = deque()
            while state.idle:
                worker = state.idle.popleft()
                if not worker.alive or (now - worker.last_used) >= self._idle_timeout_sec:
                    await worker.close()
                    evicted += 1
                else:
                    kept.append(worker)
            state.idle = kept
            if not state.idle:
                empty_keys.append(repo_key)
        for key in empty_keys:
            if key in self._repos and not self._repos[key].idle:
                self._repos.pop(key, None)
        return evicted

    async def close(self) -> None:
        """Terminate all pooled processes and stop the reaper task."""
        task = self._reaper_task
        self._reaper_task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        workers: list[_CatFileWorker] = []
        for state in self._repos.values():
            while state.idle:
                workers.append(state.idle.popleft())
        self._repos.clear()
        for worker in workers:
            await worker.close()


_CAT_FILE_POOL = GitCatFileBatchPool()


def get_cat_file_pool() -> GitCatFileBatchPool:
    return _CAT_FILE_POOL


async def read_object(repo_root: str | Path, spec: str) -> GitObject | None:
    """Inspect a git object using the shared persistent ``cat-file --batch`` pool."""
    return await _CAT_FILE_POOL.get_object(repo_root, spec)


async def read_blob(repo_root: str | Path, spec: str) -> bytes | None:
    """Read a git blob using the shared persistent ``cat-file --batch`` pool."""
    return await _CAT_FILE_POOL.read_blob(repo_root, spec)


# ---------------------------------------------------------------------------
# Entry parsing & repo subdir helpers
# ---------------------------------------------------------------------------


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


async def _resolve_task_workspace(task_id: str) -> tuple[dict[str, Any], dict[str, Any] | None, str | None, bool]:
    task = await tasks.get_task(task_id)
    if task is None:
        raise RequestError(HTTP_404, "task not found")
    row = await task_worktrees.get(task_id)
    if row is None and task.get("workspace_mode") == "worktree":
        return task, None, None, False
    removed = row is not None and row["state"] == "removed"
    directory = (row["repo_dir"] if removed else row["path"]) if row else (
        task.get("workspace_dir") or task.get("work_dir"))
    if not directory or not await asyncio.to_thread(Path(directory).is_dir):
        return task, row, None, removed
    return task, row, str(directory), removed


async def _resolve_branch_and_base(
    layout: _RepoLayout | None,
    top: Path,
    row: dict[str, Any] | None,
    removed: bool,
) -> tuple[tuple[str, ...], str | None, bool, str | None]:
    """Verify branch identity and build diff base args with zero git spawns when loose/packed refs suffice.

    Returns ``(base_args, error_reason, base_equals_head, tip_sha)``.
    """
    if row is None:
        if layout is not None:
            head_sha, _, definitive = await asyncio.to_thread(
                _resolve_ref_sync, layout.git_dir, layout.common_dir, "HEAD"
            )
            if definitive:
                return (("HEAD",) if head_sha else ()), None, True, head_sha
        has_head = await git._git(top, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", check=False, env=_GIT_ENV)
        return (("HEAD",) if has_head.returncode == 0 else ()), None, True, (has_head.text if has_head.returncode == 0 else None)

    ref = "refs/heads/" + row["branch"].removeprefix("refs/heads/")
    tip_sha: str | None = None
    head_sha: str | None = None
    resolved_via_fs = False

    if layout is not None:
        tip_sha, _, tip_def = await asyncio.to_thread(
            _resolve_ref_sync, layout.git_dir, layout.common_dir, ref
        )
        if tip_def:
            if tip_sha is None:
                return (), "branch_missing", False, None
            if not removed:
                head_sha, head_sym, head_def = await asyncio.to_thread(
                    _resolve_ref_sync, layout.git_dir, layout.common_dir, "HEAD"
                )
                if head_def:
                    if head_sym is not None:
                        if head_sym != ref:
                            return (), "branch_changed", False, None
                    elif head_sha != tip_sha:
                        return (), "branch_changed", False, None
                    resolved_via_fs = True
            else:
                resolved_via_fs = True

    if not resolved_via_fs:
        tip = await git._git(top, "rev-parse", "--verify", "--quiet", "--end-of-options",
                             f"{ref}^{{commit}}", check=False, env=_GIT_ENV)
        if tip.returncode:
            return (), ("branch_missing" if tip.returncode == 1 else "git_error"), False, None
        tip_sha = tip.text
        if not removed:
            attached = await git._git(top, "symbolic-ref", "--quiet", "HEAD", check=False, env=_GIT_ENV)
            if attached.returncode not in (0, 1):
                raise git.GitError("cannot read HEAD branch")
            head = await git._git(top, "rev-parse", "--verify", "HEAD^{commit}", env=_GIT_ENV)
            head_sha = head.text
            if (attached.returncode == 0 and attached.text != ref) or (
                    attached.returncode == 1 and head.text != tip.text):
                return (), "branch_changed", False, None

    raw_base = str(row["base_commit"])
    if _HEX_RE.fullmatch(raw_base):
        base_text = raw_base.lower()
    else:
        base_obj = await git._git(top, "rev-parse", "--verify", "--end-of-options",
                                  f"{raw_base}^{{commit}}", env=_GIT_ENV)
        base_text = base_obj.text

    assert tip_sha is not None
    base_args = (base_text, tip_sha) if removed else (base_text,)
    base_equals_head = (not removed) and (head_sha is not None) and (head_sha.lower() == base_text.lower())
    return base_args, None, base_equals_head, tip_sha


async def _read_internal(task_id: str, *, limit: int = 100) -> tuple[dict[str, Any], _ReadContext | None]:
    if type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError("limit must be an integer from 1 to 200")
    unavailable = {"task_id": task_id, "kind": "unavailable", "scope": None, "files": [],
                   "truncated": False, "reason": "workspace_missing"}
    task, row, directory, removed = await _resolve_task_workspace(task_id)
    if directory is None:
        return unavailable, None

    row_subdir = str(row.get("subdir") or "") if row else None
    layout = await asyncio.to_thread(_discover_repo_sync, directory, row_subdir, bool(row and not removed))

    try:
        if layout is None:
            # Verify via git only if directory exists but .git was not found cleanly
            detected = await git._git(directory, "rev-parse", "--show-toplevel", check=False, env=_GIT_ENV)
            if detected.returncode:
                return {**unavailable, "reason": "not_git" if detected.returncode == 128 else "git_error"}, None
            top_raw = detected.stdout.decode("utf-8", "surrogateescape").removesuffix("\n")
            top, subdir, ok = await asyncio.to_thread(
                _resolve_repo_subdir, top_raw, directory, row_subdir, bool(row and not removed))
            if not ok:
                return unavailable, None
        else:
            top, subdir = layout.top, layout.subdir

        branch_ref = ("refs/heads/" + row["branch"].removeprefix("refs/heads/")) if row else None
        base_commit = str(row["base_commit"]) if row else ""
        scope_key = (
            str(top),
            subdir,
            bool(row),
            removed,
            branch_ref,
            base_commit,
        )
        dirty_hint = _LAST_DIRTY_PATHS.get(f"{top}\0{subdir}", ())

        stamp: str | None = None
        partial_stamp = False
        if layout is not None:
            stamp, partial_stamp = await _compute_worktree_stamp(
                layout.top,
                layout.top,
                git_dir=layout.git_dir,
                common_dir=layout.common_dir,
                subdir=subdir,
                branch_ref=branch_ref,
                base_commit=base_commit,
                removed=removed,
                dirty_paths=dirty_hint,
            )

        if stamp is not None:
            cached = _READ_CACHE.get((task_id, scope_key, stamp, limit))
            if cached is not None:
                cached_result, cached_ctx = cached
                return _copy_result(cached_result), cached_ctx

        base_args, reason, base_equals_head, _tip_sha = await _resolve_branch_and_base(layout, top, row, removed)
        if reason is not None:
            return {**unavailable, "reason": reason}, None

        pathspec = f":(top,literal){subdir}" if subdir else ":(top)"
        if row:
            if removed:
                diff = await git._git(top, "diff", "--no-ext-diff", "--no-textconv", "--name-status", "-z",
                                      "--find-renames", *base_args, "--", pathspec, env=_GIT_ENV)
                entries: Iterator[dict] = _entries(diff.stdout, subdir)
            else:
                diff, pending = await asyncio.gather(
                    git._git(top, "diff", "--no-ext-diff", "--no-textconv", "--name-status", "-z",
                             "--find-renames", *base_args, "--", pathspec, env=_GIT_ENV),
                    git._git(top, "status", "--porcelain=v1", "-z", "--untracked-files=all",
                             "--", pathspec, env=_GIT_ENV),
                )
                # Diff against a commit reports conflicted paths as M; preserve the index's U before deduplication.
                status_entries = list(_entries(pending.stdout, subdir, porcelain=True))
                conflicts_only = (e for e in status_entries if e["status"] == "conflicted")
                untracked_only = (e for e in status_entries if e["status"] == "untracked")
                entries = chain(conflicts_only, _entries(diff.stdout, subdir), untracked_only)
            scope = "task_branch"
        else:
            pending = await git._git(top, "status", "--porcelain=v1", "-z", "--untracked-files=all",
                                     "--", pathspec, env=_GIT_ENV)
            entries, scope = _entries(pending.stdout, subdir, porcelain=True), "working_tree"

        files: dict[str, dict] = {}
        for entry in entries:
            files.setdefault(entry["path"], entry)
            if len(files) > limit:
                break
        result = {
            "task_id": task_id,
            "kind": "ok",
            "scope": scope,
            "files": list(files.values())[:limit],
            "truncated": len(files) > limit,
            "reason": None,
        }
        ctx = _ReadContext(
            layout=layout,
            top=top,
            subdir=subdir,
            base_args=base_args,
            removed=removed,
            stamp=stamp,
            partial_stamp=partial_stamp,
            scope_key=scope_key,
        )
        dirty_list = tuple(entry["path"] for entry in result["files"][:200])
        _LAST_DIRTY_PATHS[f"{top}\0{subdir}"] = dirty_list
        if stamp is not None:
            ttl = _PARTIAL_STAMP_TTL_SEC if partial_stamp else None
            _READ_CACHE.set((task_id, scope_key, stamp, limit), (_copy_result(result), ctx), ttl=ttl)
        return result, ctx
    except (git.GitError, OSError, ValueError):
        return {**unavailable, "reason": "git_error"}, None


@git_safe.attributed
async def read(task_id: str, *, limit: int = 100) -> dict:
    """Read at most limit files (hard maximum 200); never prepare or reopen a workspace.

    Uses a zero-git worktree stamp cache so unchanged repositories return with 0 git spawns.
    """
    result, _ = await _read_internal(task_id, limit=limit)
    return result


# ---------------------------------------------------------------------------
# Unified diff helpers & single-batch diff splitting
# ---------------------------------------------------------------------------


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


def _unquote_git_path(raw: str) -> str:
    """Decode a git C-quoted path (e.g. ``"a/foo\\nbar"``) or return an unquoted path as-is."""
    if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
        inner = raw[1:-1]
        out = bytearray()
        idx = 0
        length = len(inner)
        escapes = {"a": 7, "b": 8, "f": 12, "n": 10, "r": 13, "t": 9, "v": 11, "\\": 92, '"': 34}
        while idx < length:
            ch = inner[idx]
            if ch == "\\" and idx + 1 < length:
                nxt = inner[idx + 1]
                if nxt in escapes:
                    out.append(escapes[nxt])
                    idx += 2
                    continue
                if "0" <= nxt <= "7" and idx + 3 < length and all("0" <= c <= "7" for c in inner[idx + 1:idx + 4]):
                    out.append(int(inner[idx + 1:idx + 4], 8))
                    idx += 4
                    continue
            out.extend(ch.encode("utf-8", "surrogateescape"))
            idx += 1
        return out.decode("utf-8", "surrogateescape")
    return raw


def _strip_ab_prefix(path: str, prefix: str) -> str:
    if path.startswith(prefix):
        return path[len(prefix):]
    return path


def _parse_diff_git_tokens(header_line: str) -> tuple[str | None, str | None]:
    """Parse ``diff --git <a_path> <b_path>`` handling spaces and C-quoted tokens."""
    rest = header_line[len("diff --git "):]
    if not rest:
        return None, None
    tokens: list[str] = []
    idx = 0
    length = len(rest)
    while idx < length and len(tokens) < 2:
        while idx < length and rest[idx] == " ":
            idx += 1
        if idx >= length:
            break
        if rest[idx] == '"':
            end = idx + 1
            while end < length:
                if rest[end] == "\\" and end + 1 < length:
                    end += 2
                    continue
                if rest[end] == '"':
                    end += 1
                    break
                end += 1
            tokens.append(_unquote_git_path(rest[idx:end]))
            idx = end
        else:
            # Unquoted token: if the rest contains `" b/` or ` b/`, split cleanly.
            if len(tokens) == 0:
                if rest.startswith("a/"):
                    marker = rest.find(' "b/', idx)
                    if marker != -1:
                        tokens.append(rest[idx:marker])
                        idx = marker + 1
                        continue
                    # Try symmetric split first (identical old and new paths, possibly containing spaces)
                    mid = (length - 1) // 2
                    if (length - 1) % 2 == 0 and rest[mid] == " " and rest[mid + 1:mid + 3] == "b/" and rest[2:mid] == rest[mid + 3:]:
                        tokens.append(rest[:mid])
                        tokens.append(rest[mid + 1:])
                        break
                    marker = rest.find(" b/", idx)
                    if marker != -1:
                        tokens.append(rest[idx:marker])
                        idx = marker + 1
                        continue
            tokens.append(rest[idx:])
            break
    if len(tokens) == 2:
        return _strip_ab_prefix(tokens[0], "a/"), _strip_ab_prefix(tokens[1], "b/")
    return None, None


@dataclass(frozen=True)
class _DiffSection:
    old_path: str | None
    new_path: str | None
    raw: bytes


def _extract_section_paths(raw_section: bytes) -> tuple[str | None, str | None]:
    """Extract repo-relative (old_path, new_path) from a single file's diff section header."""
    header_slice = raw_section[:4096].decode("utf-8", "surrogateescape")
    lines = header_slice.splitlines()
    if not lines:
        return None, None
    first = lines[0]
    old_p: str | None = None
    new_p: str | None = None
    if first.startswith("diff --git "):
        old_p, new_p = _parse_diff_git_tokens(first)
    elif first.startswith("diff --cc "):
        p = _unquote_git_path(first[len("diff --cc "):])
        return p, p
    elif first.startswith("diff --combined "):
        p = _unquote_git_path(first[len("diff --combined "):])
        return p, p

    rename_from: str | None = None
    rename_to: str | None = None
    minus_path: str | None = None
    plus_path: str | None = None
    for line in lines[1:16]:
        if line.startswith("@@ ") or line.startswith("Binary files ") or line == "GIT binary patch":
            break
        if line.startswith("rename from ") or line.startswith("copy from "):
            rename_from = _unquote_git_path(line.split(" ", 2)[2])
        elif line.startswith("rename to ") or line.startswith("copy to "):
            rename_to = _unquote_git_path(line.split(" ", 2)[2])
        elif line.startswith("--- ") and line != "--- /dev/null":
            cand = _unquote_git_path(line[4:].split("\t", 1)[0])
            minus_path = _strip_ab_prefix(cand, "a/")
        elif line.startswith("+++ ") and line != "+++ /dev/null":
            cand = _unquote_git_path(line[4:].split("\t", 1)[0])
            plus_path = _strip_ab_prefix(cand, "b/")

    final_old = rename_from or minus_path or old_p
    final_new = rename_to or plus_path or new_p
    return final_old, final_new


_DIFF_BOUNDARY_RE = re.compile(rb"(?:^|\n)(?=diff --(?:git|cc|combined) )")


def _split_batched_diff(raw: bytes) -> list[_DiffSection]:
    """Split a single batched ``git diff`` stdout buffer into per-file raw byte sections."""
    if not raw:
        return []
    starts = [m.end() for m in _DIFF_BOUNDARY_RE.finditer(raw)]
    if not starts:
        return []
    sections: list[_DiffSection] = []
    for idx, start in enumerate(starts):
        end = starts[idx + 1] if idx + 1 < len(starts) else len(raw)
        chunk = raw[start:end]
        old_p, new_p = _extract_section_paths(chunk)
        sections.append(_DiffSection(old_path=old_p, new_path=new_p, raw=chunk))
    return sections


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


def _decode_section_patch(raw: bytes, file_limit: int) -> tuple[str, bool, bool, int, int]:
    file_truncated = len(raw) > file_limit
    if file_truncated:
        raw = raw[:file_limit]
    patch = raw.decode("utf-8", "replace")
    binary = _is_binary_patch(patch)
    if binary:
        return "", True, file_truncated, 0, 0
    adds, dels = _count_patch_lines(patch)
    return patch, False, file_truncated, adds, dels


def _relative_from_repo_path(repo_path: str | None, subdir: str) -> str | None:
    if not repo_path:
        return None
    parts = PurePosixPath(repo_path)
    if parts.is_absolute() or ".." in parts.parts:
        return None
    try:
        value = parts.relative_to(subdir) if subdir else parts
    except ValueError:
        return None
    text = str(value)
    return text if text != "." else None


def _entry_from_diff_section(section: _DiffSection, subdir: str) -> dict[str, Any] | None:
    """Derive a ``read()``-compatible file entry from a ``git diff`` section header."""
    header = section.raw[:2048].decode("utf-8", "surrogateescape").splitlines()[:12]
    status = "modified"
    for line in header[1:]:
        if line.startswith("@@ ") or line.startswith("Binary files "):
            break
        if line.startswith("new file mode "):
            status = "added"
            break
        if line.startswith("deleted file mode "):
            status = "deleted"
            break
        if line.startswith("rename from "):
            status = "renamed"
            break
        if line.startswith("copy from "):
            status = "copied"
            break
    new_rel = _relative_from_repo_path(section.new_path, subdir)
    old_rel = _relative_from_repo_path(section.old_path, subdir)
    if status in ("renamed", "copied"):
        if new_rel is None and old_rel is not None and status == "renamed":
            return {"path": old_rel, "status": "deleted", "old_path": None}
        if new_rel is not None and old_rel is None:
            return {"path": new_rel, "status": "added", "old_path": None}
        if new_rel is not None:
            return {"path": new_rel, "status": status, "old_path": old_rel}
        return None
    target = new_rel or old_rel
    if target is None:
        return None
    return {"path": target, "status": status, "old_path": None}


@git_safe.attributed
async def read_diff(task_id: str, *, path: str | None = None, context_lines: int = 3) -> dict:
    """Read bounded unified diffs for a task's changed files, reusing metadata and batching into a single git diff."""
    if type(context_lines) is not int or not 0 <= context_lines <= 20:
        raise ValueError("context_lines must be an integer from 0 to 20")
    normalized_path: str | None = None
    if path is not None:
        normalized_path = _normalize_rel_path(path)
        if normalized_path is None:
            raise ValueError("path must be a relative path inside the task repository")

    unavailable = {"task_id": task_id, "kind": "unavailable", "scope": None, "files": [],
                   "truncated": False, "reason": "workspace_missing"}
    task, row, directory, removed = await _resolve_task_workspace(task_id)
    if directory is None:
        return unavailable

    row_subdir = str(row.get("subdir") or "") if row else None
    layout = await asyncio.to_thread(_discover_repo_sync, directory, row_subdir, bool(row and not removed))

    # Fast path: check diff cache directly with 0 git subprocesses when worktree stamp matches!
    if layout is not None:
        branch_ref = ("refs/heads/" + row["branch"].removeprefix("refs/heads/")) if row else None
        base_commit = str(row["base_commit"]) if row else ""
        scope_key = (str(layout.top), layout.subdir, bool(row), removed, branch_ref, base_commit)
        dirty_hint = _LAST_DIRTY_PATHS.get(f"{layout.top}\0{layout.subdir}", ())
        stamp, partial_stamp = await _compute_worktree_stamp(
            layout.top,
            layout.top,
            git_dir=layout.git_dir,
            common_dir=layout.common_dir,
            subdir=layout.subdir,
            branch_ref=branch_ref,
            base_commit=base_commit,
            removed=removed,
            dirty_paths=dirty_hint,
        )
        if stamp is not None:
            cached_diff = _DIFF_CACHE.get((task_id, scope_key, stamp, normalized_path, context_lines))
            if cached_diff is not None:
                return _copy_result(cached_diff)
    else:
        stamp = None
        partial_stamp = False
        scope_key = None

    try:
        # 2-process cold path for active task_branch when read() isn't cached yet:
        # combine status (conflicts + untracked) and a single batched diff (tracked files + patches) in 2 spawns total!
        if (
            layout is not None
            and row is not None
            and not removed
            and (stamp is None or _READ_CACHE.get((task_id, scope_key, stamp, 200)) is None)
        ):
            base_args, reason, _base_equals_head, _ = await _resolve_branch_and_base(layout, layout.top, row, removed)
            if reason is not None:
                return {**unavailable, "reason": reason}
            top, subdir = layout.top, layout.subdir
            pathspec = f":(top,literal){subdir}" if subdir else ":(top)"
            diff_target = (
                [f":(top,literal){_repo_rel_path(subdir, normalized_path)}"]
                if normalized_path is not None
                else [pathspec]
            )
            diff_res, status_res = await asyncio.gather(
                git._git(
                    top, "diff", "--no-ext-diff", "--no-textconv", "--no-color",
                    f"-U{context_lines}", "--find-renames", *base_args, "--", *diff_target,
                    env=_GIT_ENV,
                ),
                git._git(
                    top, "status", "--porcelain=v1", "-z", "--untracked-files=all",
                    "--", pathspec, env=_GIT_ENV,
                ),
            )
            sections = _split_batched_diff(diff_res.stdout)
            section_by_path: dict[str, _DiffSection] = {}
            tracked_entries: list[dict[str, Any]] = []
            for sec in sections:
                entry = _entry_from_diff_section(sec, subdir)
                if entry is not None:
                    tracked_entries.append(entry)
                    section_by_path[entry["path"]] = sec
                    if entry.get("old_path"):
                        section_by_path.setdefault(entry["old_path"], sec)
            status_entries = list(_entries(status_res.stdout, subdir, porcelain=True))
            conflicts = [e for e in status_entries if e["status"] == "conflicted"]
            untracked = [e for e in status_entries if e["status"] == "untracked"]
            merged: dict[str, dict[str, Any]] = {}
            for entry in chain(conflicts, tracked_entries, untracked):
                merged.setdefault(entry["path"], entry)
            all_files = list(merged.values())
            candidates = [e for e in all_files if normalized_path is None or e["path"] == normalized_path]
            truncated_overall = len(all_files) > 200 or len(candidates) > MAX_DIFF_FILES
            selected = candidates[:MAX_DIFF_FILES]

            diff_files: list[dict[str, Any]] = []
            total_bytes = 0
            for entry in selected:
                rel_path = entry["path"]
                remaining_budget = MAX_TOTAL_PATCH_BYTES - total_bytes
                if remaining_budget <= 0:
                    truncated_overall = True
                    break
                file_limit = min(MAX_FILE_PATCH_BYTES, remaining_budget)
                if entry["status"] == "untracked":
                    patch, binary, file_truncated, adds, dels = await asyncio.to_thread(
                        _read_untracked_file_diff, top, subdir, rel_path, file_limit)
                else:
                    sec = section_by_path.get(rel_path)
                    raw_sec = sec.raw if sec is not None else b""
                    patch, binary, file_truncated, adds, dels = _decode_section_patch(raw_sec, file_limit)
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

            result = {
                "task_id": task_id,
                "kind": "ok",
                "scope": "task_branch",
                "files": diff_files,
                "truncated": truncated_overall,
                "reason": None,
            }
            _LAST_DIRTY_PATHS[f"{top}\0{subdir}"] = tuple(e["path"] for e in all_files[:200])
            if stamp is not None and scope_key is not None:
                ttl = _PARTIAL_STAMP_TTL_SEC if partial_stamp else None
                _DIFF_CACHE.set((task_id, scope_key, stamp, normalized_path, context_lines), _copy_result(result), ttl=ttl)
            return result

        # Standard path: reuse read() metadata (0 spawns if cached, 1 spawn cold) + 1 batched git diff!
        meta, ctx = await _read_internal(task_id, limit=200)
        if meta["kind"] != "ok" or ctx is None:
            return {"task_id": task_id, "kind": "unavailable", "scope": None, "files": [],
                    "truncated": False, "reason": meta["reason"]}

        top, subdir, base_args, removed = ctx.top, ctx.subdir, ctx.base_args, ctx.removed
        candidates = [entry for entry in meta["files"]
                      if normalized_path is None or entry["path"] == normalized_path]
        truncated_overall = bool(meta["truncated"]) or len(candidates) > MAX_DIFF_FILES
        selected = candidates[:MAX_DIFF_FILES]

        # Collect all tracked paths for a SINGLE batched `git diff` invocation.
        tracked_repo_paths: list[str] = []
        seen_specs: set[str] = set()
        for entry in selected:
            if entry["status"] == "untracked" and not removed:
                continue
            spec = f":(top,literal){_repo_rel_path(subdir, entry['path'])}"
            if spec not in seen_specs:
                seen_specs.add(spec)
                tracked_repo_paths.append(spec)
            old_p = entry.get("old_path")
            if old_p:
                old_spec = f":(top,literal){_repo_rel_path(subdir, old_p)}"
                if old_spec not in seen_specs:
                    seen_specs.add(old_spec)
                    tracked_repo_paths.append(old_spec)

        section_by_repo_path: dict[str, _DiffSection] = {}
        if tracked_repo_paths:
            res = await git._git(
                top, "diff", "--no-ext-diff", "--no-textconv", "--no-color",
                f"-U{context_lines}", "--find-renames",
                *base_args, "--", *tracked_repo_paths, env=_GIT_ENV,
            )
            for sec in _split_batched_diff(res.stdout):
                if sec.new_path:
                    section_by_repo_path[sec.new_path] = sec
                if sec.old_path:
                    section_by_repo_path.setdefault(sec.old_path, sec)

        diff_files = []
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
                repo_rel = _repo_rel_path(subdir, rel_path)
                sec = section_by_repo_path.get(repo_rel)
                if sec is None and entry.get("old_path"):
                    sec = section_by_repo_path.get(_repo_rel_path(subdir, entry["old_path"]))
                raw_sec = sec.raw if sec is not None else b""
                patch, binary, file_truncated, adds, dels = _decode_section_patch(raw_sec, file_limit)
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

        result = {
            "task_id": task_id,
            "kind": "ok",
            "scope": meta["scope"],
            "files": diff_files,
            "truncated": truncated_overall,
            "reason": None,
        }
        if ctx.stamp is not None:
            ttl = _PARTIAL_STAMP_TTL_SEC if ctx.partial_stamp else None
            _DIFF_CACHE.set(
                (task_id, ctx.scope_key, ctx.stamp, normalized_path, context_lines),
                _copy_result(result),
                ttl=ttl,
            )
        return result
    except (git.GitError, OSError, ValueError):
        return {**unavailable, "reason": "git_error"}
