"""Tests for Speed Wave S1: HTTP/1.1 Keep-Alive + gzip, Wire-Diet history, hot-path PG parallelism,
zero-PG Activity SSE, append-only bus journal deltas, WebChannel/SSE delta coalescing, and
single-query migration checks.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import api_v1, chat_attachments, http_server, overview, projects
from looper.agents.broadcast import Broadcaster
from looper.agents.bus import CONSUMED_INTO, MessageBus, MessageJournal
from looper.agents.channels.web import WebChannelAdapter
from looper.agents.http_server import AgentHTTPServer
from looper.agents.message import MANAGER_ADDRESS, MessageEnvelope, MessageType, channel_address
from looper.agents.v1_domains import operator_chat_history, operator_chat_streams
from looper.db import activity as db_activity, chat as db_chat, connection as db_connection, tasks as db_tasks
from tests.test_api_v1_auth import CLIENT_TOKEN, _bearer, _send, _serving, clients as clients
from tests.test_operator_auth import TOKEN
from tests.test_usage_api_db import _Writer


async def _read_http_response(reader: asyncio.StreamReader, timeout: float = 5.0) -> tuple[int, dict[str, str], bytes]:
    head_raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=timeout)
    lines = head_raw[:-4].decode("latin-1").split("\r\n")
    status = int(lines[0].split(" ", 2)[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        key, val = line.split(":", 1)
        headers[key.strip().lower()] = val.strip()
    length = int(headers.get("content-length", "0"))
    body = await asyncio.wait_for(reader.readexactly(length), timeout=timeout) if length else b""
    return status, headers, body


# ---------------------------------------------------------------------------
# 1. HTTP/1.1 Keep-Alive + gzip compression
# ---------------------------------------------------------------------------


def test_http_keep_alive_reuses_single_tcp_connection_for_five_requests(tmp_path: Path) -> None:
    async def run() -> None:
        server = AgentHTTPServer(
            port=0,
            operator_token=TOKEN,
            runtime_root=tmp_path,
            static_dir=tmp_path,
            web_adapter=SimpleNamespace(),
            task_router=SimpleNamespace(),
            supervisor=SimpleNamespace(),
        )
        accepts = 0
        original = AgentHTTPServer._handle_connection

        async def counting(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            nonlocal accepts
            accepts += 1
            await original(server, reader, writer)

        server._handle_connection = counting  # type: ignore[method-assign]
        await server.start()
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", server._port)
            try:
                for idx in range(5):
                    req = (
                        f"GET /api/v1/whoami HTTP/1.1\r\n"
                        f"Host: 127.0.0.1:{server._port}\r\n"
                        f"Authorization: Bearer {TOKEN}\r\n\r\n"
                    ).encode("utf-8")
                    writer.write(req)
                    await writer.drain()
                    status, headers, body = await _read_http_response(reader)
                    assert status == 200
                    assert headers.get("connection", "").lower() == "keep-alive"
                    assert f"timeout=30, max={200 - idx}" == headers.get("keep-alive")
                    assert json.loads(body)["result"]["principal"] == "operator"
                assert accepts == 1

                # Explicit Connection: close terminates the persistent connection cleanly.
                writer.write(
                    (
                        f"GET /api/v1/whoami HTTP/1.1\r\n"
                        f"Host: 127.0.0.1:{server._port}\r\n"
                        f"Authorization: Bearer {TOKEN}\r\n"
                        f"Connection: close\r\n\r\n"
                    ).encode("utf-8")
                )
                await writer.drain()
                status, headers, _ = await _read_http_response(reader)
                assert status == 200
                assert headers.get("connection", "").lower() == "close"
                assert await asyncio.wait_for(reader.read(), timeout=2.0) == b""
            finally:
                writer.close()
                await writer.wait_closed()
        finally:
            await server.stop()

    asyncio.run(run())


def test_http_gzip_compresses_large_json_and_static_js_but_skips_small_and_opted_out(tmp_path: Path) -> None:
    js_body = ("const item = 'compressible payload string for static bundle';\n" * 60).encode("utf-8")
    (tmp_path / "app.js").write_bytes(js_body)
    (tmp_path / "index.html").write_text("<html>ok</html>", encoding="utf-8")

    async def run() -> None:
        server = AgentHTTPServer(
            port=0,
            operator_token=TOKEN,
            runtime_root=tmp_path,
            static_dir=tmp_path,
            web_adapter=SimpleNamespace(),
            task_router=SimpleNamespace(),
            supervisor=SimpleNamespace(),
        )
        await server.start()
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", server._port)
            try:
                # Large JSON (/api/v1/openapi.json) with Accept-Encoding: gzip
                writer.write(
                    (
                        f"GET /api/v1/openapi.json HTTP/1.1\r\n"
                        f"Host: 127.0.0.1:{server._port}\r\n"
                        f"Authorization: Bearer {TOKEN}\r\n"
                        f"Accept-Encoding: gzip, deflate\r\n\r\n"
                    ).encode("utf-8")
                )
                await writer.drain()
                status, headers, gz_body = await _read_http_response(reader)
                assert status == 200
                assert headers.get("content-encoding") == "gzip"
                assert "accept-encoding" in headers.get("vary", "").lower()
                assert int(headers["content-length"]) == len(gz_body)
                raw_json = gzip.decompress(gz_body)
                assert len(gz_body) < len(raw_json) * 0.5
                assert json.loads(raw_json)["openapi"] == "3.1.0"

                # Large static JS with Accept-Encoding: gzip (reusing same keep-alive socket!)
                writer.write(
                    (
                        f"GET /app.js HTTP/1.1\r\n"
                        f"Host: 127.0.0.1:{server._port}\r\n"
                        f"Accept-Encoding: gzip\r\n\r\n"
                    ).encode("utf-8")
                )
                await writer.drain()
                status, headers, gz_js = await _read_http_response(reader)
                assert status == 200
                assert headers.get("content-encoding") == "gzip"
                assert gzip.decompress(gz_js) == js_body

                # Small JSON (<= 1024B) stays uncompressed
                writer.write(
                    (
                        f"GET /api/v1/whoami HTTP/1.1\r\n"
                        f"Host: 127.0.0.1:{server._port}\r\n"
                        f"Authorization: Bearer {TOKEN}\r\n"
                        f"Accept-Encoding: gzip\r\n\r\n"
                    ).encode("utf-8")
                )
                await writer.drain()
                status, headers, small_body = await _read_http_response(reader)
                assert status == 200
                assert "content-encoding" not in headers
                assert json.loads(small_body)["status"] == "ok"

                # Opt-out via gzip;q=0 stays uncompressed
                writer.write(
                    (
                        f"GET /app.js HTTP/1.1\r\n"
                        f"Host: 127.0.0.1:{server._port}\r\n"
                        f"Accept-Encoding: gzip;q=0\r\n"
                        f"Connection: close\r\n\r\n"
                    ).encode("utf-8")
                )
                await writer.drain()
                status, headers, plain_js = await _read_http_response(reader)
                assert status == 200
                assert "content-encoding" not in headers
                assert plain_js == js_body
            finally:
                writer.close()
                await writer.wait_closed()
        finally:
            await server.stop()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 2. Wire-Diet optional trimming + single-message detail fetch
# ---------------------------------------------------------------------------


def test_operator_chat_wire_diet_and_message_detail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clients: Any) -> None:
    long_content = "A" * 5000
    short_content = "short reply"
    rows = [
        {"message_id": "m-short", "role": "user", "content": short_content, "created_at": "2026-12-18T00:00:00Z", "channel": "web"},
        {"message_id": "m-long", "role": "assistant", "content": long_content, "created_at": "2026-12-18T00:00:01Z", "channel": "web"},
    ]
    monkeypatch.setattr(db_chat, "thread_owner", AsyncMock(return_value="manager"))
    monkeypatch.setattr(db_chat, "older_messages", AsyncMock(return_value=(rows, False, None)))
    monkeypatch.setattr(
        db_chat,
        "get_message",
        AsyncMock(side_effect=lambda sid, mid: next((r for r in rows if r["message_id"] == mid), None)),
    )

    async def run() -> None:
        async with _serving(tmp_path) as server:
            # Default (wire_diet omitted): full content, no truncation keys
            status, _, full_res = await _send(
                server,
                "POST /api/v1/operator_chat/messages",
                _bearer(TOKEN),
                json.dumps({"session_id": "s1"}),
            )
            assert status == 200
            msgs = full_res["result"]["messages"]
            assert msgs[1]["content"] == long_content
            assert "content_truncated" not in msgs[1]
            assert "full_content_length" not in msgs[1]

            # Opt-in wire_diet=True: trims oversized bodies and attaches metadata
            status, _, diet_res = await _send(
                server,
                "POST /api/v1/operator_chat/messages",
                _bearer(TOKEN),
                json.dumps({"session_id": "s1", "wire_diet": True}),
            )
            assert status == 200
            api_v1.validate_arguments(api_v1.find("POST", "/api/v1/operator_chat/messages").result, diet_res["result"])
            short_msg, long_msg = diet_res["result"]["messages"]
            assert short_msg["content"] == short_content
            assert "content_truncated" not in short_msg
            assert len(long_msg["content"]) == operator_chat_history.WIRE_DIET_MAX_CHARS
            assert long_msg["content_truncated"] is True
            assert long_msg["full_content_length"] == 5000

            # Single-message full detail fetch
            status, _, detail_res = await _send(
                server,
                "POST /api/v1/operator_chat/message_detail",
                _bearer(TOKEN),
                json.dumps({"session_id": "s1", "message_id": "m-long"}),
            )
            assert status == 200
            api_v1.validate_arguments(api_v1.find("POST", "/api/v1/operator_chat/message_detail").result, detail_res["result"])
            assert detail_res["result"]["message"]["content"] == long_content

            # Missing message returns 404
            status, _, missing_res = await _send(
                server,
                "POST /api/v1/operator_chat/message_detail",
                _bearer(TOKEN),
                json.dumps({"session_id": "s1", "message_id": "missing"}),
            )
            assert status == 404 and missing_res["error"]["code"] == "not_found"

            # Non-operator client is refused
            status, _, refused = await _send(
                server,
                "POST /api/v1/operator_chat/message_detail",
                _bearer(CLIENT_TOKEN),
                json.dumps({"session_id": "s1", "message_id": "m-long"}),
            )
            assert status == 403 and refused["error"]["code"] == "forbidden"

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 3. Hot-path PG parallelism: task_detail (with 2s LRU cache) & build_overview
# ---------------------------------------------------------------------------


def test_task_detail_runs_independent_queries_in_parallel_and_caches_with_invalidation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from looper.agents import admission, failure_handling, gate_service, network_pause_settings, profile_registry, room, task_roles
    from looper.db import (
        advisor_advice,
        agent_setting_layers,
        llm_records,
        manager_actions,
        managers as db_managers,
        task_changes,
        task_delivery,
    )

    projects.invalidate_task_detail_cache(None)
    task_row: dict[str, Any] = {
        "id": "task-par",
        "requirement": "Parallel test",
        "name": "Parallel",
        "title": "Parallel",
        "status": "running",
        "phase": "executing",
        "project_id": "proj-1",
        "project_name": "P1",
        "manager_id": "manager",
        "work_dir": "/tmp",
        "config": {},
        "steps": [{"id": "s1", "step_key": "s1", "status": "running", "depends_on": []}],
        "journal": [],
        "updated_at": "2026-12-18T00:00:00+00:00",
        "created_at": "2026-12-18T00:00:00+00:00",
        "run_no": 1,
    }

    entered = 0
    both_entered = asyncio.Event()
    costs_calls = 0

    async def barrier_costs(ids: list[str]) -> dict[str, Any]:
        nonlocal entered, costs_calls
        costs_calls += 1
        entered += 1
        if entered >= 2:
            both_entered.set()
        async with asyncio.timeout(1.0):
            await both_entered.wait()
        return {"task-par": {"cost_usd": 0.12, "runs": 1, "by_role": {}}}

    async def barrier_gates(task_id: str) -> list[dict[str, Any]]:
        nonlocal entered
        entered += 1
        if entered >= 2:
            both_entered.set()
        async with asyncio.timeout(1.0):
            await both_entered.wait()
        return []

    monkeypatch.setattr(projects.db_tasks, "get_task_with_steps", AsyncMock(side_effect=lambda tid: dict(task_row, steps=[dict(s) for s in task_row["steps"]])))
    monkeypatch.setattr(projects.db_llm_records, "task_costs", barrier_costs)
    monkeypatch.setattr(projects, "agents_view", AsyncMock(return_value={"roles": {}, "concurrency_max": 4, "editable": True}))
    monkeypatch.setattr(projects, "task_readiness", AsyncMock(return_value=[]))
    monkeypatch.setattr(llm_records, "list_task_runs", AsyncMock(return_value=[]))
    monkeypatch.setattr(advisor_advice, "consults_view", AsyncMock(return_value=[]))
    monkeypatch.setattr(agent_setting_layers, "profile_overrides", AsyncMock(return_value={}))
    monkeypatch.setattr(task_changes, "requirement_versions", AsyncMock(return_value=[]))
    monkeypatch.setattr(manager_actions, "for_task", AsyncMock(return_value=[]))
    monkeypatch.setattr(db_managers, "get_manager", AsyncMock(return_value={"id": "manager", "name": "Manager"}))
    monkeypatch.setattr(task_roles, "roles_view", AsyncMock(return_value={"roles": [], "builtin": {}}))
    monkeypatch.setattr(gate_service, "gates_view", barrier_gates)
    monkeypatch.setattr(projects, "task_workspace_view", AsyncMock(return_value={"workspace_dir": "/tmp", "mode": "in_place", "base": "", "worktree": None}))
    monkeypatch.setattr(projects, "step_workspaces_view", AsyncMock(return_value=None))
    monkeypatch.setattr(room, "task_view", AsyncMock(return_value=None))
    monkeypatch.setattr(failure_handling, "get_service", lambda: None)
    monkeypatch.setattr(network_pause_settings, "load", AsyncMock(return_value=SimpleNamespace(enabled=False)))
    monkeypatch.setattr(task_delivery, "read_delivery", AsyncMock(return_value=None))
    monkeypatch.setattr(profile_registry, "profile_views", AsyncMock(return_value={}))
    monkeypatch.setattr(admission, "task_hold", lambda tid: None)

    async def run() -> None:
        # 1. Parallel barrier proves barrier_costs and barrier_gates overlap concurrently.
        first = await projects.task_detail("task-par", use_cache=True)
        assert first["cost"]["cost_usd"] == 0.12
        assert costs_calls == 1

        # 2. Second call within 2s with identical raw fingerprint hits the projection cache.
        second = await projects.task_detail("task-par", use_cache=True)
        assert second["cost"]["cost_usd"] == 0.12
        assert costs_calls == 1

        # 3. In-memory usage_hold is overlaid fresh even on cache hit.
        monkeypatch.setattr(admission, "task_hold", lambda tid: SimpleNamespace(view=lambda: {"reason": "quota"}))
        with_hold = await projects.task_detail("task-par", use_cache=True)
        assert with_hold["usage_hold"] == {"reason": "quota"}
        assert costs_calls == 1
        monkeypatch.setattr(admission, "task_hold", lambda tid: None)

        # 4. Broadcaster.publish invalidates cache immediately.
        bus = Broadcaster()
        bus.publish("task-par", {"kind": "phase", "summary": "updated"})
        both_entered.clear()
        entered_before = costs_calls
        await projects.task_detail("task-par", use_cache=True)
        assert costs_calls == entered_before + 1

        # 5. Direct DB mutation updating task.updated_at / status busts cache even without Broadcaster.
        task_row["status"] = "completed"
        task_row["updated_at"] = "2026-12-18T00:00:05+00:00"
        both_entered.clear()
        entered_before = costs_calls
        third = await projects.task_detail("task-par", use_cache=True)
        assert third["status"] == "completed"
        assert costs_calls == entered_before + 1

    asyncio.run(run())
    projects.invalidate_task_detail_cache(None)


def test_build_overview_runs_independent_queries_concurrently(monkeypatch: pytest.MonkeyPatch) -> None:
    arrived = 0
    all_arrived = asyncio.Event()

    async def barrier(result: Any) -> Any:
        nonlocal arrived
        arrived += 1
        if arrived >= 3:
            all_arrived.set()
        async with asyncio.timeout(1.0):
            await all_arrived.wait()
        return result

    async def _status_counts(**kw: Any) -> Any:
        return await barrier([])

    async def _spend_since(*a: Any, **kw: Any) -> Any:
        return await barrier({"cost_usd": 0.0})

    async def _sched(*a: Any, **kw: Any) -> Any:
        return await barrier({"total": 0})

    monkeypatch.setattr(overview.db_task_archive, "archived_ids", AsyncMock(return_value=set()))
    monkeypatch.setattr(overview.db_tasks, "status_counts", _status_counts)
    monkeypatch.setattr(overview.db_llm_records, "spend_since", _spend_since)
    monkeypatch.setattr(overview.db_tasks, "names_and_projects_of", AsyncMock(return_value={}))
    monkeypatch.setattr(overview, "schedule_overview", _sched)

    result = asyncio.run(
        overview.build_overview(
            task_router=SimpleNamespace(running_planners=lambda: []),
            worker_pool=SimpleNamespace(runs=lambda: []),
            manager=None,
            supervisor=SimpleNamespace(agent_status=lambda: {}),
        )
    )
    assert arrived == 3
    assert result["tasks"]["total"] == 0


# ---------------------------------------------------------------------------
# 4. Zero-PG re-read Activity SSE
# ---------------------------------------------------------------------------


def test_activity_sse_streams_structured_events_with_zero_pg_rereads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def make_event(seq: int) -> dict[str, Any]:
        return {
            "seq": seq,
            "task_id": "task-live",
            "worker": "planner",
            "kind": "phase",
            "summary": f"Step {seq}",
            "metadata": None,
            "input_tokens": None,
            "output_tokens": None,
            "created_at": "2026-12-18T00:00:00+00:00",
        }

    get_task_mock = AsyncMock(return_value={"id": "task-live", "status": "running"})
    list_activity_mock = AsyncMock(return_value=[])
    monkeypatch.setattr(db_tasks, "get_task", get_task_mock)
    monkeypatch.setattr(db_activity, "list_activity", list_activity_mock)

    async def run() -> None:
        async with _serving(tmp_path) as server:
            bus = server._broadcaster
            received_ids: list[str] = []

            class ProbeWriter(_Writer):
                async def drain(self) -> None:
                    text = self.data.decode("utf-8", errors="replace")
                    for line in text.splitlines():
                        if line.startswith("id: ") and line not in received_ids:
                            received_ids.append(line)

            writer = ProbeWriter()
            task = asyncio.create_task(
                server._handle_v1(
                    "POST",
                    "/api/v1/tasks/activity_stream",
                    {},
                    {},
                    b'{"task_id":"task-live"}',
                    writer,
                    api_v1.OPERATOR,
                )
            )
            # Wait for initial subscribe + headers
            for _ in range(50):
                if b"text/event-stream" in writer.data and "task-live" in bus._subs:
                    break
                await asyncio.sleep(0.01)

            initial_list_calls = list_activity_mock.await_count
            initial_task_calls = get_task_mock.await_count
            assert initial_list_calls == 1

            # Publish non-activity topic noise + 5 structured activity events
            bus.publish_topic("live_worker.delta", {"text": "token"}, task_id="task-live")
            bus.publish_topic("room.message", {"body": "hi"}, task_id="task-live")
            for seq in (10, 14, 15, 22, 30):
                bus.publish("task-live", make_event(seq))

            for _ in range(50):
                if len(received_ids) == 5:
                    break
                await asyncio.sleep(0.01)

            bus.close_task("task-live")
            await asyncio.wait_for(task, timeout=2.0)

            assert received_ids == ["id: 10", "id: 14", "id: 15", "id: 22", "id: 30"]
            # ZERO additional PG queries during live streaming + close!
            assert list_activity_mock.await_count == initial_list_calls
            assert get_task_mock.await_count == initial_task_calls
            assert b"event: done" in writer.data

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 5. Bus Journal append-only deltas, group-commit fsync, and compaction
# ---------------------------------------------------------------------------


def test_bus_journal_wal_group_commit_and_append_only_deltas(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fsync_calls = 0
    real_fsync = os.fsync

    def counting_fsync(fd: int) -> None:
        nonlocal fsync_calls
        fsync_calls += 1
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", counting_fsync)

    # Part A: True WAL group-commit on MessageBus.publish() batches 20 concurrent publishes into <= 2 fsyncs.
    async def run_group_commit() -> None:
        nonlocal fsync_calls
        bus = MessageBus(tmp_path / "group-bus")
        await bus.start()
        fsync_calls = 0
        batch = [
            MessageEnvelope.create(
                source=channel_address("web"),
                target=MANAGER_ADDRESS,
                message_type=MessageType.USER_MESSAGE,
                payload={"text": f"concurrent-{i}"},
            )
            for i in range(20)
        ]
        try:
            await asyncio.gather(*(bus.publish(env) for env in batch))
            assert 1 <= fsync_calls <= 2, f"expected WAL group-commit <= 2 fsyncs, got {fsync_calls}"
            delivered = [bus.get_queue("manager").get_nowait().message_id for _ in batch]
            assert delivered == [e.message_id for e in batch]
        finally:
            await bus.shutdown()

        # Restart replays all 20 messages in exact FIFO order.
        restarted = MessageBus(tmp_path / "group-bus")
        try:
            await restarted.start()
            replayed = [restarted.get_queue("manager").get_nowait().message_id for _ in batch]
            assert replayed == [e.message_id for e in batch]
        finally:
            await restarted.shutdown()

    asyncio.run(run_group_commit())

    # Part B: Append-only deltas skip whole-file rewrites and per-delta fsyncs, fold on replay, and compact cleanly.
    fsync_calls = 0
    journal = MessageJournal(tmp_path / "delta-bus")
    replace_calls = 0
    real_replace = journal._replace

    def counting_replace(path: Path, text: str) -> None:
        nonlocal replace_calls
        replace_calls += 1
        real_replace(path, text)

    monkeypatch.setattr(journal, "_replace", counting_replace)

    envs = [
        MessageEnvelope.create(
            source=channel_address("web"),
            target=MANAGER_ADDRESS,
            message_type=MessageType.USER_MESSAGE,
            payload={"text": f"msg-{i}"},
        )
        for i in range(10)
    ]
    journal.append_batch(envs)
    assert fsync_calls == 1
    assert not journal.has_pending_flush()

    # Metadata updates append delta lines instead of rewriting the whole file, and durably fsync each barrier.
    assert journal.claim_notice(envs[0], "started") is True
    assert journal.claim_notice(envs[0], "started") is False
    journal.checkpoint_answer(envs[0], {"card_index": 1, "next_part": 2})
    journal.checkpoint_answer(envs[0], {"card_index": 0, "next_part": 5})  # stale regression ignored
    assert envs[0].metadata["answer_delivery"] == {"card_index": 1, "next_part": 2}
    assert journal.mark_consumed(envs[1].message_id, "turn-99") is True
    assert journal.mark_consumed("missing-id", "turn-99") is False
    journal.save_reply_parts({envs[2].message_id: {"part-a"}}, {envs[2].message_id: {"part-b": "sending"}})
    assert replace_calls == 0
    # 1 (append_batch) + 1 (claim_notice) + 1 (checkpoint_answer) + 1 (mark_consumed) + 1 (save_reply_parts) = 5.
    assert fsync_calls == 5
    assert not journal.has_pending_flush()

    # Fresh journal folds all append-only deltas accurately.
    reloaded = MessageJournal(tmp_path / "delta-bus")
    by_id = {e.message_id: e for e in reloaded.undelivered()}
    assert by_id[envs[0].message_id].metadata["notice_claims"] == ["started"]
    assert by_id[envs[0].message_id].metadata["answer_delivery"] == {"card_index": 1, "next_part": 2}
    assert by_id[envs[1].message_id].metadata[CONSUMED_INTO] == "turn-99"
    assert by_id[envs[2].message_id].metadata["delivered_reply_parts"] == ["part-a"]
    assert by_id[envs[2].message_id].metadata["reply_part_stages"] == {"part-b": "sending"}

    # Compaction threshold + delta folding into clean envelope lines.
    journal._compact_min_lines = 5
    assert journal.maybe_needs_compaction() is True
    for env in envs[3:]:
        journal.mark_delivered(env.message_id)
    assert journal.needs_compaction() is True
    journal.compact()
    assert replace_calls == 1
    raw_lines = [json.loads(line) for line in journal._journal_path.read_text(encoding="utf-8").splitlines()]
    assert len(raw_lines) == 3
    assert all("_delta" not in row for row in raw_lines)
    assert raw_lines[0]["metadata"]["notice_claims"] == ["started"]
    journal.close_journal()
    journal.close_delivered()


# ---------------------------------------------------------------------------
# 6. Manager / WebChannel SSE Delta Coalescing
# ---------------------------------------------------------------------------


def test_web_channel_coalesces_deltas_and_flushes_on_barriers_and_thresholds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    redact_calls: list[str] = []
    real_redact = chat_attachments.redact

    def counting_redact(text: str, root: Path, *, paths: list[str] | None = None) -> str:
        redact_calls.append(text)
        return real_redact(text, root, paths=paths)

    monkeypatch.setattr(chat_attachments, "redact", counting_redact)

    async def run() -> None:
        adapter = WebChannelAdapter()
        adapter._bus = SimpleNamespace(runtime_root=tmp_path)  # type: ignore[assignment]
        cid = await adapter.begin_reply("sess-1", "msg-1", persist=False)

        # Send 20 small answer.delta tokens followed by a tool_start barrier.
        for i in range(20):
            env = MessageEnvelope.create(
                source=MANAGER_ADDRESS,
                target=channel_address("web"),
                message_type=MessageType.STATUS_UPDATE,
                payload={"delta": True, "text": f"{i},"},
                correlation_id=cid,
            )
            assert (await adapter.deliver(env)).success

        # Still buffered (< 256 chars and < 30ms); redact has not run per token.
        assert adapter._sse_queues[cid].empty()
        assert redact_calls == []

        # Tool start barrier flushes coalesced delta FIRST, then enqueues tool.start.
        barrier = MessageEnvelope.create(
            source=MANAGER_ADDRESS,
            target=channel_address("web"),
            message_type=MessageType.STATUS_UPDATE,
            payload={"tool_start": {"tool_use_id": "t1", "name": "Read", "label": "Reading"}},
            correlation_id=cid,
        )
        assert (await adapter.deliver(barrier)).success
        first = adapter._sse_queues[cid].get_nowait()
        second = adapter._sse_queues[cid].get_nowait()
        expected_text = "".join(f"{i}," for i in range(20))
        assert first == {"kind": "answer.delta", "payload": {"text": expected_text}}
        assert second["kind"] == "agent.tool.start"
        assert redact_calls == [expected_text]

        # 256-char threshold flushes immediately without waiting 30ms.
        big = MessageEnvelope.create(
            source=MANAGER_ADDRESS,
            target=channel_address("web"),
            message_type=MessageType.STATUS_UPDATE,
            payload={"delta": True, "text": "x" * 260},
            correlation_id=cid,
        )
        assert (await adapter.deliver(big)).success
        flushed = adapter._sse_queues[cid].get_nowait()
        assert flushed == {"kind": "answer.delta", "payload": {"text": "x" * 260}}

        # Thinking delta flushes after 30ms timer even without a barrier.
        think = MessageEnvelope.create(
            source=MANAGER_ADDRESS,
            target=channel_address("web"),
            message_type=MessageType.STATUS_UPDATE,
            payload={"thinking_delta": "pondering..."},
            correlation_id=cid,
        )
        assert (await adapter.deliver(think)).success
        assert adapter._sse_queues[cid].empty()
        await asyncio.sleep(0.06)
        think_ev = adapter._sse_queues[cid].get_nowait()
        assert think_ev == {"kind": "answer.thinking", "payload": {"delta": "pondering..."}}
        await adapter.stop()

    asyncio.run(run())


def test_operator_chat_streams_coalescer_preserves_generator_across_window_timeout() -> None:
    async def producer():
        yield {"kind": "answer.delta", "payload": {"text": "hel"}}
        yield {"kind": "answer.delta", "payload": {"text": "lo"}}
        await asyncio.sleep(0.05)  # forces 30ms flush without cancelling producer!
        yield {"kind": "answer.delta", "payload": {"text": " world"}}
        yield {"kind": "answer.final", "payload": {"text": "hello world", "response": {"message": "hello world"}, "outcome": "answered"}}

    async def run() -> list[dict[str, Any]]:
        out = []
        async for ev in operator_chat_streams._coalesce_reply_events(producer(), window=0.02, max_chars=256):
            out.append(ev)
        return out

    events = asyncio.run(run())
    assert events == [
        {"kind": "answer.delta", "payload": {"text": "hello"}},
        {"kind": "answer.delta", "payload": {"text": " world"}},
        {"kind": "answer.final", "payload": {"text": "hello world", "response": {"message": "hello world"}, "outcome": "answered"}},
    ]


# ---------------------------------------------------------------------------
# 7. Startup Migration Single-Query Fast-Path
# ---------------------------------------------------------------------------


def test_migration_conn_serves_schema_migrations_checks_from_single_query(monkeypatch: pytest.MonkeyPatch) -> None:
    applied_names = {m.name for m in db_connection._MIGRATIONS} | {"post_bridge_baseline"}

    class FakeConn:
        def __init__(self) -> None:
            self.fetch_queries: list[str] = []
            self.fetchval_queries: list[str] = []
            self.execute_queries: list[str] = []

        async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
            self.fetch_queries.append(query)
            if "FROM schema_migrations" in query:
                return [{"name": n} for n in applied_names]
            return []

        async def fetchval(self, query: str, *args: Any) -> Any:
            self.fetchval_queries.append(query)
            if "schema_migrations" in query:
                raise AssertionError(f"per-migration schema_migrations query leaked to DB: {query}")
            return True

        async def execute(self, query: str, *args: Any) -> str:
            self.execute_queries.append(query)
            return "OK"

        def transaction(self) -> Any:
            class _Tx:
                async def __aenter__(self) -> None:
                    return None

                async def __aexit__(self, *a: Any) -> None:
                    return None

            return _Tx()

    async def run() -> None:
        conn = FakeConn()
        applied = await db_connection._load_applied_migrations(conn)  # type: ignore[arg-type]
        cached = db_connection._MigrationConn(conn, applied)  # type: ignore[arg-type]

        # Probe every single migration that checks schema_migrations: 0 per-migration DB queries!
        for name in applied_names:
            assert await cached.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", name) is True
            assert await cached.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name=$1)", name) is True
        assert await cached.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", "not_applied") is False
        assert conn.fetch_queries == ["SELECT name FROM schema_migrations"]
        assert conn.fetchval_queries == []

        # INSERT and DELETE keep the in-memory set synchronized without extra SELECTs.
        await cached.execute("INSERT INTO schema_migrations (name) VALUES ($1) ON CONFLICT DO NOTHING", "newly_applied")
        assert await cached.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", "newly_applied") is True
        await cached.execute("DELETE FROM schema_migrations WHERE name = $1", "newly_applied")
        assert await cached.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", "newly_applied") is False
        assert len(conn.fetch_queries) == 1

        # Verify schema_change_pending runs exactly ONE SELECT name FROM schema_migrations.
        conn2 = FakeConn()
        monkeypatch.setattr(db_connection, "_classify_schema", AsyncMock(return_value="current"))
        m1 = SimpleNamespace(
            name="m1",
            pending=AsyncMock(side_effect=lambda c: c.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", "m1")),
        )
        m2 = SimpleNamespace(
            name="m2",
            pending=AsyncMock(side_effect=lambda c: c.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", "m2")),
        )
        # Wrap so pending() returns False when already applied (like real migrations).
        async def _p(c: Any, n: str) -> bool:
            return not await c.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = $1)", n)

        applied_names.update({"m1", "m2"})
        monkeypatch.setattr(
            db_connection,
            "_PENDING_MIGRATIONS",
            (
                SimpleNamespace(name="m1", pending=lambda c: _p(c, "m1")),
                SimpleNamespace(name="m2", pending=lambda c: _p(c, "m2")),
            ),
        )
        assert await db_connection.schema_change_pending(conn2) is False  # type: ignore[arg-type]
        assert conn2.fetch_queries == ["SELECT name FROM schema_migrations"]
        assert conn2.fetchval_queries == []

    asyncio.run(run())


def test_http_keep_alive_exception_after_headers_does_not_inject_500_frame(tmp_path: Path) -> None:
    async def run() -> None:
        server = AgentHTTPServer(
            port=0,
            operator_token=TOKEN,
            runtime_root=tmp_path,
            static_dir=tmp_path,
            web_adapter=SimpleNamespace(),
            task_router=SimpleNamespace(),
            supervisor=SimpleNamespace(),
        )

        async def exploding_v1(method, path, query, headers, body, req_writer, principal):
            req_writer.write(http_server._json_response(http_server.HTTP_200, {"ok": True}))
            await req_writer.drain()
            raise RuntimeError("boom after response headers sent")

        server._handle_v1 = exploding_v1  # type: ignore[method-assign]
        await server.start()
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", server._port)
            try:
                writer.write(
                    (
                        f"GET /api/v1/whoami HTTP/1.1\r\n"
                        f"Host: 127.0.0.1:{server._port}\r\n"
                        f"Authorization: Bearer {TOKEN}\r\n\r\n"
                    ).encode("utf-8")
                )
                await writer.drain()
                raw = await asyncio.wait_for(reader.read(), timeout=5.0)
                assert raw.startswith(b"HTTP/1.1 200 OK\r\n")
                assert b"HTTP/1.1 500" not in raw
                assert b"internal server error" not in raw
            finally:
                writer.close()
                await writer.wait_closed()
        finally:
            await server.stop()

    asyncio.run(run())


def test_bus_leader_cancelled_mid_commit_resolves_all_queued_followers_without_deadlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    async def run() -> None:
        bus = MessageBus(tmp_path / "cancel-leader-bus")
        await bus.start()
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()
        real_fsync = os.fsync
        first_blocked = False

        def block_first_fsync(fd: int) -> None:
            nonlocal first_blocked
            if not first_blocked:
                first_blocked = True
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(5), "test did not release leader fsync"
            real_fsync(fd)

        leader_env = MessageEnvelope.create(
            source=channel_address("web"),
            target=MANAGER_ADDRESS,
            message_type=MessageType.USER_MESSAGE,
            payload={"text": "leader"},
        )
        follower_envs = [
            MessageEnvelope.create(
                source=channel_address("web"),
                target=MANAGER_ADDRESS,
                message_type=MessageType.USER_MESSAGE,
                payload={"text": f"follower-{i}"},
            )
            for i in range(5)
        ]
        handoff_env = MessageEnvelope.create(
            source=channel_address("web"),
            target=MANAGER_ADDRESS,
            message_type=MessageType.USER_MESSAGE,
            payload={"text": "handoff-follower"},
        )
        try:
            with monkeypatch.context() as patch:
                patch.setattr(os, "fsync", block_first_fsync)
                leader_task = asyncio.create_task(bus.publish(leader_env))
                await asyncio.wait_for(entered.wait(), timeout=2.0)

                follower_tasks = [asyncio.create_task(bus.publish(env)) for env in follower_envs]
                await asyncio.sleep(0)
                assert len(bus._pending_publishes) == 5

                # Cancel the leader while its fsync is in flight and 5 followers are queued.
                leader_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await leader_task

                # Leader handoff MUST keep _publish_leader_active=True until drainer finishes.
                assert bus._publish_leader_active is True
                handoff_task = asyncio.create_task(bus.publish(handoff_env))
                await asyncio.sleep(0)

                release.set()
                await asyncio.wait_for(asyncio.gather(*follower_tasks, handoff_task), timeout=5.0)

            expected_ids = [env.message_id for env in (*follower_envs, handoff_env)]
            delivered_ids = [bus.get_queue("manager").get_nowait().message_id for _ in expected_ids]
            assert delivered_ids == expected_ids
            assert bus.get_queue("manager").empty()
            assert bus._publish_leader_active is False
        finally:
            release.set()
            await bus.shutdown()

    asyncio.run(run())
