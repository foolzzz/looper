"""Opt-in declarative git worktree lifecycle hooks (Phase E5).

Strictly opt-in: ``hooks_enabled=True`` in the operator's project configuration
is mandatory. When ``hooks_enabled`` is false or absent, this module never reads
repository YAML files, never copies files, and never executes commands.

Security boundaries:
- ``.looper/workspace.yaml`` / ``looper-workspace.yaml`` are parsed with
  ``yaml.safe_load``, bounded to 32 KiB, opened with ``O_NOFOLLOW``, and may
  never self-enable ``hooks_enabled``.
- ``copy_workspace_files`` validates every path as strictly relative with no
  ``..`` segments, refuses symlinks on both intermediate directories and target
  files (``O_NOFOLLOW``), enforces regular-file checks, and caps copies at 32
  files and 10 MiB total.
- ``run_hook_command`` runs in its own process group (``start_new_session=True``)
  bounded by ``asyncio.timeout(...)`` and terminates the entire process group on
  timeout.
"""

from __future__ import annotations

import asyncio
import errno
import io
import os
import re
import shlex
import signal
import stat
import tarfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from .bot_memory_guardrails import BotMemoryGuardrailError, check_no_secrets

MAX_YAML_BYTES = 32 * 1024
MAX_COPY_FILES = 32
MAX_COPY_TOTAL_BYTES = 10 * 1024 * 1024
MAX_OUTPUT_CHARS = 16_000
DEFAULT_HOOK_TIMEOUT_SECONDS = 120
MIN_HOOK_TIMEOUT_SECONDS = 5
MAX_HOOK_TIMEOUT_SECONDS = 1800
_KILL_GRACE_SECONDS = 2.0
_COPY_CHUNK_BYTES = 64 * 1024
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
SENSITIVE_COPY_FILENAMES: frozenset[str] = frozenset({
    ".netrc",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
    ".npmrc",
    ".pypirc",
})

REPO_YAML_CANDIDATES: tuple[str, ...] = (".looper/workspace.yaml", "looper-workspace.yaml")


class WorkspaceHookError(Exception):
    """Raised when a workspace hook configuration or file copy violates safety or fails."""


@dataclass(frozen=True)
class WorkspaceHookConfig:
    hooks_enabled: bool = False
    copy_files: tuple[str, ...] = ()
    setup_command: str = ""
    teardown_command: str = ""
    hook_timeout_seconds: int = DEFAULT_HOOK_TIMEOUT_SECONDS
    yaml_source: str | None = None


@dataclass(frozen=True)
class CopyReport:
    copied: tuple[str, ...]
    skipped: tuple[str, ...]
    total_bytes: int


@dataclass(frozen=True)
class HookResult:
    ok: bool
    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool
    duration_ms: int


@dataclass(frozen=True)
class SetupOutcome:
    ran: bool
    copy: CopyReport | None = None
    hook: HookResult | None = None


def validate_relative_copy_path(raw: str) -> str:
    """Validate and normalize a relative file path for ``copy_files``.

    Refuses empty strings, NUL bytes, absolute paths, drive prefixes,
    backslashes, and ``.`` / ``..`` segments.
    """
    if not isinstance(raw, str):
        raise WorkspaceHookError(f"copy_files entry must be a string, got {type(raw).__name__}")
    text = raw.strip()
    if not text:
        raise WorkspaceHookError("copy_files entry cannot be empty")
    if "\x00" in text or "\n" in text or "\r" in text:
        raise WorkspaceHookError(f"copy_files path contains control characters: {raw!r}")
    if "\\" in text or text.startswith("/") or os.path.isabs(text):
        raise WorkspaceHookError(f"copy_files path must be a relative POSIX path: {raw!r}")
    if ":" in text.split("/", 1)[0]:
        raise WorkspaceHookError(f"copy_files path cannot contain a drive prefix: {raw!r}")

    parts = PurePosixPath(text).parts
    if not parts:
        raise WorkspaceHookError(f"copy_files path is empty: {raw!r}")
    for part in parts:
        if part in ("", ".", "..", "/"):
            raise WorkspaceHookError(f"copy_files path cannot contain traversal segment {part!r}: {raw!r}")
    return "/".join(parts)


def _clamp_timeout(value: Any, *, default: int = DEFAULT_HOOK_TIMEOUT_SECONDS) -> int:
    if value is None:
        return default
    try:
        seconds = int(value)
    except (TypeError, ValueError) as exc:
        raise WorkspaceHookError(f"invalid hook_timeout_seconds: {value!r}") from exc
    return max(MIN_HOOK_TIMEOUT_SECONDS, min(MAX_HOOK_TIMEOUT_SECONDS, seconds))


def _ensure_no_symlink_components(root_real: Path, rel_parts: Sequence[str], *, check_leaf: bool) -> Path:
    """Verify every traversed component inside ``root_real`` is not a symlink and stays within ``root_real``."""
    current = root_real
    limit = len(rel_parts) if check_leaf else max(0, len(rel_parts) - 1)
    for index, part in enumerate(rel_parts):
        current = current / part
        if index < limit:
            try:
                st = os.lstat(current)
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(st.st_mode):
                raise WorkspaceHookError(f"refusing symlink path component: {'/'.join(rel_parts[:index + 1])}")
    resolved = current.resolve()
    try:
        resolved.relative_to(root_real)
    except ValueError:
        raise WorkspaceHookError(f"path escapes root directory: {'/'.join(rel_parts)}") from None
    return current


def _read_bounded_regular_file(root_real: Path, rel_path: str, max_bytes: int) -> bytes | None:
    """Read a regular file inside ``root_real`` refusing symlinks and files over ``max_bytes``."""
    parts = PurePosixPath(rel_path).parts
    target = _ensure_no_symlink_components(root_real, parts, check_leaf=True)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(target), flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EMLINK):
            raise WorkspaceHookError(f"refusing symlink file: {rel_path}") from None
        raise WorkspaceHookError(f"cannot open {rel_path}: {exc}") from None

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise WorkspaceHookError(f"refusing non-regular file: {rel_path}")
        if st.st_size > max_bytes:
            raise WorkspaceHookError(f"{rel_path} exceeds {max_bytes} byte limit")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, _COPY_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise WorkspaceHookError(f"{rel_path} exceeds {max_bytes} byte limit")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def load_repo_workspace_yaml(project_dir: str | Path) -> dict[str, Any]:
    """Read optional ``.looper/workspace.yaml`` or ``looper-workspace.yaml`` safely.

    Returns a normalized dict with optional keys ``source``, ``copy_files``,
    ``setup_command``, ``teardown_command``, ``hook_timeout_seconds``.
    Never reads or returns ``hooks_enabled`` from repository files.
    """
    base = Path(project_dir)
    if not base.is_dir():
        return {}
    root_real = base.resolve()

    for candidate in REPO_YAML_CANDIDATES:
        raw_bytes = _read_bounded_regular_file(root_real, candidate, MAX_YAML_BYTES)
        if raw_bytes is None:
            continue
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise WorkspaceHookError(f"{candidate} is not valid UTF-8") from exc
        try:
            parsed = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise WorkspaceHookError(f"failed to parse {candidate}: {exc}") from None
        if parsed is None:
            return {"source": candidate}
        if not isinstance(parsed, Mapping):
            raise WorkspaceHookError(f"{candidate} must contain a YAML mapping")

        result: dict[str, Any] = {"source": candidate}
        if "copy_files" in parsed and parsed["copy_files"] is not None:
            raw_files = parsed["copy_files"]
            if not isinstance(raw_files, list):
                raise WorkspaceHookError(f"{candidate}: copy_files must be a list of relative paths")
            if len(raw_files) > MAX_COPY_FILES:
                raise WorkspaceHookError(f"{candidate}: copy_files exceeds {MAX_COPY_FILES} file limit")
            result["copy_files"] = [validate_relative_copy_path(item) for item in raw_files]

        setup = parsed.get("setup_command")
        if setup is None:
            setup = parsed.get("setup")
        if setup is not None:
            if not isinstance(setup, str):
                raise WorkspaceHookError(f"{candidate}: setup_command must be a string")
            result["setup_command"] = setup.strip()

        teardown = parsed.get("teardown_command")
        if teardown is None:
            teardown = parsed.get("teardown")
        if teardown is not None:
            if not isinstance(teardown, str):
                raise WorkspaceHookError(f"{candidate}: teardown_command must be a string")
            result["teardown_command"] = teardown.strip()

        timeout = parsed.get("hook_timeout_seconds")
        if timeout is None:
            timeout = parsed.get("timeout_seconds")
        if timeout is not None:
            result["hook_timeout_seconds"] = _clamp_timeout(timeout)

        return result

    return {}


def resolve_hook_config(
    db_config: Mapping[str, Any] | None,
    project_dir: str | Path | None = None,
) -> WorkspaceHookConfig:
    """Merge explicit DB hook config with optional repo YAML fallback.

    Strictly opt-in: if ``db_config`` is missing or ``hooks_enabled`` is false,
    returns a disabled config immediately without touching the filesystem.
    """
    if not db_config or not bool(db_config.get("hooks_enabled")):
        return WorkspaceHookConfig(hooks_enabled=False)

    repo_yaml = load_repo_workspace_yaml(project_dir) if project_dir else {}

    db_copy_raw = db_config.get("copy_files") or []
    if not isinstance(db_copy_raw, Sequence) or isinstance(db_copy_raw, (str, bytes)):
        raise WorkspaceHookError("copy_files must be a sequence of relative paths")
    if len(db_copy_raw) > MAX_COPY_FILES:
        raise WorkspaceHookError(f"copy_files exceeds {MAX_COPY_FILES} file limit")
    db_copy = [validate_relative_copy_path(item) for item in db_copy_raw]
    effective_copy = tuple(db_copy) if db_copy else tuple(repo_yaml.get("copy_files") or ())

    db_setup = str(db_config.get("setup_command") or "").strip()
    effective_setup = db_setup or str(repo_yaml.get("setup_command") or "").strip()

    db_teardown = str(db_config.get("teardown_command") or "").strip()
    effective_teardown = db_teardown or str(repo_yaml.get("teardown_command") or "").strip()

    db_timeout = db_config.get("hook_timeout_seconds")
    if db_timeout is not None:
        effective_timeout = _clamp_timeout(db_timeout)
    elif "hook_timeout_seconds" in repo_yaml:
        effective_timeout = _clamp_timeout(repo_yaml["hook_timeout_seconds"])
    else:
        effective_timeout = DEFAULT_HOOK_TIMEOUT_SECONDS

    return WorkspaceHookConfig(
        hooks_enabled=True,
        copy_files=effective_copy,
        setup_command=effective_setup,
        teardown_command=effective_teardown,
        hook_timeout_seconds=effective_timeout,
        yaml_source=repo_yaml.get("source"),
    )


def copy_workspace_files(
    project_dir: str | Path,
    worktree_dir: str | Path,
    rel_paths: Sequence[str],
) -> CopyReport:
    """Safely copy up to 32 regular files (max 10 MiB total) into a worktree.

    Every path must be relative with no ``..`` segments, resolve inside
    ``project_dir`` and ``worktree_dir``, and contain no symlinks (enforced via
    component ``lstat`` and ``os.O_NOFOLLOW``).
    """
    if len(rel_paths) > MAX_COPY_FILES:
        raise WorkspaceHookError(f"copy_files exceeds maximum of {MAX_COPY_FILES} files")

    normalized_paths = [validate_relative_copy_path(p) for p in rel_paths]
    if not normalized_paths:
        return CopyReport(copied=(), skipped=(), total_bytes=0)

    src_root = Path(project_dir).resolve()
    dst_root = Path(worktree_dir).resolve()
    if not src_root.is_dir():
        raise WorkspaceHookError(f"project directory does not exist: {project_dir}")
    if not dst_root.is_dir():
        raise WorkspaceHookError(f"worktree directory does not exist: {worktree_dir}")

    copied: list[str] = []
    skipped: list[str] = []
    total_bytes = 0
    nofollow = getattr(os, "O_NOFOLLOW", 0)

    for rel in dict.fromkeys(normalized_paths):
        parts = PurePosixPath(rel).parts
        src_path = _ensure_no_symlink_components(src_root, parts, check_leaf=True)

        try:
            src_fd = os.open(str(src_path), os.O_RDONLY | nofollow)
        except FileNotFoundError:
            skipped.append(rel)
            continue
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EMLINK):
                raise WorkspaceHookError(f"refusing symlink source file: {rel}") from None
            raise WorkspaceHookError(f"cannot open source file {rel}: {exc}") from None

        try:
            st = os.fstat(src_fd)
            if not stat.S_ISREG(st.st_mode):
                raise WorkspaceHookError(f"refusing non-regular source file: {rel}")
            if total_bytes + st.st_size > MAX_COPY_TOTAL_BYTES:
                raise WorkspaceHookError(
                    f"copy_files total size exceeds {MAX_COPY_TOTAL_BYTES} byte limit at {rel}"
                )

            # Verify destination intermediate components are safe and create missing parent dirs.
            _ensure_no_symlink_components(dst_root, parts, check_leaf=True)
            dst_path = dst_root.joinpath(*parts)
            dst_parent = dst_root
            for parent_part in parts[:-1]:
                dst_parent = dst_parent / parent_part
                try:
                    parent_st = os.lstat(dst_parent)
                except FileNotFoundError:
                    dst_parent.mkdir(exist_ok=True)
                else:
                    if stat.S_ISLNK(parent_st.st_mode) or not stat.S_ISDIR(parent_st.st_mode):
                        raise WorkspaceHookError(f"refusing unsafe destination directory for {rel}")

            try:
                existing_dst = os.lstat(dst_path)
            except FileNotFoundError:
                pass
            else:
                if stat.S_ISLNK(existing_dst.st_mode):
                    raise WorkspaceHookError(f"refusing symlink destination file: {rel}")
                if stat.S_ISDIR(existing_dst.st_mode):
                    raise WorkspaceHookError(f"destination path is a directory: {rel}")

            safe_mode = (st.st_mode & 0o777) & ~0o111
            if st.st_mode & 0o100:
                safe_mode |= 0o100
            safe_mode = safe_mode or 0o644

            try:
                dst_fd = os.open(
                    str(dst_path),
                    os.O_WRONLY | os.O_CREAT | os.O_TRUNC | nofollow,
                    safe_mode,
                )
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.EMLINK):
                    raise WorkspaceHookError(f"refusing symlink destination file: {rel}") from None
                raise WorkspaceHookError(f"cannot write destination file {rel}: {exc}") from None

            written_this_file = 0
            try:
                while True:
                    chunk = os.read(src_fd, _COPY_CHUNK_BYTES)
                    if not chunk:
                        break
                    if total_bytes + written_this_file + len(chunk) > MAX_COPY_TOTAL_BYTES:
                        raise WorkspaceHookError(
                            f"copy_files total size exceeds {MAX_COPY_TOTAL_BYTES} byte limit at {rel}"
                        )
                    view = memoryview(chunk)
                    while view:
                        n = os.write(dst_fd, view)
                        view = view[n:]
                    written_this_file += len(chunk)
            except Exception:
                os.close(dst_fd)
                try:
                    dst_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            else:
                os.close(dst_fd)
                total_bytes += written_this_file
                copied.append(rel)
        finally:
            os.close(src_fd)

    return CopyReport(copied=tuple(copied), skipped=tuple(skipped), total_bytes=total_bytes)


def _kill_process_group(pid: int, sig: int) -> None:
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _truncate(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "\n...[truncated]"


async def _terminate_subprocess_group(proc: asyncio.subprocess.Process) -> tuple[bytes, bytes]:
    """Terminate an entire process group cleanly: SIGTERM, brief grace, then SIGKILL."""
    pgid = proc.pid
    _kill_process_group(pgid, signal.SIGTERM)
    try:
        async with asyncio.timeout(_KILL_GRACE_SECONDS):
            result = await proc.communicate()
    except TimeoutError:
        _kill_process_group(pgid, signal.SIGKILL)
        try:
            async with asyncio.timeout(_KILL_GRACE_SECONDS):
                result = await proc.communicate()
        except TimeoutError:
            result = (b"", b"")
    # Ensure no lingering background descendants survive if the shell leader exited fast on SIGTERM.
    _kill_process_group(pgid, signal.SIGKILL)
    return result


async def run_hook_command(
    command: str,
    cwd: str | Path,
    timeout_seconds: int = DEFAULT_HOOK_TIMEOUT_SECONDS,
    extra_env: Mapping[str, str] | None = None,
) -> HookResult:
    """Execute a shell hook command inside its own process group with a strict timeout."""
    cmd = (command or "").strip()
    if not cmd:
        return HookResult(ok=True, exit_code=0, stdout="", stderr="", timed_out=False, duration_ms=0)

    timeout = max(0.1, float(timeout_seconds))
    env = dict(os.environ)
    if extra_env:
        for k, v in extra_env.items():
            env[str(k)] = str(v)

    started = time.monotonic()
    proc = await asyncio.create_subprocess_exec(
        "/bin/sh",
        "-c",
        cmd,
        cwd=str(cwd),
        env=env,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )

    timed_out = False
    try:
        async with asyncio.timeout(timeout):
            out_bytes, err_bytes = await proc.communicate()
    except TimeoutError:
        timed_out = True
        out_bytes, err_bytes = await _terminate_subprocess_group(proc)

    duration_ms = max(0, int((time.monotonic() - started) * 1000))
    stdout = _truncate(out_bytes.decode("utf-8", errors="replace"))
    stderr = _truncate(err_bytes.decode("utf-8", errors="replace"))
    exit_code = None if timed_out else proc.returncode
    ok = (not timed_out) and (exit_code == 0)
    return HookResult(
        ok=ok,
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        timed_out=timed_out,
        duration_ms=duration_ms,
    )


async def run_setup(
    project_dir: str | Path,
    worktree_dir: str | Path,
    *,
    db_config: Mapping[str, Any] | None,
    project_id: str = "",
    task_id: str = "",
) -> SetupOutcome:
    """Run opt-in copy_files and setup_command after a worktree is created.

    When ``hooks_enabled`` is false in ``db_config`` (or ``db_config`` is None),
    returns immediately without touching repository files or running commands.
    """
    if not db_config or not bool(db_config.get("hooks_enabled")):
        return SetupOutcome(ran=False)

    cfg = await asyncio.to_thread(resolve_hook_config, db_config, project_dir)
    if not cfg.hooks_enabled:
        return SetupOutcome(ran=False)

    copy_report: CopyReport | None = None
    if cfg.copy_files:
        copy_report = await asyncio.to_thread(
            copy_workspace_files, project_dir, worktree_dir, cfg.copy_files
        )

    hook_result: HookResult | None = None
    if cfg.setup_command:
        hook_result = await run_hook_command(
            cfg.setup_command,
            worktree_dir,
            timeout_seconds=cfg.hook_timeout_seconds,
            extra_env={
                "LOOPER_PROJECT_DIR": str(project_dir),
                "LOOPER_WORKTREE_DIR": str(worktree_dir),
                "LOOPER_PROJECT_ID": str(project_id),
                "LOOPER_TASK_ID": str(task_id),
            },
        )

    return SetupOutcome(ran=True, copy=copy_report, hook=hook_result)


async def run_teardown(
    project_dir: str | Path,
    worktree_dir: str | Path,
    *,
    db_config: Mapping[str, Any] | None,
    project_id: str = "",
    task_id: str = "",
) -> HookResult | None:
    """Run opt-in teardown_command before a worktree directory is removed.

    When ``hooks_enabled`` is false in ``db_config`` (or ``db_config`` is None),
    returns ``None`` immediately without touching repository files or commands.
    """
    if not db_config or not bool(db_config.get("hooks_enabled")):
        return None

    cfg = await asyncio.to_thread(resolve_hook_config, db_config, project_dir)
    if not cfg.hooks_enabled or not cfg.teardown_command:
        return None

    return await run_hook_command(
        cfg.teardown_command,
        worktree_dir,
        timeout_seconds=cfg.hook_timeout_seconds,
        extra_env={
            "LOOPER_PROJECT_DIR": str(project_dir),
            "LOOPER_WORKTREE_DIR": str(worktree_dir),
            "LOOPER_PROJECT_ID": str(project_id),
            "LOOPER_TASK_ID": str(task_id),
        },
    )


def _normalized_tar_mode(st_mode: int) -> int:
    """Restrict synced file modes to safe ``0o600``, ``0o644``, or ``0o755``."""
    perms = st_mode & 0o777
    if perms & 0o100:
        return 0o755
    if (perms & 0o077) == 0:
        return 0o600
    return 0o644


def build_safe_copy_tar_bytes(
    project_dir: str | Path,
    rel_paths: Sequence[str],
    *,
    strict_no_secrets: bool = True,
) -> tuple[bytes, CopyReport, list[str]]:
    """Build a bounded, symlink-free, secret-screened POSIX tar archive for remote sync.

    Enforces the same 32-file / 10 MiB / ``O_NOFOLLOW`` / no-traversal rules as
    ``copy_workspace_files``. When ``strict_no_secrets`` is true, any text file
    matching ``check_no_secrets()`` is refused so callers cannot accidentally
    bypass Host Credential Broker isolation via ``copy_files``.
    """
    if len(rel_paths) > MAX_COPY_FILES:
        raise WorkspaceHookError(f"copy_files exceeds maximum of {MAX_COPY_FILES} files")

    normalized_paths = [validate_relative_copy_path(p) for p in rel_paths]
    if not normalized_paths:
        return b"", CopyReport(copied=(), skipped=(), total_bytes=0), []

    src_root = Path(project_dir).resolve()
    if not src_root.is_dir():
        raise WorkspaceHookError(f"project directory does not exist: {project_dir}")

    copied: list[str] = []
    skipped: list[str] = []
    warnings: list[str] = []
    total_bytes = 0
    nofollow = getattr(os, "O_NOFOLLOW", 0)

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        for rel in dict.fromkeys(normalized_paths):
            parts = PurePosixPath(rel).parts
            basename = parts[-1]
            if basename in SENSITIVE_COPY_FILENAMES:
                warnings.append(f"sensitive filename in copy_files: {rel}")

            src_path = _ensure_no_symlink_components(src_root, parts, check_leaf=True)
            try:
                src_fd = os.open(str(src_path), os.O_RDONLY | nofollow)
            except FileNotFoundError:
                skipped.append(rel)
                continue
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.EMLINK):
                    raise WorkspaceHookError(f"refusing symlink source file: {rel}") from None
                raise WorkspaceHookError(f"cannot open source file {rel}: {exc}") from None

            try:
                st = os.fstat(src_fd)
                if not stat.S_ISREG(st.st_mode):
                    raise WorkspaceHookError(f"refusing non-regular source file: {rel}")
                if total_bytes + st.st_size > MAX_COPY_TOTAL_BYTES:
                    raise WorkspaceHookError(
                        f"copy_files total size exceeds {MAX_COPY_TOTAL_BYTES} byte limit at {rel}"
                    )
                chunks: list[bytes] = []
                read_this_file = 0
                while True:
                    chunk = os.read(src_fd, _COPY_CHUNK_BYTES)
                    if not chunk:
                        break
                    read_this_file += len(chunk)
                    if total_bytes + read_this_file > MAX_COPY_TOTAL_BYTES:
                        raise WorkspaceHookError(
                            f"copy_files total size exceeds {MAX_COPY_TOTAL_BYTES} byte limit at {rel}"
                        )
                    chunks.append(chunk)
                data = b"".join(chunks)
            finally:
                os.close(src_fd)

            if strict_no_secrets:
                try:
                    decoded = data.decode("utf-8")
                except UnicodeDecodeError:
                    decoded = ""
                if decoded:
                    try:
                        check_no_secrets(decoded)
                    except BotMemoryGuardrailError:
                        raise WorkspaceHookError(
                            f"refusing to sync {rel!r}: plaintext secret or provider API key detected"
                        ) from None

            info = tarfile.TarInfo(name=rel)
            info.size = len(data)
            info.mode = _normalized_tar_mode(st.st_mode)
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            info.mtime = int(st.st_mtime)
            tf.addfile(info, io.BytesIO(data))
            total_bytes += len(data)
            copied.append(rel)

    return buf.getvalue(), CopyReport(copied=tuple(copied), skipped=tuple(skipped), total_bytes=total_bytes), warnings


async def sync_workspace_files_remote(
    project_dir: str | Path,
    ssh_host: str,
    remote_workdir: str,
    rel_paths: Sequence[str],
    *,
    strict_no_secrets: bool = True,
    timeout_seconds: int = DEFAULT_HOOK_TIMEOUT_SECONDS,
    transport: Any | None = None,
) -> tuple[CopyReport, list[str]]:
    """Stream validated ``copy_files`` to a remote SSH host over a tar pipe (zero temp files)."""
    from .env_provider import (
        SshDevboxDriver,
        shell_quote_remote_path,
        validate_remote_workdir,
        validate_ssh_host,
    )

    validated_host = validate_ssh_host(ssh_host)
    validated_dir = validate_remote_workdir(remote_workdir)
    if not validated_dir:
        raise WorkspaceHookError("remote_workdir is required for remote file sync")

    tar_bytes, report, warnings = await asyncio.to_thread(
        build_safe_copy_tar_bytes,
        project_dir,
        rel_paths,
        strict_no_secrets=strict_no_secrets,
    )
    if not report.copied:
        return report, warnings

    quoted_dir = shell_quote_remote_path(validated_dir)
    remote_cmd = (
        f"mkdir -p -- {quoted_dir} && "
        f"tar --no-same-owner --no-same-permissions -xf - -C {quoted_dir}"
    )
    argv = SshDevboxDriver.build_ssh_argv(validated_host, remote_cmd, transport=transport)
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    timed_out = False
    try:
        async with asyncio.timeout(max(1.0, float(timeout_seconds))):
            out_bytes, err_bytes = await proc.communicate(tar_bytes)
    except TimeoutError:
        timed_out = True
        out_bytes, err_bytes = await _terminate_subprocess_group(proc)

    if timed_out:
        raise WorkspaceHookError(f"remote copy_files sync timed out after {timeout_seconds}s")
    if proc.returncode != 0:
        detail = _truncate((err_bytes or out_bytes).decode("utf-8", errors="replace")).strip()[:300]
        raise WorkspaceHookError(
            f"remote copy_files sync failed (exit={proc.returncode})" + (f": {detail}" if detail else "")
        )
    return report, warnings


def build_remote_setsid_command(
    remote_workdir: str,
    command: str,
    *,
    extra_env: Mapping[str, str] | None = None,
    timeout_seconds: int | None = None,
) -> str:
    """Wrap a hook command for remote execution inside a dedicated process group.

    When ``timeout_seconds`` is provided, installs a POSIX-portable remote
    watchdog and ``HUP/INT/TERM`` trap so the entire remote process group is
    terminated cleanly (SIGTERM -> 2s grace -> SIGKILL) on timeout or SSH drop.
    """
    from .env_provider import shell_quote_remote_path

    exports: list[str] = []
    if extra_env:
        for key, value in extra_env.items():
            k = str(key)
            if not _ENV_KEY_RE.fullmatch(k):
                raise WorkspaceHookError(f"invalid remote hook env var name: {k!r}")
            exports.append(f"export {k}={shlex.quote(str(value))}")
    prefix = ("; ".join(exports) + "; ") if exports else ""
    cd_part = f"cd -- {shell_quote_remote_path(remote_workdir)} && " if remote_workdir else ""
    inner = f"{prefix}{cd_part}{command}"
    quoted_inner = shlex.quote(inner)

    if timeout_seconds is None:
        return (
            f"if command -v setsid >/dev/null 2>&1; then "
            f"exec setsid /bin/sh -c {quoted_inner}; "
            f"else exec /bin/sh -c {quoted_inner}; fi"
        )

    bounded = max(1, int(timeout_seconds))
    # Spawn child in its own process group, attach HUP/INT/TERM cleanup trap,
    # and run a bounded remote watchdog so background descendants never leak.
    return (
        f"if command -v setsid >/dev/null 2>&1; then "
        f"setsid /bin/sh -c {quoted_inner} & "
        f"else /bin/sh -c {quoted_inner} & fi; "
        "CHILD_PID=$!; "
        "cleanup_pg() { "
        "kill -TERM -\"$CHILD_PID\" >/dev/null 2>&1 || kill -TERM \"$CHILD_PID\" >/dev/null 2>&1 || true; "
        "sleep 1; "
        "kill -KILL -\"$CHILD_PID\" >/dev/null 2>&1 || kill -KILL \"$CHILD_PID\" >/dev/null 2>&1 || true; "
        "}; "
        "trap 'cleanup_pg; exit 143' HUP INT TERM; "
        f"( sleep {bounded}; cleanup_pg ) >/dev/null 2>&1 & "
        "WATCHDOG_PID=$!; "
        "wait \"$CHILD_PID\"; RC=$?; "
        "kill \"$WATCHDOG_PID\" >/dev/null 2>&1 || true; "
        "exit \"$RC\""
    )


async def run_remote_hook_command(
    ssh_host: str,
    remote_workdir: str,
    command: str,
    *,
    timeout_seconds: int = DEFAULT_HOOK_TIMEOUT_SECONDS,
    extra_env: Mapping[str, str] | None = None,
    transport: Any | None = None,
) -> HookResult:
    """Execute a hook command on a remote SSH host inside its own process group with strict timeout."""
    from .env_provider import SshDevboxDriver, validate_remote_workdir, validate_ssh_host

    cmd = (command or "").strip()
    if not cmd:
        return HookResult(ok=True, exit_code=0, stdout="", stderr="", timed_out=False, duration_ms=0)

    validated_host = validate_ssh_host(ssh_host)
    validated_dir = validate_remote_workdir(remote_workdir)
    remote_script = build_remote_setsid_command(
        validated_dir,
        cmd,
        extra_env=extra_env,
        timeout_seconds=max(1, int(timeout_seconds)),
    )
    argv = SshDevboxDriver.build_ssh_argv(validated_host, remote_script, transport=transport)
    started = time.monotonic()
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    timed_out = False
    try:
        async with asyncio.timeout(max(0.1, float(timeout_seconds))):
            out_bytes, err_bytes = await proc.communicate()
    except TimeoutError:
        timed_out = True
        out_bytes, err_bytes = await _terminate_subprocess_group(proc)

    duration_ms = max(0, int((time.monotonic() - started) * 1000))
    stdout = _truncate(out_bytes.decode("utf-8", errors="replace"))
    stderr = _truncate(err_bytes.decode("utf-8", errors="replace"))
    exit_code = None if timed_out else proc.returncode
    ok = (not timed_out) and (exit_code == 0)
    return HookResult(
        ok=ok,
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        timed_out=timed_out,
        duration_ms=duration_ms,
    )
