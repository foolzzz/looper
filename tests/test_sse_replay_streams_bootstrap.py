"""Regression tests for SSE replay, slow-consumer overflow, reply streams,
mobile bootstrap consistency, conversation paging, trace errors, and collaboration metrics."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import api_v1, attention
from looper.agents.broadcast import Broadcaster, _BUFFER_SIZE
from looper.agents.channels.web import WebChannelAdapter
from looper.agents.http_server import AgentHTTPServer
from looper.agents.live_workers import DeliveryResult, LiveWorkerPool
from looper.agents.llmrec import trace_inspector
from looper.agents.message import MANAGER_ADDRESS, MessageEnvelope, MessageType
from looper.agents.ops import ErrorCode, OpError, PublicOpError
from looper.agents.v1_domains import activity as activity_domain
from looper.agents.v1_domains import llm_traces as llm_traces_domain
from looper.agents.v1_domains import operator_chat_streams as chat_streams
from looper.db import activity as db_activity
from looper.db import chat as db_chat
from looper.db import client_requests as db_client_requests
from looper.db import collaboration_metrics
from looper.db import llm_requests as db_llm_requests
from looper.db import managers as db_managers
from looper.db import tasks as db_tasks
from looper.db import user_gates as db_user_gates
from tests.test_api_v1_auth import _bearer, _send, _send_raw, _serving
from tests.test_events_stream_sse import _open_sse, _read_sse_frame
from tests.test_operator_auth import TOKEN, _request


# ---------------------------------------------------------------------------
# 1. Global & task SSE handshake, slow consumer overflow, LRU gap, close_task,
#    and periodic heartbeat under filtered traffic
# ---------------------------------------------------------------------------


def test_global_sse_handshake_does_not_commit_future_cursor_before_replay() -> None:
    async def _run() -> None:
        bc = Broadcaster(ring_size=20, epoch="ep-hs")
        server = AgentHTTPServer(
            host="127.0.0.1",
            port=0,
            web_adapter=WebChannelAdapter(),
            task_router=SimpleNamespace(),
            supervisor=SimpleNamespace(agents=[]),
            broadcaster=bc,
            operator_token="op-token-handshake-123456789012345678901234",
        )
        await server.start()
        assert server._server is not None
        port = server._server.sockets[0].getsockname()[1]
        auth = {"Authorization": "Bearer op-token-handshake-123456789012345678901234"}
        try:
            e1 = bc.publish_topic("task.changed", {"task_id": "t1"})
            e2 = bc.publish_topic("task.changed", {"task_id": "t2"})
            e3 = bc.publish_topic("task.changed", {"task_id": "t3"})
            assert (e1, e2, e3) == ("ep-hs:1", "ep-hs:2", "ep-hs:3")

            status, _, reader, writer = await _open_sse(
                "127.0.0.1",
                port,
                f"/api/v1/events/stream?last_event_id={e1}",
                headers=auth,
            )
            assert status == "HTTP/1.1 200 OK"
            connected = await _read_sse_frame(reader)
            assert connected["event"] == "connected"
            # Handshake must not attach an SSE id: line that would advance EventSource cursor.
            assert connected["id"] is None
            assert connected["data"]["current_event_id"] == e3
            assert "event_id" not in connected["data"]

            r2 = await _read_sse_frame(reader)
            r3 = await _read_sse_frame(reader)
            assert r2["id"] == e2 and r2["data"]["task_id"] == "t2"
            assert r3["id"] == e3 and r3["data"]["task_id"] == "t3"
            writer.close()
            await writer.wait_closed()
        finally:
            await server.stop()

    asyncio.run(_run())


def test_slow_consumer_overflow_emits_resync_and_unsubscribe_cleans_overflow_set() -> None:
    async def _run() -> None:
        bc = Broadcaster(ring_size=500, epoch="ep-ovf")
        sub = bc.subscribe_events("*")
        for idx in range(_BUFFER_SIZE + 5):
            bc.publish_topic("task.changed", {"n": idx})
        assert sub in bc._overflowed
        bc.unsubscribe_events(sub)
        assert sub not in bc._overflowed
        assert not bc._id_subs.get("*")

        # End-to-end over /api/v1/events/stream: overflow emits resync_required and closes without post-gap cursor.
        server = AgentHTTPServer(
            host="127.0.0.1",
            port=0,
            web_adapter=WebChannelAdapter(),
            task_router=SimpleNamespace(),
            supervisor=SimpleNamespace(agents=[]),
            broadcaster=bc,
            operator_token="op-token-overflow-123456789012345678901234",
        )
        server._events_stream_heartbeat = 0.05
        await server.start()
        assert server._server is not None
        port = server._server.sockets[0].getsockname()[1]
        auth = {"Authorization": "Bearer op-token-overflow-123456789012345678901234"}
        try:
            status, _, reader, writer = await _open_sse(
                "127.0.0.1",
                port,
                "/api/v1/events/stream",
                headers=auth,
            )
            assert status == "HTTP/1.1 200 OK"
            connected = await _read_sse_frame(reader)
            assert connected["event"] == "connected"

            # Overflow the active subscriber queue without reading until after overflow occurs.
            for idx in range(_BUFFER_SIZE + 20):
                bc.publish_topic("task.changed", {"n": idx})

            saw_resync = False
            while True:
                try:
                    frame = await _read_sse_frame(reader, timeout=2.0)
                except EOFError:
                    break
                if frame["event"] == "resync_required":
                    assert frame["id"] is None
                    assert frame["data"]["reason"] == "slow_consumer_overflow"
                    saw_resync = True
                    break
            assert saw_resync is True
            writer.close()
            await writer.wait_closed()
            for _ in range(30):
                if not bc._id_subs.get("*") and not bc._overflowed:
                    break
                await asyncio.sleep(0.01)
            assert not bc._overflowed
        finally:
            await server.stop()

    asyncio.run(_run())


def test_task_replay_ring_lru_eviction_recovers_via_global_ring_or_requests_resync() -> None:
    bc = Broadcaster(ring_size=5, max_task_rings=1, epoch="ep-lru")
    a1 = bc.publish("task-a", {"n": 1})
    a2 = bc.publish("task-a", {"n": 2})
    bc.publish("task-b", {"n": 3})  # LRU-evicts task-a's per-task ring

    # Global ring still holds a2 -> recover a2 without silent skip.
    missed, needs_resync, reason = bc.replay_since_with_reason(a1, task_id="task-a")
    assert needs_resync is False and reason is None
    assert [eid for eid, _, _ in missed] == [a2]

    # Publishing a4 recreates task-a's per-task ring; replaying from a1 must still include a2 and a4.
    a4 = bc.publish("task-a", {"n": 4})
    missed2, needs_resync2, reason2 = bc.replay_since_with_reason(a1, task_id="task-a")
    assert needs_resync2 is False and reason2 is None
    assert [eid for eid, _, _ in missed2] == [a2, a4]

    # Once global ring also evicts past a1, replay must signal resync_required.
    for idx in range(5, 12):
        bc.publish("task-c", {"n": idx})
    missed3, needs_resync3, reason3 = bc.replay_since_with_reason(a1, task_id="task-a")
    assert missed3 == []
    assert needs_resync3 is True
    assert reason3 == "stale_cursor"


def test_close_task_delivers_termination_sentinel_to_full_and_normal_subscribers() -> None:
    async def _run() -> None:
        bc = Broadcaster(ring_size=300, epoch="ep-close")
        full_q = bc.subscribe_events("task-1")
        normal_q = bc.subscribe_events("task-1")
        for idx in range(_BUFFER_SIZE):
            bc.publish("task-1", {"n": idx})
        assert full_q.full()
        # Drain normal_q so it is non-full when close_task runs.
        while not normal_q.empty():
            normal_q.get_nowait()

        bc.close_task("task-1")

        # Normal subscriber gets None immediately.
        assert normal_q.get_nowait() is None
        # Full subscriber had overflow marked and still receives None at tail.
        assert bc.consume_overflow(full_q) is True
        items = []
        while not full_q.empty():
            items.append(full_q.get_nowait())
        assert items[-1] is None

    asyncio.run(_run())


def test_global_sse_emits_heartbeat_comment_while_filtering_unrelated_topics() -> None:
    async def _run() -> None:
        bc = Broadcaster(ring_size=50, epoch="ep-hb")
        server = AgentHTTPServer(
            host="127.0.0.1",
            port=0,
            web_adapter=WebChannelAdapter(),
            task_router=SimpleNamespace(),
            supervisor=SimpleNamespace(agents=[]),
            broadcaster=bc,
            operator_token="op-token-hb-123456789012345678901234567890",
        )
        server._events_stream_heartbeat = 0.08
        await server.start()
        assert server._server is not None
        port = server._server.sockets[0].getsockname()[1]
        auth = {"Authorization": "Bearer op-token-hb-123456789012345678901234567890"}
        try:
            status, _, reader, writer = await _open_sse(
                "127.0.0.1",
                port,
                "/api/v1/events/stream?topics=gate.changed",
                headers=auth,
            )
            assert status == "HTTP/1.1 200 OK"
            connected = await _read_sse_frame(reader)
            assert connected["event"] == "connected"

            async def _spam_other_topic() -> None:
                for idx in range(8):
                    await asyncio.sleep(0.025)
                    bc.publish_topic("live_worker.delta", {"n": idx})

            spam = asyncio.create_task(_spam_other_topic())
            ping = await _read_sse_frame(reader, timeout=1.5)
            await spam
            assert ping["comment"] == "ping"
            writer.close()
            await writer.wait_closed()
        finally:
            await server.stop()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2. Reply stream producer retention, multi-subscriber fan-out, monotonic seq,
#    save-failure error frame, and resume parameter validation
# ---------------------------------------------------------------------------


def test_reply_stream_survives_client_disconnect_and_replays_second_half_on_resume(tmp_path) -> None:
    async def _run() -> None:
        async with _serving(tmp_path, listen=True) as server:
            adapter = WebChannelAdapter()
            adapter._delta_coalesce_seconds = 0.0
            server._web_adapter = adapter
            cid = await adapter.begin_reply(None, "m-resume", persist=False)
            assert adapter.publish_sse_event(cid, {"kind": "answer.delta", "payload": {"text": "part-1 "}})

            # First subscriber reads part-1, gets its event id, then disconnects mid-turn.
            reader1, writer1 = await asyncio.open_connection("127.0.0.1", server._port)
            writer1.write(
                _request(
                    server._port,
                    "POST /api/v1/operator_chat/reply_events",
                    _bearer(TOKEN),
                    json.dumps({"correlation_id": cid}),
                ).encode("utf-8")
            )
            await writer1.drain()
            headers1 = await asyncio.wait_for(reader1.readuntil(b"\r\n\r\n"), 2.0)
            assert b"200 OK" in headers1
            frame1 = await _read_sse_frame(reader1)
            assert frame1["event"] == "answer.delta"
            assert frame1["data"]["text"] == "part-1 "
            first_eid = frame1["id"]
            assert first_eid == f"{cid}:1"

            writer1.close()
            await writer1.wait_closed()
            await asyncio.sleep(0.05)

            # Producer continues emitting while no consumer is connected.
            assert adapter.publish_sse_event(cid, {"kind": "answer.delta", "payload": {"text": "part-2"}})
            assert adapter.publish_sse_event(
                cid,
                {
                    "kind": "answer.final",
                    "payload": {
                        "text": "part-1 part-2",
                        "response": {"message": "part-1 part-2"},
                        "outcome": "answered",
                    },
                },
            )

            # Reconnect passing last_event_id in JSON body (desktop resume contract) -> receives part-2 and answer.final.
            status, _, body = await _send_raw(
                server,
                "POST /api/v1/operator_chat/reply_events",
                _bearer(TOKEN),
                json.dumps({"correlation_id": cid, "last_event_id": first_eid}),
            )
            assert status == 200
            blocks = [b for b in body.strip().split("\n\n") if b.strip()]
            events = []
            for block in blocks:
                ev_type = None
                ev_data = None
                ev_id = None
                for line in block.splitlines():
                    if line.startswith("event: "):
                        ev_type = line[7:]
                    elif line.startswith("data: "):
                        ev_data = json.loads(line[6:])
                    elif line.startswith("id: "):
                        ev_id = line[4:]
                events.append((ev_type, ev_id, ev_data))
            assert [e[0] for e in events] == ["answer.delta", "answer.final"]
            assert events[0][1] == f"{cid}:2" and events[0][2]["text"] == "part-2"
            assert events[1][1] == f"{cid}:3" and events[1][2]["text"] == "part-1 part-2"

    asyncio.run(_run())


def test_reply_stream_multiple_subscribers_receive_independent_copies_and_terminal() -> None:
    async def _run() -> None:
        adapter = WebChannelAdapter()
        cid = await adapter.begin_reply(None, "m-fanout", persist=False)

        got_a: list[dict[str, Any]] = []
        got_b: list[dict[str, Any]] = []
        ready_a = asyncio.Event()
        ready_b = asyncio.Event()

        async def _consume(out: list[dict[str, Any]], ready: asyncio.Event) -> None:
            stream = adapter.iter_sse_events(cid, timeout=2.0)
            ready.set()
            async for ev in stream:
                out.append(ev)

        task_a = asyncio.create_task(_consume(got_a, ready_a))
        task_b = asyncio.create_task(_consume(got_b, ready_b))
        await asyncio.gather(ready_a.wait(), ready_b.wait())
        await asyncio.sleep(0.02)

        adapter.publish_sse_event(cid, {"kind": "answer.delta", "payload": {"text": "hello "}})
        adapter.publish_sse_event(cid, {"kind": "answer.delta", "payload": {"text": "world"}})
        adapter.publish_sse_event(
            cid,
            {"kind": "answer.final", "payload": {"text": "hello world", "response": {"message": "hello world"}, "outcome": "answered"}},
        )
        await asyncio.wait_for(asyncio.gather(task_a, task_b), timeout=2.0)

        assert [e["kind"] for e in got_a] == ["answer.delta", "answer.delta", "answer.final"]
        assert [e["kind"] for e in got_b] == ["answer.delta", "answer.delta", "answer.final"]
        assert got_a[-1]["payload"]["text"] == "hello world"
        assert got_b[-1]["payload"]["text"] == "hello world"

    asyncio.run(_run())


def test_reply_replay_store_preserves_monotonic_seq_across_lru_eviction() -> None:
    store = chat_streams.ReplyEventReplayStore(ring_size=10, ttl_seconds=180.0, max_correlations=1)
    a1 = store.record("A", "answer.delta", {"text": "first"})
    assert a1 == "A:1"
    b1 = store.record("B", "answer.delta", {"text": "other"})
    assert b1 == "B:1"
    # Re-creating A's ring must not reuse A:1.
    a2 = store.record("A", "answer.final", {"text": "done"})
    assert a2 == "A:2"

    missed, needs_resync, reason = store.replay_since("A", a1)
    assert needs_resync is False and reason is None
    assert [(eid, kind) for eid, kind, _ in missed] == [("A:2", "answer.final")]


def test_live_worker_chat_sink_save_failure_emits_error_without_chat_message_and_allows_retry(monkeypatch) -> None:
    async def _run() -> None:
        adapter = WebChannelAdapter()
        cid = await adapter.begin_reply(None, "msg-persist-1", persist=False)
        chat_sub = adapter._chats.subscribe("worker:disp-1")

        attempts = {"count": 0}

        async def _flaky_save(**kwargs: Any) -> None:
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise RuntimeError("disk full")

        monkeypatch.setattr(db_chat, "save_message", _flaky_save)

        sink = chat_streams._LiveWorkerChatSink(adapter, cid, "worker:disp-1", "msg-persist-1")
        await sink.on_final("generated text", outcome="answered")

        # Must not publish fabricated chat.message on save failure.
        assert chat_sub.empty()
        stream = adapter._reply_streams[cid]
        kinds = [ev["kind"] for _, _, _, ev in stream.events]
        assert "error" in kinds
        assert "answer.final" in kinds
        err_ev = next(ev for _, _, _, ev in stream.events if ev["kind"] == "error")
        final_ev = next(ev for _, _, _, ev in stream.events if ev["kind"] == "answer.final")
        assert err_ev["payload"]["code"] == "persistence_failed"
        assert final_ev["payload"]["persisted"] is False
        assert final_ev["payload"]["save_failed"] is True
        assert "disk full" in final_ev["payload"]["persistence_error"]

        # Retry succeeds with deterministic reply_id and publishes chat.message once.
        await sink.on_final("generated text", outcome="answered")
        assert attempts["count"] == 2
        published_chat = chat_sub.get_nowait()
        assert published_chat["kind"] == "chat.message"
        assert published_chat["payload"]["message_id"] == "msg-persist-1:reply"
        adapter._chats.unsubscribe("worker:disp-1", chat_sub)

    asyncio.run(_run())


def test_reply_events_schema_accepts_last_event_id_and_rejects_unknown_keys() -> None:
    op = api_v1.find("POST", "/api/v1/operator_chat/reply_events")
    assert op is not None
    validated = api_v1.validate_arguments(op.request, {"correlation_id": "cid-1", "last_event_id": "cid-1:2"})
    assert validated == {"correlation_id": "cid-1", "last_event_id": "cid-1:2"}
    with pytest.raises(OpError) as exc_info:
        api_v1.validate_arguments(op.request, {"correlation_id": "cid-1", "unexpected": True})
    assert exc_info.value.code is ErrorCode.INVALID


# ---------------------------------------------------------------------------
# 3. Live Worker direct chat retry idempotency & steer receipt
# ---------------------------------------------------------------------------


def test_live_worker_direct_chat_retry_deduplicates_by_message_id(monkeypatch) -> None:
    async def _run() -> None:
        chat_streams._LIVE_CHAT_IDEMPOTENCY.clear()
        monkeypatch.setattr(db_chat, "save_message", AsyncMock())
        monkeypatch.setattr(db_chat, "has_message", AsyncMock(return_value=False))

        calls: list[dict[str, Any]] = []

        class _FakePool:
            async def operator_send(self, **kwargs: Any) -> dict[str, Any]:
                calls.append(kwargs)
                if kwargs.get("before_launch") is not None:
                    await kwargs["before_launch"]("worker:disp-idem")
                return {
                    "dispatch_id": "disp-idem",
                    "session_id": "worker:disp-idem",
                    "delivery_mode": "steered",
                }

        server = SimpleNamespace(_live_workers=_FakePool(), _web_adapter=WebChannelAdapter())
        first = await chat_streams._deliver_live_worker_chat(
            server,
            target_arg={"kind": "live_worker", "dispatch_id": "disp-idem"},
            text="adjust timeout",
            session_id=None,
            message_id="idem-msg-001",
            delivery="steer",
            new_session_profile_id=None,
            attachments=None,
        )
        second = await chat_streams._deliver_live_worker_chat(
            server,
            target_arg={"kind": "live_worker", "dispatch_id": "disp-idem"},
            text="adjust timeout",
            session_id=None,
            message_id="idem-msg-001",
            delivery="steer",
            new_session_profile_id=None,
            attachments=None,
        )
        assert first["correlation_id"] == second["correlation_id"]
        assert len(calls) == 1

    asyncio.run(_run())


def test_live_worker_deliver_to_live_handle_returns_steered_and_fallback_reason() -> None:
    async def _run() -> None:
        pool = LiveWorkerPool.__new__(LiveWorkerPool)
        pool._handles = {}
        pool._by_seat = {}
        pool._instance_id = "inst-1"
        pool._draining = False
        pool._require_not_draining = lambda _op: None
        pool._is_driver_alive = lambda _h: True
        pool._publish_delta = lambda **_kw: None

        class _FakeSession:
            def __init__(self, can_steer: bool, result: DeliveryResult) -> None:
                self.can_steer = can_steer
                self._result = result

            async def steer(self, _prompt: str) -> DeliveryResult:
                return self._result

        active_turn = SimpleNamespace(sinks=[])
        handle = SimpleNamespace(
            lock=asyncio.Lock(),
            state="working",
            task_id="t-1",
            seat_key="backend",
            session=_FakeSession(True, DeliveryResult.ACCEPTED),
            active_turn=active_turn,
            pending_prompts=[],
            append_event=lambda *_a, **_kw: None,
        )
        pool._handles["d-steer"] = handle

        res_steered = await pool._deliver_to_live_handle(
            handle,
            did="d-steer",
            thread_id="worker:d-steer",
            task_id="t-1",
            seat_key="backend",
            prompt="pivot",
            eff_delivery="steer",
            message_id="m-steer-1",
        )
        assert res_steered is not None
        assert res_steered["delivery_mode"] == "steered"

        handle.session = _FakeSession(False, DeliveryResult.ACCEPTED)
        res_queued = await pool._deliver_to_live_handle(
            handle,
            did="d-steer",
            thread_id="worker:d-steer",
            task_id="t-1",
            seat_key="backend",
            prompt="next",
            eff_delivery="steer",
            message_id="m-steer-2",
        )
        assert res_queued is not None
        assert res_queued["delivery_mode"] == "queued"
        assert res_queued["fallback_reason"] == "runtime_no_mid_turn_input"

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. Mobile bootstrap cursor ordering & active status filtering, conversation
#    paging >= 40, trace request ID/error mapping, and collaboration tax units
# ---------------------------------------------------------------------------


def test_mobile_bootstrap_captures_cursor_before_queries_and_filters_active_statuses(monkeypatch) -> None:
    async def _run() -> None:
        bc = Broadcaster(ring_size=50, epoch="ep-boot")
        initial_id = bc.publish_topic("task.changed", {"task_id": "t-0"})
        captured_kwargs: dict[str, Any] = {}

        async def _list_tasks(**kwargs: Any) -> list[dict[str, Any]]:
            captured_kwargs.update(kwargs)
            # Simulate a concurrent event arriving AFTER snapshot query begins.
            bc.publish_topic("task.changed", {"task_id": "t-concurrent"})
            return [
                {
                    "id": f"task-{i}",
                    "title": f"Task {i}",
                    "goal_id": None,
                    "requirement": "work",
                    "status": "running",
                    "phase": "executing",
                    "project_id": "p1",
                    "project_name": "Proj",
                    "created_at": datetime.now(timezone.utc),
                }
                for i in range(51)
            ]

        monkeypatch.setattr(db_tasks, "list_tasks", _list_tasks)
        monkeypatch.setattr(db_user_gates, "list_gates", AsyncMock(return_value=[]))
        monkeypatch.setattr(db_client_requests, "pending_summary", AsyncMock(return_value=([], 0)))
        monkeypatch.setattr(attention, "enabled", AsyncMock(return_value=False))
        monkeypatch.setattr(db_managers, "list_managers", AsyncMock(return_value=[]))

        server = AgentHTTPServer.__new__(AgentHTTPServer)
        server._public_host = "looper.example.com"
        server._broadcaster = bc
        server._managers = None

        snap = await server._mobile_bootstrap(None)
        # Cursor must be captured BEFORE list_tasks mutated the broadcaster.
        assert snap["event_seq"] == initial_id
        assert bc.current_event_id != initial_id
        # Active statuses must be passed directly to list_tasks, never filtered post-hoc from 50 arbitrary rows.
        assert "statuses" in captured_kwargs
        assert "running" in captured_kwargs["statuses"]
        assert "awaiting_budget" in captured_kwargs["statuses"]
        assert "waiting_user" in captured_kwargs["statuses"]
        assert len(snap["active_tasks"]) == 50
        assert snap["active_tasks_truncated"] is True

    asyncio.run(_run())


def test_task_conversation_supports_reading_events_at_and_after_seq_40(monkeypatch) -> None:
    async def _run() -> None:
        recorded_calls: list[dict[str, Any]] = []

        async def _fake_conv_window(task_id: str, **kwargs: Any) -> dict[str, Any]:
            recorded_calls.append({"task_id": task_id, **kwargs})
            return {
                "rows": [
                    {"seq": 41, "worker": "lead", "kind": "text", "summary": "msg 41", "created_at": "2027-01-01T00:00:00Z"},
                    {"seq": 42, "worker": "lead", "kind": "text", "summary": "msg 42", "created_at": "2027-01-01T00:00:01Z"},
                ],
                "has_more": False,
                "oldest_seq": 41,
                "latest_seq": 42,
            }

        monkeypatch.setattr(db_tasks, "get_task", AsyncMock(return_value={"id": "task-40", "status": "running"}))
        monkeypatch.setattr(db_activity, "conversation_window", _fake_conv_window)

        op = api_v1.find("POST", "/api/v1/tasks/conversation")
        assert op is not None
        args = api_v1.validate_arguments(op.request, {"task_id": "task-40", "after": 40, "limit": 20})
        res = await activity_domain.run(SimpleNamespace(), op, args, SimpleNamespace(), {})
        assert [row["seq"] for row in res["rows"]] == [41, 42]
        assert recorded_calls[-1]["after"] == 40
        assert recorded_calls[-1]["limit"] == 20

    asyncio.run(_run())


def test_llm_traces_accepts_numeric_string_ids_and_distinguishes_not_found_disabled_and_missing_part(
    monkeypatch,
) -> None:
    async def _run() -> None:
        op_detail = api_v1.find("POST", "/api/v1/llm_traces/request_detail")
        op_diff = api_v1.find("POST", "/api/v1/llm_traces/diff_turns")
        assert op_detail is not None and op_diff is not None

        # Numeric string request_id passes schema validation; invalid string fails.
        assert api_v1.validate_arguments(op_detail.request, {"request_id": "17"}) == {"request_id": "17"}
        assert api_v1.validate_arguments(op_diff.request, {"base_request_id": "16", "target_request_id": 17}) == {
            "base_request_id": "16",
            "target_request_id": 17,
        }
        with pytest.raises(OpError):
            api_v1.validate_arguments(op_detail.request, {"request_id": "0"})
        with pytest.raises(OpError):
            api_v1.validate_arguments(op_detail.request, {"request_id": "abc"})

        # 1) Feature disabled -> 403 FORBIDDEN (feature_disabled)
        monkeypatch.setattr(trace_inspector, "is_trace_inspector_enabled", AsyncMock(return_value=False))
        with pytest.raises(PublicOpError) as disabled_err:
            await llm_traces_domain.run(SimpleNamespace(), op_detail, {"request_id": "17"}, SimpleNamespace(), {})
        assert disabled_err.value.code is ErrorCode.FORBIDDEN
        assert (disabled_err.value.details or {}).get("reason") == "feature_disabled"

        # 2) Record missing -> 404 NOT_FOUND (record_not_found)
        monkeypatch.setattr(trace_inspector, "get_pool", lambda: SimpleNamespace())
        monkeypatch.setattr(trace_inspector, "is_trace_inspector_enabled", AsyncMock(return_value=True))
        monkeypatch.setattr(db_llm_requests, "get_request", AsyncMock(return_value=None))
        with pytest.raises(PublicOpError) as missing_err:
            await llm_traces_domain.run(SimpleNamespace(), op_detail, {"request_id": "17"}, SimpleNamespace(), {})
        assert missing_err.value.code is ErrorCode.NOT_FOUND
        assert (missing_err.value.details or {}).get("reason") == "record_not_found"

        # 3) Missing body part -> explicit missing_request_part details
        monkeypatch.setattr(
            db_llm_requests,
            "get_request",
            AsyncMock(side_effect=db_llm_requests.MissingRequestPart(17, missing_parts=["sha-abc"])),
        )
        with pytest.raises(PublicOpError) as part_err:
            await llm_traces_domain.run(SimpleNamespace(), op_detail, {"request_id": "17"}, SimpleNamespace(), {})
        assert part_err.value.code is ErrorCode.UNAVAILABLE
        assert "missing_request_part" in str(part_err.value)
        assert (part_err.value.details or {}).get("reason") == "missing_request_part"
        assert (part_err.value.details or {}).get("missing_parts") == ["sha-abc"]

    asyncio.run(_run())


def test_collaboration_metrics_tax_pct_and_ratio_units() -> None:
    now = datetime.now(timezone.utc)
    base_task = {
        "id": "task-tax",
        "project_id": "proj-1",
        "coordinator_mode": "employee",
        "status": "completed",
        "created_at": now - timedelta(seconds=60),
        "completed_at": now,
        "updated_at": now,
        "human_interventions": 0,
        "first_worker_started_at": now - timedelta(seconds=59),
    }

    def _card_for(coord_ms: int, worker_ms: int) -> dict[str, Any]:
        llm = {
            "coordinator_active_ms": coord_ms,
            "llm_worker_active_ms": worker_ms,
            "llm_total_cost_usd": 0.0,
            "llm_input_tokens": 0,
            "llm_output_tokens": 0,
            "llm_cache_read_tokens": 0,
            "llm_cache_creation_tokens": 0,
        }
        return collaboration_metrics._build_task_card(base_task, [], llm, [], active_wall_clock_ms=1000, now=now)

    # 1% tax: 1.0 percentage points, 0.01 ratio
    c1 = _card_for(10, 990)
    assert c1["cost_efficiency"]["coordination_tax_pct"] == pytest.approx(1.0)
    assert c1["cost_efficiency"]["coordination_tax_ratio"] == pytest.approx(0.01)

    # 0.5% tax
    c_half = _card_for(5, 995)
    assert c_half["cost_efficiency"]["coordination_tax_pct"] == pytest.approx(0.5)
    assert c_half["cost_efficiency"]["coordination_tax_ratio"] == pytest.approx(0.005)

    # 1.01% tax
    c_above = _card_for(101, 9899)
    assert c_above["cost_efficiency"]["coordination_tax_pct"] == pytest.approx(1.01)
    assert c_above["cost_efficiency"]["coordination_tax_ratio"] == pytest.approx(0.0101)

    # Empty sample
    c_empty = _card_for(0, 0)
    assert c_empty["cost_efficiency"]["coordination_tax_pct"] == 0.0
    assert c_empty["cost_efficiency"]["coordination_tax_ratio"] == 0.0

    agg = collaboration_metrics._aggregate_cards([c1])
    assert agg["coordination_tax_pct"] == pytest.approx(1.0)
    assert agg["coordination_tax_ratio"] == pytest.approx(0.01)
