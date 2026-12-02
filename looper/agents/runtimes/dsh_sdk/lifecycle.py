"""Record and end sdk session processes with the shared process tree.

The record is the pid and start time under the runtime root, the same record
other agent processes use. Startup sweeps that directory. A stop signals the
tree with SIGTERM and, after three seconds, SIGKILL. Nothing is selected by
executable name.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import threading
from collections.abc import Coroutine
from pathlib import Path
from typing import Any

from ... import proc_tree
from .errors import ProcessFailed

_LIFE = threading.Lock()


class _PopenAgent:
    """A ``Popen`` with the async ``wait`` the process tree expects."""

    def __init__(self, proc: subprocess.Popen[bytes]) -> None:
        self._proc = proc
        self.pid = proc.pid

    @property
    def returncode(self) -> int | None:
        return self._proc.poll()

    def send_signal(self, sig: int) -> None:
        self._proc.send_signal(sig)

    async def wait(self) -> int:
        return await asyncio.to_thread(self._proc.wait)


def sweep(runtime_root: Path) -> None:
    """End recorded processes a previous server left on ``runtime_root``."""
    root = Path(runtime_root).resolve()
    with _LIFE:
        _run(proc_tree.sweep(root))
        directory = root / proc_tree.RECORDS_DIR
        if directory.is_dir():
            directory.chmod(0o700)


def remember(runtime_root: Path, pid: int) -> Path:
    """Record ``pid`` until it is reaped. Raises when its start time cannot be read."""
    with _LIFE:
        return _remember_locked(runtime_root, pid)


def end_tree(proc: subprocess.Popen[bytes], *, label: str) -> None:
    """End ``proc`` and its tree. A process that has already exited is only forgotten."""
    with _LIFE:
        try:
            if proc.poll() is None:
                _run(proc_tree.end(_PopenAgent(proc), label=label))
        except Exception:
            if proc.poll() is None:
                try:
                    proc.kill()
                    proc.wait(timeout=1)
                except Exception:
                    pass
            raise
        finally:
            _forget_locked(proc.pid)


def _remember_locked(runtime_root: Path, pid: int) -> Path:
    _ensure_owner_locked(runtime_root)
    started = proc_tree._start_time(pid)
    if not started or proc_tree._records is None or proc_tree._server is None:
        raise ProcessFailed("cannot record the session process")
    path = proc_tree._write_record(proc_tree._records, pid, started, proc_tree._server)
    os.chmod(path, 0o600)
    proc_tree._recorded[pid] = (path, started)
    return path


def _ensure_owner_locked(runtime_root: Path) -> None:
    root = Path(runtime_root).resolve()
    directory = root / proc_tree.RECORDS_DIR
    current = proc_tree._records
    if current is not None and Path(current).resolve() == directory and proc_tree._server is not None:
        return
    proc_tree.own_records(root)
    directory.mkdir(parents=True, exist_ok=True)
    directory.chmod(0o700)


def _forget_locked(pid: int) -> None:
    recorded = proc_tree._recorded.pop(pid, None)
    if recorded is None:
        return
    path, started = recorded
    try:
        if json.loads(path.read_text(encoding="utf-8")).get("started") == started:
            path.unlink()
    except (OSError, ValueError):
        pass


def _run(coro: Coroutine[Any, Any, Any]) -> None:
    """Run ``coro`` on a private loop so a caller that already has one can wait."""
    box: dict[str, BaseException] = {}

    def work() -> None:
        try:
            asyncio.run(coro)
        except BaseException as exc:
            box["error"] = exc

    thread = threading.Thread(target=work, name="dsh-sdk-proc")
    thread.start()
    thread.join()
    if "error" in box:
        raise box["error"]
