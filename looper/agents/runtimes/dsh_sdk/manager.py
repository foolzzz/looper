"""One DSH process per session, a concurrency ceiling, and orphan reaping.

A process started by an earlier run is found from its marker file under the
runtime root (pid and start stamp). The executable name is not consulted.
Stopping a session signals its process group, so children it spawned go with it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .... import child_env
from .errors import CeilingExceeded, ProcessFailed, SessionExists
from .hooks import SdkHooks
from .process import (
    ProcessState, PromptAnswer, SdkProcess, ShutdownBudget, process_started, terminate_group,
)

logger = logging.getLogger(__name__)

_RESIDENT_BYTES = 250 * 1024 * 1024
_MAX_SLOTS = 8
_SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")
_LIVE = frozenset({
    ProcessState.STARTING, ProcessState.READY, ProcessState.RUNNING, ProcessState.STOPPING,
})
# inherited() may carry another runtime's credentials. This process gets a private home instead,
# and those credentials are not part of a DSH session unless the caller passes them in ``env``.
_DROPPED = frozenset({
    "HOME", "TMPDIR", "TMP", "TEMP",
    "DSH_HOME", "DSH_AGENTS_HOME",
    "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR",
    "XDG_CONFIG_DIRS", "XDG_DATA_DIRS",
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
    "CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "XAI_API_KEY", "GROK_CODE_XAI_API_KEY", "GROK_AUTH",
})

_current: SessionManager | None = None


def default_ceiling(free_bytes: int | None = None) -> int:
    """``min(8, free_bytes / 250MB)``. A negative reading counts as no free memory.

    When free memory cannot be read, the ceiling falls open to 8 so a missing
    reading does not refuse every session.
    """
    if free_bytes is None:
        try:
            free_bytes = free_memory_bytes()
        except OSError:
            return _MAX_SLOTS
    if free_bytes < 0:
        free_bytes = 0
    return min(_MAX_SLOTS, free_bytes // _RESIDENT_BYTES)


def free_memory_bytes() -> int:
    """Bytes the kernel reports as available. Raises ``OSError`` when that cannot be read."""
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        for line in meminfo.read_text(encoding="utf-8").splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
        raise OSError("MemAvailable is missing")
    pages = int(subprocess.check_output(["sysctl", "-n", "hw.pagesize"], text=True, timeout=2))
    free_pages = int(subprocess.check_output(["sysctl", "-n", "vm.page_free_count"], text=True, timeout=2))
    return pages * free_pages


def current() -> SessionManager | None:
    """The manager ``enable`` installed in this process, if it is still running."""
    return _current


def enable(runtime_root: Path, *, ceiling: int | None = None, executable: str = "dsh") -> SessionManager:
    """Reap orphans, then keep the manager as this process's DSH sdk transport.

    Does not start the Node runner. While it is installed, the ``dsh`` adapter
    refuses CLI and runner launches so a selected sdk transport cannot fall
    through to them.
    """
    global _current
    manager = SessionManager(runtime_root, ceiling=ceiling, executable=executable)
    manager.reap_orphans()
    manager.bind_adapter()
    _current = manager
    return manager


def session_environment(home: Path, extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """A child's environment: inherited names, minus other runtimes' credentials, plus this session's home."""
    base = {key: value for key, value in child_env.inherited().items() if key not in _DROPPED}
    private = _private_paths(home)
    return {**base, **dict(extra or {}), **private}


def patch_for_launch(launch: Any, cwd: str | Path) -> list[dict[str, Any]]:
    """The patch the CLI path already builds. This layer does not invent a second one."""
    from ..dsh import _launch_patch
    return _launch_patch(launch, cwd)


def sdk_command(executable: str, patch_file: Path) -> list[str]:
    """``dsh --profile sdk --patch <file>``."""
    return [executable, "--profile", "sdk", "--patch", str(patch_file)]


def _private_paths(home: Path) -> dict[str, str]:
    root = home.parent
    return {
        "HOME": str(home),
        "DSH_HOME": str(root / "dsh"),
        "DSH_AGENTS_HOME": str(root / "agents"),
        "TMPDIR": str(root / "tmp"),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "XDG_STATE_HOME": str(home / ".local" / "state"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_RUNTIME_DIR": str(home / ".run"),
        "XDG_CONFIG_DIRS": str(home / ".config-dirs"),
        "XDG_DATA_DIRS": str(home / ".data-dirs"),
    }


def _check_session_id(session_id: str) -> str:
    if not isinstance(session_id, str) or _SESSION_ID.fullmatch(session_id) is None:
        raise ProcessFailed("session id must be 1 to 80 letters, digits, dots, underscores or hyphens")
    return session_id


class SessionManager:
    """The sessions this process owns, and the markers left by a previous one."""

    def __init__(self, runtime_root: Path, *, ceiling: int | None = None, executable: str = "dsh") -> None:
        self.runtime_root = Path(runtime_root)
        self.executable = executable
        self.hooks = SdkHooks()
        self._ceiling = default_ceiling() if ceiling is None else ceiling
        if self._ceiling < 0:
            raise CeilingExceeded("concurrency ceiling must be zero or more")
        self._sessions: dict[str, SdkProcess | _Slot] = {}
        self._lock = threading.Lock()
        self._closed = False
        self._previous_adapter: Any = None
        self._bound = False
        self.root = self.runtime_root / "dsh-sdk"
        self.marker_dir = self.root / "markers"
        self.session_dir = self.root / "sessions"

    @property
    def ceiling(self) -> int:
        return self._ceiling

    def reap_orphans(self) -> tuple[str, ...]:
        """End processes whose marker still names a live pid with the same start stamp.

        A marker whose pid is dead, or whose pid was reused (a different start
        stamp), is deleted and the process is left alone. Nothing is selected
        by executable name.
        """
        if not self.marker_dir.is_dir():
            return ()
        reaped: list[str] = []
        for path in sorted(self.marker_dir.glob("*.json")):
            record = _read_marker(path)
            if record is None:
                path.unlink(missing_ok=True)
                continue
            pid, pgid, started = record
            if process_started(pid) == started:
                logger.info("dsh sdk reaping orphan pid=%s", pid)
                terminate_group(pgid, term_s=0.5, kill_s=0.5, pid=pid)
                reaped.append(path.name)
            path.unlink(missing_ok=True)
        return tuple(reaped)

    def start(
        self,
        session_id: str,
        *,
        cwd: Path,
        provider: str,
        model: str,
        effort: str | None = None,
        patch: list[dict[str, Any]] | None = None,
        command: Sequence[str] | None = None,
        env: Mapping[str, str] | None = None,
        initialize_timeout: float = 30.0,
    ) -> SdkProcess:
        """Spawn one process, handshake, and leave it ``ready``. The ceiling counts live processes only."""
        session_id = _check_session_id(session_id)
        if self._closed:
            raise ProcessFailed("the session manager is stopped")
        cwd = Path(cwd)
        home = self.session_dir / session_id / "home"
        self._reserve(session_id)
        directory = self.session_dir / session_id
        try:
            _private_tree(directory)
            for name in ("home", "dsh", "agents", "tmp"):
                _private_tree(directory / name)
            rows = self.hooks.plugins.apply(list(patch or []))
            rows = self.hooks.platform_tools.apply(rows)
            rows = self.hooks.read_only.apply(rows)
            patch_path = directory / "patch.json"
            _write_private(patch_path, json.dumps(rows, separators=(",", ":")))
            argv = list(command) if command is not None else sdk_command(self.executable, patch_path)
            process = SdkProcess(
                session_id=session_id,
                argv=argv,
                cwd=cwd,
                env=session_environment(home, env),
                stderr_path=directory / "stderr.log",
                marker_path=self.marker_dir / f"{session_id}.json",
            )
        except Exception:
            self._drop(session_id)
            raise
        self._remember(session_id, process)
        params: dict[str, Any] = {"cwd": str(cwd), "provider": provider, "model": model}
        if effort:
            params["reasoningEffort"] = effort
        try:
            process.initialize(params, timeout=initialize_timeout)
        except Exception:
            try:
                process.close()
            except Exception:
                logger.info("dsh sdk session %s did not close after a failed handshake", session_id)
            raise
        return process

    def prompt(self, session_id: str, text: str, *, timeout: float = 30.0) -> PromptAnswer:
        """One plain prompt. A second prompt while the turn is running is refused, not steered."""
        session_id = _check_session_id(session_id)
        process = self.get(session_id)
        self.hooks.admission.before_prompt(session_id, text)
        return process.prompt(text, timeout=timeout)

    def cancel(self, session_id: str) -> None:
        """No cancel behaviour in this layer."""
        self.hooks.cancel.cancel(session_id)

    def shutdown(self, session_id: str, budget: ShutdownBudget | None = None) -> None:
        process = self.get(session_id)
        process.shutdown(budget)
        self._drop(session_id)

    def get(self, session_id: str) -> SdkProcess:
        with self._lock:
            process = self._sessions.get(session_id)
        if not isinstance(process, SdkProcess):
            raise ProcessFailed(f"no sdk session {session_id}")
        return process

    def bind_adapter(self) -> None:
        """Refuse CLI and runner launches on the ``dsh`` adapter until ``stop``."""
        if self._bound:
            return
        from .runtime import install
        self._previous_adapter = install()
        self._bound = True

    async def stop(self) -> None:
        """Shut every live session down and restore the previous ``dsh`` adapter."""
        await asyncio.to_thread(self.close)

    def close(self) -> None:
        global _current
        with self._lock:
            if self._closed:
                return
            self._closed = True
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for process in sessions:
            try:
                process.close()
            except Exception:
                logger.info("dsh sdk session %s did not close", process.session_id)
        if self._bound:
            from .runtime import restore
            restore(self._previous_adapter)
            self._bound = False
        if _current is self:
            _current = None

    def _reserve(self, session_id: str) -> None:
        """Hold a slot before spawn so two starts cannot both pass the ceiling."""
        retiring: SdkProcess | None = None
        with self._lock:
            existing = self._sessions.get(session_id)
            if existing is not None and existing.state in _LIVE:
                raise SessionExists(f"session {session_id} already has a process")
            live = sum(1 for item in self._sessions.values() if item.state in _LIVE)
            if live >= self._ceiling:
                raise CeilingExceeded(f"dsh sdk concurrency ceiling is {self._ceiling}")
            if isinstance(existing, SdkProcess):
                retiring = existing
            # A placeholder is replaced by ``_remember`` once the process exists.
            self._sessions[session_id] = _Slot()
        if retiring is not None:
            retiring.close()

    def _remember(self, session_id: str, process: SdkProcess) -> None:
        with self._lock:
            self._sessions[session_id] = process

    def _drop(self, session_id: str) -> None:
        with self._lock:
            current_process = self._sessions.get(session_id)
            if isinstance(current_process, SdkProcess) and current_process.state in _LIVE:
                return
            self._sessions.pop(session_id, None)


class _Slot:
    """A reserved ceiling slot that is not a process yet. Its state stays ``starting``."""

    state = ProcessState.STARTING
    session_id = ""

    def close(self) -> None:
        return None


def _read_marker(path: Path) -> tuple[int, int, str] | None:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(record, dict):
        return None
    pid, pgid, started = record.get("pid"), record.get("pgid"), record.get("started")
    if isinstance(pid, bool) or isinstance(pgid, bool):
        return None
    if not isinstance(pid, int) or not isinstance(pgid, int) or not isinstance(started, str):
        return None
    if pid <= 0 or pgid <= 0 or not started:
        return None
    return pid, pgid, started


def _private_tree(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(0o700)


def _write_private(path: Path, text: str) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


