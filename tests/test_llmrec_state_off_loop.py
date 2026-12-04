"""Periodic recording-proxy state reads stay off the event-loop thread."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path

import pytest

from looper.agents import keeper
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


_STATE = {"pid": 1, "start_time": "t", "port": 9, "instance": "i"}


class _Stop(Exception):
    pass


def _record_state_reads(owner: control.ProxyControl, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    readers: list[int] = []

    def recording_state() -> dict:
        readers.append(threading.get_ident())
        return dict(_STATE)

    monkeypatch.setattr(owner, "_state", recording_state)
    return readers


def _run_site(owner: control.ProxyControl, readers: list[int], make) -> None:
    async def run() -> int:
        try:
            await make()
        except _Stop:
            pass
        return threading.get_ident()

    loop_thread = asyncio.run(run())
    assert readers, "the call never read the proxy state"
    assert loop_thread not in readers


def test_close_reads_owner_and_state_off_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    owner = _owner(tmp_path)
    readers = _record_state_reads(owner, monkeypatch)
    owner_readers: list[int] = []

    def recording_read(path: Path) -> None:
        owner_readers.append(threading.get_ident())
        return None

    monkeypatch.setattr(keeper, "read_json", recording_read)
    _run_site(owner, readers, owner.close)
    assert owner_readers and threading.get_ident() not in owner_readers


def test_ownership_check_reads_state_off_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    owner = _owner(tmp_path)
    readers = _record_state_reads(owner, monkeypatch)
    _run_site(owner, readers, lambda: owner._owns_process(dict(_STATE)))


def test_stop_rechecks_state_off_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    owner = _owner(tmp_path)
    readers = _record_state_reads(owner, monkeypatch)

    async def stopped(state) -> bool:
        return False

    monkeypatch.setattr(owner, "_running", stopped)
    _run_site(owner, readers, lambda: owner._stop(dict(_STATE)))
    assert len(readers) == 1


def test_stop_does_not_delete_state_published_after_its_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    owner = _owner(tmp_path)
    state_file = owner.runtime_root / STATE_FILE
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps(_STATE))
    replacement = {**_STATE, "pid": _STATE["pid"] + 1, "instance": "replacement"}
    real_to_thread = asyncio.to_thread
    published: list[bool] = []

    async def to_thread_then_publish(func, /, *args, **kwargs):
        result = await real_to_thread(func, *args, **kwargs)
        # A concurrent start publishes in the first loop turn after a state read returns.
        if not published and getattr(func, "__name__", "") in ("_state", "_unlink_state_if_same"):
            published.append(True)
            state_file.write_text(json.dumps(replacement))
        return result

    monkeypatch.setattr(control.asyncio, "to_thread", to_thread_then_publish)
    async def stopped(state) -> bool:
        return False

    monkeypatch.setattr(owner, "_running", stopped)

    async def run() -> None:
        await owner._stop(dict(_STATE))
        await asyncio.sleep(0)

    asyncio.run(run())
    assert json.loads(state_file.read_text()) == replacement


def test_start_port_check_tolerates_missing_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    owner = _owner(tmp_path)
    owner._outdated = False

    async def healthy(*, cached=False) -> dict:
        return {"healthy": True}

    async def no_owner() -> None:
        return None

    monkeypatch.setattr(owner, "_health", healthy)
    monkeypatch.setattr(owner, "_claim_owner", no_owner)
    monkeypatch.setattr(owner, "_state", lambda: None)
    assert asyncio.run(owner._start(port=9)) is False


def test_start_reads_state_off_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    owner = _owner(tmp_path)
    readers = _record_state_reads(owner, monkeypatch)

    async def healthy(*, cached=False) -> dict:
        return {"healthy": True}

    monkeypatch.setattr(owner, "_health", healthy)
    owner._outdated = False

    async def start() -> None:
        assert await owner._start(port=9) is True

    _run_site(owner, readers, start)

    readers.clear()
    owner._start_attempted = False

    async def unhealthy(*, cached=False) -> None:
        return None

    async def no_boot(*args, **kwargs):
        raise _Stop

    monkeypatch.setattr(owner, "_health", unhealthy)
    monkeypatch.setattr(control.asyncio, "create_subprocess_exec", no_boot)
    _run_site(owner, readers, owner._start)


def test_cache_reported_reads_state_off_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    owner = _owner(tmp_path)
    readers = _record_state_reads(owner, monkeypatch)

    async def no_context() -> None:
        raise _Stop

    monkeypatch.setattr(control, "_health_verify_context", no_context)
    _run_site(owner, readers, lambda: owner.cache_reported("r", 1))


def test_set_gateway_reads_state_off_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from looper.db import system_settings

    owner = _owner(tmp_path)
    readers = _record_state_reads(owner, monkeypatch)

    async def healthy(*, cached=False) -> dict:
        return {"healthy": True}

    async def put(values) -> None:
        raise _Stop

    monkeypatch.setattr(owner, "_health", healthy)
    monkeypatch.setattr(system_settings, "put_settings", put)
    _run_site(owner, readers, lambda: owner.set_gateway(False, port=9))


def test_at_start_reads_state_off_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from looper.db import system_settings

    owner = _owner(tmp_path)
    readers = _record_state_reads(owner, monkeypatch)

    async def settings(keys) -> dict:
        return {"healthy": True}

    async def healthy(*, cached=False) -> None:
        return None

    monkeypatch.setattr(system_settings, "get_settings", settings)
    monkeypatch.setattr(owner, "_health", healthy)
    _run_site(owner, readers, lambda: owner.at_start([]))


def test_no_async_method_reads_state_on_the_loop() -> None:
    # Covers the sites that need a live proxy to drive (launch attach paths, the boot wait loop).
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(control))
    offenders = []
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef):
            for call in ast.walk(node):
                if (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                        and call.func.attr == "_state") or (
                        isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                        and call.func.id == "read_json"):
                    offenders.append((node.name, call.lineno))
    assert offenders == []
