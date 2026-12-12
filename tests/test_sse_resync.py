"""Tests for Broadcaster ring buffer, SSE id:<epoch>:<seq>, Last-Event-ID replay & resync_required."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

from looper.agents.broadcast import Broadcaster
from looper.db import activity, tasks
from tests.test_api_v1_auth import _bearer, _serving
from tests.test_operator_auth import TOKEN


def test_broadcaster_ring_buffer_replay_and_eviction():
    bus = Broadcaster(ring_size=3, epoch="ep0001")
    assert bus.server_epoch == "ep0001"
    assert bus.current_event_id == "ep0001:0"

    ids = [bus.publish("task-a", {"seq": i, "summary": f"e{i}"}) for i in range(1, 6)]
    assert ids == ["ep0001:1", "ep0001:2", "ep0001:3", "ep0001:4", "ep0001:5"]
    assert bus.current_event_id == "ep0001:5"

    # Ring holds 3, 4, 5 (evicted_seq == 2).
    missed, resync = bus.replay_since("ep0001:2")
    assert resync is False
    assert [eid for eid, _, _ in missed] == ["ep0001:3", "ep0001:4", "ep0001:5"]

    missed, resync = bus.replay_since("ep0001:4")
    assert resync is False
    assert [eid for eid, _, _ in missed] == ["ep0001:5"]

    # Already at head -> no replay, no resync.
    missed, resync = bus.replay_since("ep0001:5")
    assert resync is False and missed == []

    # Evicted seq (< 2) -> resync_required!
    missed, resync = bus.replay_since("ep0001:1")
    assert resync is True and missed == []

    # Different server epoch (restart) -> resync_required!
    missed, resync = bus.replay_since("old000:4")
    assert resync is True and missed == []

    # Invalid format -> resync_required!
    missed, resync = bus.replay_since("not-an-id")
    assert resync is True and missed == []


def test_mobile_events_sse_replay_header_query_and_resync(tmp_path: Path):
    async def run():
        async with _serving(tmp_path, listen=True) as server:
            bus = Broadcaster(ring_size=3, epoch="epdemo")
            server._broadcaster = bus
            e1 = bus.publish("task-1", {"kind": "phase", "summary": "step 1"})
            e2 = bus.publish("task-1", {"kind": "phase", "summary": "step 2"})
            e3 = bus.publish("task-1", {"kind": "phase", "summary": "step 3"})

            # 1) Reconnect with Last-Event-ID header -> replays e2 & e3 in order, then streams live e4.
            reader, writer = await asyncio.open_connection("127.0.0.1", server._port)
            writer.write((
                f"GET /api/mobile/events HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{server._port}\r\n"
                f"Authorization: Bearer {TOKEN}\r\n"
                f"Last-Event-ID: {e1}\r\n\r\n"
            ).encode("utf-8"))
            await writer.drain()
            try:
                head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=2)
                assert b"200 OK" in head and b"text/event-stream" in head
                chunk = b""
                while b"step 3" not in chunk:
                    chunk += await asyncio.wait_for(reader.read(4096), timeout=2)
                text = chunk.decode("utf-8")
                assert f"id: {e2}\n" in text and f"id: {e3}\n" in text
                assert text.index(f"id: {e2}\n") < text.index(f"id: {e3}\n")
                assert "resync_required" not in text

                # Live event arrives with monotonic id.
                e4 = bus.publish("task-1", {"kind": "phase", "summary": "step 4"})
                live = b""
                while b"step 4" not in live:
                    live += await asyncio.wait_for(reader.read(4096), timeout=2)
                assert f"id: {e4}\n" in live.decode("utf-8")
            finally:
                writer.close()
                await writer.wait_closed()

            # 2) Stale epoch via ?last_event_id= query fallback -> emits resync_required then live events!
            reader2, writer2 = await asyncio.open_connection("127.0.0.1", server._port)
            writer2.write((
                f"GET /api/mobile/events?last_event_id=stale0:1 HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{server._port}\r\n"
                f"Authorization: Bearer {TOKEN}\r\n\r\n"
            ).encode("utf-8"))
            await writer2.drain()
            try:
                head2 = await asyncio.wait_for(reader2.readuntil(b"\r\n\r\n"), timeout=2)
                assert b"200 OK" in head2
                resync_chunk = b""
                while b"resync_required" not in resync_chunk:
                    resync_chunk += await asyncio.wait_for(reader2.read(4096), timeout=2)
                resync_text = resync_chunk.decode("utf-8")
                assert "event: resync_required\n" in resync_text
                data_line = next(line for line in resync_text.splitlines() if line.startswith("data: "))
                parsed = json.loads(data_line[6:])
                assert parsed["reason"] == "stale_or_restarted"
                assert parsed["current_id"] == bus.current_event_id

                # Continues live stream after resync_required.
                e5 = bus.publish("task-1", {"kind": "phase", "summary": "step 5"})
                live2 = b""
                while b"step 5" not in live2:
                    live2 += await asyncio.wait_for(reader2.read(4096), timeout=2)
                assert f"id: {e5}\n" in live2.decode("utf-8")
            finally:
                writer2.close()
                await writer2.wait_closed()

    asyncio.run(run())


def test_activity_stream_honors_last_event_id_resync_and_query_fallback(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(tasks, "get_task", AsyncMock(return_value={"id": "task-a", "status": "completed"}))
    monkeypatch.setattr(activity, "list_activity", AsyncMock(return_value=[]))

    async def run():
        async with _serving(tmp_path, listen=True) as server:
            server._broadcaster = Broadcaster(ring_size=5, epoch="epact1")
            body = b'{"task_id":"task-a"}'
            reader, writer = await asyncio.open_connection("127.0.0.1", server._port)
            writer.write((
                f"POST /api/v1/tasks/activity_stream?last_event_id=old999:1 HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{server._port}\r\n"
                f"Authorization: Bearer {TOKEN}\r\n"
                f"Content-Length: {len(body)}\r\n\r\n"
            ).encode("utf-8") + body)
            await writer.drain()
            try:
                raw = await asyncio.wait_for(reader.read(), timeout=2)
                text = raw.decode("utf-8")
                assert "200 OK" in text
                assert "event: resync_required\n" in text
                assert "stale_or_restarted" in text
                assert "event: done\n" in text
            finally:
                writer.close()
                await writer.wait_closed()

    asyncio.run(run())
