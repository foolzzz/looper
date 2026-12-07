"""A bridge pass reads the collector's chats.json and users.json off the event-loop thread.

Both name files are loaded before the chat directory is scanned. Their stat, read and JSON parsing are
synchronous, so ``_pass`` runs them in a worker thread. The test wraps the real read, notes the thread each
call runs on, and checks that the loop thread made none while the reads did happen (so the wrapper is proven
to see them). The wrapped read also sleeps, which a synchronous call on the loop could not hide from the
loop-turn measurement.
"""

from __future__ import annotations

import asyncio
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from looper.agents import source_service
from tests import msgflow_support as sup

_SLEEP_S = 0.4
_LIMIT_MS = 150.0
_NAME_FILES = ("chats.json", "users.json")


class _NameReadThreads:
    """The thread of every chats.json/users.json read ``_load_names`` makes."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.loop_thread: int | None = None
        self.on_loop: list[str] = []
        self.seen: list[str] = []
        original = Path.read_text

        def reading(self: Path, *args: Any, **kwargs: Any) -> str:
            if self.name in _NAME_FILES:
                calls.seen.append(self.name)
                if threading.get_ident() == calls.loop_thread:
                    calls.on_loop.append(self.name)
                time.sleep(_SLEEP_S)
            return original(self, *args, **kwargs)

        calls = self
        monkeypatch.setattr(Path, "read_text", reading)


async def _loop_blocked_ms(awaitable: object) -> float:
    """How long a callback scheduled just before ``awaitable`` had to wait."""
    loop = asyncio.get_running_loop()
    started = time.monotonic()
    ready: asyncio.Future[float] = loop.create_future()

    def stamp() -> None:
        if not ready.done():
            ready.set_result(time.monotonic())

    loop.call_soon(stamp)
    try:
        await awaitable  # type: ignore[misc]
    finally:
        woke = await ready
    return (woke - started) * 1000.0


def test_pass_loads_name_files_off_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(source_service, "_name_cache", {})
    sup.write_names(tmp_path, chats={"oc_a_synthetic": {"name": "A"}},
                    users={sup.ALICE: {"name": "Alice", "source": "contact"}})
    (tmp_path / "chats").mkdir()
    calls = _NameReadThreads(monkeypatch)

    class _Open:
        def is_closed(self) -> bool:
            return False

    async def run_pass() -> None:
        report = await source_service._pass(
            {"id": "src_synthetic"}, tmp_path, "bridge", "scheduled", None, True, (),
            datetime.now(timezone.utc), _Open(), None)
        assert report.status == "ok"
        assert report.error is None

    async def main() -> None:
        calls.loop_thread = threading.get_ident()
        blocked = await _loop_blocked_ms(run_pass())
        assert blocked < _LIMIT_MS, f"event loop blocked for {blocked:.0f} ms"

    asyncio.run(main())
    assert sorted(calls.seen) == list(_NAME_FILES)
    assert calls.on_loop == []
