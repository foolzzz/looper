"""Regression tests for LiveWorkerPool lifecycle, drain, run isolation, queuing, eviction, locks, and recovery."""

from __future__ import annotations

import asyncio
import gc
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import live_workers as live_workers_mod
from looper.agents.drain import DrainPhase, DrainScope, DrainState
from looper.agents.live_workers import LiveWorkerPool, _LiveHandle, _QueuedTurn
from looper.agents.llmrec import LlmrecRoute
from looper.agents.ops import ErrorCode, OpError
from looper.agents.room import Presence
from looper.agents.runtimes.channel import DeliveryResult
from looper.agents.runtimes.live_session import LiveTurnResult


class _FakeSession:
    def __init__(
        self,
        *,
        can_steer: bool = False,
        steer_result: DeliveryResult = DeliveryResult.REJECTED,
        turn_fn=None,
    ) -> None:
        self.transport_mode = "duplex_chat"
        self.runtime_type = "claude"
        self.session_id = "sid-fake-1"
        self.can_steer = can_steer
        self._steer_result = steer_result
        self._turn_fn = turn_fn
        self.prompts: list[str] = []
        self.steered: list[str] = []
        self.stop_calls = 0

    async def run_turn(self, prompt: str, on_event) -> LiveTurnResult:
        self.prompts.append(prompt)
        if self._turn_fn is not None:
            return await self._turn_fn(prompt, on_event)
        return LiveTurnResult(outcome="succeeded", summary=f"ok:{prompt}", session_id=self.session_id)

    async def steer(self, prompt: str) -> DeliveryResult:
        self.steered.append(prompt)
        return self._steer_result

    async def interrupt(self) -> bool:
        return True

    async def stop(self) -> None:
        self.stop_calls += 1


class _FakeChatSink:
    def __init__(self, label: str = "") -> None:
        self.label = label
        self.session_id: str | None = None
        self.started: list[tuple[bool, bool]] = []
        self.deltas: list[str] = []
        self.finals: list[tuple[str, str]] = []

    def set_session_id(self, session_id: str) -> None:
        self.session_id = session_id

    async def on_turn_started(self, *, can_stop: bool = True, can_steer: bool = False) -> None:
        self.started.append((can_stop, can_steer))

    async def on_delta(self, text: str) -> None:
        self.deltas.append(text)

    async def on_final(self, text: str, outcome: str = "answered") -> None:
        self.finals.append((text, outcome))


def _row(dispatch_id: str = "lw-1", **overrides: Any) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    base: dict[str, Any] = {
        "id": dispatch_id,
        "task_id": "task-1",
        "manager_id": "manager",
        "coordinator_session_key": "task:task-1",
        "seat_key": "worker@a",
        "role_kind": "work",
        "role_key": "worker",
        "role_charter": "",
        "title": "Worker A",
        "spec": "do work",
        "profile_id": None,
        "worktree_mode": "shared",
        "work_dir": "/tmp",
        "workspace_id": None,
        "owned_paths": [],
        "state": "working",
        "keep_open": False,
        "transport_mode": "duplex_chat",
        "prompt_signature": "sig-1",
        "provider_session_id": "sid-fake-1",
        "runtime_type": "claude",
        "turn_count": 0,
        "cached_input_tokens": 0,
        "total_input_tokens": 0,
        "output_tokens": 0,
        "cache_creation_tokens": 0,
        "cost_usd": 0.0,
        "active_ms": 0,
        "cold_start_ms": 0,
        "wasted_active_ms": 0,
        "wasted_turns": 0,
        "wasted_cost_usd": 0.0,
        "last_outcome": None,
        "last_summary": None,
        "files_modified": [],
        "review_mode": "on_demand",
        "review_verdict": None,
        "last_reviewed_sha": None,
        "fast_fix_rounds": 0,
        "idle_expires_at": None,
        "created_at": now,
        "updated_at": now,
        "ended_at": None,
        "specialist_id": None,
        "project_id": None,
        "dispatch_kind": "task",
        "chat_session_id": f"worker-chat:{dispatch_id}",
        "memory_version_used": None,
        "knowledge_sha256": None,
        "lease_owner": None,
    }
    base.update(overrides)
    return base


def _patch_common_db(monkeypatch: pytest.MonkeyPatch, rows: dict[str, dict[str, Any]]) -> None:
    async def _upsert(row: dict[str, Any]) -> dict[str, Any]:
        merged = _row(str(row["id"]), **row)
        rows[str(row["id"])] = merged
        return dict(merged)

    async def _update(did: str, fields: dict[str, Any]) -> dict[str, Any] | None:
        if did not in rows:
            return None
        rows[did] = {**rows[did], **fields}
        return dict(rows[did])

    async def _get(did: str) -> dict[str, Any] | None:
        r = rows.get(did)
        return dict(r) if r is not None else None

    async def _list(**kw: Any) -> list[dict[str, Any]]:
        out = list(rows.values())
        if kw.get("task_id") is not None:
            out = [r for r in out if r.get("task_id") == kw["task_id"]]
        if kw.get("states"):
            out = [r for r in out if r.get("state") in kw["states"]]
        if kw.get("role_kind") is not None:
            out = [r for r in out if r.get("role_kind") == kw["role_kind"]]
        return [dict(r) for r in out]

    async def _get_by_seat(task_id: str, seat_key: str) -> dict[str, Any] | None:
        for r in rows.values():
            if r.get("task_id") == task_id and r.get("seat_key") == seat_key:
                return dict(r)
        return None

    monkeypatch.setattr(live_workers_mod.db_live_workers, "upsert_dispatch", _upsert)
    monkeypatch.setattr(live_workers_mod.db_live_workers, "update_dispatch", _update)
    monkeypatch.setattr(live_workers_mod.db_live_workers, "get_dispatch", _get)
    monkeypatch.setattr(live_workers_mod.db_live_workers, "list_dispatches", _list)
    monkeypatch.setattr(live_workers_mod.db_live_workers, "get_dispatch_by_seat", _get_by_seat)
    monkeypatch.setattr(live_workers_mod.db_live_workers, "max_event_seq", AsyncMock(return_value=0))
    monkeypatch.setattr(live_workers_mod.db_live_workers, "append_event", AsyncMock(return_value=None))
    monkeypatch.setattr(live_workers_mod.db_live_workers, "update_context_receipts", AsyncMock(return_value=True))
    monkeypatch.setattr(live_workers_mod.db_live_workers, "mark_first_worker_started", AsyncMock(return_value=None))
    monkeypatch.setattr(live_workers_mod.db_live_workers, "increment_human_interventions", AsyncMock(return_value=None))
    monkeypatch.setattr(live_workers_mod.db_llm_records, "start_record", AsyncMock(return_value=None))
    monkeypatch.setattr(live_workers_mod.db_room, "messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(live_workers_mod.db_room, "add", AsyncMock(return_value={"id": 1}))
    monkeypatch.setattr(live_workers_mod.db_room, "mark_read", AsyncMock(return_value=None))
    monkeypatch.setattr("looper.db.session_journal.record_turn_to_journal", AsyncMock(return_value=None))
    monkeypatch.setattr("looper.agents.bot_memory.render_bot_memory_section", AsyncMock(return_value=("", 0)))


def test_drain_snapshot_blocks_during_start_and_active_turn_and_rejects_new_dispatches(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def _run() -> None:
        rows: dict[str, dict[str, Any]] = {}
        _patch_common_db(monkeypatch, rows)

        in_build = asyncio.Event()
        release_build = asyncio.Event()
        in_turn = asyncio.Event()
        release_turn = asyncio.Event()

        async def _turn_fn(prompt: str, on_event) -> LiveTurnResult:
            in_turn.set()
            await release_turn.wait()
            return LiveTurnResult(outcome="succeeded", summary="done")

        async def _session_factory(spec):
            in_build.set()
            await release_build.wait()
            return _FakeSession(turn_fn=_turn_fn)

        pool = LiveWorkerPool(runtime_root=tmp_path, session_factory=_session_factory, idle_ttl_seconds=60)
        drain = DrainState()
        pool.set_drain_state(drain)
        drain.add_source(pool.drain_snapshot)
        monkeypatch.setattr(pool, "_matched_playbooks_for_worker", AsyncMock(return_value=("", {})))
        monkeypatch.setattr(pool, "_load_project_knowledge", AsyncMock(return_value=live_workers_mod.EMPTY_KNOWLEDGE))
        monkeypatch.setattr(pool, "_resolve_worker_vault", AsyncMock(return_value=None))

        task = {"id": "task-drain", "run_no": 1, "work_dir": str(tmp_path), "project_id": None}
        item = {
            "seat_key": "worker@a",
            "role_kind": "work",
            "role_key": "worker",
            "role_charter": "",
            "title": "A",
            "spec": "work",
            "profile_id": None,
            "worktree_mode": "shared",
            "work_dir": str(tmp_path),
            "owned_paths": [],
            "keep_open": False,
            "review_mode": "on_demand",
            "reuse_existing": True,
            "fresh_session": False,
        }

        start_task = asyncio.create_task(
            pool._start_or_reuse_seat(
                task=task,
                manager_id="manager",
                coordinator_session_key="task:task-drain",
                item=item,
                existing=None,
            )
        )
        await in_build.wait()

        # Starting placeholder blocks drain before handle is even registered.
        snap_starting = drain.begin(DrainScope.RUNS, timeout_seconds=60)
        assert snap_starting["phase"] == DrainPhase.DRAINING.value
        assert snap_starting["waiting"]["starting"] == 1

        # While draining, new dispatches are rejected immediately and room delivery is ignored.
        with pytest.raises(OpError) as exc_info:
            await pool.start_workers(task_id="task-drain", work_dir=str(tmp_path), workers=[{"spec": "blocked"}])
        assert exc_info.value.code is ErrorCode.UNAVAILABLE
        assert await pool.deliver_room_message("task-drain", "worker@a", {"id": 1, "body": "hi"}) == "ignored"

        # Finish cold start and enter active turn: runs list must keep drain in DRAINING.
        release_build.set()
        row, _ = await start_task
        await in_turn.wait()
        snap_running = drain.snapshot()
        assert snap_running["phase"] == DrainPhase.DRAINING.value
        assert snap_running["waiting"]["starting"] == 0
        assert snap_running["waiting"]["runs"] == [
            {"task_id": "task-drain", "dispatch_id": row["id"], "keepable": False}
        ]

        # Complete turn and wait for settlement: drain transitions to DRAINED.
        release_turn.set()
        handle = pool._handles[row["id"]]
        if handle.turn_task is not None:
            await handle.turn_task
        snap_done = drain.snapshot()
        assert snap_done["phase"] == DrainPhase.DRAINED.value
        assert snap_done["waiting"]["runs"] == []
        assert snap_done["waiting"]["starting"] == 0

    asyncio.run(_run())


def test_task_ended_isolated_by_run_no_allows_restarted_run_delivery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def _run() -> None:
        rows: dict[str, dict[str, Any]] = {}
        _patch_common_db(monkeypatch, rows)
        pool = LiveWorkerPool(runtime_root=tmp_path, idle_ttl_seconds=60)

        # End run 1 of task-1.
        await pool.on_task_ended("task-1", run_no=1)
        assert pool._is_task_ended("task-1", run_no=1) is True

        # Start run 2 of task-1 and register a handle for run 2.
        pool.on_task_started("task-1", run_no=2)
        assert pool._is_task_ended("task-1", run_no=2) is False
        assert pool._is_task_ended("task-1") is False

        in_turn = asyncio.Event()
        release_turn = asyncio.Event()

        async def _turn_fn(prompt: str, on_event) -> LiveTurnResult:
            in_turn.set()
            await release_turn.wait()
            return LiveTurnResult(outcome="succeeded", summary=f"done:{prompt}")

        sess = _FakeSession(turn_fn=_turn_fn)
        did = "lw-run2"
        rows[did] = _row(did, task_id="task-1", seat_key="worker@a", state="idle", lease_owner=pool._instance_id)
        handle = _LiveHandle(
            dispatch_id=did,
            task_id="task-1",
            manager_id="manager",
            seat_key="worker@a",
            role_kind="work",
            role_key="worker",
            session=sess,
            prompt_signature="sig-1",
            run_id=f"live-{did}",
            work_dir=str(tmp_path),
            state="idle",
            generation=pool._alloc_handle_generation(),
            task_run_no=2,
        )
        pool._handles[did] = handle
        pool._by_seat[("task-1", "worker@a")] = did

        # Room delivery on run 2 wakes the worker instead of being dropped by run 1's end flag.
        res = await pool.deliver_room_message("task-1", "worker@a", {"id": 10, "body": "msg A", "sender_seat": "lead"})
        assert res == "woken"
        await in_turn.wait()

        # Late end callback for run 1 must not release run 2's handle or drop queued messages.
        await pool.on_task_ended("task-1", run_no=1)
        assert did in pool._handles
        res2 = await pool.deliver_room_message(
            "task-1", "worker@a", {"id": 11, "body": "msg B", "sender_seat": "lead"}, run_no=2
        )
        assert res2 == "queued"

        # Stale delivery explicitly tagged with run 1 is ignored.
        res_stale = await pool.deliver_room_message(
            "task-1", "worker@a", {"id": 12, "body": "stale", "sender_seat": "lead"}, run_no=1
        )
        assert res_stale == "ignored"

        release_turn.set()
        if handle.turn_task is not None:
            await handle.turn_task
        assert len(sess.prompts) == 2

        # Legacy unversioned on_task_ended still blocks until on_task_started clears it.
        await pool.on_task_ended("task-legacy")
        assert pool._is_task_ended("task-legacy") is True
        pool.on_task_started("task-legacy")
        assert pool._is_task_ended("task-legacy") is False

    asyncio.run(_run())


def test_release_during_cold_start_prevents_turn_launch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def _run() -> None:
        rows: dict[str, dict[str, Any]] = {}
        _patch_common_db(monkeypatch, rows)

        sess = _FakeSession()
        in_playbooks = asyncio.Event()
        release_playbooks = asyncio.Event()

        async def _slow_playbooks(*args, **kwargs):
            in_playbooks.set()
            await release_playbooks.wait()
            return "", {}

        pool = LiveWorkerPool(runtime_root=tmp_path, session_factory=lambda spec: sess, idle_ttl_seconds=60)
        monkeypatch.setattr(pool, "_matched_playbooks_for_worker", _slow_playbooks)
        monkeypatch.setattr(pool, "_load_project_knowledge", AsyncMock(return_value=live_workers_mod.EMPTY_KNOWLEDGE))
        monkeypatch.setattr(pool, "_resolve_worker_vault", AsyncMock(return_value=None))

        task = {"id": "task-cold", "run_no": 1, "work_dir": str(tmp_path), "project_id": None}
        item = {
            "seat_key": "worker@cold",
            "role_kind": "work",
            "role_key": "worker",
            "role_charter": "",
            "title": "Cold",
            "spec": "do cold work",
            "profile_id": None,
            "worktree_mode": "shared",
            "work_dir": str(tmp_path),
            "owned_paths": [],
            "keep_open": False,
            "review_mode": "on_demand",
            "reuse_existing": True,
            "fresh_session": False,
        }

        start_coro = asyncio.create_task(
            pool._start_or_reuse_seat(
                task=task,
                manager_id="manager",
                coordinator_session_key="task:task-cold",
                item=item,
                existing=None,
            )
        )
        await in_playbooks.wait()

        # Release the worker while cold start is paused in playbook loading.
        await pool.stop_workers(task_id="task-cold", action="release")
        release_playbooks.set()
        try:
            await start_coro
        except asyncio.CancelledError:
            pass

        # Yield a tick so any accidental task would run.
        await asyncio.sleep(0.02)
        assert sess.prompts == []
        assert sess.stop_calls >= 1
        assert pool._handles == {}

    asyncio.run(_run())


def test_queued_operator_message_receives_own_answer_and_steer_binds_active_turn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def _run() -> None:
        rows: dict[str, dict[str, Any]] = {}
        _patch_common_db(monkeypatch, rows)

        turn_a_started = asyncio.Event()
        release_turn_a = asyncio.Event()
        turn_b_started = asyncio.Event()
        release_turn_b = asyncio.Event()

        async def _turn_fn(prompt: str, on_event) -> LiveTurnResult:
            if prompt == "prompt A":
                turn_a_started.set()
                await on_event({"type": "stream_event", "event": {"delta": {"type": "text_delta", "text": "delta-A"}}})
                await release_turn_a.wait()
                return LiveTurnResult(outcome="succeeded", summary="answer A")
            if prompt == "prompt B":
                turn_b_started.set()
                await on_event({"type": "stream_event", "event": {"delta": {"type": "text_delta", "text": "delta-B"}}})
                await release_turn_b.wait()
                return LiveTurnResult(outcome="succeeded", summary="answer B")
            return LiveTurnResult(outcome="succeeded", summary=f"answer:{prompt}")

        sess = _FakeSession(can_steer=True, steer_result=DeliveryResult.ACCEPTED, turn_fn=_turn_fn)
        pool = LiveWorkerPool(runtime_root=tmp_path, idle_ttl_seconds=60)
        did = "lw-queue"
        rows[did] = _row(did, task_id="task-q", seat_key="worker@q", state="working", lease_owner=pool._instance_id)
        handle = _LiveHandle(
            dispatch_id=did,
            task_id="task-q",
            manager_id="manager",
            seat_key="worker@q",
            role_kind="work",
            role_key="worker",
            session=sess,
            prompt_signature="sig-1",
            run_id=f"live-{did}",
            work_dir=str(tmp_path),
            state="idle",
            generation=pool._alloc_handle_generation(),
        )
        pool._handles[did] = handle
        pool._by_seat[("task-q", "worker@q")] = did

        # Coordinator launches Turn A with no operator sink.
        async with handle.lock:
            assert pool._launch_turn_locked(handle, _QueuedTurn(prompt="prompt A")) is True
        await turn_a_started.wait()

        # Operator sends B with delivery="queue" while A is running.
        sink_b = _FakeChatSink("B")
        res_b = await pool.operator_send(
            target_kind="live_worker",
            dispatch_id=did,
            text="prompt B",
            delivery="queue",
            message_id="msg-B",
            chat_sink=sink_b,
        )
        assert res_b["delivery_mode"] == "queued"

        # Finish Turn A: sink_b must NOT receive Turn A's delta or answer!
        release_turn_a.set()
        await turn_b_started.wait()
        assert sink_b.deltas == ["delta-B"]
        assert sink_b.finals == []

        # While Turn B is running, Operator sends C with delivery="steer" (accepted) and D with rejected steer.
        sink_c = _FakeChatSink("C")
        res_c = await pool.operator_send(
            target_kind="live_worker",
            dispatch_id=did,
            text="prompt C",
            delivery="steer",
            message_id="msg-C",
            chat_sink=sink_c,
        )
        assert res_c["delivery_mode"] == "steered"

        sess._steer_result = DeliveryResult.REJECTED
        sink_d = _FakeChatSink("D")
        res_d = await pool.operator_send(
            target_kind="live_worker",
            dispatch_id=did,
            text="prompt D",
            delivery="steer",
            message_id="msg-D",
            chat_sink=sink_d,
        )
        assert res_d["delivery_mode"] == "queued"

        release_turn_b.set()
        if handle.turn_task is not None:
            await handle.turn_task

        # Turn B's answer goes to both sink_b and steered sink_c; sink_d gets its own Turn D answer.
        assert sink_b.finals == [("answer B", "answered")]
        assert sink_c.finals == [("answer B", "answered")]
        assert sink_d.finals == [("answer:prompt D", "answered")]
        assert sess.prompts == ["prompt A", "prompt B", "prompt D"]

    asyncio.run(_run())


def test_turn_settlement_db_error_evicts_handle_notifies_sinks_and_blocks_dead_queue(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def _run() -> None:
        rows: dict[str, dict[str, Any]] = {}
        _patch_common_db(monkeypatch, rows)

        turn_started = asyncio.Event()
        release_turn = asyncio.Event()

        async def _turn_fn(prompt: str, on_event) -> LiveTurnResult:
            turn_started.set()
            await release_turn.wait()
            return LiveTurnResult(outcome="succeeded", summary="done A")

        sess = _FakeSession(turn_fn=_turn_fn)
        pool = LiveWorkerPool(runtime_root=tmp_path, idle_ttl_seconds=60)
        did = "lw-settle-err"
        rows[did] = _row(did, task_id="task-err", seat_key="worker@e", state="working", lease_owner=pool._instance_id)
        handle = _LiveHandle(
            dispatch_id=did,
            task_id="task-err",
            manager_id="manager",
            seat_key="worker@e",
            role_kind="work",
            role_key="worker",
            session=sess,
            prompt_signature="sig-1",
            run_id=f"live-{did}",
            work_dir=str(tmp_path),
            state="idle",
            generation=pool._alloc_handle_generation(),
        )
        pool._handles[did] = handle
        pool._by_seat[("task-err", "worker@e")] = did

        # Fail get_dispatch once during settlement.
        real_get = live_workers_mod.db_live_workers.get_dispatch
        calls = {"n": 0}

        async def _flaky_get(dispatch_id: str) -> dict[str, Any] | None:
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("transient db read error")
            return await real_get(dispatch_id)

        monkeypatch.setattr(live_workers_mod.db_live_workers, "get_dispatch", _flaky_get)

        sink_a = _FakeChatSink("A")
        sink_b = _FakeChatSink("B")
        async with handle.lock:
            assert pool._launch_turn_locked(handle, _QueuedTurn(prompt="A", sinks=[sink_a])) is True
        await turn_started.wait()
        handle.pending_prompts.append(_QueuedTurn(prompt="B", sinks=[sink_b]))

        release_turn.set()
        assert handle.turn_task is not None
        await handle.turn_task

        # Handle must be evicted, marked failed in memory and DB, and both sinks notified with failure.
        assert did not in pool._handles
        assert ("task-err", "worker@e") not in pool._by_seat
        assert handle.state == "failed"
        assert rows[did]["state"] == "failed"
        assert len(sink_a.finals) == 1 and sink_a.finals[0][1] == "failed"
        assert len(sink_b.finals) == 1 and sink_b.finals[0][1] == "failed"
        assert sess.stop_calls == 1

    asyncio.run(_run())


def test_ttl_reap_and_lru_eviction_skip_concurrently_woken_worker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def _run() -> None:
        rows: dict[str, dict[str, Any]] = {}
        _patch_common_db(monkeypatch, rows)

        released_conditionally: list[str] = []

        async def _conditional_release(dispatch_id: str, *, require_expired_before=None, pool=None):
            row = rows.get(dispatch_id)
            if row is None or row["state"] != "idle" or row.get("keep_open"):
                return None
            if require_expired_before is not None:
                exp = row.get("idle_expires_at")
                if exp is None or exp > require_expired_before:
                    return None
            rows[dispatch_id] = {**row, "state": "released", "idle_expires_at": None}
            released_conditionally.append(dispatch_id)
            return dict(rows[dispatch_id])

        monkeypatch.setattr(
            live_workers_mod.db_live_workers,
            "release_idle_dispatch_if_still_idle",
            _conditional_release,
        )

        now = datetime.now(timezone.utc)
        expired_at = now - timedelta(seconds=30)

        # Part 1: TTL reap barrier race.
        in_list_expired = asyncio.Event()
        release_list_expired = asyncio.Event()

        async def _list_expired(*, now=None):
            in_list_expired.set()
            await release_list_expired.wait()
            return [dict(rows["lw-wake"]), dict(rows["lw-stale"])]

        monkeypatch.setattr(live_workers_mod.db_live_workers, "list_expired_idle", _list_expired)

        turn_started = asyncio.Event()
        release_turn = asyncio.Event()

        async def _turn_fn(prompt: str, on_event) -> LiveTurnResult:
            turn_started.set()
            await release_turn.wait()
            return LiveTurnResult(outcome="succeeded", summary="woken ok")

        pool = LiveWorkerPool(runtime_root=tmp_path, idle_ttl_seconds=60, max_idle_override=1)
        sess_wake = _FakeSession(turn_fn=_turn_fn)
        sess_stale = _FakeSession()

        rows["lw-wake"] = _row("lw-wake", task_id="task-r", seat_key="worker@wake", state="idle", idle_expires_at=expired_at)
        rows["lw-stale"] = _row("lw-stale", task_id="task-r", seat_key="worker@stale", state="idle", idle_expires_at=expired_at)

        h_wake = _LiveHandle(
            dispatch_id="lw-wake",
            task_id="task-r",
            manager_id="manager",
            seat_key="worker@wake",
            role_kind="work",
            role_key="worker",
            session=sess_wake,
            prompt_signature="sig-1",
            run_id="live-lw-wake",
            work_dir=str(tmp_path),
            state="idle",
            generation=pool._alloc_handle_generation(),
            idle_expires_at=expired_at,
        )
        h_stale = _LiveHandle(
            dispatch_id="lw-stale",
            task_id="task-r",
            manager_id="manager",
            seat_key="worker@stale",
            role_kind="work",
            role_key="worker",
            session=sess_stale,
            prompt_signature="sig-1",
            run_id="live-lw-stale",
            work_dir=str(tmp_path),
            state="idle",
            generation=pool._alloc_handle_generation(),
            idle_expires_at=expired_at,
        )
        pool._handles["lw-wake"] = h_wake
        pool._by_seat[("task-r", "worker@wake")] = "lw-wake"
        pool._handles["lw-stale"] = h_stale
        pool._by_seat[("task-r", "worker@stale")] = "lw-stale"

        reap_task = asyncio.create_task(pool.reap_expired_idle(now=now))
        await in_list_expired.wait()

        # Wake lw-wake concurrently before reap proceeds.
        wake_res = await pool.deliver_room_message("task-r", "worker@wake", {"id": 1, "body": "wake up"})
        assert wake_res == "woken"
        await turn_started.wait()

        release_list_expired.set()
        reaped = await reap_task
        assert reaped == ["lw-stale"]
        assert "lw-wake" in pool._handles
        assert h_wake.state == "working"
        assert sess_wake.stop_calls == 0
        assert sess_stale.stop_calls == 1
        assert released_conditionally == ["lw-stale"]

        # Finish woken turn, then test LRU eviction barrier race.
        release_turn.set()
        if h_wake.turn_task is not None:
            await h_wake.turn_task
        assert h_wake.state == "idle"

        in_room_msgs = asyncio.Event()
        release_room_msgs = asyncio.Event()

        async def _slow_room_msgs(tid: str):
            in_room_msgs.set()
            await release_room_msgs.wait()
            return []

        monkeypatch.setattr(live_workers_mod.db_room, "messages", _slow_room_msgs)

        sess_other = _FakeSession()
        rows["lw-other"] = _row("lw-other", task_id="task-r", seat_key="worker@other", state="idle")
        h_other = _LiveHandle(
            dispatch_id="lw-other",
            task_id="task-r",
            manager_id="manager",
            seat_key="worker@other",
            role_kind="work",
            role_key="worker",
            session=sess_other,
            prompt_signature="sig-1",
            run_id="live-lw-other",
            work_dir=str(tmp_path),
            state="idle",
            generation=pool._alloc_handle_generation(),
            last_idle_at=h_wake.last_idle_at + 10.0,
        )
        pool._handles["lw-other"] = h_other
        pool._by_seat[("task-r", "worker@other")] = "lw-other"

        turn_started.clear()
        release_turn.clear()
        lru_task = asyncio.create_task(pool._enforce_idle_lru(exclude_dispatch_id="lw-other"))
        await in_room_msgs.wait()

        # Wake h_wake while LRU is awaiting room messages.
        wake_res2 = await pool.deliver_room_message("task-r", "worker@wake", {"id": 2, "body": "wake again"})
        assert wake_res2 == "woken"
        await turn_started.wait()

        release_room_msgs.set()
        await lru_task
        assert "lw-wake" in pool._handles
        assert h_wake.state == "working"
        assert sess_wake.stop_calls == 0

        release_turn.set()
        if h_wake.turn_task is not None:
            await h_wake.turn_task

    asyncio.run(_run())


def test_keyed_locks_preserve_mutual_exclusion_and_reclaim_after_exit(tmp_path: Path) -> None:
    async def _run() -> None:
        pool = LiveWorkerPool(runtime_root=tmp_path)
        entered_first = asyncio.Event()
        release_first = asyncio.Event()
        order: list[str] = []

        async def _holder(tag: str, wait_event: asyncio.Event | None) -> None:
            async with pool._seat_lock("task-lock", "worker@1"):
                order.append(f"enter:{tag}")
                if wait_event is not None:
                    entered_first.set()
                    await wait_event.wait()
                order.append(f"exit:{tag}")

        t1 = asyncio.create_task(_holder("1", release_first))
        await entered_first.wait()
        t2 = asyncio.create_task(_holder("2", None))
        await asyncio.sleep(0.01)
        assert order == ["enter:1"]
        release_first.set()
        await asyncio.gather(t1, t2)
        assert order == ["enter:1", "exit:1", "enter:2", "exit:2"]

        async with pool._dispatch_lock("lw-temp"):
            assert "lw-temp" in pool._dispatch_locks
        async with pool._direct_chat_lock("spec-1", "proj-1"):
            assert ("spec-1", "proj-1") in pool._direct_chat_locks

        gc.collect()
        assert len(pool._seat_locks) == 0
        assert len(pool._dispatch_locks) == 0
        assert len(pool._direct_chat_locks) == 0

    asyncio.run(_run())


def test_unregistered_session_cleans_up_created_llmrec_route_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def _run() -> None:
        rows: dict[str, dict[str, Any]] = {}
        _patch_common_db(monkeypatch, rows)

        ended_routes: list[str] = []
        released_brokers: list[str] = []

        monkeypatch.setattr("looper.agents.llmrec.control.end_route", lambda rid: ended_routes.append(rid) or True)
        monkeypatch.setattr(
            "looper.agents.credential_broker.release_broker_route",
            AsyncMock(side_effect=lambda launch, reason="": released_brokers.append(reason)),
        )

        # Case 1: Upsert failure on newly created route ends the route and stops session.
        sess_new = _FakeSession()
        setattr(sess_new, "_looper_launch", SimpleNamespace(llmrec=LlmrecRoute("route-new-1", "http://127.0.0.1/r/1", "https://api")))
        setattr(sess_new, "_looper_owned_llmrec_route_id", "route-new-1")

        pool = LiveWorkerPool(runtime_root=tmp_path, session_factory=lambda spec: sess_new, idle_ttl_seconds=60)
        monkeypatch.setattr(pool, "_matched_playbooks_for_worker", AsyncMock(return_value=("", {})))
        monkeypatch.setattr(pool, "_load_project_knowledge", AsyncMock(return_value=live_workers_mod.EMPTY_KNOWLEDGE))
        monkeypatch.setattr(pool, "_resolve_worker_vault", AsyncMock(return_value=None))
        monkeypatch.setattr(live_workers_mod.db_live_workers, "upsert_dispatch", AsyncMock(side_effect=OSError("db write fail")))

        task = {"id": "task-rec", "run_no": 1, "work_dir": str(tmp_path), "project_id": None}
        item = {
            "seat_key": "worker@rec",
            "role_kind": "work",
            "role_key": "worker",
            "role_charter": "",
            "title": "Rec",
            "spec": "work",
            "profile_id": None,
            "worktree_mode": "shared",
            "work_dir": str(tmp_path),
            "owned_paths": [],
            "keep_open": False,
            "review_mode": "on_demand",
            "reuse_existing": True,
            "fresh_session": False,
        }

        with pytest.raises(OSError, match="db write fail"):
            await pool._start_or_reuse_seat(
                task=task,
                manager_id="manager",
                coordinator_session_key="task:task-rec",
                item=item,
                existing=None,
            )
        assert ended_routes == ["route-new-1"]
        assert sess_new.stop_calls == 1
        assert len(released_brokers) == 1

        # Case 2: Cancellation during upsert also cleans up the newly created route.
        ended_routes.clear()
        sess_cancel = _FakeSession()
        setattr(sess_cancel, "_looper_launch", SimpleNamespace(llmrec=LlmrecRoute("route-cancel-2", "http://127.0.0.1/r/2", "https://api")))
        setattr(sess_cancel, "_looper_owned_llmrec_route_id", "route-cancel-2")
        in_upsert = asyncio.Event()

        async def _blocking_upsert(row):
            in_upsert.set()
            await asyncio.sleep(10)
            return row

        pool2 = LiveWorkerPool(runtime_root=tmp_path, session_factory=lambda spec: sess_cancel, idle_ttl_seconds=60)
        monkeypatch.setattr(pool2, "_matched_playbooks_for_worker", AsyncMock(return_value=("", {})))
        monkeypatch.setattr(pool2, "_load_project_knowledge", AsyncMock(return_value=live_workers_mod.EMPTY_KNOWLEDGE))
        monkeypatch.setattr(pool2, "_resolve_worker_vault", AsyncMock(return_value=None))
        monkeypatch.setattr(live_workers_mod.db_live_workers, "upsert_dispatch", _blocking_upsert)

        t_cancel = asyncio.create_task(
            pool2._start_or_reuse_seat(
                task=task,
                manager_id="manager",
                coordinator_session_key="task:task-rec",
                item=item,
                existing=None,
            )
        )
        await in_upsert.wait()
        t_cancel.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t_cancel
        assert ended_routes == ["route-cancel-2"]
        assert sess_cancel.stop_calls == 1

        # Case 3: Reused route (_looper_owned_llmrec_route_id is None) is NOT ended on upsert failure.
        ended_routes.clear()
        sess_reused = _FakeSession()
        setattr(sess_reused, "_looper_launch", SimpleNamespace(llmrec=LlmrecRoute("route-shared-3", "http://127.0.0.1/r/3", "https://api")))
        setattr(sess_reused, "_looper_owned_llmrec_route_id", None)
        pool3 = LiveWorkerPool(runtime_root=tmp_path, session_factory=lambda spec: sess_reused, idle_ttl_seconds=60)
        monkeypatch.setattr(pool3, "_matched_playbooks_for_worker", AsyncMock(return_value=("", {})))
        monkeypatch.setattr(pool3, "_load_project_knowledge", AsyncMock(return_value=live_workers_mod.EMPTY_KNOWLEDGE))
        monkeypatch.setattr(pool3, "_resolve_worker_vault", AsyncMock(return_value=None))
        monkeypatch.setattr(live_workers_mod.db_live_workers, "upsert_dispatch", AsyncMock(side_effect=OSError("db fail")))

        with pytest.raises(OSError, match="db fail"):
            await pool3._start_or_reuse_seat(
                task=task,
                manager_id="manager",
                coordinator_session_key="task:task-rec",
                item=item,
                existing=None,
            )
        assert ended_routes == []
        assert sess_reused.stop_calls == 1

    asyncio.run(_run())


def test_orphaned_rows_after_failed_startup_recovery_do_not_block_completion_and_self_heal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def _run() -> None:
        pool = LiveWorkerPool(runtime_root=tmp_path, idle_ttl_seconds=60)
        rows: dict[str, dict[str, Any]] = {
            "lw-orphan": _row(
                "lw-orphan",
                task_id="task-heal",
                seat_key="worker@old",
                state="working",
                lease_owner="pool-previous-instance",
            ),
            "lw-current": _row(
                "lw-current",
                task_id="task-heal",
                seat_key="worker@new",
                state="idle",
                turn_count=1,
                last_outcome="succeeded",
                lease_owner=pool._instance_id,
            ),
        }
        _patch_common_db(monkeypatch, rows)

        # Simulate startup orphan recovery failing initially.
        fail_recovery = {"fail": True}
        recovery_calls: list[dict[str, Any]] = []

        async def _recover_orphans(*, exclude_lease_owner=None, task_id=None, pool=None) -> int:
            recovery_calls.append({"exclude_lease_owner": exclude_lease_owner, "task_id": task_id})
            if fail_recovery["fail"]:
                raise OSError("db unavailable at startup")
            released = 0
            for did, r in list(rows.items()):
                if r["state"] in ("starting", "working", "idle", "stopping"):
                    if exclude_lease_owner and r.get("lease_owner") == exclude_lease_owner:
                        continue
                    if task_id and r.get("task_id") != task_id:
                        continue
                    rows[did] = {**r, "state": "released"}
                    released += 1
            return released

        monkeypatch.setattr(live_workers_mod.db_live_workers, "recover_orphaned_on_startup", _recover_orphans)

        with pytest.raises(OSError, match="db unavailable at startup"):
            await pool.recover_orphaned_on_startup()
        assert pool._startup_recovery_attempted is True
        assert pool._startup_recovery_completed is False

        # While recovery is still failing, orphan row must NOT show ONLINE or block consensus_status.
        members = await pool.room_members("task-heal")
        by_seat = {m.seat: m for m in members}
        assert by_seat["worker@old"].presence is Presence.OFFLINE
        assert by_seat["worker@old"].step_status == "recovering"
        assert by_seat["worker@new"].presence is Presence.ONLINE

        consensus = await pool.consensus_status("task-heal")
        assert consensus["working_seats"] == []
        assert consensus["ready"] is True

        # Once DB recovers, reconciliation heals only old-instance rows and preserves current-instance rows.
        fail_recovery["fail"] = False
        healed = await pool.reconcile_orphaned_dispatches()
        assert healed == 1
        assert pool._startup_recovery_completed is True
        assert rows["lw-orphan"]["state"] == "released"
        assert rows["lw-current"]["state"] == "idle"
        assert recovery_calls[-1]["exclude_lease_owner"] == pool._instance_id

    asyncio.run(_run())
