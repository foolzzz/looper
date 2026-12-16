"""Task workspace file tree, bounded file preview, optimistic-lock file writes, and local port discovery."""

from __future__ import annotations

import asyncio
import base64
import errno
import hashlib
import hmac
import mimetypes
import os
import re
import stat
import subprocess
import tempfile
from collections.abc import Iterable
from pathlib import Path, PurePosixPath
from typing import Any

from ..db import task_worktrees, tasks
from .ops import ErrorCode, OpError
from .projects import HTTP_404, RequestError

EXCLUDED_DIRS = frozenset({".git", "node_modules", ".venv", "__pycache__", "dist", "target"})
DEFAULT_MAX_ENTRIES = 500
HARD_MAX_ENTRIES = 2000
DEFAULT_MAX_BYTES = 262_144  # 256 KiB
HARD_MAX_BYTES = 1_048_576  # 1 MiB
PORT_DISCOVERY_TIMEOUT_SECONDS = 2.0
MAX_DISCOVERED_PORTS = 50
DEFAULT_EXCLUDED_PORTS = frozenset({5432, 54329})

IMAGE_MIME_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
}

_LOCAL_LSOF_LISTEN_RE = re.compile(
    r"^(?P<host>127\.0\.0\.1|localhost|\[::1\]):(?P<port>\d+)\s+\(LISTEN\)$"
)


def _normalize_rel_path(raw: str) -> str | None:
    if not isinstance(raw, str) or not raw or "\x00" in raw or "\\" in raw:
        return None
    parts = PurePosixPath(raw)
    if parts.is_absolute() or ".." in parts.parts or str(parts) in ("", "."):
        return None
    if any(part in ("", ".", "..") for part in parts.parts):
        return None
    return parts.as_posix()


def _resolve_workspace_root_sync(
    directory: str, subdir: str | None,
) -> tuple[Path | None, str | None]:
    """Resolve the task's workspace directory without creating or mutating anything."""
    if not directory:
        return None, "workspace_missing"
    base = Path(directory)
    try:
        if not base.is_dir():
            return None, "workspace_missing"
        resolved_base = base.resolve(strict=True)
    except OSError:
        return None, "workspace_missing"

    if subdir:
        norm_sub = _normalize_rel_path(subdir)
        if norm_sub is None:
            return None, "workspace_missing"
        target = resolved_base / norm_sub
        try:
            resolved_target = target.resolve(strict=True)
            if not resolved_target.is_relative_to(resolved_base) or not resolved_target.is_dir():
                return None, "workspace_missing"
        except OSError:
            return None, "workspace_missing"
        return resolved_target, None

    return resolved_base, None


async def resolve_workspace_root(
    directory: str, subdir: str | None = None,
) -> tuple[Path | None, str | None]:
    """Resolve an existing workspace directory off the event loop without mutating it."""
    return await asyncio.to_thread(_resolve_workspace_root_sync, directory, subdir)


async def _resolve_task_root(task_id: str) -> tuple[Path | None, str | None]:
    """Resolve the active workspace root for ``task_id`` using the same confinement rules as ``task_changes``."""
    task = await tasks.get_task(task_id)
    if task is None:
        raise RequestError(HTTP_404, "task not found")
    row = await task_worktrees.get(task_id)
    if row is None and task.get("workspace_mode") == "worktree":
        return None, "workspace_missing"
    if row is not None:
        if row.get("state") == "removed":
            return None, "workspace_missing"
        directory = str(row.get("path") or "")
        subdir = str(row.get("subdir") or "") or None
        return await resolve_workspace_root(directory, subdir)
    directory = str(task.get("workspace_dir") or task.get("work_dir") or "")
    return await resolve_workspace_root(directory, None)


def _walk_file_tree_sync(root: Path, max_entries: int) -> tuple[list[dict[str, Any]], bool]:
    """Collect a bounded, deterministic relative tree inside ``root``, excluding build/VCS dirs and escaping symlinks."""
    resolved_root = root.resolve(strict=True)
    entries: list[dict[str, Any]] = []
    truncated = False

    def walk(current_dir: Path, rel_prefix: str) -> None:
        nonlocal truncated
        if truncated:
            return
        try:
            with os.scandir(current_dir) as it:
                children = list(it)
        except OSError:
            return

        # Sort directories before files, then lexicographically by name for stable tree rendering.
        def sort_key(entry: os.DirEntry[str]) -> tuple[int, str]:
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                is_dir = False
            return (0 if is_dir else 1, entry.name.casefold(), entry.name)

        children.sort(key=sort_key)
        for child in children:
            if truncated:
                return
            name = child.name
            if name in EXCLUDED_DIRS:
                continue
            try:
                if child.is_symlink():
                    # Refuse symlinks (especially those escaping the workspace) so tree entries stay confined.
                    target = Path(child.path).resolve(strict=False)
                    if not target.is_relative_to(resolved_root):
                        continue
                    continue
                st = child.stat(follow_symlinks=False)
            except OSError:
                continue

            is_dir = stat.S_ISDIR(st.st_mode)
            is_file = stat.S_ISREG(st.st_mode)
            if not (is_dir or is_file):
                continue

            rel_path = f"{rel_prefix}/{name}" if rel_prefix else name
            try:
                child_resolved = Path(child.path).resolve(strict=True)
                if not child_resolved.is_relative_to(resolved_root):
                    continue
            except OSError:
                continue

            if len(entries) >= max_entries:
                truncated = True
                return

            entries.append({
                "path": rel_path,
                "kind": "dir" if is_dir else "file",
                "size": 0 if is_dir else int(st.st_size),
            })
            if is_dir:
                walk(child_resolved, rel_path)

    walk(resolved_root, "")
    return entries, truncated


async def read_directory_tree(
    root: Path, *, max_entries: int = DEFAULT_MAX_ENTRIES,
) -> dict[str, Any]:
    """Read a bounded relative directory tree inside ``root``."""
    if type(max_entries) is not int or not 1 <= max_entries <= HARD_MAX_ENTRIES:
        raise ValueError(f"max_entries must be an integer from 1 to {HARD_MAX_ENTRIES}")
    try:
        entries, truncated = await asyncio.to_thread(_walk_file_tree_sync, root, max_entries)
    except OSError:
        return {
            "kind": "unavailable",
            "entries": [],
            "truncated": False,
            "reason": "io_error",
        }
    return {
        "kind": "ok",
        "entries": entries,
        "truncated": truncated,
        "reason": None,
    }


async def read_file_tree(task_id: str, *, max_entries: int = DEFAULT_MAX_ENTRIES) -> dict[str, Any]:
    """Read a bounded relative directory tree inside a task's workspace/worktree."""
    if type(max_entries) is not int or not 1 <= max_entries <= HARD_MAX_ENTRIES:
        raise ValueError(f"max_entries must be an integer from 1 to {HARD_MAX_ENTRIES}")
    root, reason = await _resolve_task_root(task_id)
    if root is None:
        return {
            "task_id": task_id,
            "kind": "unavailable",
            "entries": [],
            "truncated": False,
            "reason": reason or "workspace_missing",
        }
    result = await read_directory_tree(root, max_entries=max_entries)
    return {"task_id": task_id, **result}


def _open_confined_file_fd(resolved_root: Path, parts: tuple[str, ...]) -> int:
    """Open a file component-by-component with O_NOFOLLOW so symlinks cannot escape ``resolved_root``."""
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_directory = getattr(os, "O_DIRECTORY", 0)
    cur_fd = os.open(resolved_root, os.O_RDONLY | o_directory)
    try:
        for segment in parts[:-1]:
            try:
                next_fd = os.open(segment, os.O_RDONLY | o_directory | o_nofollow, dir_fd=cur_fd)
            except OSError as exc:
                # macOS/BSD reports ENOTDIR when O_DIRECTORY | O_NOFOLLOW hits a symlink.
                if exc.errno == errno.ENOTDIR:
                    try:
                        if stat.S_ISLNK(os.lstat(segment, dir_fd=cur_fd).st_mode):
                            raise OSError(errno.ELOOP, "symlink not allowed") from None
                    except OSError as stat_exc:
                        if stat_exc.errno == errno.ELOOP:
                            raise
                raise
            os.close(cur_fd)
            cur_fd = next_fd
        file_fd = os.open(parts[-1], os.O_RDONLY | o_nofollow, dir_fd=cur_fd)
    finally:
        os.close(cur_fd)
    return file_fd


def _decode_utf8_text(raw: bytes, *, truncated: bool) -> str | None:
    if b"\x00" in raw[:8192]:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        if truncated:
            for trim in (1, 2, 3):
                if len(raw) <= trim:
                    break
                try:
                    return raw[:-trim].decode("utf-8")
                except UnicodeDecodeError:
                    continue
        return None


def _read_directory_file_sync(
    root: Path, rel_path: str, max_bytes: int,
) -> dict[str, Any]:
    resolved_root = root.resolve(strict=True)
    candidate = resolved_root / rel_path
    parts = PurePosixPath(rel_path).parts

    try:
        fd = _open_confined_file_fd(resolved_root, parts)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError("path must not traverse symlinks") from None
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return {
                "kind": "unavailable",
                "path": rel_path,
                "encoding": None,
                "mime_type": None,
                "content": "",
                "size": 0,
                "truncated": False,
                "binary": False,
                "sha256": None,
                "reason": "not_found",
            }
        return {
            "kind": "unavailable",
            "path": rel_path,
            "encoding": None,
            "mime_type": None,
            "content": "",
            "size": 0,
            "truncated": False,
            "binary": False,
            "sha256": None,
            "reason": "io_error",
        }

    try:
        # Double-check resolved path stays within resolved_root.
        resolved_candidate = candidate.resolve(strict=True)
        if not resolved_candidate.is_relative_to(resolved_root):
            os.close(fd)
            raise ValueError("path escapes workspace")
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            return {
                "kind": "unavailable",
                "path": rel_path,
                "encoding": None,
                "mime_type": None,
                "content": "",
                "size": 0,
                "truncated": False,
                "binary": False,
                "sha256": None,
                "reason": "not_a_file",
            }
        total_size = int(st.st_size)
        with os.fdopen(fd, "rb") as handle:
            raw = handle.read(max_bytes + 1)
            truncated = len(raw) > max_bytes
            hasher = hashlib.sha256(raw)
            if truncated:
                if total_size <= HARD_MAX_BYTES:
                    while chunk := handle.read(65_536):
                        hasher.update(chunk)
                    file_sha256: str | None = hasher.hexdigest()
                else:
                    file_sha256 = None
            else:
                file_sha256 = hasher.hexdigest()
    except ValueError:
        raise
    except OSError:
        return {
            "kind": "unavailable",
            "path": rel_path,
            "encoding": None,
            "mime_type": None,
            "content": "",
            "size": 0,
            "truncated": False,
            "binary": False,
            "sha256": None,
            "reason": "io_error",
        }

    if truncated:
        raw = raw[:max_bytes]
    suffix = PurePosixPath(rel_path).suffix.lower()

    if suffix in IMAGE_MIME_TYPES:
        mime_type = IMAGE_MIME_TYPES[suffix]
        encoded = base64.b64encode(raw).decode("ascii")
        return {
            "kind": "ok",
            "path": rel_path,
            "encoding": "base64",
            "mime_type": mime_type,
            "content": f"data:{mime_type};base64,{encoded}",
            "size": total_size,
            "truncated": truncated,
            "binary": False,
            "sha256": file_sha256,
            "reason": None,
        }

    text = _decode_utf8_text(raw, truncated=truncated)
    if text is None:
        return {
            "kind": "ok",
            "path": rel_path,
            "encoding": None,
            "mime_type": mimetypes.guess_type(rel_path)[0] or "application/octet-stream",
            "content": "",
            "size": total_size,
            "truncated": truncated,
            "binary": True,
            "sha256": file_sha256,
            "reason": None,
        }

    mime_type = "text/markdown" if suffix in (".md", ".markdown", ".mdx") else (
        mimetypes.guess_type(rel_path)[0] or "text/plain"
    )
    return {
        "kind": "ok",
        "path": rel_path,
        "encoding": "utf-8",
        "mime_type": mime_type,
        "content": text,
        "size": total_size,
        "truncated": truncated,
        "binary": False,
        "sha256": file_sha256,
        "reason": None,
    }


async def read_directory_file(
    root: Path, rel_path: str, *, max_bytes: int = DEFAULT_MAX_BYTES,
) -> dict[str, Any]:
    """Read a bounded preview of one confined relative file inside ``root``."""
    if type(max_bytes) is not int or not 1 <= max_bytes <= HARD_MAX_BYTES:
        raise ValueError(f"max_bytes must be an integer from 1 to {HARD_MAX_BYTES}")
    normalized = _normalize_rel_path(rel_path)
    if normalized is None:
        raise ValueError("path must be a relative path inside the workspace")
    return await asyncio.to_thread(_read_directory_file_sync, root, normalized, max_bytes)


async def read_file_content(
    task_id: str, path: str, *, max_bytes: int = DEFAULT_MAX_BYTES,
) -> dict[str, Any]:
    """Read a bounded preview of one relative file inside a task's workspace."""
    if type(max_bytes) is not int or not 1 <= max_bytes <= HARD_MAX_BYTES:
        raise ValueError(f"max_bytes must be an integer from 1 to {HARD_MAX_BYTES}")
    normalized = _normalize_rel_path(path)
    if normalized is None:
        raise ValueError("path must be a relative path inside the task workspace")
    root, reason = await _resolve_task_root(task_id)
    if root is None:
        return {
            "task_id": task_id,
            "kind": "unavailable",
            "path": normalized,
            "encoding": None,
            "mime_type": None,
            "content": "",
            "size": 0,
            "truncated": False,
            "binary": False,
            "sha256": None,
            "reason": reason or "workspace_missing",
        }
    result = await asyncio.to_thread(_read_directory_file_sync, root, normalized, max_bytes)
    return {"task_id": task_id, **result}


def _write_file_content_sync(
    root: Path, rel_path: str, content: str, expected_sha256: str,
) -> dict[str, Any]:
    if not isinstance(content, str):
        raise OpError(ErrorCode.INVALID, "content must be a UTF-8 string", field="content")
    if "\x00" in content:
        raise OpError(ErrorCode.INVALID, "binary or NUL content is not allowed", field="content")
    encoded = content.encode("utf-8")
    if len(encoded) > HARD_MAX_BYTES:
        raise OpError(
            ErrorCode.INVALID,
            f"content exceeds maximum size of {HARD_MAX_BYTES} bytes",
            field="content",
        )

    parts = PurePosixPath(rel_path).parts
    if ".git" in parts:
        raise OpError(ErrorCode.INVALID_PATH, "cannot write files inside .git directory", field="path")

    resolved_root = root.resolve(strict=True)
    candidate = resolved_root / rel_path

    try:
        fd = _open_confined_file_fd(resolved_root, parts)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise OpError(ErrorCode.INVALID_PATH, "path must not traverse or target symlinks", field="path") from None
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            raise OpError(ErrorCode.NOT_FOUND, f"file not found: {rel_path}") from None
        raise OpError(ErrorCode.UNAVAILABLE, f"unable to open file: {exc}") from None

    try:
        resolved_candidate = candidate.resolve(strict=True)
        if not resolved_candidate.is_relative_to(resolved_root):
            os.close(fd)
            raise OpError(ErrorCode.INVALID_PATH, "path escapes task workspace", field="path")
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            raise OpError(ErrorCode.INVALID_PATH, "target path is not a regular file", field="path")

        suffix = PurePosixPath(rel_path).suffix.lower()
        with os.fdopen(fd, "rb") as handle:
            existing = handle.read(HARD_MAX_BYTES + 1)
            hasher = hashlib.sha256(existing)
            oversized = len(existing) > HARD_MAX_BYTES
            if oversized:
                while chunk := handle.read(65_536):
                    hasher.update(chunk)
            current_sha256 = hasher.hexdigest()
    except OpError:
        raise
    except OSError as exc:
        raise OpError(ErrorCode.UNAVAILABLE, f"unable to read file: {exc}") from None

    if suffix in IMAGE_MIME_TYPES or b"\x00" in existing[:8192]:
        raise OpError(ErrorCode.INVALID, "binary files cannot be edited as text", field="path")
    sample = existing[:8192] if oversized else existing
    if _decode_utf8_text(sample, truncated=oversized) is None:
        raise OpError(ErrorCode.INVALID, "binary or non-UTF-8 files cannot be edited as text", field="path")

    expected_norm = expected_sha256.strip().lower()
    if not hmac.compare_digest(current_sha256, expected_norm):
        raise OpError(
            ErrorCode.CONFLICT,
            "file has changed since it was loaded; reload before saving",
            details={"reason": "sha256_mismatch", "state": current_sha256},
        )

    tmp_path: str | None = None
    try:
        fd_tmp, tmp_path = tempfile.mkstemp(prefix=".looper-edit-", suffix=".tmp", dir=resolved_candidate.parent)
        try:
            with os.fdopen(fd_tmp, "wb") as tmp_handle:
                tmp_handle.write(encoded)
                tmp_handle.flush()
                os.fsync(tmp_handle.fileno())
        except BaseException:
            raise
        os.chmod(tmp_path, stat.S_IMODE(st.st_mode))
        if candidate.is_symlink() or not resolved_candidate.parent.resolve(strict=True).is_relative_to(resolved_root):
            raise OpError(ErrorCode.INVALID_PATH, "path escapes task workspace", field="path")
        os.replace(tmp_path, resolved_candidate)
        tmp_path = None
    except OpError:
        raise
    except OSError as exc:
        raise OpError(ErrorCode.UNAVAILABLE, f"unable to write file: {exc}") from None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    return {
        "path": rel_path,
        "sha256": hashlib.sha256(encoded).hexdigest(),
        "bytes_written": len(encoded),
    }


async def write_directory_file(
    root: Path,
    rel_path: str,
    content: str,
    expected_sha256: str,
) -> dict[str, Any]:
    """Atomically write UTF-8 text to an existing confined file inside ``root``."""
    normalized = _normalize_rel_path(rel_path)
    if normalized is None:
        raise OpError(
            ErrorCode.INVALID_PATH,
            "path must be a relative path inside the workspace",
            field="path",
        )
    if not isinstance(expected_sha256, str) or not expected_sha256.strip():
        raise OpError(ErrorCode.INVALID, "expected_sha256 is required", field="expected_sha256")
    return await asyncio.to_thread(_write_file_content_sync, root, normalized, content, expected_sha256)


async def write_file_content(
    task_id: str,
    path: str,
    content: str,
    expected_sha256: str,
) -> dict[str, Any]:
    """Atomically write UTF-8 text to an existing confined file in a task's workspace."""
    normalized = _normalize_rel_path(path)
    if normalized is None:
        raise OpError(
            ErrorCode.INVALID_PATH,
            "path must be a relative path inside the task workspace",
            field="path",
        )
    if not isinstance(expected_sha256, str) or not expected_sha256.strip():
        raise OpError(ErrorCode.INVALID, "expected_sha256 is required", field="expected_sha256")
    root, reason = await _resolve_task_root(task_id)
    if root is None:
        raise OpError(
            ErrorCode.CONFLICT,
            f"task workspace is unavailable ({reason or 'workspace_missing'})",
        )
    return await write_directory_file(root, normalized, content, expected_sha256)


def _parse_lsof_local_ports(
    stdout: str, *, exclude_ports: frozenset[int], exclude_pid: int | None = None,
) -> list[dict[str, Any]]:
    """Parse ``lsof -nP -iTCP -sTCP:LISTEN`` output into deduplicated local loopback ports."""
    by_port: dict[int, dict[str, Any]] = {}
    for line in stdout.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("COMMAND "):
            continue
        # lsof columns: COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME...
        parts = stripped.split(None, 8)
        if len(parts) < 9:
            continue
        process, pid_raw, _user, _fd, _ftype, _dev, _size, node, name = parts
        if node != "TCP":
            continue
        try:
            pid = int(pid_raw)
        except ValueError:
            continue
        if exclude_pid is not None and pid == exclude_pid:
            continue
        match = _LOCAL_LSOF_LISTEN_RE.match(name.strip())
        if match is None:
            continue
        host = match.group("host")
        port = int(match.group("port"))
        if port <= 0 or port > 65535 or port in exclude_ports:
            continue
        url_host = "127.0.0.1" if host == "127.0.0.1" else "localhost"
        entry = {
            "port": port,
            "host": host,
            "process": process,
            "pid": pid,
            "url": f"http://{url_host}:{port}",
        }
        # Prefer explicit IPv4 loopback entry when both 127.0.0.1 and [::1] bind the same port.
        existing = by_port.get(port)
        if existing is None or (existing["host"] != "127.0.0.1" and host == "127.0.0.1"):
            by_port[port] = entry
    return [by_port[port] for port in sorted(by_port)[:MAX_DISCOVERED_PORTS]]


def _discover_local_ports_sync(exclude_ports: frozenset[int]) -> list[dict[str, Any]]:
    argv = ["lsof", "-nP", "-a", "-u", str(os.getuid()), "-iTCP", "-sTCP:LISTEN"]
    try:
        completed = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=PORT_DISCOVERY_TIMEOUT_SECONDS,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return []
    if completed.returncode != 0 or not completed.stdout:
        return []
    return _parse_lsof_local_ports(
        completed.stdout,
        exclude_ports=exclude_ports,
        exclude_pid=os.getpid(),
    )


async def list_local_ports(
    task_id: str, *, exclude_ports: Iterable[int] = (),
) -> dict[str, Any]:
    """Best-effort discovery of local loopback TCP listening ports owned by the current UID."""
    task = await tasks.get_task(task_id)
    if task is None:
        raise RequestError(HTTP_404, "task not found")
    excluded = DEFAULT_EXCLUDED_PORTS | frozenset(
        port for port in exclude_ports if isinstance(port, int) and 0 < port <= 65535
    )
    ports = await asyncio.to_thread(_discover_local_ports_sync, excluded)
    return {
        "task_id": task_id,
        "ports": ports,
    }
