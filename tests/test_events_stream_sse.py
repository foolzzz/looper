"""Tests for unified global SSE bus (GET /api/v1/events/stream), Broadcaster.publish_topic,
LiveWorkerPool 30ms delta coalescing & evolving-responsibility resume, and RoomService SSE publishing."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from looper.agents import config_revision, live_workers as live_workers_mod
from looper.agents.broadcast import Broadcaster
from looper.agents.channels.web import WebChannelAdapter
from looper.agents.http_server import AgentHTTPServer, _v1_bumps_config_revision, _v1_change_topics
from looper.agents.live_workers import (
    DELTA_COALESCE_MAX_CHARS,
    LiveWorkerPool,
    _assignment_update_prefix,
    compute_prompt_signature,
)
from looper.agents.room import RoomService
import pytest


async def _open_sse(host: str, port: int, path: str, headers: dict[str, str] | None = None):
    reader, writer = await asyncio.open_connection(host, port)
    req_headers = {"Host": f"{host}:{port}", **(headers or {})}
    raw_req = f"GET {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in req_headers.items()) + "\r\n"
    writer.write(raw_req.encode("utf-8"))
    await writer.drain()
    status_line = (await asyncio.wait_for(reader.readline(), timeout=3.0)).decode("utf-8").strip()
    resp_headers: dict[str, str] = {}
    while True:
        line = await asyncio.wait_for(reader.readline(), timeout=3.0)
        if line in (b"\r\n", b"\n", b""):
            break
        key, _, val = line.decode("utf-8").partition(":")
        resp_headers[key.strip().lower()] = val.strip()
    return status_line, resp_headers, reader, writer


async def _read_sse_frame(reader: asyncio.StreamReader, *, timeout: float = 3.0) -> dict[str, Any]:
    frame: dict[str, Any] = {"id": None, "event": None, "data": None, "comment": None}
    while True:
        raw = await asyncio.wait_for(reader.readline(), timeout=timeout)
        if not raw:
            raise EOFError("SSE stream closed")
        line = raw.decode("utf-8").rstrip("\r\n")
        if line == "":
            if any(frame[k] is not None for k in ("id", "event", "data", "comment")):
                return frame
            continue
        if line.startswith(":"):
            frame["comment"] = line[1:].strip()
            continue
        field, _, value = line.partition(":")
        value = value.lstrip(" ")
        if field == "id":
            frame["id"] = value
        elif field == "event":
            frame["event"] = value
        elif field == "data":
            frame["data"] = json.loads(value)


def test_broadcaster_publish_topic_no_duplicate_on_wildcard() -> None:
    async def _run() -> None:
        bc = Broadcaster(ring_size=10, epoch="ep001")
        sub = bc.subscribe_events("*")
        eid1 = bc.publish_topic("task.changed", {"task_id": "t1"})
        eid2 = bc.publish_topic("room.message", {"task_id": "t1", "body": "hi"}, task_id="t1")
        assert eid1 == "ep001:1"
        assert eid2 == "ep001:2"
        # Exactly 2 items delivered to wildcard subscriber (never doubled for task_id="*")
        items = [sub.get_nowait(), sub.get_nowait()]
        assert sub.empty()
        assert items[0][0] == "ep001:1" and items[0][2]["type"] == "task.changed"
        assert items[1][0] == "ep001:2" and items[1][2]["type"] == "room.message"

        # Replay works cleanly
        missed, resync = bc.replay_since("ep001:1")
        assert resync is False
        assert len(missed) == 1 and missed[0][0] == "ep001:2"
        # Wrong epoch triggers resync_required
        missed_bad, resync_bad = bc.replay_since("other:1")
        assert resync_bad is True and missed_bad == []
        bc.unsubscribe_events(sub)

    asyncio.run(_run())


def test_events_stream_sse_auth_topics_replay_resync_heartbeat_and_cleanup() -> None:
    async def _run() -> None:
        bc = Broadcaster(ring_size=20, epoch="srv42")
        server = AgentHTTPServer(
            host="127.0.0.1",
            port=0,
            web_adapter=WebChannelAdapter(),
            task_router=SimpleNamespace(),
            supervisor=SimpleNamespace(agents=[]),
            broadcaster=bc,
            operator_token="op-secret-token-12345678901234567890123456",
        )
        server._events_stream_heartbeat = 0.08
        await server.start()
        assert server._server is not None
        port = server._server.sockets[0].getsockname()[1]
        auth = {"Authorization": "Bearer op-secret-token-12345678901234567890123456"}
        try:
            # 1) Unauthorized returns 401
            status, _, _, w0 = await _open_sse("127.0.0.1", port, "/api/v1/events/stream")
            assert "401" in status
            w0.close()
            await w0.wait_closed()

            # Seed 2 events before connecting
            e1 = bc.publish_topic("task.changed", {"task_id": "t-1"})
            e2 = bc.publish_topic("room.message", {"task_id": "t-1", "body": "hello"}, task_id="t-1")
            assert e1 == "srv42:1" and e2 == "srv42:2"

            # 2) Topic filter + replay via ?last_event_id + live stream + heartbeat + disconnect cleanup
            status, headers, r1, w1 = await _open_sse(
                "127.0.0.1",
                port,
                f"/api/v1/events/stream?topics=room.message,live_worker.delta&last_event_id={e1}",
                headers=auth,
            )
            assert status == "HTTP/1.1 200 OK"
            assert headers["content-type"] == "text/event-stream"
            assert headers["cache-control"] == "no-store"
            assert headers["x-accel-buffering"] == "no"

            connected = await _read_sse_frame(r1)
            assert connected["event"] == "connected"
            assert connected["id"] is None
            assert connected["data"] == {"server_epoch": "srv42", "seq": 2, "current_event_id": "srv42:2"}

            replayed = await _read_sse_frame(r1)
            assert replayed["event"] == "room.message"
            assert replayed["id"] == "srv42:2"
            assert replayed["data"]["body"] == "hello"

            # Publish one filtered-out event and one matching event
            bc.publish_topic("gate.changed", {"gate_id": "g1"})
            bc.publish_topic("live_worker.delta", {"dispatch_id": "d1", "kind": "assistant", "text": "chunk"}, task_id="t-1")
            live_ev = await _read_sse_frame(r1)
            assert live_ev["event"] == "live_worker.delta"
            assert live_ev["data"]["text"] == "chunk"

            # Idle heartbeat comment `: ping`
            ping = await _read_sse_frame(r1)
            assert ping["comment"] == "ping"

            # Disconnect cleans up subscriber from broadcaster
            w1.close()
            await w1.wait_closed()
            for _ in range(30):
                if not bc._id_subs.get("*"):
                    break
                await asyncio.sleep(0.02)
            assert not bc._id_subs.get("*")

            # 3) Stale / unknown epoch Last-Event-ID header emits resync_required
            status, _, r2, w2 = await _open_sse(
                "127.0.0.1",
                port,
                "/api/v1/events/stream",
                headers={**auth, "Last-Event-ID": "old-epoch:99"},
            )
            assert status == "HTTP/1.1 200 OK"
            connected2 = await _read_sse_frame(r2)
            assert connected2["event"] == "connected"
            resync = await _read_sse_frame(r2)
            assert resync["event"] == "resync_required"
            assert resync["data"]["reason"] == "epoch_mismatch"
            assert resync["data"]["server_epoch"] == "srv42"
            assert resync["data"]["current_event_id"].startswith("srv42:")
            w2.close()
            await w2.wait_closed()
        finally:
            await server.stop()

    asyncio.run(_run())


def test_v1_change_topics_and_config_revision_mapping() -> None:
    assert "task.changed" in _v1_change_topics("/api/v1/ops/tasks/create", "tasks.create")
    assert "gate.changed" in _v1_change_topics("/api/v1/ops/gates/reply", "gates.reply")
    assert "attention.changed" in _v1_change_topics("/api/v1/attention/ack", "attention.ack")
    assert "schedule.changed" in _v1_change_topics("/api/v1/schedules/update", "schedules.update")
    assert "memory.changed" in _v1_change_topics("/api/v1/memory/confirm", "memory.confirm")
    assert "intent.changed" in _v1_change_topics("/api/v1/intents/build", "intents.build")
    assert "ledger.changed" in _v1_change_topics("/api/v1/ledger/confirm", "ledger.confirm")
    assert "project.changed" in _v1_change_topics("/api/v1/projects/update", "projects.update")
    assert "desktop_approval.changed" in _v1_change_topics("/api/v1/desktop_approvals/decide", "desktop_approvals.decide")
    assert "system.changed" in _v1_change_topics("/api/v1/drain/start", "drain.start")

    assert _v1_bumps_config_revision("/api/v1/profiles/update", "profiles.update") is True
    assert _v1_bumps_config_revision("/api/v1/outbound_review/update", "outbound_review.update") is True
    assert _v1_bumps_config_revision("/api/v1/catalog/install", "catalog.install") is True
    assert _v1_bumps_config_revision("/api/v1/roles/update", "roles.update") is True
    assert _v1_bumps_config_revision("/api/v1/agent_settings/update_role", "agent_settings.update_role") is True
    assert _v1_bumps_config_revision("/api/v1/installs/create", "installs.create") is True
    assert _v1_bumps_config_revision("/api/v1/knowledge_vault/update", "knowledge_vault.update") is True
    assert _v1_bumps_config_revision("/api/v1/provider_accounts/update", "provider_accounts.update") is True
    assert _v1_bumps_config_revision("/api/v1/llmrec_settings/update", "llmrec_settings.update") is True
    assert _v1_bumps_config_revision("/api/v1/session_routing/update", "session_routing.update") is True
    assert _v1_bumps_config_revision("/api/v1/mid_turn_input/update", "mid_turn_input.update") is True
    assert _v1_bumps_config_revision("/api/v1/operator_chat/send", "operator_chat.send") is False
    assert _v1_bumps_config_revision("/api/v1/ops/tasks/list", "tasks.list") is False
    assert _v1_bumps_config_revision("/api/v1/live_workers/steer", "live_workers.steer") is False
    assert _v1_bumps_config_revision("/api/v1/ops/gates/reply", "gates.reply") is False

    # AgentHTTPServer._on_v1_mutation publishes topic and bumps config_revision
    bc = Broadcaster(epoch="mut1")
    server = AgentHTTPServer(
        host="127.0.0.1",
        port=0,
        web_adapter=WebChannelAdapter(),
        task_router=SimpleNamespace(),
        supervisor=SimpleNamespace(agents=[]),
        broadcaster=bc,
    )
    sub = bc.subscribe_events("*")
    before = config_revision.current()
    fake_op = SimpleNamespace(operation_id="profiles.update", risk="write")
    server._on_v1_mutation("/api/v1/profiles/update", fake_op, {"status": "ok", "result": {}})
    assert config_revision.current() == before + 1
    eid, tid, ev = sub.get_nowait()
    assert eid == "mut1:1" and tid == "*" and ev["type"] == "system.changed"
    bc.unsubscribe_events(sub)


def test_live_worker_delta_coalescer_and_evolving_responsibilities(tmp_path: Path) -> None:
    # 1) Narrow prompt signature: ignores role_charter and owned_paths
    sig_a = compute_prompt_signature(
        role_kind="work",
        role_key="backend",
        role_charter="Implement auth v1",
        owned_paths=["looper/auth"],
        worktree_mode="shared",
        mcp_tool_names=("looper_room_post", "looper_worker_done"),
    )
    sig_b = compute_prompt_signature(
        role_kind="work",
        role_key="backend",
        role_charter="Also own billing and webhook verification v2",
        owned_paths=["looper/auth", "looper/billing"],
        worktree_mode="shared",
        mcp_tool_names=("looper_worker_done", "looper_room_post"),
    )
    sig_diff_role = compute_prompt_signature(
        role_kind="review",
        role_key="reviewer",
        role_charter="Review diffs",
        owned_paths=(),
        worktree_mode="shared",
        mcp_tool_names=("looper_worker_done", "looper_room_post"),
    )
    assert sig_a == sig_b
    assert sig_a != sig_diff_role

    # 2) <assignment_update> prefix generated only when charter or owned_paths change
    assert _assignment_update_prefix(
        prev_charter="v1", new_charter="v1", prev_paths=["a/b"], new_paths=["a/b"]
    ) == ""
    delta = _assignment_update_prefix(
        prev_charter="v1", new_charter="v2", prev_paths=["a/b"], new_paths=["a/b", "c/d"]
    )
    assert delta.startswith("<assignment_update>") and delta.endswith("</assignment_update>")
    assert "v2" in delta and "c/d" in delta

    # 3) 30ms token micro-batch coalescer + 256-char threshold + immediate barrier flush
    async def _run() -> None:
        bc = Broadcaster(epoch="lw1")
        sub = bc.subscribe_events("*")
        pool = LiveWorkerPool(runtime_root=tmp_path, broadcaster=bc)

        # Rapid small chunks coalesce into a single event after 30ms
        pool._publish_delta(task_id="t1", dispatch_id="d1", seat_key="w@1", kind="assistant", text="Hel")
        pool._publish_delta(task_id="t1", dispatch_id="d1", seat_key="w@1", kind="assistant", text="lo ")
        pool._publish_delta(task_id="t1", dispatch_id="d1", seat_key="w@1", kind="assistant", text="world")
        assert sub.empty()
        await asyncio.sleep(0.05)
        _, _, ev1 = sub.get_nowait()
        assert sub.empty()
        assert ev1["type"] == "live_worker.delta"
        assert ev1["kind"] == "assistant"
        assert ev1["text"] == "Hello world"

        # >= 256 chars flushes immediately without waiting 30ms
        big = "x" * DELTA_COALESCE_MAX_CHARS
        pool._publish_delta(task_id="t1", dispatch_id="d1", seat_key="w@1", kind="thinking", text=big)
        _, _, ev2 = sub.get_nowait()
        assert ev2["kind"] == "thinking" and ev2["text"] == big

        # Non-coalesced barrier (tool_start) flushes pending assistant buffer first, preserving order
        pool._publish_delta(task_id="t1", dispatch_id="d1", seat_key="w@1", kind="assistant", text="Before tool")
        pool._publish_delta(task_id="t1", dispatch_id="d1", seat_key="w@1", kind="tool_start", text="Bash")
        _, _, ev3 = sub.get_nowait()
        _, _, ev4 = sub.get_nowait()
        assert ev3["kind"] == "assistant" and ev3["text"] == "Before tool"
        assert ev4["kind"] == "tool_start" and ev4["text"] == "Bash"

        # live_worker.state publication
        pool._publish_state(
            task_id="t1", dispatch_id="d1", seat_key="w@1", state="idle", review_enabled=True, review_verdict="approved"
        )
        _, _, st_ev = sub.get_nowait()
        assert st_ev["type"] == "live_worker.state"
        assert st_ev["state"] == "idle"
        assert st_ev["review_enabled"] is True
        assert st_ev["review_verdict"] == "approved"

        await pool.stop_all()
        bc.unsubscribe_events(sub)

    asyncio.run(_run())


def test_room_service_publishes_room_message_to_broadcaster() -> None:
    bc = Broadcaster(epoch="rm1")
    sub = bc.subscribe_events("*")
    room = RoomService(bus=None, worker_pool=None, broadcaster=bc)
    room._publish_room_message(
        "task-7",
        {
            "id": 42,
            "sender_seat": "backend@s1",
            "kind": "interface",
            "body": "API ready at /api/v1/events/stream",
            "created_at": datetime(2026, 12, 18, 9, 0, 0, tzinfo=timezone.utc),
        },
    )
    eid, tid, ev = sub.get_nowait()
    assert eid == "rm1:1" and tid == "task-7"
    assert ev == {
        "type": "room.message",
        "task_id": "task-7",
        "message_id": 42,
        "sender": "backend@s1",
        "kind": "interface",
        "body": "API ready at /api/v1/events/stream",
        "ts": "2026-12-18T09:00:00+00:00",
    }
    bc.unsubscribe_events(sub)


def test_live_worker_start_or_reuse_seat_preserves_session_with_assignment_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both Case 1 (live handle reuse) and Case 2 (released seat resume via provider_session_id)
    keep frozen system prompt & provider_session_id intact, prepend <assignment_update> to User Prompt,
    persist updated role_charter/owned_paths, and emit live_worker.state."""
    stored_rows: dict[str, dict[str, Any]] = {}
    received_prompts: list[str] = []
    built_specs: list[Any] = []

    class _FakeSession:
        runtime_type = "claude-code"
        transport_mode = "stdio"
        can_steer = False

        def __init__(self, spec: Any) -> None:
            self.spec = spec
            self.session_id = spec.resume_session_id or "prov-sid-frozen-1"

        async def run_turn(self, prompt: str, on_event: Any, **_kw: Any) -> Any:
            received_prompts.append(prompt)
            await on_event({"type": "thinking_delta", "delta": "working..."})
            return live_workers_mod.LiveTurnResult(
                outcome="done",
                summary="ok",
                session_id=self.session_id,
                cached_input_tokens=8,
                total_input_tokens=10,
            )

        async def stop(self, **_kw: Any) -> None:
            return None

    async def _fake_upsert(row: dict[str, Any]) -> dict[str, Any]:
        merged = {**stored_rows.get(row["id"], {}), **row}
        stored_rows[row["id"]] = merged
        return dict(merged)

    async def _fake_update(dispatch_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        merged = {**stored_rows.get(dispatch_id, {"id": dispatch_id}), **fields}
        stored_rows[dispatch_id] = merged
        return dict(merged)

    async def _fake_get(dispatch_id: str) -> dict[str, Any] | None:
        row = stored_rows.get(dispatch_id)
        return dict(row) if row is not None else None

    async def _fake_ttl() -> int:
        return 300

    monkeypatch.setattr(live_workers_mod.db_live_workers, "upsert_dispatch", _fake_upsert)
    monkeypatch.setattr(live_workers_mod.db_live_workers, "update_dispatch", _fake_update)
    monkeypatch.setattr(live_workers_mod.db_live_workers, "get_dispatch", _fake_get)
    monkeypatch.setattr(live_workers_mod, "default_idle_ttl_seconds", _fake_ttl)

    def _factory(spec: Any) -> _FakeSession:
        built_specs.append(spec)
        return _FakeSession(spec)

    async def _run() -> None:
        bc = Broadcaster(epoch="evo1")
        sub = bc.subscribe_events("*")
        pool = LiveWorkerPool(runtime_root=tmp_path, session_factory=_factory, broadcaster=bc)
        monkeypatch.setattr(pool, "_dispatch_async_review_if_configured", lambda *_a, **_kw: asyncio.sleep(0))

        task = {"id": "task-evo1", "project_id": "proj-1", "work_dir": str(tmp_path)}
        base_item = {
            "seat_key": "backend@main",
            "role_kind": "work",
            "role_key": "backend",
            "role_charter": "Implement auth v1",
            "title": "Backend",
            "spec": "Task 1: build auth",
            "profile_id": None,
            "worktree_mode": "shared",
            "work_dir": str(tmp_path),
            "owned_paths": ["looper/auth"],
            "keep_open": True,
            "reuse_existing": True,
            "fresh_session": False,
            "review_mode": "off",
        }
        # Initial start
        row1, reused1 = await pool._start_or_reuse_seat(
            task=task, manager_id="manager", coordinator_session_key="task:task-evo1", item=base_item, existing=None
        )
        assert reused1 is False
        handle = pool._handles[row1["id"]]
        assert handle.turn_task is not None
        await handle.turn_task
        frozen_prompt_file = built_specs[0].prompt_file
        frozen_prompt_before = frozen_prompt_file.read_text(encoding="utf-8")
        assert received_prompts[-1] == "Task 1: build auth"
        assert stored_rows[row1["id"]]["provider_session_id"] == "prov-sid-frozen-1"

        # Case 1: Live handle reuse with evolved role_charter & owned_paths -> 0 rebuilds, <assignment_update> prepended!
        evolved_item_1 = {
            **base_item,
            "role_charter": "Own auth + billing v2",
            "owned_paths": ["looper/auth", "looper/billing"],
            "spec": "Task 2: add billing webhook",
        }
        row2, reused2 = await pool._start_or_reuse_seat(
            task=task,
            manager_id="manager",
            coordinator_session_key="task:task-evo1",
            item=evolved_item_1,
            existing=stored_rows[row1["id"]],
        )
        assert reused2 is True
        assert len(built_specs) == 1  # No new session built!
        assert handle.turn_task is not None
        await handle.turn_task
        assert "<assignment_update>" in received_prompts[-1]
        assert "Own auth + billing v2" in received_prompts[-1]
        assert "looper/billing" in received_prompts[-1]
        assert received_prompts[-1].endswith("Task 2: add billing webhook")
        assert stored_rows[row1["id"]]["role_charter"] == "Own auth + billing v2"
        assert stored_rows[row1["id"]]["owned_paths"] == ["looper/auth", "looper/billing"]

        # Release handle, then Case 2: Resume via provider_session_id with further evolved charter/paths!
        await pool._release_handle(row1["id"], persist=True)
        assert row1["id"] not in pool._handles
        evolved_item_2 = {
            **evolved_item_1,
            "role_charter": "Own auth + billing + refunds v3",
            "owned_paths": ["looper/auth", "looper/billing", "looper/refunds"],
            "spec": "Task 3: handle refunds",
        }
        row3, reused3 = await pool._start_or_reuse_seat(
            task=task,
            manager_id="manager",
            coordinator_session_key="task:task-evo1",
            item=evolved_item_2,
            existing=stored_rows[row1["id"]],
        )
        assert reused3 is True
        assert len(built_specs) == 2
        assert built_specs[1].resume_session_id == "prov-sid-frozen-1"
        assert frozen_prompt_file.read_text(encoding="utf-8") == frozen_prompt_before  # Frozen System Prompt intact!
        handle3 = pool._handles[row3["id"]]
        assert handle3.turn_task is not None
        await handle3.turn_task
        assert "<assignment_update>" in received_prompts[-1]
        assert "Own auth + billing + refunds v3" in received_prompts[-1]
        assert "looper/refunds" in received_prompts[-1]
        assert received_prompts[-1].endswith("Task 3: handle refunds")
        assert stored_rows[row1["id"]]["role_charter"] == "Own auth + billing + refunds v3"
        assert stored_rows[row1["id"]]["owned_paths"] == ["looper/auth", "looper/billing", "looper/refunds"]

        # Verify live_worker.state events were published to broadcaster
        emitted_types = []
        while not sub.empty():
            _, _, ev = sub.get_nowait()
            emitted_types.append(ev.get("type"))
        assert "live_worker.state" in emitted_types

        await pool.stop_all()
        bc.unsubscribe_events(sub)

    asyncio.run(_run())


def test_live_worker_stream_event_tool_call_start_user_tool_result_dedup_and_steer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify _on_event handles:
    - stream_event.tool_call_start -> immediate tool_start (deduped against assistant tool_use)
    - user message tool_result blocks -> tool_end (no bogus empty assistant event)
    - streamed thinking/text not duplicated by final assistant block, and reset across multi-tool turns
    - steer events skipped without bogus empty assistant event or double steer delta"""
    stored_rows: dict[str, dict[str, Any]] = {}

    class _StreamSession:
        runtime_type = "claude-code"
        transport_mode = "stdio"
        can_steer = False
        session_id = "sid-stream"

        async def run_turn(self, _prompt: str, on_event: Any, **_kw: Any) -> Any:
            # Round 1: streamed thinking + stream_event.tool_call_start + repeated assistant block
            await on_event({
                "type": "stream_event",
                "event": {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "Thinking R1"}},
            })
            await on_event({
                "type": "stream_event",
                "event": {"type": "tool_call_start", "tool_use_id": "tu-1", "name": "Bash", "label": "Running tests"},
            })
            await on_event({
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "thinking", "thinking": "Thinking R1"},
                        {"type": "tool_use", "id": "tu-1", "name": "Bash", "input": {}},
                    ]
                },
            })
            # Tool result wrapped inside Anthropic user message
            await on_event({
                "type": "user",
                "message": {
                    "content": [
                        {"type": "tool_result", "tool_use_id": "tu-1", "name": "Bash", "content": "passed", "is_error": False}
                    ]
                },
            })
            # Steer marker emitted by runtime adapter -> must be a no-op
            await on_event({"type": "steer", "text": "hurry up"})
            # Round 2 (non-streamed assistant block after multi-tool reset): must emit thinking & text once
            await on_event({
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "thinking", "thinking": "Thinking R2"},
                        {"type": "text", "text": "All green!"},
                    ]
                },
            })
            return live_workers_mod.LiveTurnResult(outcome="done", summary="All green!", session_id="sid-stream")

        async def stop(self, **_kw: Any) -> None:
            return None

    async def _fake_upsert(row: dict[str, Any]) -> dict[str, Any]:
        merged = {**stored_rows.get(row["id"], {}), **row}
        stored_rows[row["id"]] = merged
        return dict(merged)

    async def _fake_update(dispatch_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        merged = {**stored_rows.get(dispatch_id, {"id": dispatch_id}), **fields}
        stored_rows[dispatch_id] = merged
        return dict(merged)

    async def _fake_get(dispatch_id: str) -> dict[str, Any] | None:
        row = stored_rows.get(dispatch_id)
        return dict(row) if row is not None else None

    async def _fake_ttl() -> int:
        return 300

    monkeypatch.setattr(live_workers_mod.db_live_workers, "upsert_dispatch", _fake_upsert)
    monkeypatch.setattr(live_workers_mod.db_live_workers, "update_dispatch", _fake_update)
    monkeypatch.setattr(live_workers_mod.db_live_workers, "get_dispatch", _fake_get)
    monkeypatch.setattr(live_workers_mod, "default_idle_ttl_seconds", _fake_ttl)

    async def _run() -> None:
        bc = Broadcaster(epoch="evstream")
        sub = bc.subscribe_events("*")
        pool = LiveWorkerPool(runtime_root=tmp_path, session_factory=lambda _s: _StreamSession(), broadcaster=bc)
        monkeypatch.setattr(pool, "_dispatch_async_review_if_configured", lambda *_a, **_kw: asyncio.sleep(0))
        task = {"id": "task-stream", "project_id": "proj-1", "work_dir": str(tmp_path)}
        item = {
            "seat_key": "backend@stream",
            "role_kind": "work",
            "role_key": "backend",
            "role_charter": "Run tests",
            "title": "Backend",
            "spec": "Check tests",
            "profile_id": None,
            "worktree_mode": "shared",
            "work_dir": str(tmp_path),
            "owned_paths": [],
            "keep_open": True,
            "reuse_existing": True,
            "fresh_session": False,
            "review_mode": "off",
        }
        row, _ = await pool._start_or_reuse_seat(
            task=task, manager_id="manager", coordinator_session_key="task:task-stream", item=item, existing=None
        )
        handle = pool._handles[row["id"]]
        assert handle.turn_task is not None
        await handle.turn_task
        await asyncio.sleep(0.05)  # allow 30ms coalescer flush

        deltas = []
        while not sub.empty():
            _, _, ev = sub.get_nowait()
            if ev.get("type") == "live_worker.delta":
                deltas.append(ev)

        thinking = [d["text"] for d in deltas if d["kind"] == "thinking"]
        assert thinking == ["Thinking R1", "Thinking R2"]

        tool_starts = [d for d in deltas if d["kind"] == "tool_start"]
        assert len(tool_starts) == 1
        assert tool_starts[0]["text"] == "Running tests"
        assert tool_starts[0]["meta"]["tool_use_id"] == "tu-1"
        assert tool_starts[0]["meta"]["name"] == "Bash"

        tool_ends = [d for d in deltas if d["kind"] == "tool_end"]
        assert len(tool_ends) == 1
        assert tool_ends[0]["text"] == "passed"
        end_meta = tool_ends[0]["meta"]
        assert end_meta["tool_use_id"] == "tu-1"
        assert end_meta["tool_call_id"] == "tu-1"
        assert end_meta["name"] == "Bash"
        assert end_meta["tool_name"] == "Bash"
        assert end_meta["is_error"] is False
        assert end_meta["result_preview"] == "passed"
        assert isinstance(end_meta["elapsed_ms"], int) and end_meta["elapsed_ms"] >= 0

        assistants = [d["text"] for d in deltas if d["kind"] == "assistant"]
        assert assistants == ["All green!"]
        assert not any(d["kind"] == "steer" for d in deltas)
        # Handle log must not have empty assistant entries from user/steer events
        assert not any(e.get("kind") == "assistant" and not e.get("text") for e in handle.events)

        await pool.stop_all()
        bc.unsubscribe_events(sub)

    asyncio.run(_run())


def test_broadcaster_task_rings_lru_bounded() -> None:
    bc = Broadcaster(ring_size=2, max_task_rings=2, epoch="lru1")
    bc.publish("t1", {"n": 1})
    bc.publish("t1", {"n": 2})
    bc.publish("t1", {"n": 3})  # triggers _task_evicted_seq["t1"]
    bc.publish("t2", {"n": 1})
    # Touch t1 so t2 becomes LRU, then add t3 -> t2 evicted, t1 retained
    bc.publish("t1", {"n": 4})
    bc.publish("t3", {"n": 1})
    assert set(bc._task_rings.keys()) == {"t1", "t3"}
    assert "t2" not in bc._task_evicted_seq
    # Add t4 -> t1 evicted along with its _task_evicted_seq entry
    bc.publish("t4", {"n": 1})
    assert set(bc._task_rings.keys()) == {"t3", "t4"}
    assert "t1" not in bc._task_evicted_seq


def test_start_workers_reuses_seat_when_role_key_and_owned_paths_omitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Calling start_workers on an existing seat_key without repeating role_key / role_charter /
    owned_paths must inherit the seat's invariant role_key/role_kind/worktree_mode and reuse the
    live session (reused=True, identical prompt_signature, zero session rebuilds)."""
    stored_rows: dict[str, dict[str, Any]] = {}
    task_row = {"id": "task-reuse1", "project_id": "proj-1", "work_dir": str(tmp_path), "coordinator_mode": "employee", "coordinator_session_key": "task:web:task-reuse1", "review_enabled": False}
    built_sessions: list[Any] = []

    class _IdleSession:
        runtime_type = "claude-code"
        transport_mode = "stdio"
        can_steer = False
        session_id = "sid-reuse-1"

        async def run_turn(self, _prompt: str, _on_event: Any, **_kw: Any) -> Any:
            return live_workers_mod.LiveTurnResult(outcome="done", summary="ok", session_id="sid-reuse-1")

        async def stop(self, **_kw: Any) -> None:
            return None

    async def _fake_get_task(tid: str) -> dict[str, Any] | None:
        return dict(task_row) if tid == task_row["id"] else None

    async def _fake_list_dispatches(*, task_id: str | None = None, **_kw: Any) -> list[dict[str, Any]]:
        return [dict(r) for r in stored_rows.values() if task_id is None or r["task_id"] == task_id]

    async def _fake_upsert(row: dict[str, Any]) -> dict[str, Any]:
        merged = {**stored_rows.get(row["id"], {}), **row}
        stored_rows[row["id"]] = merged
        return dict(merged)

    async def _fake_update(dispatch_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        merged = {**stored_rows.get(dispatch_id, {"id": dispatch_id}), **fields}
        stored_rows[dispatch_id] = merged
        return dict(merged)

    async def _fake_get(dispatch_id: str) -> dict[str, Any] | None:
        row = stored_rows.get(dispatch_id)
        return dict(row) if row is not None else None

    async def _fake_false(*_a: Any, **_kw: Any) -> bool:
        return False

    async def _fake_ttl() -> int:
        return 300

    monkeypatch.setattr(live_workers_mod.db_tasks, "get_task", _fake_get_task)
    monkeypatch.setattr(live_workers_mod.db_live_workers, "list_dispatches", _fake_list_dispatches)
    monkeypatch.setattr(live_workers_mod.db_live_workers, "upsert_dispatch", _fake_upsert)
    monkeypatch.setattr(live_workers_mod.db_live_workers, "update_dispatch", _fake_update)
    monkeypatch.setattr(live_workers_mod.db_live_workers, "get_dispatch", _fake_get)
    monkeypatch.setattr(live_workers_mod, "global_review_enabled", _fake_false)
    monkeypatch.setattr(live_workers_mod, "default_idle_ttl_seconds", _fake_ttl)

    def _factory(_spec: Any) -> _IdleSession:
        s = _IdleSession()
        built_sessions.append(s)
        return s

    async def _run() -> None:
        pool = LiveWorkerPool(runtime_root=tmp_path, session_factory=_factory)
        monkeypatch.setattr(pool, "_dispatch_async_review_if_configured", lambda *_a, **_kw: asyncio.sleep(0))

        started = await pool.start_workers(
            task_id="task-reuse1",
            workers=[{"seat_key": "backend@w1", "role_key": "backend", "spec": "Build login", "owned_paths": ["looper/auth"]}],
        )
        w1 = started["workers"][0]
        assert w1["reused"] is False
        h1 = pool._handles[w1["dispatch_id"]]
        assert h1.turn_task is not None
        await h1.turn_task
        sig1 = stored_rows[w1["dispatch_id"]]["prompt_signature"]

        # Turn 2 omits role_key, role_charter, and owned_paths -> MUST reuse existing live handle!
        reused = await pool.start_workers(
            task_id="task-reuse1",
            workers=[{"seat_key": "backend@w1", "spec": "Add refresh token"}],
        )
        assert reused["workers"][0]["reused"] is True
        assert h1.turn_task is not None
        await h1.turn_task
        assert len(built_sessions) == 1
        assert stored_rows[w1["dispatch_id"]]["prompt_signature"] == sig1
        assert stored_rows[w1["dispatch_id"]]["role_key"] == "backend"
        assert stored_rows[w1["dispatch_id"]]["owned_paths"] == ["looper/auth"]
        await pool.stop_all()

    asyncio.run(_run())


def test_scheduler_emits_schedule_changed_on_command_finish(monkeypatch: pytest.MonkeyPatch) -> None:
    """Background schedule run transitions broadcast schedule.changed so SSE clients refresh without polling."""
    from contextlib import asynccontextmanager
    from looper.agents.command_runs import Finished
    from looper.agents import scheduler as scheduler_mod

    class _DummyBus:
        async def publish(self, _env: Any) -> None:
            return None

    bc = Broadcaster(epoch="sc1")
    sub = bc.subscribe_events("*")
    now = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)
    sched = scheduler_mod.Scheduler(bus=_DummyBus(), clock=lambda: now, broadcaster=bc)

    @asynccontextmanager
    async def _fake_tx():
        yield object()

    async def _fake_finish_command_run(_conn: Any, _run_id: str, **_kw: Any) -> bool:
        return True

    async def _fake_noop(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(scheduler_mod.db_connection, "transaction", _fake_tx)
    monkeypatch.setattr(scheduler_mod.db_schedules, "finish_command_run", _fake_finish_command_run)
    monkeypatch.setattr(sched._notifier, "run_ended", _fake_noop)
    monkeypatch.setattr(sched, "_start_queued", _fake_noop)

    async def _run() -> None:
        obs = Finished(
            status="succeeded",
            started_at=now,
            ended_at=now,
            exit_code=0,
            signal=None,
            error=None,
            log_bytes=7,
            log_truncated=False,
            tail="updated",
        )
        await sched._settle_command({"id": "run-1", "schedule_id": "sched-1"}, obs, now)
        eid, tid, ev = sub.get_nowait()
        assert eid == "sc1:1" and tid == "*"
        assert ev == {
            "type": "schedule.changed",
            "operation": "schedule_run.finished",
            "ts": "2026-12-18T12:00:00+00:00",
            "schedule_id": "sched-1",
            "run_id": "run-1",
            "status": "succeeded",
        }
        # Drain spawned notifier task cleanly.
        if sched._background:
            await asyncio.gather(*list(sched._background))
        bc.unsubscribe_events(sub)

    asyncio.run(_run())


def test_v1_read_only_risk_none_operations_do_not_emit_sse_or_bump_config_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Read-only v1 endpoints with Operation.risk=None (e.g. attention.settings_get, cost_guard.get)
    must never trigger _on_v1_mutation SSE feedback loops or config_revision bumps."""
    from looper.agents import api_v1

    bc = Broadcaster(ring_size=16, epoch="ro1")
    sub = bc.subscribe_events("*")
    server = AgentHTTPServer(
        host="127.0.0.1",
        port=0,
        web_adapter=WebChannelAdapter(),
        task_router=SimpleNamespace(),
        supervisor=SimpleNamespace(agents=[]),
        broadcaster=bc,
    )
    rev_before = config_revision.current()

    # Read-only endpoints with risk=None (real registered Operations) must publish ZERO events.
    ops_by_path = {op.path: op for op in api_v1.operations()}
    read_cases = [
        ("/api/v1/attention/settings_get", ops_by_path.get("/api/v1/attention/settings_get")),
        ("/api/v1/cost_guard/get", ops_by_path.get("/api/v1/cost_guard/get")),
        ("/api/v1/ledger/page", ops_by_path.get("/api/v1/ledger/page")),
        ("/api/v1/operator_chat/messages", ops_by_path.get("/api/v1/operator_chat/messages")),
        ("/api/v1/system/check", SimpleNamespace(operation_id="system.check", risk=None)),
    ]
    for path, op in read_cases:
        assert op is not None, f"expected registered operation for {path}"
        server._on_v1_mutation(path, op, {"status": "ok", "result": {}})
    assert sub.empty(), "Read-only v1 operations must not emit SSE *.changed events"
    assert config_revision.current() == rev_before

    # Genuine mutations still publish SSE topics and bump config_revision when applicable.
    ack_op = SimpleNamespace(operation_id="attention.ack", risk="low")
    server._on_v1_mutation("/api/v1/attention/ack", ack_op, {"status": "ok", "result": {}})
    eid, tid, ev = sub.get_nowait()
    assert eid == "ro1:1" and tid == "*"
    assert ev["type"] == "attention.changed"
    assert ev["operation"] == "attention.ack"

    prof_op = SimpleNamespace(operation_id="profiles.update", risk="low")
    server._on_v1_mutation("/api/v1/profiles/update", prof_op, {"status": "ok", "result": {}})
    eid2, _, ev2 = sub.get_nowait()
    assert eid2 == "ro1:2"
    assert ev2["type"] == "system.changed"
    assert config_revision.current() > rev_before
    bc.unsubscribe_events(sub)

