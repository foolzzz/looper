"""Transparent Remote Devbox read-only Worktree Diff & managed loopback SSH port-forwarding.

Security invariants (v2.20.1 ERD §1.2 & §3.5):
- Dual default-off fail-closed gate: BOTH ``remote_execution.enabled`` AND
  ``remote_execution.worktree_preview.enabled`` must be ``true`` (either off -> 403).
- Host allowlist + Credential Broker gate via ``remote_exec.resolve_execution_host``.
- Remote ``worktree_path`` must be an absolute POSIX path inside the host's configured ``remote_workdir``.
- Relative ``file_path`` strictly rejects ``..``, ``.``, ``.git``, NUL, control chars, and absolute paths.
- Read-only git execution over direct-argv ``ssh`` (``BatchMode=yes``, ``GIT_OPTIONAL_LOCKS=0``,
  ``-c diff.external=``, ``-c core.hooksPath=/dev/null``), 512 KiB / 8000-line truncation cap.
- SSH local port-forwarding strictly binds ``127.0.0.1:<local_port>:127.0.0.1:<remote_port>``
  (NEVER ``0.0.0.0``), restricts ``remote_port`` to ``1024..65535``, caps 4 active forwards per host,
  and cleans up child processes on stop/task-end/drain.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import posixpath
import re
import shlex
import socket
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Any
from uuid import uuid4

from ..db import execution_hosts as db_execution_hosts
from ..db import system_settings as db_settings
from . import env_provider, git_safe, remote_exec, worktree_diff
from .ops import ErrorCode, PublicOpError

logger = logging.getLogger(__name__)

REMOTE_WORKTREE_PREVIEW_ENABLED_KEY = "remote_execution.worktree_preview.enabled"
DEFAULT_REMOTE_WORKTREE_PREVIEW_ENABLED = False

MIN_REMOTE_FORWARD_PORT = 1024
MAX_REMOTE_FORWARD_PORT = 65535
MAX_FORWARDS_PER_HOST = 4
SSH_DIFF_TIMEOUT_SECONDS = 15.0
SSH_FORWARD_STARTUP_WAIT_SECONDS = 0.25
SSH_FORWARD_READY_TIMEOUT_SECONDS = 10.0
SSH_FORWARD_READY_POLL_INTERVAL_SECONDS = 0.05
SSH_FORWARD_MAX_PORT_RETRIES = 3

_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_GIT_REF_RE = re.compile(r"^[a-zA-Z0-9._/@^~-]{1,128}$")
_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_LOCAL_PORT_CONFLICT_RE = re.compile(
    r"(address already in use|cannot listen to port|could not request local forwarding|bind.*failed)",
    re.IGNORECASE,
)
_BAD_GIT_REF_RE = re.compile(r"(unknown revision|ambiguous argument|bad revision|invalid object name)", re.IGNORECASE)

_remote_worktree_preview_enabled_mem: bool = DEFAULT_REMOTE_WORKTREE_PREVIEW_ENABLED


def _parse_bool(raw: str | None, *, default: bool) -> bool:
    if raw is None:
        return default
    cleaned = raw.strip().lower()
    if cleaned in {"1", "true", "yes", "on"}:
        return True
    if cleaned in {"0", "false", "no", "off"}:
        return False
    return default


def remote_worktree_preview_enabled_sync() -> bool:
    return _remote_worktree_preview_enabled_mem


def set_remote_worktree_preview_enabled(value: bool) -> None:
    global _remote_worktree_preview_enabled_mem
    enabled = bool(value)
    _remote_worktree_preview_enabled_mem = enabled
    if not enabled and _default_manager.has_active_or_pending():
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            _default_manager.terminate_all_sync()
        else:
            task = loop.create_task(_default_manager.stop_all())
            task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)


async def is_remote_worktree_preview_enabled(*, pool: Any = None) -> bool:
    global _remote_worktree_preview_enabled_mem
    try:
        rows = await db_settings.get_settings([REMOTE_WORKTREE_PREVIEW_ENABLED_KEY], pool=pool)
    except Exception:
        return _remote_worktree_preview_enabled_mem
    if REMOTE_WORKTREE_PREVIEW_ENABLED_KEY in rows:
        val = _parse_bool(
            rows.get(REMOTE_WORKTREE_PREVIEW_ENABLED_KEY),
            default=DEFAULT_REMOTE_WORKTREE_PREVIEW_ENABLED,
        )
        _remote_worktree_preview_enabled_mem = val
        if not val and _default_manager.has_active_or_pending():
            await _default_manager.stop_all()
        return val
    return _remote_worktree_preview_enabled_mem


async def require_remote_preview_enabled(*, pool: Any = None) -> None:
    """Dual fail-closed gate requiring BOTH ``remote_execution.enabled`` and ``remote_execution.worktree_preview.enabled``."""
    remote_enabled = await db_execution_hosts.is_remote_execution_enabled(pool=pool)
    if not remote_enabled:
        if _default_manager.has_active_or_pending():
            await _default_manager.stop_all()
        raise PublicOpError(
            ErrorCode.FORBIDDEN,
            "Remote execution is disabled (enable remote_execution.enabled to use remote worktree preview).",
            details={"reason": "remote_execution_disabled"},
        )
    preview_enabled = await is_remote_worktree_preview_enabled(pool=pool)
    if not preview_enabled:
        if _default_manager.has_active_or_pending():
            await _default_manager.stop_all()
        raise PublicOpError(
            ErrorCode.FORBIDDEN,
            "Remote worktree preview is disabled (enable remote_execution.worktree_preview.enabled).",
            details={"reason": "feature_disabled"},
        )


def validate_remote_relative_path(file_path: str) -> str:
    """Validate a repository-relative POSIX path for remote git diff (zero path traversal)."""
    if not isinstance(file_path, str):
        raise PublicOpError(
            ErrorCode.INVALID,
            "file_path must be a non-empty relative path",
            details={"reason": "path_traversal_rejected"},
        )
    if "\x00" in file_path or "\n" in file_path or "\r" in file_path:
        raise PublicOpError(
            ErrorCode.INVALID,
            "file_path contains forbidden control characters",
            details={"reason": "path_traversal_rejected"},
        )
    raw = file_path.strip()
    if not raw or raw.startswith(("/", "\\")) or _WINDOWS_DRIVE_RE.match(raw) or "\\" in raw:
        raise PublicOpError(
            ErrorCode.INVALID,
            "file_path must be a relative POSIX path inside the worktree",
            details={"reason": "path_traversal_rejected"},
        )
    parts = [p for p in raw.split("/") if p != ""]
    if not parts:
        raise PublicOpError(
            ErrorCode.INVALID,
            "file_path must not be empty",
            details={"reason": "path_traversal_rejected"},
        )
    for part in parts:
        if part in (".", "..", ".git"):
            raise PublicOpError(
                ErrorCode.INVALID,
                f"file_path contains forbidden segment {part!r}",
                details={"reason": "path_traversal_rejected"},
            )
    return "/".join(parts)


def validate_remote_worktree_path(worktree_path: str, allowed_workdir: str) -> str:
    """Validate that ``worktree_path`` is an absolute POSIX path within ``allowed_workdir``."""
    if not isinstance(worktree_path, str) or not worktree_path.strip():
        raise PublicOpError(
            ErrorCode.INVALID,
            "worktree_path is required",
            details={"reason": "path_traversal_rejected"},
        )
    raw = worktree_path.strip()
    if "\x00" in raw or "\n" in raw or "\r" in raw:
        raise PublicOpError(
            ErrorCode.INVALID,
            "worktree_path contains forbidden control characters",
            details={"reason": "path_traversal_rejected"},
        )
    if not raw.startswith("/"):
        raise PublicOpError(
            ErrorCode.INVALID,
            "worktree_path must be an absolute POSIX path",
            details={"reason": "path_traversal_rejected"},
        )
    if ".." in raw.split("/"):
        raise PublicOpError(
            ErrorCode.INVALID,
            "worktree_path must not contain '..' segments",
            details={"reason": "path_traversal_rejected"},
        )
    norm_path = posixpath.normpath(raw)
    if not allowed_workdir or not allowed_workdir.strip():
        raise PublicOpError(
            ErrorCode.FORBIDDEN,
            "execution host has no configured remote_workdir allowlist",
            details={"reason": "remote_workdir_not_configured"},
        )
    norm_base = posixpath.normpath(allowed_workdir.strip())
    if not PurePosixPath(norm_path).is_relative_to(PurePosixPath(norm_base)):
        raise PublicOpError(
            ErrorCode.FORBIDDEN,
            f"worktree_path {norm_path!r} escapes host allowed remote_workdir {norm_base!r}",
            details={"reason": "path_traversal_rejected"},
        )
    return norm_path


def validate_remote_port(remote_port: int) -> int:
    if isinstance(remote_port, bool) or not isinstance(remote_port, int):
        raise PublicOpError(
            ErrorCode.INVALID,
            "remote_port must be an integer",
            details={"reason": "invalid_port"},
        )
    if not (MIN_REMOTE_FORWARD_PORT <= remote_port <= MAX_REMOTE_FORWARD_PORT):
        raise PublicOpError(
            ErrorCode.INVALID,
            f"remote_port must be in {MIN_REMOTE_FORWARD_PORT}..{MAX_REMOTE_FORWARD_PORT}",
            details={"reason": "invalid_port"},
        )
    return int(remote_port)


def _validate_base_ref(base_ref: str | None) -> str | None:
    if base_ref is None:
        return None
    cleaned = base_ref.strip()
    if not cleaned:
        return None
    if cleaned.startswith("-") or not _GIT_REF_RE.match(cleaned):
        raise PublicOpError(ErrorCode.INVALID, f"invalid base_ref: {cleaned!r}")
    return cleaned


async def resolve_verified_remote_host(
    host_id: str,
    *,
    admit_run_id: str | None = None,
    pool: Any = None,
) -> remote_exec.ResolvedExecutionTarget:
    """Resolve and verify a remote SSH execution host under all Fail-Closed gates."""
    await require_remote_preview_enabled(pool=pool)
    try:
        target = await remote_exec.resolve_execution_host(
            on_host=host_id,
            require_enabled=True,
            require_broker=True,
            admit_run_id=admit_run_id,
            pool=pool,
        )
    except remote_exec.RemoteHostNotFoundError as exc:
        raise PublicOpError(ErrorCode.NOT_FOUND, str(exc), details={"reason": exc.code}) from None
    except remote_exec.RemoteHostCapacityError as exc:
        raise PublicOpError(
            ErrorCode.CONFLICT,
            str(exc),
            details={
                "reason": exc.code,
                "host_id": exc.host_id,
                "host_name": exc.host_name,
                "active_runs": exc.active_runs,
                "max_concurrent_runs": exc.max_concurrent_runs,
            },
        ) from None
    except (remote_exec.RemoteExecutionDisabledError, remote_exec.RemoteBrokerRequiredError) as exc:
        raise PublicOpError(ErrorCode.FORBIDDEN, str(exc), details={"reason": exc.code}) from None
    except remote_exec.RemoteExecutionError as exc:
        code = ErrorCode.FORBIDDEN if exc.code == "execution_host_disabled" else ErrorCode.INVALID
        raise PublicOpError(code, str(exc), details={"reason": exc.code}) from None

    if not target.is_remote or target.host_kind != "ssh_devbox" or not target.ssh_host:
        raise PublicOpError(
            ErrorCode.INVALID,
            f"execution host {host_id!r} is not an ssh_devbox target",
            details={"reason": "invalid_host_kind"},
        )
    return target


def _safe_git_prefix(worktree_path: str) -> str:
    return (
        "GIT_OPTIONAL_LOCKS=0 GIT_TERMINAL_PROMPT=0 GIT_PAGER=cat "
        f"git -C {shlex.quote(worktree_path)} "
        "-c diff.external= -c core.hooksPath=/dev/null -c core.fsmonitor=false -c core.useReplaceRefs=false"
    )


def build_remote_ssh_exec_argv(
    target: remote_exec.ResolvedExecutionTarget,
    remote_command: str,
    *,
    connect_timeout_seconds: int = 10,
) -> list[str]:
    transport = env_provider.parse_ssh_transport_options(target.recipe_config_json)
    if connect_timeout_seconds and transport.connect_timeout_seconds != connect_timeout_seconds:
        transport = env_provider.SshTransportOptions(
            **{**transport.__dict__, "connect_timeout_seconds": max(1, int(connect_timeout_seconds))}
        )
    return env_provider.SshDevboxDriver.build_ssh_argv(
        target.ssh_host,
        remote_command=remote_command,
        transport=transport,
    )


def build_local_port_forward_ssh_argv(
    target: remote_exec.ResolvedExecutionTarget,
    *,
    local_port: int,
    remote_port: int,
    connect_timeout_seconds: int = 10,
) -> list[str]:
    """Build direct-exec SSH argv for loopback-only local port forwarding (NEVER 0.0.0.0)."""
    validate_remote_port(remote_port)
    if not (1 <= int(local_port) <= 65535):
        raise PublicOpError(ErrorCode.INVALID, "local_port must be in 1..65535")
    env_provider.validate_ssh_host(target.ssh_host)
    transport = env_provider.parse_ssh_transport_options(target.recipe_config_json)
    if connect_timeout_seconds and transport.connect_timeout_seconds != connect_timeout_seconds:
        transport = env_provider.SshTransportOptions(
            **{**transport.__dict__, "connect_timeout_seconds": max(1, int(connect_timeout_seconds))}
        )
    return env_provider.SshDevboxDriver.build_ssh_argv(
        target.ssh_host,
        extra_ssh_args=[
            "-N",
            "-o",
            "ExitOnForwardFailure=yes",
            "-L",
            f"127.0.0.1:{int(local_port)}:127.0.0.1:{int(remote_port)}",
        ],
        transport=transport,
    )


async def _run_ssh_command_bounded(
    target: remote_exec.ResolvedExecutionTarget,
    remote_command: str,
    *,
    timeout: float = SSH_DIFF_TIMEOUT_SECONDS,
    max_stdout_bytes: int | None = None,
    max_stderr_bytes: int | None = 16384,
    stop_on_limit: bool = True,
) -> tuple[int, bytes, bytes, int, bool]:
    argv = build_remote_ssh_exec_argv(target, remote_command)
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        return await git_safe.communicate_bounded(
            proc,
            timeout=timeout,
            max_stdout_bytes=max_stdout_bytes,
            max_stderr_bytes=max_stderr_bytes,
            stop_on_limit=stop_on_limit,
        )
    except TimeoutError:
        raise PublicOpError(ErrorCode.UNAVAILABLE, "remote SSH git command timed out") from None


async def _run_ssh_command(
    target: remote_exec.ResolvedExecutionTarget,
    remote_command: str,
    *,
    timeout: float = SSH_DIFF_TIMEOUT_SECONDS,
) -> tuple[int, bytes, bytes]:
    rc, stdout, stderr, _total, _truncated = await _run_ssh_command_bounded(
        target,
        remote_command,
        timeout=timeout,
        max_stdout_bytes=None,
        max_stderr_bytes=None,
    )
    return rc, stdout, stderr


def _parse_porcelain_z(raw: bytes) -> list[tuple[str, str, str | None]]:
    """Parse ``git status --porcelain=v1 -z`` into ``(xy, path, old_path)`` tuples."""
    tokens = raw.split(b"\x00")
    entries: list[tuple[str, str, str | None]] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if len(tok) < 4:
            continue
        xy = tok[:2].decode("utf-8", errors="replace")
        path = tok[3:].decode("utf-8", errors="replace")
        old_path: str | None = None
        if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
            if i < len(tokens):
                old_path = tokens[i].decode("utf-8", errors="replace")
                i += 1
        entries.append((xy, path, old_path))
    return entries


def _parse_numstat_z(raw: bytes) -> dict[str, tuple[int, int, bool]]:
    """Parse ``git diff --numstat -z`` into ``{path: (additions, deletions, binary)}``."""
    tokens = raw.split(b"\x00")
    stats: dict[str, tuple[int, int, bool]] = {}
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if not tok:
            continue
        parts = tok.decode("utf-8", errors="replace").split("\t")
        if len(parts) < 3:
            continue
        add_s, del_s, path = parts[0], parts[1], parts[2]
        if not path and i + 1 < len(tokens):
            # rename format: add\tdel\t\0old\0new
            i += 1
            path = tokens[i].decode("utf-8", errors="replace")
            i += 1
        if add_s == "-" or del_s == "-":
            stats[path] = (0, 0, True)
        else:
            stats[path] = (int(add_s or 0), int(del_s or 0), False)
    return stats


def _parse_unified_hunks(patch_text: str) -> tuple[list[dict[str, Any]], int, int]:
    return worktree_diff.parse_unified_hunks(patch_text)


async def list_remote_diff_files(
    *,
    host_id: str,
    worktree_path: str,
    base_ref: str | None = None,
    include_untracked: bool = True,
    limit: int = worktree_diff.DEFAULT_DIFF_FILES_LIMIT,
    pool: Any = None,
) -> dict[str, Any]:
    """List changed files in a remote SSH Devbox worktree (isomorphic to ``worktree_diff.files``)."""
    target = await resolve_verified_remote_host(host_id, pool=pool)
    norm_wt = validate_remote_worktree_path(worktree_path, target.remote_workdir)
    clean_base = _validate_base_ref(base_ref)
    limit = max(1, min(int(limit), worktree_diff.MAX_DIFF_FILES))

    git = _safe_git_prefix(norm_wt)
    meta_cmd = (
        f"BRANCH=$({git} symbolic-ref --short -q HEAD 2>/dev/null || echo HEAD); "
        f"SHA=$({git} rev-parse --verify -q HEAD 2>/dev/null || true); "
        "printf '%s\\n%s\\n' \"$BRANCH\" \"$SHA\""
    )
    rc_meta, out_meta, _ = await _run_ssh_command(target, meta_cmd)
    meta_lines = out_meta.decode("utf-8", errors="replace").splitlines() if rc_meta == 0 else []
    branch = meta_lines[0].strip() if len(meta_lines) >= 1 else ""
    head_sha = meta_lines[1].strip() if len(meta_lines) >= 2 else ""

    untracked_flag = "--untracked-files=all" if include_untracked else "--untracked-files=no"
    rc_st, out_st, err_st = await _run_ssh_command(target, f"{git} status --porcelain=v1 -z {untracked_flag}")
    if rc_st != 0:
        raise PublicOpError(
            ErrorCode.UNAVAILABLE,
            f"remote git status failed: {err_st.decode('utf-8', errors='replace')[:200]}",
        )

    if clean_base:
        ns_cmd = f"{git} diff --numstat -z --no-ext-diff --no-color {shlex.quote(clean_base)}"
    elif head_sha:
        ns_cmd = f"{git} diff --numstat -z --no-ext-diff --no-color HEAD"
    else:
        ns_cmd = f"{git} diff --cached --numstat -z --no-ext-diff --no-color"

    rc_ns, out_ns, err_ns = await _run_ssh_command(target, ns_cmd)
    if rc_ns != 0:
        err_text = err_ns.decode("utf-8", errors="replace").strip()[:200]
        if clean_base and _BAD_GIT_REF_RE.search(err_text):
            raise PublicOpError(
                ErrorCode.INVALID,
                f"invalid remote base_ref {clean_base!r}: {err_text}",
                details={"reason": "invalid_base_ref"},
            )
        raise PublicOpError(
            ErrorCode.UNAVAILABLE,
            f"remote git diff --numstat failed: {err_text}",
            details={"reason": "git_numstat_failed"},
        )
    numstats = _parse_numstat_z(out_ns)

    parsed = _parse_porcelain_z(out_st)
    file_map: dict[str, dict[str, Any]] = {}
    for xy, path, old_path in parsed:
        staged = xy[0] not in (" ", "?")
        status_char = "?" if xy == "??" else (xy[1] if xy[1] != " " else xy[0])
        file_map[path] = {
            "path": path,
            "old_path": old_path,
            "status": status_char,
            "staged": staged,
        }

    # Include committed changes relative to base_ref even when the working tree is clean.
    if clean_base:
        for path in numstats:
            if path not in file_map:
                file_map[path] = {
                    "path": path,
                    "old_path": None,
                    "status": "M",
                    "staged": True,
                }

    sorted_paths = sorted(file_map.keys())
    truncated = len(sorted_paths) > limit
    files: list[dict[str, Any]] = []
    total_add = 0
    total_del = 0

    for path in sorted_paths[:limit]:
        entry = file_map[path]
        adds, dels, is_bin = numstats.get(path, (0, 0, False))
        total_add += adds
        total_del += dels
        files.append({
            "path": path,
            "old_path": entry["old_path"],
            "status": entry["status"],
            "staged": entry["staged"],
            "additions": adds,
            "deletions": dels,
            "binary": is_bin,
            "truncated": False,
            "open_comment_count": 0,
        })

    return {
        "worktree_key": f"remote:{target.name}:{norm_wt}",
        "branch": branch,
        "base_ref": clean_base,
        "head_sha": head_sha,
        "files": files,
        "truncated": truncated,
        "total_additions": total_add,
        "total_deletions": total_del,
    }


async def get_remote_file_patch(
    *,
    host_id: str,
    worktree_path: str,
    file_path: str,
    base_ref: str | None = None,
    context_lines: int = 3,
    pool: Any = None,
) -> dict[str, Any]:
    """Read a bounded read-only diff patch for one file on a remote SSH Devbox worktree."""
    target = await resolve_verified_remote_host(host_id, pool=pool)
    norm_wt = validate_remote_worktree_path(worktree_path, target.remote_workdir)
    norm_file = validate_remote_relative_path(file_path)
    clean_base = _validate_base_ref(base_ref)
    ctx = max(0, min(int(context_lines), 20))

    git = _safe_git_prefix(norm_wt)
    if clean_base:
        cmd = f"{git} diff --no-ext-diff --no-color -U{ctx} {shlex.quote(clean_base)} -- {shlex.quote(norm_file)}"
    else:
        cmd = (
            f"if {git} rev-parse --verify -q HEAD >/dev/null 2>&1; then "
            f"{git} diff --no-ext-diff --no-color -U{ctx} HEAD -- {shlex.quote(norm_file)}; "
            f"else {git} diff --no-ext-diff --no-color -U{ctx} --cached -- {shlex.quote(norm_file)}; fi"
        )
    rc, stdout, stderr, total_bytes, diff_truncated = await _run_ssh_command_bounded(
        target,
        cmd,
        max_stdout_bytes=worktree_diff.MAX_FILE_PATCH_BYTES,
        stop_on_limit=True,
    )
    if not diff_truncated and rc != 0:
        err_text = stderr.decode("utf-8", errors="replace").strip()[:200]
        if clean_base and _BAD_GIT_REF_RE.search(err_text):
            raise PublicOpError(
                ErrorCode.INVALID,
                f"invalid remote base_ref {clean_base!r}: {err_text}",
                details={"reason": "invalid_base_ref"},
            )
        raise PublicOpError(
            ErrorCode.UNAVAILABLE,
            f"remote git diff failed: {err_text}",
        )

    byte_size = total_bytes
    is_binary = (
        b"\x00" in stdout[: worktree_diff.BINARY_SNIFF_BYTES]
        or b"\nBinary files " in stdout[:4096]
        or stdout.startswith(b"Binary files ")
    )
    if is_binary:
        return {
            "worktree_key": f"remote:{target.name}:{norm_wt}",
            "file_path": norm_file,
            "status": "M",
            "binary": True,
            "truncated": False,
            "truncation_reason": "binary_file",
            "byte_size": byte_size,
            "additions": 0,
            "deletions": 0,
            "patch": "",
            "hunks": [],
        }

    truncated = bool(diff_truncated)
    truncation_reason: str | None = "byte_limit_exceeded" if diff_truncated else None
    if len(stdout) > worktree_diff.MAX_FILE_PATCH_BYTES:
        stdout = stdout[: worktree_diff.MAX_FILE_PATCH_BYTES]
        truncated = True
        truncation_reason = "byte_limit_exceeded"

    patch_text = stdout.decode("utf-8", errors="replace")
    lines = patch_text.splitlines()
    if len(lines) > worktree_diff.MAX_FILE_DIFF_LINES:
        patch_text = "\n".join(lines[: worktree_diff.MAX_FILE_DIFF_LINES])
        truncated = True
        truncation_reason = truncation_reason or "line_limit_exceeded"

    hunks, additions, deletions = _parse_unified_hunks(patch_text)
    return {
        "worktree_key": f"remote:{target.name}:{norm_wt}",
        "file_path": norm_file,
        "status": "M",
        "binary": False,
        "truncated": truncated,
        "truncation_reason": truncation_reason,
        "byte_size": byte_size,
        "additions": additions,
        "deletions": deletions,
        "patch": patch_text,
        "hunks": hunks,
    }


def _allocate_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@dataclass
class ManagedPortForward:
    forward_id: str
    host_id: str
    host_name: str
    ssh_host: str
    local_port: int
    remote_port: int
    task_id: str | None
    worktree_key: str | None
    created_at: str
    process: asyncio.subprocess.Process | None = None

    @property
    def local_url(self) -> str:
        return f"http://127.0.0.1:{self.local_port}"

    def is_alive(self) -> bool:
        return self.process is not None and self.process.returncode is None

    def to_view(self) -> dict[str, Any]:
        return {
            "forward_id": self.forward_id,
            "host_id": self.host_id,
            "host_name": self.host_name,
            "local_port": self.local_port,
            "local_url": self.local_url,
            "remote_port": self.remote_port,
            "task_id": self.task_id,
            "worktree_key": self.worktree_key,
            "healthy": self.is_alive(),
            "created_at": self.created_at,
        }


async def _probe_loopback_port(local_port: int, *, timeout: float = 0.25) -> bool:
    """Return True if 127.0.0.1:<local_port> accepts a TCP connection."""
    try:
        async with asyncio.timeout(max(0.05, float(timeout))):
            _reader, writer = await asyncio.open_connection("127.0.0.1", int(local_port))
    except (OSError, TimeoutError):
        return False
    writer.close()
    with contextlib.suppress(Exception):
        await writer.wait_closed()
    return True


@dataclass
class _PendingForward:
    forward_id: str
    host_id: str
    host_name: str
    task_id: str | None
    worktree_key: str | None
    process: asyncio.subprocess.Process | None = None
    cancelled: bool = False


class PortForwardManager:
    """Lifecycle-bound registry for loopback-only SSH local port forwards."""

    def __init__(
        self,
        *,
        ready_timeout_seconds: float = SSH_FORWARD_READY_TIMEOUT_SECONDS,
        probe_interval_seconds: float = SSH_FORWARD_READY_POLL_INTERVAL_SECONDS,
        max_port_retries: int = SSH_FORWARD_MAX_PORT_RETRIES,
    ) -> None:
        self._forwards: dict[str, ManagedPortForward] = {}
        self._pending: dict[str, _PendingForward] = {}
        self._closing: bool = False
        self._ready_timeout_seconds = max(0.05, float(ready_timeout_seconds))
        self._probe_interval_seconds = max(0.01, float(probe_interval_seconds))
        self._max_port_retries = max(1, int(max_port_retries))

    def reopen(self) -> None:
        """Allow new forwards again (called on fresh server startup)."""
        self._closing = False

    def has_forward(self, forward_id: str) -> bool:
        return forward_id in self._forwards or forward_id in self._pending

    def has_active_or_pending(self) -> bool:
        self._prune_dead()
        return bool(self._forwards or self._pending)

    def terminate_all_sync(self) -> None:
        """Best-effort synchronous termination for non-async callers."""
        for fwd in list(self._forwards.values()):
            proc = fwd.process
            if proc is not None and proc.returncode is None:
                with contextlib.suppress(ProcessLookupError, OSError):
                    proc.terminate()
        self._forwards.clear()
        for pending in list(self._pending.values()):
            pending.cancelled = True
            proc = pending.process
            if proc is not None and proc.returncode is None:
                with contextlib.suppress(ProcessLookupError, OSError):
                    proc.terminate()
        self._pending.clear()

    def _prune_dead(self) -> None:
        dead = [fid for fid, fwd in self._forwards.items() if not fwd.is_alive()]
        for fid in dead:
            self._forwards.pop(fid, None)

    def active_for_host(self, host_id: str) -> list[ManagedPortForward]:
        self._prune_dead()
        return [fwd for fwd in self._forwards.values() if fwd.host_id == host_id]

    def _reserved_count_for_host(self, host_id: str) -> int:
        self._prune_dead()
        active = sum(1 for fwd in self._forwards.values() if fwd.host_id == host_id)
        pending = sum(1 for item in self._pending.values() if item.host_id == host_id)
        return active + pending

    async def _wait_for_ready(
        self,
        *,
        local_port: int,
        proc: asyncio.subprocess.Process,
        timeout: float,
    ) -> tuple[bool, str, bool]:
        """Wait until ``127.0.0.1:<local_port>`` accepts a TCP connection or ``proc`` exits.

        Returns ``(ready, error_detail, is_port_conflict)``.
        """
        if SSH_FORWARD_STARTUP_WAIT_SECONDS <= 0:
            await asyncio.sleep(0)
            if proc.returncode is not None:
                stderr = getattr(proc, "stderr", None)
                err_bytes = await stderr.read() if stderr is not None else b""
                detail = err_bytes.decode("utf-8", errors="replace").strip()[:200]
                return False, detail, bool(_LOCAL_PORT_CONFLICT_RE.search(detail))
            return True, "", False

        deadline = time.monotonic() + max(0.05, float(timeout))
        while True:
            if proc.returncode is not None:
                stderr = getattr(proc, "stderr", None)
                err_bytes = await stderr.read() if stderr is not None else b""
                detail = err_bytes.decode("utf-8", errors="replace").strip()[:200]
                return False, detail, bool(_LOCAL_PORT_CONFLICT_RE.search(detail))

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False, "", False

            if await _probe_loopback_port(local_port, timeout=min(0.25, remaining)):
                if proc.returncode is None:
                    return True, "", False
                stderr = getattr(proc, "stderr", None)
                err_bytes = await stderr.read() if stderr is not None else b""
                detail = err_bytes.decode("utf-8", errors="replace").strip()[:200]
                return False, detail, bool(_LOCAL_PORT_CONFLICT_RE.search(detail))

            sleep_for = min(self._probe_interval_seconds, max(0.0, deadline - time.monotonic()))
            if sleep_for <= 0:
                return False, "", False
            await asyncio.sleep(sleep_for)

    async def start(
        self,
        *,
        host_id: str,
        remote_port: int,
        task_id: str | None = None,
        worktree_key: str | None = None,
        pool: Any = None,
    ) -> dict[str, Any]:
        target = await resolve_verified_remote_host(host_id, pool=pool)
        port = validate_remote_port(remote_port)
        resolved_host_id = str(target.host_id or target.name)
        clean_task_id = task_id.strip() if isinstance(task_id, str) and task_id.strip() else None
        clean_worktree_key = worktree_key.strip() if isinstance(worktree_key, str) and worktree_key.strip() else None

        # Atomic check-and-reserve before the first await so concurrent starts cannot exceed the per-host cap.
        if self._closing:
            raise PublicOpError(
                ErrorCode.UNAVAILABLE,
                "port forward manager is shutting down",
                details={"reason": "shutting_down"},
            )
        if self._reserved_count_for_host(resolved_host_id) >= MAX_FORWARDS_PER_HOST:
            raise PublicOpError(
                ErrorCode.FORBIDDEN,
                f"maximum concurrent port forwards ({MAX_FORWARDS_PER_HOST}) reached for host {target.name!r}",
                details={"reason": "port_forward_limit_reached"},
            )

        fid = f"pf_{uuid4().hex[:12]}"
        pending = _PendingForward(
            forward_id=fid,
            host_id=resolved_host_id,
            host_name=target.name,
            task_id=clean_task_id,
            worktree_key=clean_worktree_key,
        )
        self._pending[fid] = pending

        local_port = 0
        proc: asyncio.subprocess.Process | None = None
        try:
            last_error = ""
            for attempt in range(1, self._max_port_retries + 1):
                if self._closing or pending.cancelled or fid not in self._pending:
                    raise PublicOpError(
                        ErrorCode.UNAVAILABLE,
                        "port forward startup was cancelled",
                        details={"reason": "startup_cancelled"},
                    )
                local_port = _allocate_loopback_port()
                argv = build_local_port_forward_ssh_argv(target, local_port=local_port, remote_port=port)
                proc = await asyncio.create_subprocess_exec(
                    *argv,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE,
                )
                pending.process = proc

                ready, detail, is_conflict = await self._wait_for_ready(
                    local_port=local_port,
                    proc=proc,
                    timeout=self._ready_timeout_seconds,
                )
                if ready:
                    break

                await self._terminate_process(proc)
                pending.process = None
                proc = None
                last_error = detail
                if is_conflict and attempt < self._max_port_retries:
                    continue
                if detail:
                    raise PublicOpError(
                        ErrorCode.UNAVAILABLE,
                        f"SSH port forward exited early: {detail}",
                        details={"reason": "port_forward_failed"},
                    )
                raise PublicOpError(
                    ErrorCode.UNAVAILABLE,
                    f"SSH port forward did not become ready on 127.0.0.1:{local_port} within "
                    f"{self._ready_timeout_seconds:.1f}s",
                    details={"reason": "port_forward_not_ready"},
                )
            else:
                raise PublicOpError(
                    ErrorCode.UNAVAILABLE,
                    f"SSH port forward failed after {self._max_port_retries} port allocation attempts"
                    + (f": {last_error}" if last_error else ""),
                    details={"reason": "port_forward_port_conflict"},
                )

            if self._closing or pending.cancelled or fid not in self._pending:
                if proc is not None:
                    await self._terminate_process(proc)
                raise PublicOpError(
                    ErrorCode.UNAVAILABLE,
                    "port forward startup was cancelled",
                    details={"reason": "startup_cancelled"},
                )

            fwd = ManagedPortForward(
                forward_id=fid,
                host_id=resolved_host_id,
                host_name=target.name,
                ssh_host=target.ssh_host,
                local_port=local_port,
                remote_port=port,
                task_id=clean_task_id,
                worktree_key=clean_worktree_key,
                created_at=datetime.now(timezone.utc).isoformat(),
                process=proc,
            )
            self._pending.pop(fid, None)
            self._forwards[fid] = fwd
            return fwd.to_view()
        except BaseException:
            self._pending.pop(fid, None)
            if pending.process is not None:
                await self._terminate_process(pending.process)
                pending.process = None
            elif proc is not None:
                await self._terminate_process(proc)
            raise

    async def stop(self, forward_id: str) -> dict[str, Any]:
        fwd = self._forwards.pop(forward_id, None)
        if fwd is not None:
            await self._terminate(fwd)
            return {"forward_id": forward_id, "stopped": True}
        pending = self._pending.pop(forward_id, None)
        if pending is not None:
            pending.cancelled = True
            if pending.process is not None:
                await self._terminate_process(pending.process)
                pending.process = None
            return {"forward_id": forward_id, "stopped": True}
        raise PublicOpError(ErrorCode.NOT_FOUND, f"port forward not found: {forward_id!r}")

    async def stop_for_task(self, task_id: str) -> int:
        if not task_id:
            return 0
        count = 0
        targets = [fid for fid, fwd in self._forwards.items() if fwd.task_id == task_id]
        for fid in targets:
            fwd = self._forwards.pop(fid, None)
            if fwd is not None:
                await self._terminate(fwd)
                count += 1
        pending_targets = [fid for fid, item in self._pending.items() if item.task_id == task_id]
        for fid in pending_targets:
            item = self._pending.pop(fid, None)
            if item is not None:
                item.cancelled = True
                if item.process is not None:
                    await self._terminate_process(item.process)
                    item.process = None
                count += 1
        return count

    async def stop_for_worktree(self, worktree_key: str) -> int:
        if not worktree_key:
            return 0
        count = 0
        targets = [fid for fid, fwd in self._forwards.items() if fwd.worktree_key == worktree_key]
        for fid in targets:
            fwd = self._forwards.pop(fid, None)
            if fwd is not None:
                await self._terminate(fwd)
                count += 1
        pending_targets = [fid for fid, item in self._pending.items() if item.worktree_key == worktree_key]
        for fid in pending_targets:
            item = self._pending.pop(fid, None)
            if item is not None:
                item.cancelled = True
                if item.process is not None:
                    await self._terminate_process(item.process)
                    item.process = None
                count += 1
        return count

    async def stop_for_worktree_path(self, worktree_path: str) -> int:
        """Stop forwards matching a worktree key or a ``remote:<host>:<worktree_path>`` suffix."""
        if not worktree_path:
            return 0
        norm = posixpath.normpath(worktree_path.strip())
        suffix = f":{norm}"

        def _matches(key: str | None) -> bool:
            if not key:
                return False
            return key == norm or key.endswith(suffix)

        count = 0
        targets = [fid for fid, fwd in self._forwards.items() if _matches(fwd.worktree_key)]
        for fid in targets:
            fwd = self._forwards.pop(fid, None)
            if fwd is not None:
                await self._terminate(fwd)
                count += 1
        pending_targets = [fid for fid, item in self._pending.items() if _matches(item.worktree_key)]
        for fid in pending_targets:
            item = self._pending.pop(fid, None)
            if item is not None:
                item.cancelled = True
                if item.process is not None:
                    await self._terminate_process(item.process)
                    item.process = None
                count += 1
        return count

    async def stop_for_host(self, host_id: str) -> int:
        if not host_id:
            return 0
        count = 0
        targets = [fid for fid, fwd in self._forwards.items() if fwd.host_id == host_id or fwd.host_name == host_id]
        for fid in targets:
            fwd = self._forwards.pop(fid, None)
            if fwd is not None:
                await self._terminate(fwd)
                count += 1
        pending_targets = [
            fid for fid, item in self._pending.items() if item.host_id == host_id or item.host_name == host_id
        ]
        for fid in pending_targets:
            item = self._pending.pop(fid, None)
            if item is not None:
                item.cancelled = True
                if item.process is not None:
                    await self._terminate_process(item.process)
                    item.process = None
                count += 1
        return count

    async def stop_all(self) -> int:
        items = list(self._forwards.values())
        self._forwards.clear()
        pending_items = list(self._pending.values())
        self._pending.clear()
        for pending in pending_items:
            pending.cancelled = True
            if pending.process is not None:
                await self._terminate_process(pending.process)
                pending.process = None
        for fwd in items:
            await self._terminate(fwd)
        return len(items) + len(pending_items)

    async def shutdown(self) -> int:
        """Stop accepting new forwards and terminate all active and in-flight forwards."""
        self._closing = True
        return await self.stop_all()

    def list_forwards(self, *, host_id: str | None = None, task_id: str | None = None) -> list[dict[str, Any]]:
        self._prune_dead()
        out = []
        for fwd in self._forwards.values():
            if host_id and fwd.host_id != host_id and fwd.host_name != host_id:
                continue
            if task_id and fwd.task_id != task_id:
                continue
            out.append(fwd.to_view())
        return out

    @staticmethod
    async def _terminate_process(proc: asyncio.subprocess.Process | None) -> None:
        if proc is None or proc.returncode is not None:
            return
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.terminate()
        try:
            async with asyncio.timeout(3.0):
                await proc.wait()
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.kill()
            with contextlib.suppress(Exception):
                await proc.wait()

    @classmethod
    async def _terminate(cls, fwd: ManagedPortForward) -> None:
        await cls._terminate_process(fwd.process)


_default_manager = PortForwardManager()


def get_port_forward_manager() -> PortForwardManager:
    return _default_manager
