"""Periodic recording-proxy state reads stay off the event-loop thread."""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path

import pytest

from looper.agents.llmrec import STATE_FILE
from looper.agents.llmrec import control


def _owner(tmp_path: Path) -> control.ProxyControl:
    return control.ProxyControl(tmp_path, "", enabled=False)


def test_tick_state_file_check_runs_off_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    owner = _owner(tmp_path)
    target = owner.runtime_root / STATE_FILE
    callers: list[int] = []
    original = Path.exists

    def recording_exists(self: Path) -> bool:
        if self == target:
            callers.append(threading.get_ident())
            return False
        return original(self)

    monkeypatch.setattr(Path, "exists", recording_exists)

    async def started() -> None:
        raise AssertionError("tick started the proxy")

    monkeypatch.setattr(owner, "_start", started)
    failed = {"instance": "kept", "pid": 1}
    owner._failed_health = failed

    async def run() -> int:
        await owner.tick()
        return threading.get_ident()

    loop_thread = asyncio.run(run())
    assert callers, "tick did not check the state file"
    assert loop_thread not in callers
    assert owner._failed_health is failed


def test_health_state_read_runs_off_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    owner = _owner(tmp_path)
    readers: list[int] = []

    def recording_read(path: Path) -> None:
        readers.append(threading.get_ident())
        return None

    monkeypatch.setattr(control.HeldFile, "read", lambda self, _read=recording_read: _read(self))

    async def run() -> int:
        assert await owner._health() is None
        return threading.get_ident()

    loop_thread = asyncio.run(run())
    assert readers, "health did not read proxy state"
    assert loop_thread not in readers


def test_cached_health_does_not_read_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    owner = _owner(tmp_path)
    cached = {"instance": "cached"}
    owner._health_cache = cached
    owner._health_at = time.monotonic()

    def recording_read(path: Path) -> None:
        raise AssertionError("cached health read the state file")

    monkeypatch.setattr(control.HeldFile, "read", lambda self, _read=recording_read: _read(self))

    async def run() -> dict | None:
        return await owner._health(cached=True)

    assert asyncio.run(run()) is cached


def test_status_state_read_runs_off_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    owner = _owner(tmp_path)
    owner._health_cache = None
    owner._health_at = time.monotonic()
    readers: list[int] = []

    def recording_read(path: Path) -> None:
        readers.append(threading.get_ident())
        return None

    monkeypatch.setattr(control.HeldFile, "read", lambda self, _read=recording_read: _read(self))

    async def run() -> int:
        report = await owner.status(cached=True)
        assert report["proxy"]["state"] == "stopped"
        assert report["proxy"]["port"] is None
        return threading.get_ident()

    loop_thread = asyncio.run(run())
    assert len(readers) == 1
    assert loop_thread not in readers


def test_health_state_read_error_keeps_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    owner = _owner(tmp_path)
    failed = {"instance": "kept", "pid": 3}
    cached = {"instance": "cached-health"}
    owner._failed_health = failed
    owner._health_cache = cached
    owner._health_at = 123.0

    def broken(path: Path) -> None:
        raise RuntimeError("state unreadable")

    monkeypatch.setattr(control.HeldFile, "read", lambda self, _read=broken: _read(self))

    async def run() -> None:
        with pytest.raises(RuntimeError, match="state unreadable"):
            await owner._health()

    asyncio.run(run())
    assert owner._failed_health is failed
    assert owner._health_cache is cached
    assert owner._health_at == 123.0


def test_cancel_during_health_state_read_keeps_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    owner = _owner(tmp_path)
    failed = {"instance": "kept", "pid": 9}
    cached = {"instance": "cached-health"}
    owner._failed_health = failed
    owner._health_cache = cached
    owner._health_at = 123.0
    entered = threading.Event()
    release = threading.Event()

    def blocking_read(path: Path) -> None:
        entered.set()
        # Unblock if cancellation does not interrupt the worker; the assertion is the exception, not the wait.
        release.wait(10)
        return None

    monkeypatch.setattr(control.HeldFile, "read", lambda self, _read=blocking_read: _read(self))

    async def run() -> None:
        task = asyncio.create_task(owner._health())
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert owner._failed_health is failed
            assert owner._health_cache is cached
            assert owner._health_at == 123.0
        finally:
            release.set()
            if not task.done():
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

    asyncio.run(run())
