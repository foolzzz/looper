"""The Lark stream's end-of-stream marker: written on a normal disconnect, never when the stream is cancelled."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest

from lark_platform_fake import FakeLarkPlatform
from looper.agents.channels import lark_stream
from looper.agents.channels.lark_api import LarkApi
from looper.agents.channels.lark_stream import stream_events


def _tracked_queue(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Record every item handed to the stream's event queue, including the ``None`` end-of-stream marker."""
    written: list[Any] = []
    queue_type = asyncio.Queue

    class TrackingQueue(queue_type):
        def put_nowait(self, item: Any) -> None:
            written.append(item)
            super().put_nowait(item)

        async def put(self, item: Any) -> None:
            written.append(item)
            await super().put(item)

    monkeypatch.setattr(lark_stream.asyncio, "Queue", TrackingQueue)
    return written


async def _wait_until(predicate: Callable[[], bool]) -> None:
    async with asyncio.timeout(2):
        while not predicate():
            await asyncio.sleep(0.005)


def test_cancelled_stream_never_writes_the_end_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    written = _tracked_queue(monkeypatch)

    async def main() -> None:
        async with FakeLarkPlatform() as fake:
            api = LarkApi(fake.app_id, "test-secret", base_url=fake.base_url)
            events = stream_events(api)
            try:
                received = asyncio.create_task(anext(events))
                await _wait_until(lambda: fake.connections == 1)
                received.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await received
                # The run task's cleanup has finished once the socket is gone; no marker may have been queued.
                await _wait_until(lambda: not fake.clients)
                assert not any(item is None for item in written)
            finally:
                await events.aclose()
                await api.aclose()

    asyncio.run(main())


def test_normal_disconnect_still_writes_the_end_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    written = _tracked_queue(monkeypatch)

    async def main() -> None:
        async with FakeLarkPlatform() as fake:
            api = LarkApi(fake.app_id, "test-secret", base_url=fake.base_url)
            events = stream_events(api)
            try:
                received = asyncio.create_task(anext(events))
                await _wait_until(lambda: fake.connections == 1)
                await asyncio.gather(*(client.close(code=1000) for client in tuple(fake.clients)))
                with pytest.raises(StopAsyncIteration):
                    await asyncio.wait_for(received, 2)
                assert written[-1] is None
            finally:
                await events.aclose()
                await api.aclose()

    asyncio.run(main())
