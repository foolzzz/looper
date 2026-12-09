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


def test_active_sse_queues_are_never_evicted_past_awaiting_max(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(web_channel, "AWAITING_MAX", 3)

    async def run() -> None:
        adapter = WebChannelAdapter()
        active_cid = await adapter.begin_reply(None, None, persist=False)
        idle_cid = await adapter.begin_reply(None, None, persist=False)

        # Attach a live consumer to active_cid before filling past capacity.
        received: list[dict[str, Any]] = []
        started = asyncio.Event()

        async def consume(cid: str) -> None:
            stream = adapter.iter_sse_events(cid, timeout=2.0)
            # Trigger generator entry by pulling once via background task wait.
            started.set()
            async for ev in stream:
                received.append(ev)

        consumer = asyncio.create_task(consume(active_cid))
        await started.wait()
        await asyncio.sleep(0)
        assert adapter._active_sse_consumers.get(active_cid) == 1

        # Creating new unattached queues evicts idle_cid first, never active_cid.
        extra_1 = await adapter.begin_reply(None, None, persist=False)
        extra_2 = await adapter.begin_reply(None, None, persist=False)
        assert active_cid in adapter._sse_queues
        assert idle_cid not in adapter._sse_queues
        assert extra_1 in adapter._sse_queues and extra_2 in adapter._sse_queues

        # Even if every queue has an active consumer and capacity is exceeded, none are evicted.
        extra_consumers: list[asyncio.Task[None]] = []
        for cid in (extra_1, extra_2):
            ready = asyncio.Event()

            async def watch(target_cid: str, flag: asyncio.Event = ready) -> None:
                flag.set()
                async for _ in adapter.iter_sse_events(target_cid, timeout=2.0):
                    pass

            t = asyncio.create_task(watch(cid))
            await ready.wait()
            await asyncio.sleep(0)
            extra_consumers.append(t)

        with caplog.at_level("WARNING"):
            overflow_cid = await adapter.begin_reply(None, None, persist=False)
        assert active_cid in adapter._sse_queues
        assert extra_1 in adapter._sse_queues
        assert extra_2 in adapter._sse_queues
        assert overflow_cid in adapter._sse_queues
        assert any("preserving connected streams" in rec.message for rec in caplog.records)

        # Delivering a final answer to the oldest active stream still succeeds.
        receipt = await adapter.deliver(MessageEnvelope.create(
            source=MANAGER_ADDRESS,
            target=adapter._address,
            message_type=MessageType.AGENT_REPLY,
            payload={"text": "still alive"},
            correlation_id=active_cid,
        ))
        assert receipt.success is True
        await consumer
        assert received[-1]["kind"] == "answer.final"
        assert received[-1]["payload"]["text"] == "still alive"
        assert active_cid not in adapter._sse_queues
        assert active_cid not in adapter._active_sse_consumers

        for t in extra_consumers:
            t.cancel()
            with pytest.raises(asyncio.CancelledError):
                await t
        assert extra_1 not in adapter._active_sse_consumers
        assert extra_2 not in adapter._active_sse_consumers

    asyncio.run(run())


def test_iter_sse_events_heartbeats_do_not_extend_idle_deadline() -> None:
    async def run() -> None:
        scale = time_scale()
        timeout = 0.16 * scale
        heartbeat = 0.04 * scale

        adapter = WebChannelAdapter()
        cid = await adapter.begin_reply(None, None, persist=False)

        loop = asyncio.get_running_loop()
        started = loop.time()
        received = [
            event
            async for event in adapter.iter_sse_events(cid, timeout=timeout, heartbeat=heartbeat)
        ]
        elapsed = loop.time() - started

        assert len(received) >= 2
        assert all(ev["kind"] == "heartbeat" for ev in received)
        # Must terminate near timeout rather than extending deadline on every heartbeat.
        assert elapsed < timeout * 2.5
        assert cid not in adapter._sse_queues
        assert cid not in adapter._active_sse_consumers

    asyncio.run(run())


def test_turn_started_sse_event_emits_can_stop_and_can_steer() -> None:
    async def run() -> None:
        adapter = WebChannelAdapter()
        cid = await adapter.begin_reply(None, None, persist=False)
        env = MessageEnvelope.create(
            source=MANAGER_ADDRESS,
            target=adapter._address,
            message_type=MessageType.STATUS_UPDATE,
            payload={"turn_started": {"can_stop": True, "can_steer": False}},
            correlation_id=cid,
        )
        receipt = await adapter.deliver(env)
        assert receipt.success is True
        event = adapter._sse_queues[cid].get_nowait()
        assert event == {
            "kind": "turn.started",
            "payload": {"can_stop": True, "can_steer": False},
        }

    asyncio.run(run())


def test_ephemeral_merged_reply_streams_without_persisting_to_db(monkeypatch: pytest.MonkeyPatch) -> None:
    from looper.agents import mid_turn_input, status_card
    from looper.db import chat as db_chat

    saved_calls: list[dict[str, Any]] = []

    async def fake_save_message(**kwargs: Any) -> None:
        saved_calls.append(kwargs)

    monkeypatch.setattr(db_chat, "save_message", fake_save_message)

    async def run() -> None:
        adapter = WebChannelAdapter()
        cid = await adapter.begin_reply("sess-1", "msg-2", persist=True)
        env = MessageEnvelope.create(
            source=MANAGER_ADDRESS,
            target=adapter._address,
            message_type=MessageType.AGENT_REPLY,
            payload={"text": mid_turn_input.MERGED_REPLY, "outcome": "answered"},
            correlation_id=cid,
            metadata={status_card.EPHEMERAL_CHAT: True},
        )
        receipt = await adapter.deliver(env)
        assert receipt.success is True
        assert saved_calls == []
        assert cid not in adapter._awaiting
        event = adapter._sse_queues[cid].get_nowait()
        assert event["kind"] == "answer.final"
        assert event["payload"]["text"] == mid_turn_input.MERGED_REPLY

    asyncio.run(run())


def test_manager_send_turn_started_guards_missing_bus_and_api_clients(tmp_path: Any) -> None:
    from looper.agents.message import channel_address
    from looper.agents.tiers.manager import ManagerAgent, ManagerConfig

    async def run() -> None:
        manager = ManagerAgent(config=ManagerConfig(), runtime_root=tmp_path)
        assert manager._bus is None

        web_env = MessageEnvelope.create(
            source=channel_address("web", "channel-web"),
            target=MANAGER_ADDRESS,
            message_type=MessageType.USER_MESSAGE,
            payload={"text": "hi", "channel_context": {"session_id": "sess-1"}},
            correlation_id="corr-web",
            metadata={"origin_channel_id": "channel-web"},
        )
        # Without an attached bus, _send_turn_started returns cleanly.
        await manager._send_turn_started(web_env, can_stop=True, can_steer=True)

        published: list[MessageEnvelope] = []

        class FakeBus:
            async def publish(self, envelope: MessageEnvelope) -> None:
                published.append(envelope)

        manager._bus = FakeBus()  # type: ignore[assignment]
        await manager._send_turn_started(web_env, can_stop=True, can_steer=False)
        assert len(published) == 1
        assert published[0].message_type is MessageType.STATUS_UPDATE
        assert published[0].correlation_id == "corr-web"
        assert published[0].reply_to == web_env.message_id
        assert published[0].payload == {"turn_started": {"can_stop": True, "can_steer": False}}

        # API client messages carry channel_context.client and must not emit turn.started.
        client_env = MessageEnvelope.create(
            source=channel_address("web", "channel-web"),
            target=MANAGER_ADDRESS,
            message_type=MessageType.USER_MESSAGE,
            payload={
                "text": "hi from api",
                "channel_context": {"session_id": "sess-1", "client": {"id": "c1", "name": "cli"}},
            },
            correlation_id="corr-client",
            metadata={"origin_channel_id": "channel-web"},
        )
        await manager._send_turn_started(client_env, can_stop=True, can_steer=True)
        assert len(published) == 1

    asyncio.run(run())
