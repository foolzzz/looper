"""Regression tests for Manager turn routing, coalescing settlement, session switch recovery,
TaskManager drain/steer concurrency, background timeout cleanup, and task message deduplication."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import bus as bus_mod
from looper.agents import mid_turn_input, session_routing, task_conversations_settings
from looper.agents.channels.web import WebChannelAdapter
from looper.agents.drain import DrainScope, DrainState
from looper.agents.http_server import AgentHTTPServer
from looper.agents.message import MANAGER_ADDRESS, MessageEnvelope, MessageType, channel_address
from looper.agents.ops import TurnOrigin
from looper.agents.run_usage import Usage
from looper.agents.runtimes import MidTurnInput
from looper.agents.tiers import background_turn, manager_routing, manager_session, task_manager
from looper.agents.tiers.manager import ManagerAgent, ReplyOutcome, SessionSwitch, SwitchReason
from looper.agents.tiers.manager_session import MAIN_SESSION, ManagerSession
from looper.agents.tiers.task_manager import TaskManagerEvent, TaskManagerPool


class _RecordingSink:
    def __init__(self) -> None:
        self.events: list[tuple[Any, dict[str, Any]]] = []
        self.phases: list[tuple[str, dict[str, Any]]] = []
        self.finals: list[tuple[str, str]] = []

    async def delta(self, text: str) -> None:
        pass

    async def tool(self, record: Any) -> None:
        pass

    async def phase(self, text: str, **kwargs: Any) -> None:
        self.phases.append((text, kwargs))

    async def event(self, kind: Any, payload: Any) -> None:
        self.events.append((kind, dict(payload)))

    async def final(self, text: str, outcome: str, **kwargs: Any) -> None:
        self.finals.append((text, outcome))


class _FakeSteerResident(MidTurnInput):
    def __init__(self, *, write_gate: asyncio.Event | None = None, accept: bool = True) -> None:
        self.started = True
        self.idle = False
        self.writes: list[str] = []
        self.write_started = asyncio.Event()
        self._write_gate = write_gate
        self._accept = accept

    async def write_mid_turn(self, text: str, *, message_id: str) -> bool:
        self.writes.append(message_id)
        self.write_started.set()
        if self._write_gate is not None:
            await self._write_gate.wait()
        return self._accept

    async def stop(self, **kwargs: Any) -> None:
        self.started = False

    async def try_stop_if_idle(self) -> bool:
        return False


def _user_envelope(message_id: str, text: str, *, chat: str = "chat-1", sender: str = "user-1") -> MessageEnvelope:
    return replace(
        MessageEnvelope.create(
            source=channel_address("web"),
            target=MANAGER_ADDRESS,
            message_type=MessageType.USER_MESSAGE,
            payload={
                "text": text,
                "channel_context": {"session_id": chat, "sender_id": sender},
            },
            correlation_id=f"corr-{message_id}",
        ),
        message_id=message_id,
    )


# ---------------------------------------------------------------------------
# 1. TaskManagerPool Drain integration
# ---------------------------------------------------------------------------


def test_task_manager_pool_drain_snapshot_and_admission(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def _run() -> None:
        monkeypatch.setattr(task_conversations_settings, "enabled", lambda: True)
        monkeypatch.setattr(task_conversations_settings, "manager_answers", lambda: True)

        pool = TaskManagerPool(tmp_path, "claude", max_resident=lambda: 4)
        drain = DrainState()
        drain.add_source(pool.drain_snapshot)
        pool.set_drain_state(drain)

        turn_started = asyncio.Event()
        turn_release = asyncio.Event()
        started_ids: list[str] = []

        async def fake_turn(agent: Any, request: Any) -> None:
            started_ids.append(request.message_id)
            if not request.admitted.done():
                request.admitted.set_result(task_manager.Submitted("started"))
            turn_started.set()
            await turn_release.wait()
            request.final_outcome = "answered"
            await request.sink.final("ok", "answered")

        try:
            agent1 = pool.agent("task-1")
            monkeypatch.setattr(agent1, "turn", lambda req: fake_turn(agent1, req))

            sink1 = _RecordingSink()
            sub1 = await pool.submit("task-1", "hello", message_id="m1", sink=sink1)
            assert sub1.state == "started"
            await asyncio.wait_for(turn_started.wait(), timeout=2.0)

            snap = drain.begin(DrainScope.RUNS, timeout_seconds=60)
            assert snap["phase"] == "draining"
            assert "task-manager-task-1" in snap["waiting"]["manager_turns"]
            assert snap["waiting"]["starting"] == 0

            # A second task submitted while draining must stay queued and not start.
            agent2 = pool.agent("task-2")
            started_task2 = asyncio.Event()

            async def fake_turn2(request: Any) -> None:
                started_ids.append(request.message_id)
                if not request.admitted.done():
                    request.admitted.set_result(task_manager.Submitted("started"))
                started_task2.set()
                request.final_outcome = "answered"
                await request.sink.final("ok2", "answered")

            monkeypatch.setattr(agent2, "turn", fake_turn2)
            sink2 = _RecordingSink()
            sub2 = await pool.submit("task-2", "second", message_id="m2", sink=sink2)
            assert sub2.state == "queued"
            assert "m2" not in started_ids

            # Finish task-1: drain transitions to drained because task-2 is still blocked by drain.
            turn_release.set()
            await asyncio.sleep(0.05)
            snap_after = drain.snapshot()
            assert snap_after["phase"] == "drained"
            assert snap_after["waiting"]["manager_turns"] == []
            assert "m2" not in started_ids

            # Cancelling drain wakes the pool and starts the queued task-2 turn.
            drain.cancel()
            await asyncio.wait_for(started_task2.wait(), timeout=2.0)
            assert "m2" in started_ids
        finally:
            await pool.shutdown()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2. TaskManagerPool concurrent steer slot reservation & in-flight receipt wait
# ---------------------------------------------------------------------------


def test_task_manager_concurrent_steers_reserve_last_slot_atomically(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def _run() -> None:
        monkeypatch.setattr(task_conversations_settings, "enabled", lambda: True)
        monkeypatch.setattr(task_conversations_settings, "manager_answers", lambda: True)
        monkeypatch.setattr(mid_turn_input, "enabled", lambda _id: True)

        pool = TaskManagerPool(tmp_path, "claude", max_resident=lambda: 4)
        write_gate = asyncio.Event()
        resident = _FakeSteerResident(write_gate=write_gate, accept=True)

        turn_started = asyncio.Event()
        turn_release = asyncio.Event()
        turn_runs: list[str] = []

        try:
            agent = pool.agent("task-steer")
            agent.resident = resident  # type: ignore[assignment]

            async def fake_turn(request: Any) -> None:
                turn_runs.append(request.message_id)
                if not request.admitted.done():
                    request.admitted.set_result(task_manager.Submitted("started"))
                turn_started.set()
                await turn_release.wait()
                request.final_outcome = "answered"
                await request.sink.final("done", "answered")

            monkeypatch.setattr(agent, "turn", fake_turn)

            # Start primary turn and pre-fill merged_steers to MAX_MERGED - 1.
            await pool.submit("task-steer", "primary", message_id="primary", sink=_RecordingSink())
            await asyncio.wait_for(turn_started.wait(), timeout=2.0)
            active = pool._active["task-steer"]
            for i in range(mid_turn_input.MAX_MERGED - 1):
                active.merged_steers.append(
                    task_manager._Request(
                        "task-steer", f"pre-{i}", f"pre-{i}", _RecordingSink(), (),
                        asyncio.get_running_loop().create_future(), delivery="steer",
                    )
                )

            # Two concurrent steers race for the single remaining merge slot.
            sink_a, sink_b = _RecordingSink(), _RecordingSink()
            task_a = asyncio.create_task(
                pool.submit("task-steer", "steer-a", message_id="steer-a", sink=sink_a, delivery="steer")
            )
            await asyncio.wait_for(resident.write_started.wait(), timeout=2.0)
            task_b = asyncio.create_task(
                pool.submit("task-steer", "steer-b", message_id="steer-b", sink=sink_b, delivery="steer")
            )
            await asyncio.sleep(0.02)

            # Only steer-a should have written to the resident; steer-b is queued immediately.
            assert resident.writes == ["steer-a"]
            sub_b = await asyncio.wait_for(task_b, timeout=2.0)
            assert sub_b.state == "queued"

            # Release the primary turn while steer-a's write is still in flight; the turn must wait for steer-a.
            turn_release.set()
            await asyncio.sleep(0.02)
            assert "task-steer" in pool._active

            write_gate.set()
            sub_a = await asyncio.wait_for(task_a, timeout=2.0)
            assert sub_a.state == "started"

            # Wait for queued steer-b to run its own turn; steer-a must NEVER be re-queued or run again.
            for _ in range(50):
                if "steer-b" in turn_runs:
                    break
                await asyncio.sleep(0.02)
            assert turn_runs == ["primary", "steer-b"]
            assert "steer-a" not in turn_runs
            assert any(outcome == "answered" for _, outcome in sink_a.finals)
        finally:
            await pool.shutdown()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. Background turn timeout cleanup when fallback fails or is cancelled
# ---------------------------------------------------------------------------


def test_background_turn_timeout_cleans_up_even_when_fallback_fails() -> None:
    async def _run() -> None:
        session = SimpleNamespace(turn_ended_at=None)
        agent = SimpleNamespace(
            _log="manager",
            _late_turns=set(),
            _running_token=None,
            _clock=lambda: 123.0,
            _session_now=lambda: session,
        )
        cancelled = asyncio.Event()
        late_called: list[asyncio.Task[str]] = []

        async def hanging_work() -> str:
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.set()
                raise
            return ""

        async def failing_fallback(_reason: str) -> None:
            raise OSError("db write failed")

        async def late_cleanup(task: asyncio.Task[str]) -> None:
            late_called.append(task)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        with pytest.raises(OSError, match="db write failed"):
            await background_turn.run(
                agent,  # type: ignore[arg-type]
                origin=TurnOrigin.IDLE_CHECK,
                deadline_seconds=0.02,
                fallback=failing_fallback,
                state={},
                work=hanging_work(),
                late=late_cleanup,
            )

        assert len(late_called) == 1
        assert cancelled.is_set()
        assert late_called[0].done()
        assert session.turn_ended_at == 123.0

    asyncio.run(_run())


def test_background_turn_timeout_tracks_late_task_when_cleanup_cancelled() -> None:
    async def _run() -> None:
        session = SimpleNamespace(turn_ended_at=None)
        agent = SimpleNamespace(
            _log="manager",
            _late_turns=set(),
            _running_token=None,
            _clock=lambda: 456.0,
            _session_now=lambda: session,
        )
        fallback_entered = asyncio.Event()
        cleanup_entered = asyncio.Event()
        child_cancelled = asyncio.Event()

        async def stubborn_work() -> str:
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                child_cancelled.set()
                raise
            return ""

        async def blocking_fallback(_reason: str) -> None:
            fallback_entered.set()
            await asyncio.Future()

        async def late_cleanup(task: asyncio.Task[str]) -> None:
            cleanup_entered.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        runner = asyncio.create_task(
            background_turn.run(
                agent,  # type: ignore[arg-type]
                origin=TurnOrigin.IDLE_CHECK,
                deadline_seconds=0.02,
                fallback=blocking_fallback,
                state={},
                work=stubborn_work(),
                late=late_cleanup,
            )
        )
        await asyncio.wait_for(fallback_entered.wait(), timeout=2.0)
        runner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await runner

        assert cleanup_entered.is_set()
        assert child_cancelled.is_set()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. Manager routing settlement failure resilience (keeps worker alive)
# ---------------------------------------------------------------------------


def test_manager_routing_keeps_worker_alive_after_settlement_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        monkeypatch.setattr(manager_routing, "_SETTLE_RETRY_ATTEMPTS", 2)
        monkeypatch.setattr(manager_routing, "_SETTLE_RETRY_DELAY", 0.0)
        monkeypatch.setattr(session_routing, "group_isolation", lambda _id: session_routing.GroupIsolation.SHARED)

        handled: list[str] = []
        settled_batches: list[list[str]] = []
        fail_remaining = 2  # Fail all retry attempts for message A, succeed on message B.
        done_b = asyncio.Event()

        class _FakeBus:
            async def settle_handled(self, envelope: MessageEnvelope) -> None:
                await self.settle_handled_many([envelope])

            async def settle_handled_many(self, envelopes: list[MessageEnvelope]) -> None:
                nonlocal fail_remaining
                if fail_remaining > 0:
                    fail_remaining -= 1
                    raise OSError("disk full")
                settled_batches.append([e.message_id for e in envelopes])

        main_session = ManagerSession(
            key=MAIN_SESSION,
            route=session_routing.MAIN_KEY,
            claude=SimpleNamespace(started=False),
            claude_runtime=SimpleNamespace(type="claude_code"),
            last_activity=0.0,
        )

        async def fake_handle(env: MessageEnvelope) -> None:
            handled.append(env.message_id)
            if env.message_id == "msg-b":
                done_b.set()

        agent = SimpleNamespace(
            agent_id="manager",
            _running=True,
            _bus=_FakeBus(),
            _sessions={MAIN_SESSION: main_session},
            _current=SimpleNamespace(set=lambda _s: None),
            _clock=lambda: 1.0,
            _handle=fake_handle,
            _turns=SimpleNamespace(find=lambda _id: None),
            _bind_coalesced=lambda *_a, **_kw: None,
            _unbind_coalesced=lambda *_a, **_kw: None,
        )

        router = manager_routing.SessionRouter(agent)  # type: ignore[arg-type]
        monkeypatch.setattr(router, "_collect_coalesced", AsyncMock(return_value=[]))
        monkeypatch.setattr(router, "_turn_ended", AsyncMock())

        env_a = _user_envelope("msg-a", "first")
        env_b = _user_envelope("msg-b", "second")

        router.dispatch(main_session, env_a)
        router.dispatch(main_session, env_b)

        await asyncio.wait_for(done_b.wait(), timeout=2.0)
        await asyncio.sleep(0.05)

        # B was processed without needing a third message, A was never re-run, and A's failed ID was settled with B.
        assert handled == ["msg-a", "msg-b"]
        assert settled_batches == [["msg-a", "msg-b"]]
        assert router._failed_settlements == {}

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5. Coalesced batch atomic settlement & restart replay protection
# ---------------------------------------------------------------------------


def test_coalesced_batch_single_write_settlement_and_consumed_replay_guard(tmp_path: Path) -> None:
    async def _run() -> None:
        journal_dir = tmp_path / "journal"
        bus1 = bus_mod.MessageBus(journal_dir)
        await bus1.start()

        env_a = _user_envelope("batch-a", "part 1")
        env_b = _user_envelope("batch-b", "part 2")
        env_c = _user_envelope("batch-c", "part 3")

        received: list[str] = []

        def on_msg1(e: MessageEnvelope) -> bool:
            received.append(e.message_id)
            return False

        bus1.subscribe_topic(MessageType.USER_MESSAGE.value, on_msg1, consumes=True)
        await bus1.publish(env_a)
        await bus1.publish(env_b)
        await bus1.publish(env_c)

        # Simulate primary reply published: absorbed siblings B and C are durably marked consumed into A.
        await bus1.mark_consumed_many([env_b, env_c], env_a.message_id)

        # Simulate crash BEFORE settle_handled_many runs: restart a fresh bus on the same journal.
        await bus1._journal_io(bus1._journal.close_journal)
        await bus1._journal.run_exclusive(bus1._journal.close_delivered)
        if bus1._flush_task is not None:
            bus1._flush_task.cancel()
            await asyncio.gather(bus1._flush_task, return_exceptions=True)

        bus2 = bus_mod.MessageBus(journal_dir)
        replayed: list[str] = []

        def on_msg2(e: MessageEnvelope) -> bool:
            replayed.append(e.message_id)
            return False

        bus2.subscribe_topic(MessageType.USER_MESSAGE.value, on_msg2, consumes=True)
        await bus2.start()
        try:
            # B and C must NOT replay as fresh independent inputs because they were consumed into A.
            assert replayed == ["batch-a"]

            # Now settle a new coalesced batch in one single write.
            env_d = _user_envelope("batch-d", "d")
            env_e = _user_envelope("batch-e", "e")
            await bus2.publish(env_d)
            await bus2.publish(env_e)
            delivered_writes: list[bytes] = []
            orig_append_delivered = bus2._journal._append_delivered

            def spy_append_delivered(data: bytes) -> None:
                delivered_writes.append(data)
                orig_append_delivered(data)

            bus2._journal._append_delivered = spy_append_delivered  # type: ignore[method-assign]
            await bus2.settle_handled_many([env_d, env_e])
            assert len(delivered_writes) == 1
            assert b"batch-d\n" in delivered_writes[0] and b"batch-e\n" in delivered_writes[0]
            undelivered = await bus2._journal.run_exclusive(bus2._journal.undelivered)
            assert [e.message_id for e in undelivered] == ["batch-a"]
        finally:
            await bus2.shutdown()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 6. Task message dedup claim release and closed-stream retry
# ---------------------------------------------------------------------------


def test_task_message_dedup_releases_on_stream_close_and_retries_with_fresh_stream() -> None:
    async def _run() -> None:
        web = WebChannelAdapter()
        server = object.__new__(AgentHTTPServer)
        server._web_adapter = web
        server._task_message_claims = {}
        server._task_message_claim_lock = asyncio.Lock()

        calls = 0

        async def accept_once() -> dict[str, Any]:
            nonlocal calls
            calls += 1
            cid = await web.begin_reply("task:t1", f"msg-{calls}")
            return {"correlation_id": cid}

        # 1,000 distinct messages whose streams close must leave zero retained claims.
        for i in range(1000):
            mid = f"m-{i}"
            res = await server._one_task_message("t1", mid, f"body-{i}", accept_once)
            web.close_sse_stream(res["correlation_id"])
        assert len(server._task_message_claims) == 0

        # While a stream is still open, a duplicate returns the same correlation_id without re-running accept.
        calls = 0
        first = await server._one_task_message("t1", "dup-1", "same-body", accept_once)
        second = await server._one_task_message("t1", "dup-1", "same-body", accept_once)
        assert first["correlation_id"] == second["correlation_id"]
        assert calls == 1
        assert web.has_sse_stream(first["correlation_id"])

        # After the stream closes, the claim is released and a late retry calls accept (DB duplicate readback path)
        # and obtains a fresh live correlation_id instead of the closed one.
        web.close_sse_stream(first["correlation_id"])
        assert ("t1", "dup-1") not in server._task_message_claims
        third = await server._one_task_message("t1", "dup-1", "same-body", accept_once)
        assert third["correlation_id"] != first["correlation_id"]
        assert web.has_sse_stream(third["correlation_id"])
        assert calls == 2
        web.close_sse_stream(third["correlation_id"])
        assert len(server._task_message_claims) == 0

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 7. Manager session switch preserves auxiliary state on persistence failure / cancel
# ---------------------------------------------------------------------------


def test_manager_session_switch_preserves_state_on_write_failure_and_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        replaced_events: list[str] = []

        class _Recorder:
            def on_replaced(self, key: str) -> None:
                replaced_events.append(key)

        recorder = _Recorder()
        before_len = len(manager_session._REPLACED)
        manager_session.on_session_replaced(recorder.on_replaced)

        try:
            session = ManagerSession(
                key=MAIN_SESSION,
                route=session_routing.MAIN_KEY,
                claude=SimpleNamespace(started=False, stop=AsyncMock()),
                claude_runtime=SimpleNamespace(type="claude_code"),
                last_activity=0.0,
            )
            session.session_id = "sess-original"
            session.side_run_notes = ["committed summary 1"]
            session.sticky_pool_account_id = "acct-sticky"
            initial_gen = session.background_generation

            agent = object.__new__(ManagerAgent)
            agent._agent_id = "manager"
            agent._log = "manager"
            agent._sessions = {MAIN_SESSION: session}
            agent._session_now = lambda: session  # type: ignore[method-assign]
            agent._process = None

            switch = SessionSwitch(SwitchReason.PROFILE_CHANGED, "model changed")
            cancel = SimpleNamespace(requested=False, on_request=lambda _cb: (lambda: None))

            # Case 1: persistence failure preserves all state and emits zero replacement events.
            monkeypatch.setattr(agent, "_write_session_state", AsyncMock(side_effect=OSError("db down")))
            with pytest.raises(OSError, match="db down"):
                await agent._switch_session(switch, cancel)  # type: ignore[arg-type]

            assert session.session_id == "sess-original"
            assert session.side_run_notes == ["committed summary 1"]
            assert session.sticky_pool_account_id == "acct-sticky"
            assert session.background_generation == initial_gen
            assert replaced_events == []

            # Case 2: cancellation during persistence preserves all state and emits zero replacement events.
            monkeypatch.setattr(agent, "_write_session_state", AsyncMock(side_effect=asyncio.CancelledError()))
            with pytest.raises(asyncio.CancelledError):
                await agent._switch_session(switch, cancel)  # type: ignore[arg-type]

            assert session.session_id == "sess-original"
            assert session.side_run_notes == ["committed summary 1"]
            assert session.sticky_pool_account_id == "acct-sticky"
            assert session.background_generation == initial_gen
            assert replaced_events == []

            # Case 3: persistence success commits switch, clears auxiliary state, increments gen, notifies once.
            write_mock = AsyncMock()
            monkeypatch.setattr(agent, "_write_session_state", write_mock)
            await agent._switch_session(switch, cancel)  # type: ignore[arg-type]

            assert write_mock.await_count == 1
            assert write_mock.await_args.kwargs["session_id"] is None
            assert session.session_id is None
            assert session.side_run_notes == []
            assert session.sticky_pool_account_id is None
            assert session.background_generation == initial_gen + 1
            assert replaced_events == [MAIN_SESSION]
        finally:
            del manager_session._REPLACED[before_len:]

    asyncio.run(_run())
