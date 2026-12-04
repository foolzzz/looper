"""Blocking work that used to run on the event-loop thread stays off it.

A stand-in sleeps inside the real call (process start, or the managed-settings read). A callback scheduled
before that call records when the loop could run it. The sleep is long enough that a synchronous call on the
loop misses the deadline, and short enough that the test does not wait on the loop watchdog's own threshold.
"""

from __future__ import annotations

import asyncio
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from looper.agents import processor
from looper.agents.channels import lark_cli
from looper.agents.channels.lark_cli import LarkCliError
from looper.agents.channels.lark_transport import CliTransport

_STAND_IN = "loop-block-stand-in"
_SLEEP_S = 0.4
_LIMIT_MS = 150.0


async def _loop_blocked_ms(awaitable: object) -> float:
    """How long a callback scheduled just before ``awaitable`` had to wait.

    The callback is queued before the call. Work that runs on the loop before its first await delays the
    callback by that much; work that awaits a thread first lets the callback run immediately.
    """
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


def _sleeping_popen(real: type[subprocess.Popen[bytes]]) -> type:
    def stand_in(argv: object, *args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        program = argv[0] if isinstance(argv, (list, tuple)) and argv else argv
        if program == _STAND_IN:
            time.sleep(_SLEEP_S)
            raise OSError("stand-in")
        return real(argv, *args, **kwargs)  # type: ignore[arg-type, no-any-return]

    return stand_in  # type: ignore[return-value]


def test_lark_cli_spawn_does_not_block_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "Popen", _sleeping_popen(subprocess.Popen))

    async def call() -> None:
        with pytest.raises(LarkCliError, match="could not start"):
            await lark_cli.run([_STAND_IN])

    async def main() -> None:
        blocked = await _loop_blocked_ms(call())
        assert blocked < _LIMIT_MS, f"event loop blocked for {blocked:.0f} ms"

    asyncio.run(main())


def test_lark_event_consumer_spawn_does_not_block_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "Popen", _sleeping_popen(subprocess.Popen))
    monkeypatch.setattr(lark_cli, "consume_command", lambda profile=None: [_STAND_IN])

    async def call() -> None:
        transport = CliTransport()
        stream = transport.events()
        try:
            with pytest.raises(OSError, match="stand-in"):
                await anext(stream)
        finally:
            await stream.aclose()

    async def main() -> None:
        blocked = await _loop_blocked_ms(call())
        assert blocked < _LIMIT_MS, f"event loop blocked for {blocked:.0f} ms"

    asyncio.run(main())


def test_managed_hooks_read_does_not_block_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    original = Path.read_text
    slept = False

    def slow(self: Path, *args: object, **kwargs: object) -> str:
        nonlocal slept
        if self.name == "managed-settings.json":
            if not slept:
                slept = True
                time.sleep(_SLEEP_S)
            raise FileNotFoundError(self)
        return original(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", slow)
    settings = SimpleNamespace(profile=SimpleNamespace(runtime=SimpleNamespace(type="claude-code")))

    async def call() -> None:
        assert await processor._read_managed_hooks(settings) is None
        assert slept

    async def main() -> None:
        blocked = await _loop_blocked_ms(call())
        assert blocked < _LIMIT_MS, f"event loop blocked for {blocked:.0f} ms"

    asyncio.run(main())
