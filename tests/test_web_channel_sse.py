"""Unit tests for WebChannelAdapter SSE queue backpressure, bounding, and idle timeout."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from looper.agents.channels import web as web_channel
from looper.agents.channels.web import WebChannelAdapter, _enqueue_sse_event
from looper.agents.message import MANAGER_ADDRESS, MessageEnvelope, MessageType
from tests.time_scale_support import time_scale


def test_full_sse_queue_evicts_oldest_non_terminal_to_preserve_answer_final() -> None:
    async def run() -> None:
        adapter = WebChannelAdapter()
        cid = await adapter.begin_reply(None, None, persist=False)
        queue = adapter._sse_queues[cid]
        for idx in range(queue.maxsize):
            queue.put_nowait({"kind": "answer.delta", "payload": {"text": f"delta-{idx}"}})
        assert queue.full()

        envelope = MessageEnvelope.create(
            source=MANAGER_ADDRESS,
            target=adapter._address,
            message_type=MessageType.AGENT_REPLY,
            payload={"text": "final answer"},
            correlation_id=cid,
        )
        receipt = await adapter.deliver(envelope)
        assert receipt.success is True

        drained: list[dict[str, Any]] = []
        while not queue.empty():
            drained.append(queue.get_nowait())
        assert len(drained) == queue.maxsize
        assert drained[0] == {"kind": "answer.delta", "payload": {"text": "delta-1"}}
        assert drained[-2] == {"kind": "answer.delta", "payload": {"text": f"delta-{queue.maxsize - 1}"}}
        assert drained[-1]["kind"] == "answer.final"
        assert drained[-1]["payload"]["text"] == "final answer"

    asyncio.run(run())


def test_full_sse_queue_drops_non_terminal_and_preserves_existing_terminal_events() -> None:
    async def run() -> None:
        adapter = WebChannelAdapter()
        cid = await adapter.begin_reply(None, None, persist=False)
        queue = adapter._sse_queues[cid]
        for idx in range(queue.maxsize):
            queue.put_nowait({"kind": "answer.delta", "payload": {"text": f"delta-{idx}"}})

        delta_env = MessageEnvelope.create(
            source=MANAGER_ADDRESS,
            target=adapter._address,
            message_type=MessageType.STATUS_UPDATE,
            payload={"text": "overflow", "delta": True},
            correlation_id=cid,
        )
        receipt = await adapter.deliver(delta_env)
        assert receipt.success is False
        assert receipt.error == "SSE queue full"

        # Earlier terminal events stay in place while the oldest non-terminal event is evicted.
        small: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=3)
        t1 = {"kind": "turn.completed", "payload": {"seq": 1}}
        d1 = {"kind": "answer.delta", "payload": {"text": "old"}}
        d2 = {"kind": "answer.delta", "payload": {"text": "newer"}}
        t2 = {"kind": "answer.final", "payload": {"text": "done"}}
        small.put_nowait(t1)
        small.put_nowait(d1)
        small.put_nowait(d2)

        assert _enqueue_sse_event(small, t2) is True
        assert [small.get_nowait(), small.get_nowait(), small.get_nowait()] == [t1, d2, t2]

        # When every queued slot is already terminal, nothing is evicted and enqueue reports full.
        all_terminal: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=2)
        a = {"kind": "turn.failed", "payload": {"id": 1}}
        b = {"kind": "answer.final", "payload": {"id": 2}}
        c = {"kind": "turn.completed", "payload": {"id": 3}}
        all_terminal.put_nowait(a)
        all_terminal.put_nowait(b)

        assert _enqueue_sse_event(all_terminal, c) is False
        assert [all_terminal.get_nowait(), all_terminal.get_nowait()] == [a, b]

    asyncio.run(run())


def test_sse_queues_evict_oldest_entries_past_awaiting_max(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(web_channel, "AWAITING_MAX", 5)

    async def run() -> None:
        adapter = WebChannelAdapter()
        ids = [await adapter.begin_reply(None, None, persist=False) for _ in range(8)]
        assert list(adapter._sse_queues.keys()) == ids[3:]
        assert len(adapter._sse_queues) == 5

    asyncio.run(run())


def test_iter_sse_events_resets_idle_timeout_on_active_events() -> None:
    async def run() -> None:
        scale = time_scale()
        timeout = 0.14 * scale
        step = 0.06 * scale

        adapter = WebChannelAdapter()
        cid = await adapter.begin_reply(None, None, persist=False)
        queue = adapter._sse_queues[cid]

        async def producer() -> None:
            for idx in range(4):
                await asyncio.sleep(step)
                queue.put_nowait({"kind": "answer.delta", "payload": {"text": f"chunk-{idx}"}})
            await asyncio.sleep(step)
            queue.put_nowait({"kind": "answer.final", "payload": {"text": "complete"}})

        task = asyncio.create_task(producer())
        received: list[dict[str, Any]] = []
        async for event in adapter.iter_sse_events(cid, timeout=timeout):
            received.append(event)
        await task

        assert [e["kind"] for e in received] == [
            "answer.delta",
            "answer.delta",
            "answer.delta",
            "answer.delta",
            "answer.final",
        ]
        assert cid not in adapter._sse_queues

    asyncio.run(run())


def test_iter_sse_events_times_out_when_idle_and_cleans_up_queue() -> None:
    async def run() -> None:
        adapter = WebChannelAdapter()
        cid = await adapter.begin_reply(None, None, persist=False)
        received = [event async for event in adapter.iter_sse_events(cid, timeout=0.05 * time_scale())]
        assert received == []
        assert cid not in adapter._sse_queues

    asyncio.run(run())


def test_iter_sse_events_finally_does_not_evict_replaced_queue() -> None:
    async def run() -> None:
        adapter = WebChannelAdapter()
        cid = await adapter.begin_reply(None, None, persist=False)
        original_q = adapter._sse_queues[cid]
        replacement_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=10)

        original_q.put_nowait({"kind": "answer.final", "payload": {"text": "done"}})
        stream = adapter.iter_sse_events(cid, timeout=1.0)
        first = await anext(stream)
        assert first["kind"] == "answer.final"
        # Simulate a newer queue registered under the same correlation_id before stream closes.
        adapter._sse_queues[cid] = replacement_q
        await stream.aclose()
        assert adapter._sse_queues.get(cid) is replacement_q

    asyncio.run(run())
