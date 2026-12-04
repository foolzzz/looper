"""A hosted run started on the file-IO pool does not leak when its caller is cancelled while the pool thread runs.

A pool thread cannot be stopped, so ``hosted_start.start`` waits it out and ends the handle the thread made before
the cancellation propagates (the caller's own cleanup runs after that).
"""

from __future__ import annotations

import asyncio
import threading
from typing import Any

import pytest

from looper.agents import hosted_start
from looper.agents.runtimes.channel import RunStartError


class _Handle:
    def __init__(self) -> None:
        self.end_calls = 0

    async def end(self) -> None:
        self.end_calls += 1


class _Runtime:
    """``hosted_run`` blocks in its pool thread until the test releases it."""

    def __init__(self, *, fail: Exception | None = None) -> None:
        self.entered, self.proceed = threading.Event(), threading.Event()
        self.handle, self.fail = _Handle(), fail
        self.finished_at: list[str] = []

    def hosted_run(self, executable: str, **kwargs: Any) -> _Handle:
        self.entered.set()
        assert self.proceed.wait(5)
        self.finished_at.append("thread")
        if self.fail is not None:
            raise self.fail
        return self.handle


def test_the_handle_is_returned_when_nothing_is_cancelled() -> None:
    runtime = _Runtime()
    runtime.proceed.set()
    handle = asyncio.run(hosted_start.start(runtime, "claude", cwd="x"))
    assert handle is runtime.handle and handle.end_calls == 0


def test_a_refusal_reaches_the_caller() -> None:
    runtime = _Runtime(fail=RunStartError("no"))
    runtime.proceed.set()
    with pytest.raises(RunStartError):
        asyncio.run(hosted_start.start(runtime, "claude"))


def test_a_cancel_while_the_thread_runs_waits_for_it_and_ends_its_handle() -> None:
    runtime = _Runtime()

    async def scenario() -> list[str]:
        task = asyncio.create_task(hosted_start.start(runtime, "claude"))
        assert await asyncio.to_thread(runtime.entered.wait, 5)
        task.cancel()
        await asyncio.sleep(0.1)
        assert not task.done()  # the caller is held until the thread ends: its cleanup must see the finished state
        runtime.proceed.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        return runtime.finished_at

    assert asyncio.run(scenario()) == ["thread"]
    assert runtime.handle.end_calls == 1


def test_a_cancel_while_the_thread_fails_leaves_nothing_to_end() -> None:
    runtime = _Runtime(fail=RunStartError("no"))

    async def scenario() -> None:
        task = asyncio.create_task(hosted_start.start(runtime, "claude"))
        assert await asyncio.to_thread(runtime.entered.wait, 5)
        task.cancel()
        runtime.proceed.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)

    asyncio.run(scenario())
    assert runtime.handle.end_calls == 0
