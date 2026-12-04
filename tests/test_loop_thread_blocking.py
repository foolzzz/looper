"""The event-loop thread must not list bridge files or load certificates.

For the directory scan, a callback is armed before the operation starts, so a
synchronous block before the coroutine's first await still shows up as a late
loop turn. Production loop_watch uses a one-second threshold and cannot see this
half-second stall. The certificate tests record which thread builds the context,
so they do not depend on timing.

The static check looks only at direct calls, by name, in the source of
``source_service._pass``, ``ProxyControl._health`` and
``ProxyControl.cache_reported``. It does not follow helpers, does not see an
httpx client that builds its own context, does not see other blocking calls such
as ``stat`` or file reads, and does not cover other directory scans such as
route-file globs. The named-file reads of chats.json and users.json have their
own thread check in test_source_names_off_loop.py.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import textwrap
import threading
import time
from collections.abc import Awaitable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

_POLL_S = 0.02
_BOUND_S = 0.2
_SLOW_S = 0.5
_FORBIDDEN = frozenset({"glob", "rglob", "iterdir", "scandir", "listdir", "walk",
                        "create_default_context", "create_ssl_context"})


async def _loop_stall_s(awaitable: Awaitable[Any]) -> float:
    """Largest gap between loop turns while ``awaitable`` runs."""
    loop = asyncio.get_running_loop()
    gaps: list[float] = []
    last = time.monotonic()
    armed = True
    pending: asyncio.Handle | None = None

    def stamp() -> None:
        nonlocal last, pending
        now = time.monotonic()
        gaps.append(now - last)
        last = now
        if armed:
            pending = loop.call_later(_POLL_S, stamp)

    loop.call_soon(stamp)
    await asyncio.sleep(0)
    try:
        await awaitable
    finally:
        # Sample before yielding. A coroutine that blocks and then returns
        # without awaiting cancels an overdue timer on the next turn, so the
        # timer never records that stall.
        armed = False
        now = time.monotonic()
        gaps.append(now - last)
        if pending is not None:
            pending.cancel()
        await asyncio.sleep(0)
    return max(gaps, default=0.0)


def _direct_calls(func: Any) -> list[str]:
    tree = ast.parse(textwrap.dedent(inspect.getsource(func)))
    found: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func_node = node.func
        if isinstance(func_node, ast.Attribute):
            name = func_node.attr
        elif isinstance(func_node, ast.Name):
            name = func_node.id
        else:
            continue
        if name in _FORBIDDEN:
            found.append(name)
    return found


def test_bridge_directory_scan_stays_off_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from looper.agents import source_service

    chats = tmp_path / "chats"
    chats.mkdir()
    calls = {"n": 0}
    original = Path.glob

    def slow_glob(self: Path, pattern: str):
        calls["n"] += 1
        time.sleep(_SLOW_S)
        return original(self, pattern)

    monkeypatch.setattr(Path, "glob", slow_glob)

    class _Open:
        def is_closed(self) -> bool:
            return False

    async def run() -> float:
        report = await source_service._pass(
            {"id": "src"}, tmp_path, "bridge", "scheduled", None, True, (),
            datetime.now(timezone.utc), _Open(), None)
        assert report.status == "ok"
        assert report.error is None
        assert report.files == 0
        return 0.0

    async def measured() -> float:
        return await _loop_stall_s(run())

    gap = asyncio.run(measured())
    assert calls["n"] >= 1
    assert gap < _BOUND_S, f"loop stalled {gap:.3f}s during the bridge directory scan"


def test_health_certificate_load_stays_off_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import ssl

    from looper.agents.keeper import write_json
    from looper.agents.llmrec import STATE_FILE
    from looper.agents.llmrec import control

    if hasattr(control, "_verify_context"):
        monkeypatch.setattr(control, "_verify_context", None)
    builders: list[int] = []
    original = ssl.create_default_context

    def recording_context(*args: Any, **kwargs: Any):
        builders.append(threading.get_ident())
        return original(*args, **kwargs)

    monkeypatch.setattr(ssl, "create_default_context", recording_context)
    owner = control.ProxyControl(tmp_path, "", enabled=True)
    state = {"pid": 1234, "instance": "owned", "start_time": "owned-start", "port": 1}
    (tmp_path / STATE_FILE).parent.mkdir(parents=True)
    write_json(tmp_path / STATE_FILE, state)
    monkeypatch.setattr(owner, "_running", lambda _state: _async_true())

    async def once() -> None:
        assert await owner._health() is None

    async def twice() -> tuple[int, int]:
        await once()
        loaded = len(builders)
        await once()
        return threading.get_ident(), loaded

    loop_thread, loaded = asyncio.run(twice())
    assert loaded == 1
    assert len(builders) == loaded, "the second health check rebuilt the certificate context"
    assert loop_thread not in builders, "certificates were loaded on the event-loop thread"


def test_cache_usage_uses_the_shared_certificate_context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import ssl

    from looper.agents.keeper import write_json
    from looper.agents.llmrec import STATE_FILE
    from looper.agents.llmrec import control

    monkeypatch.setattr(control, "_verify_context", None)
    builders: list[int] = []
    original = ssl.create_default_context

    def recording_context(*args: Any, **kwargs: Any):
        builders.append(threading.get_ident())
        return original(*args, **kwargs)

    monkeypatch.setattr(ssl, "create_default_context", recording_context)
    owner = control.ProxyControl(tmp_path, "", enabled=True)
    state = {"pid": 1234, "instance": "owned", "start_time": "owned-start", "port": 1}
    (tmp_path / STATE_FILE).parent.mkdir(parents=True)
    write_json(tmp_path / STATE_FILE, state)

    async def once() -> None:
        assert await owner.cache_reported("route", 1) is None

    async def twice() -> int:
        await once()
        await once()
        return threading.get_ident()

    loop_thread = asyncio.run(twice())
    assert len(builders) == 1, "the certificate context was not built exactly once"
    assert loop_thread not in builders, "certificates were loaded on the event-loop thread"


def test_cited_functions_do_not_scan_directories_or_load_certificates() -> None:
    from looper.agents import source_service
    from looper.agents.llmrec.control import ProxyControl

    found = {
        "source_service._pass": _direct_calls(source_service._pass),
        "ProxyControl._health": _direct_calls(ProxyControl._health),
        "ProxyControl.cache_reported": _direct_calls(ProxyControl.cache_reported),
    }
    offenders = {name: calls for name, calls in found.items() if calls}
    assert not offenders


async def _async_true() -> bool:
    return True
