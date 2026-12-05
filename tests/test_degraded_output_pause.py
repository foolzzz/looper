"""While the control plane cannot confirm its lock, run output is not consumed (not read = not lost)."""
from __future__ import annotations

import asyncio
import json
from collections import deque
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from looper.agents import claude_cli, control_plane as control, output_gate, overload_recovery as recovery, serve
from looper.agents.kept_run import DetachKind, KeptRun, KeptRunState, KeptStream
from looper.agents.tiers.worker import WorkerPool, _Reminders
from looper.db import connection
from tests.pi_runtime_support import launch as pi_launch, provider as pi_provider
from tests.runtime_model_helpers import builtin_launch


@pytest.fixture(autouse=True)
def _gate_open():
    output_gate.reset()
    yield
    output_gate.reset()


async def _collect(stream, into):
    async for line in claude_cli.iter_lines(stream):
        into.append(line)


def test_iter_lines_holds_every_line_while_paused_and_loses_none_after():
    async def run():
        reader = asyncio.StreamReader()
        got: list[bytes] = []
        reader.feed_data(b"one\ntwo\n")
        output_gate.pause()
        task = asyncio.create_task(_collect(reader, got))
        await asyncio.sleep(0.05)
        assert got == []  # nothing was handed on, though the bytes were already there
        reader.feed_data(b"three\n")
        reader.feed_eof()
        await asyncio.sleep(0.05)
        assert got == []
        output_gate.resume()
        await asyncio.wait_for(task, 1)
        assert got == [b"one\n", b"two\n", b"three\n"]
    asyncio.run(run())


def test_a_pause_that_starts_between_lines_of_one_chunk_holds_the_rest():
    async def run():
        reader = asyncio.StreamReader()
        got: list[bytes] = []
        reader.feed_data(b"a\nb\nc\n")
        reader.feed_eof()
        lines = claude_cli.iter_lines(reader)
        got.append(await anext(lines))
        output_gate.pause()
        pending = asyncio.create_task(anext(lines))
        await asyncio.sleep(0.05)
        assert not pending.done()
        output_gate.resume()
        got.append(await asyncio.wait_for(pending, 1))
        got.append(await anext(lines))
        assert got == [b"a\n", b"b\n", b"c\n"]
    asyncio.run(run())


def test_a_kept_stream_delivers_nothing_while_paused_and_everything_after():
    async def run():
        stream = KeptStream()
        got: list[bytes] = []
        output_gate.pause()
        task = asyncio.create_task(_collect(stream, got))
        stream.feed(0, b"x\ny\n")
        stream.feed(4, b"z\n")
        await asyncio.sleep(0.05)
        assert got == [] and stream.delivered == 0  # the delivered offset does not run ahead of what is stored
        output_gate.resume()
        await asyncio.sleep(0.05)
        stream.feed_eof(6)
        await asyncio.wait_for(task, 1)
        assert got == [b"x\n", b"y\n", b"z\n"] and stream.delivered == 6
    asyncio.run(run())


def test_the_keeper_clients_dispatcher_holds_callbacks_while_paused():
    from looper.agents.keeper.client import KeeperClient

    async def run():
        client = KeeperClient()
        client.hold = output_gate.wait_open
        seen = []
        notifications, overflow = asyncio.Queue(maxsize=64), deque()
        available, finished = asyncio.Event(), asyncio.Event()
        notifications.put_nowait((lambda *a: seen.append(a), ("stdout", 0, b"x\n"), 2))
        client._queued_bytes = 2
        output_gate.pause()
        task = asyncio.create_task(client._dispatch(notifications, overflow, available, finished))
        available.set()
        await asyncio.sleep(0.05)
        assert seen == []
        output_gate.resume()
        await asyncio.sleep(0.05)
        assert seen == [("stdout", 0, b"x\n")]
        finished.set()
        available.set()
        await asyncio.wait_for(task, 1)
    asyncio.run(run())


def test_the_gate_pauses_before_writes_are_refused_and_resumes_after_they_work(monkeypatch):
    from looper.agents import proc_tree

    monkeypatch.setattr(proc_tree, "_lease_uncertain", False)
    monkeypatch.setattr(connection, "_read_only", False)
    order = []
    real = connection.set_read_only

    def watch(read_only):
        order.append((read_only, output_gate.paused()))
        real(read_only)

    monkeypatch.setattr(connection, "set_read_only", watch)
    conn = Mock(get_server_pid=Mock(return_value=1))

    async def run():
        lease = control.ControlPlaneLease(conn, Mock())
        lease._enter_degraded()
        lease._leave_degraded(0.0)
    asyncio.run(run())
    # read-only went on while the gate was already closed; it went off while the gate was still closed
    assert order == [(True, True), (False, True)]
    assert not output_gate.paused() and output_gate.paused_seconds() >= 0


def test_paused_seconds_counts_the_pause_in_progress(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(output_gate.time, "monotonic", lambda: clock[0])
    output_gate.pause()
    clock[0] = 160.0
    assert output_gate.paused_seconds() == 60.0
    output_gate.resume()
    clock[0] = 500.0
    assert output_gate.paused_seconds() == 60.0


def _attached(clean: bool) -> KeptRun:
    run = object.__new__(KeptRun)
    run.state, run._ending, run.clean = KeptRunState.ATTACHED, False, clean
    return run


def _detachable(clean: bool, run_dir) -> KeptRun:
    """An attached handle that ``detach`` would detach: idle stream, no input in flight."""
    run = _attached(clean)
    idle = asyncio.Event()
    idle.set()
    stdout = SimpleNamespace(pause=Mock(), resume=Mock(), eof_delivered=False, idle=idle, _eof=False,
                             delivered=7, held=0, replay_until=None)
    run._process = SimpleNamespace(stdout=stdout, stdin=SimpleNamespace(inflight=None, offset=0))
    run.run_dir = run_dir
    run._client = SimpleNamespace(close=AsyncMock(), wait_closed=AsyncMock())
    return run


@pytest.mark.parametrize("clean", [True, False])
def test_a_dirty_handle_cannot_detach(tmp_path, clean):
    from looper.agents import keeper

    async def run():
        handle = _detachable(clean, tmp_path)
        outcome = await handle.detach(epoch=1, timeout=0.1)
        return handle, outcome
    handle, outcome = asyncio.run(run())
    if clean:  # the same handle, clean, detaches: the dirty case is refused by the rule, not by the stand-in
        assert outcome.kind is DetachKind.DETACHED and (tmp_path / keeper.DETACH).exists()
    else:
        assert outcome.kind is DetachKind.BUSY
        assert handle.state is KeptRunState.ATTACHED and not (tmp_path / keeper.DETACH).exists()


def test_a_handle_starts_clean_and_mark_dirty_clears_it():
    run = _attached(True)
    assert run.clean
    run.mark_dirty()
    assert not run.clean


@pytest.mark.parametrize("where", ["event", "heartbeat"])
def test_a_dropped_record_write_marks_the_run_dirty(monkeypatch, tmp_path, where):
    from looper.db import llm_records

    async def run():
        recorder = claude_cli.ClaudeRunRecorder(agent_id="w", task_id=None, command=["claude"], cwd=str(tmp_path),
                                                input_text="synthetic", launch=builtin_launch())
        recorder._record_id = 7
        failures = []
        recorder.on_persist_failure = lambda: failures.append(1)
        boom = AsyncMock(side_effect=RuntimeError("cannot execute INSERT in a read-only transaction"))
        monkeypatch.setattr(llm_records, "append_events" if where == "event" else "touch_record", boom)
        if where == "event":
            monkeypatch.setattr(recorder, "_heartbeat", AsyncMock())
        else:
            monkeypatch.setattr(llm_records, "append_events", AsyncMock())
        await recorder.persist({"type": "assistant", "message": {"content": [{"type": "text", "text": "hi"}]}})
        assert failures == [1]
    asyncio.run(run())


def _pool_with_run() -> tuple[WorkerPool, KeptRun]:
    handle = _attached(True)
    pool = object.__new__(WorkerPool)
    pool._active = {"w1": SimpleNamespace(handle=handle)}
    return pool, handle


def test_a_dropped_activity_write_marks_the_run_dirty(monkeypatch):
    from looper.db import activity

    async def run():
        pool, handle = _pool_with_run()
        monkeypatch.setattr(activity, "insert_activity", AsyncMock(side_effect=RuntimeError("read-only")))
        await pool._activity("t", "w1", "phase", "x", category=activity.ActivityCategory.PROGRESS)
        assert not handle.clean
    asyncio.run(run())


def test_a_dropped_delivery_confirmation_marks_the_run_dirty():
    async def run():
        pool, handle = _pool_with_run()
        state = _Reminders(confirm=AsyncMock(side_effect=RuntimeError("read-only")))
        await pool._confirm_delivery("w1", state, 3)
        assert not handle.clean
    asyncio.run(run())


def test_the_exit_record_carries_the_paused_seconds_and_the_note_states_them(tmp_path):
    recovery.write(tmp_path, "unconfirmed", streams_paused_seconds=123.44)
    assert json.loads((tmp_path / recovery.FILE).read_text())["streams_paused_seconds"] == 123.4
    record = recovery.read(tmp_path)
    assert record is not None and record.streams_paused_seconds == 123.4
    assert "123 s" in recovery.delay_note(["build"], 30.0, True, record.streams_paused_seconds)
    assert "Run output was not read" not in recovery.delay_note(["build"], 30.0, True)


def test_a_record_without_the_field_reads_as_zero(tmp_path):
    (tmp_path / recovery.FILE).write_text(json.dumps({"kind": "unconfirmed", "at": __import__("time").time(),
                                                      "load_per_cpu": 1.5}))
    record = recovery.read(tmp_path)
    assert record is not None and record.streams_paused_seconds == 0.0


def test_the_exit_writes_the_paused_seconds(monkeypatch, tmp_path):
    from looper.agents import proc_tree

    async def run():
        monkeypatch.setattr(proc_tree, "_spawns_fenced", False)
        monkeypatch.setattr(connection, "fence", lambda: None)
        monkeypatch.setattr(proc_tree, "end_owned", AsyncMock())
        # The pause of this episode, not the process total that includes earlier, recovered ones.
        monkeypatch.setattr(output_gate, "paused_seconds", lambda: 500.0)
        monkeypatch.setattr(output_gate, "current_pause_seconds", lambda: 42.0)
        fence = serve.Fence(exit_now=lambda code: None, runtime_root=tmp_path,
                            lease=SimpleNamespace(loss_kind=control.LossKind.UNCONFIRMED))
        fence.lost("lost")
        await fence._ending
        fence._backstop.cancel()
    asyncio.run(run())
    assert json.loads((tmp_path / recovery.FILE).read_text())["streams_paused_seconds"] == 42.0


def test_the_delayed_resume_tells_the_task_how_long_streams_were_paused(monkeypatch):
    from looper.db import activity

    async def run():
        notes = []
        monkeypatch.setattr(serve, "_interrupted_steps", AsyncMock(return_value={"t1": ["build"]}))
        monkeypatch.setattr(activity, "insert_activity", AsyncMock(side_effect=lambda **kw: notes.append(kw)))
        router = SimpleNamespace(resume_tasks=AsyncMock(), start_tasks=AsyncMock())
        await serve.carry_on_after_overload(router, serve.LeftRunning(["t1"], []),
                                            wait=AsyncMock(return_value=(0.0, True)), streams_paused_seconds=95.0)
        assert notes[0]["metadata"] == {"streams_paused_seconds": 95.0}
        assert "95 s" in notes[0]["summary"]
    asyncio.run(run())


def test_the_candidate_expiry_starts_after_the_delayed_resume_not_before(monkeypatch):
    async def run():
        order, release = [], asyncio.Event()

        async def wait():
            order.append("wait")
            await release.wait()
            return 0.0, True

        async def resume_tasks(ids):
            order.append("resume")

        monkeypatch.setattr(recovery, "wait_for_recovery", wait)
        monkeypatch.setattr(serve, "_interrupted_steps", AsyncMock(return_value={}))
        router = SimpleNamespace(resume_tasks=resume_tasks, start_tasks=AsyncMock())
        background: list[asyncio.Task] = []
        await serve.carry_on_tasks(router, serve.LeftRunning(["t1"], []), after_overload=background,
                                   after_resume=lambda: order.append("expiry"))
        await asyncio.sleep(0.01)
        assert order == ["wait"]  # the 300 s adoption window has not started while the resume is delayed
        release.set()
        await background[0]
        assert order == ["wait", "resume", "expiry"]
    asyncio.run(run())


def test_a_recovered_episode_reports_its_length_and_the_pause_to_the_operator_hook(monkeypatch):
    from looper.agents import proc_tree

    monkeypatch.setattr(proc_tree, "_lease_uncertain", False)
    monkeypatch.setattr(connection, "_read_only", False)
    clock = [1000.0]
    monkeypatch.setattr(control.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(output_gate.time, "monotonic", lambda: clock[0])
    seen = []

    async def run():
        lease = control.ControlPlaneLease(Mock(get_server_pid=Mock(return_value=1)), Mock())
        lease.on_recovered = lambda seconds, paused: seen.append((seconds, paused))
        entered = clock[0]
        lease._enter_degraded()
        clock[0] += 75.0
        lease._leave_degraded(entered)
    asyncio.run(run())
    assert seen == [(75.0, 75.0)]


def test_an_episode_is_written_to_every_running_task_with_typed_fields(monkeypatch):
    from looper.db import activity

    async def run():
        written = []
        pool = Mock(fetch=AsyncMock(return_value=[{"id": "t1"}, {"id": "t2"}]))
        monkeypatch.setattr(connection, "get_pool", lambda: pool)
        monkeypatch.setattr(activity, "insert_activity", AsyncMock(side_effect=lambda **kw: written.append(kw)))
        await recovery.note_lease_episode(61.2, 60.0)
        assert [w["task_id"] for w in written] == ["t1", "t2"]
        assert all(w["metadata"] == {"lease_uncertain_seconds": 61.2, "streams_paused_seconds": 60.0}
                   and w["category"] is activity.ActivityCategory.MESSAGE for w in written)
        assert "61 s" in written[0]["summary"] and "60 s" in written[0]["summary"]
        activity.insert_activity.side_effect = RuntimeError("down")
        await recovery.note_lease_episode(1.0, 0.0)  # logged, never raised
    asyncio.run(run())


def test_a_proven_loss_tells_each_interrupted_task_on_the_next_start(monkeypatch):
    from looper.db import activity

    async def run():
        written = []
        monkeypatch.setattr(serve, "_interrupted_steps", AsyncMock(return_value={"t1": ["build"], "t2": []}))
        monkeypatch.setattr(activity, "insert_activity", AsyncMock(side_effect=lambda **kw: written.append(kw)))
        await serve.note_proven_exit(serve.LeftRunning(["t1"], ["t2"]), 30.0)
        assert [w["task_id"] for w in written] == ["t1", "t2"]
        assert "lost its control plane lock" in written[0]["summary"] and "build" in written[0]["summary"]
        assert written[0]["metadata"] == {"streams_paused_seconds": 30.0}
    asyncio.run(run())


def test_the_exit_record_survives_until_the_start_clears_it(tmp_path):
    recovery.write(tmp_path, "proven")
    assert recovery.read(tmp_path, consume=False) is not None
    assert (tmp_path / recovery.FILE).exists()  # a start that fails now leaves it for the next one
    recovery.clear(tmp_path)
    assert recovery.read(tmp_path) is None


def test_a_kept_run_holds_its_keeper_clients_callbacks_with_the_gate(tmp_path):
    from looper.agents.runtimes import CLAUDE_CODE

    async def run():
        handle = KeptRun(CLAUDE_CODE, ["claude"], launch=builtin_launch(), cwd=tmp_path, session_dir=None,
                         label="gate wiring", run_dir=tmp_path / "run", runtime_root=tmp_path / "runtime", epoch=1,
                         on_stale=lambda reason: None)
        assert handle._client.hold is output_gate.wait_open
        assert handle.clean
    asyncio.run(run())


# The write funnel: every runtime's consumer writes run output through ClaudeRunRecorder.persist, whatever it reads.

def test_a_queue_fed_consumer_is_held_at_the_write_and_stores_every_event_in_order_after(monkeypatch, tmp_path):
    """Channels that hand events over through an in-memory queue (SDK runner, Codex app-server, DSH SDK) are not
    paused where they read: the consumer stops at its write, so the queue keeps the events until the gate opens."""
    from looper.db import llm_records

    async def run():
        stored: list[int] = []

        async def append(record_id, events, **kwargs):
            stored.extend(seq for seq, _ in events)

        monkeypatch.setattr(llm_records, "append_events", append)
        monkeypatch.setattr(llm_records, "touch_record", AsyncMock())
        recorder = claude_cli.ClaudeRunRecorder(agent_id="w", task_id=None, command=["pi"], cwd=str(tmp_path),
                                                input_text="synthetic", launch=pi_launch(pi_provider()))
        recorder._record_id = 7
        queue: asyncio.Queue = asyncio.Queue()

        async def consume():
            while (event := await queue.get()) is not None:
                await recorder.record(event)

        consumer = asyncio.create_task(consume())
        for n in range(3):
            queue.put_nowait({"type": "assistant", "message": {"content": [{"type": "text", "text": f"e{n}"}]}})
        await asyncio.sleep(0.05)
        output_gate.pause()
        for n in range(3, 8):
            queue.put_nowait({"type": "assistant", "message": {"content": [{"type": "text", "text": f"e{n}"}]}})
        queue.put_nowait(None)
        await asyncio.sleep(0.1)
        assert stored == [1, 2, 3]  # nothing written while closed
        assert queue.qsize() >= 4  # the consumer holds one event at its write; the rest wait in the queue
        output_gate.resume()
        await asyncio.wait_for(consumer, 5)
        assert stored == [1, 2, 3, 4, 5, 6, 7, 8]
    asyncio.run(run())


def test_a_write_interrupted_by_the_degrade_is_written_again_after_with_the_same_seq(monkeypatch, tmp_path):
    from looper.db import llm_records

    async def run():
        calls: list[int] = []

        async def append(record_id, events, **kwargs):
            seq = events[0][0]
            calls.append(seq)
            if len(calls) == 1:  # the degraded state begins while this write is under way: its connection ends
                output_gate.pause()
                raise ConnectionError("connection was closed in the middle of operation")

        monkeypatch.setattr(llm_records, "append_events", append)
        monkeypatch.setattr(llm_records, "touch_record", AsyncMock())
        recorder = claude_cli.ClaudeRunRecorder(agent_id="w", task_id=None, command=["claude"], cwd=str(tmp_path),
                                                input_text="synthetic", launch=builtin_launch())
        recorder._record_id = 7
        failures: list[int] = []
        recorder.on_persist_failure = lambda: failures.append(1)
        write = asyncio.create_task(recorder.persist({"type": "assistant", "message": {"content": []}}))
        await asyncio.sleep(0.05)
        assert calls == [1] and not write.done()  # held until writes are allowed again
        output_gate.resume()
        await asyncio.wait_for(write, 5)
        assert calls == [1, 1] and failures == []
        await recorder.persist({"type": "assistant", "message": {"content": []}})
        assert calls == [1, 1, 2]  # the next event follows it
    asyncio.run(run())


def test_an_event_whose_first_insert_committed_is_stored_once_and_the_run_stays_clean(monkeypatch, tmp_path):
    """The first INSERT reached the server and committed, then the degraded state ended its connection: the retry
    hits the primary key (record_id, seq). That counts as stored: one row, no failure reported, the handle clean."""
    import asyncpg
    from looper.db import llm_records

    async def run():
        rows: dict[int, dict] = {}
        calls = 0

        async def append(record_id, events, **kwargs):
            nonlocal calls
            calls += 1
            for seq, event in events:
                if seq in rows:
                    raise asyncpg.UniqueViolationError("duplicate key value violates unique constraint")
                rows[seq] = event
            if calls == 1:  # committed on the server; the client then sees its connection end
                output_gate.pause()
                raise asyncpg.ConnectionDoesNotExistError("connection was closed in the middle of operation")

        monkeypatch.setattr(llm_records, "append_events", append)
        monkeypatch.setattr(llm_records, "touch_record", AsyncMock())
        recorder = claude_cli.ClaudeRunRecorder(agent_id="w", task_id=None, command=["claude"], cwd=str(tmp_path),
                                                input_text="synthetic", launch=builtin_launch())
        recorder._record_id = 7
        failures: list[int] = []
        recorder.on_persist_failure = lambda: failures.append(1)
        write = asyncio.create_task(recorder.persist({"type": "assistant", "message": {"content": []}}))
        await asyncio.sleep(0.05)
        output_gate.resume()
        await asyncio.wait_for(write, 5)
        assert calls == 2 and list(rows) == [1] and failures == []
        await recorder.persist({"type": "assistant", "message": {"content": []}})
        assert list(rows) == [1, 2] and failures == []
    asyncio.run(run())


def test_a_key_conflict_on_the_retry_means_the_first_attempt_was_stored():
    class Conflict(Exception):
        pass

    async def run():
        calls = []

        async def write():
            calls.append(1)
            if len(calls) == 1:
                output_gate.pause()
                raise ConnectionError("terminated")
            raise Conflict("duplicate key value violates unique constraint")

        task = asyncio.create_task(output_gate.durable(write, stored_if=Conflict))
        await asyncio.sleep(0.02)
        output_gate.resume()
        assert await asyncio.wait_for(task, 5) is None and len(calls) == 2
    asyncio.run(run())


def test_a_write_that_fails_with_the_gate_open_is_not_retried():
    """Only a failure the degrade caused is retried; any other one is raised to the caller (logged, run dirty)."""
    async def run():
        calls = []

        async def write():
            calls.append(1)
            raise RuntimeError("violates check constraint")

        with pytest.raises(RuntimeError):
            await output_gate.durable(write)
        assert calls == [1]

        async def conflict():
            calls.append(2)
            raise KeyError("first attempt")

        with pytest.raises(KeyError):  # a key conflict on a first attempt is not taken as stored
            await output_gate.durable(conflict, stored_if=KeyError)
    asyncio.run(run())


@pytest.mark.parametrize("write", ["heartbeat", "activity", "delivery"])
def test_other_output_driven_writes_are_held_and_retried(monkeypatch, tmp_path, write):
    from looper.db import activity, llm_records

    async def run():
        calls: list[int] = []

        async def flaky(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                output_gate.pause()
                raise ConnectionError("terminated")

        pool, handle = _pool_with_run()
        if write == "heartbeat":
            monkeypatch.setattr(llm_records, "touch_record", flaky)
            recorder = claude_cli.ClaudeRunRecorder(agent_id="w", task_id=None, command=["claude"],
                                                    cwd=str(tmp_path), input_text="synthetic",
                                                    launch=builtin_launch())
            recorder._record_id = 7
            job = recorder._heartbeat()
        elif write == "activity":
            monkeypatch.setattr(activity, "insert_activity", flaky)
            job = pool._activity("t", "w1", "phase", "x", category=activity.ActivityCategory.PROGRESS)
        else:
            job = pool._confirm_delivery("w1", _Reminders(confirm=flaky), 3)
        task = asyncio.create_task(job)
        await asyncio.sleep(0.05)
        assert not task.done()
        output_gate.resume()
        await asyncio.wait_for(task, 5)
        assert len(calls) == 2 and handle.clean
    asyncio.run(run())


def test_a_runner_turn_authorizes_no_model_request_while_the_gate_is_closed():
    """This bounds the runner channel's queue while the consumer is held: the runner finishes the request under
    way, then waits for the next one's authorization."""
    from looper.agents.runtimes.runner.turn import RunnerTurn

    async def limits():
        return {"run_cap": None, "task_cap": None, "task_spent": 0}

    async def run():
        turn = RunnerTurn(session_id="s", trace_id="t", role="worker", tools=SimpleNamespace(),
                          provider_id="account", model="m", price=None, limits=limits)
        params = {"session_id": "s", "trace_id": "t", "request_id": "r1", "kind": "turn", "provider": "account",
                  "model": "m", "estimated_input_tokens": 10, "max_output_tokens": 10}
        output_gate.pause()
        reply = asyncio.create_task(turn.authorize(params))
        await asyncio.sleep(0.05)
        assert not reply.done()
        assert not turn._lock.locked()  # request_end of the request under way is not blocked behind it
        output_gate.resume()
        assert (await asyncio.wait_for(reply, 5))["allow"] is True
    asyncio.run(run())
