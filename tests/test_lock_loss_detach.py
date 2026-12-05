"""Kept runs handed over when the control plane gives up its lock without proof of loss.

An unconfirmed loss (out of the degraded state, with run output paused) or a restart out of a long degraded state
detaches the clean kept runs under a guard; proof of loss never does.
"""
from __future__ import annotations

import asyncio
import errno
import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from looper.agents import control_plane as control, keeper, kept_dirs, output_gate, overload_recovery, proc_tree, serve
from looper.agents.claude_cli import iter_lines
from looper.agents.kept_run import DetachKind, KeptStream
from looper.db import connection
from tests.test_control_plane import _fast, _lease, _until
from tests.test_kept_run import eventually, exercise, opened, tmp_path  # noqa: F401 (tmp_path: short socket paths)

# Four events written at once: the consumer reads them as one chunk.
BURST = """
import sys, time
from pathlib import Path
sys.stdout.write(''.join('{"type": "assistant", "n": %d}\\n' % n for n in range(4)))
sys.stdout.flush()
while not Path('release').exists():
    time.sleep(.02)
print('{"type": "assistant", "n": 4}', flush=True)
time.sleep(5)
"""


@pytest.fixture(autouse=True)
def _open_gate():
    output_gate.reset()
    yield
    output_gate.reset()


BURST_BYTES = len("".join('{"type": "assistant", "n": %d}\n' % n for n in range(4)))


async def _consume_until_paused(handle, processed: list[bytes], *, pause_after: int, during=None):
    """Consume the run's lines; while handling line ``pause_after`` (1-based) pause output (the lease degrades).
    It starts once the whole burst was fed, so the first read takes all four lines as one chunk."""
    await eventually(lambda: handle._process.stdout.offset >= BURST_BYTES)
    async for line in iter_lines(handle._process.stdout):
        processed.append(line)
        if len(processed) == pause_after:
            output_gate.pause()
            if during is not None:
                await during()


def test_a_consumer_holding_read_lines_at_the_gate_is_detached_after_what_it_handed_on(tmp_path):
    async def run():
        async with opened(tmp_path, BURST) as handle:
            stream, processed = handle._process.stdout, []
            consumer = asyncio.create_task(_consume_until_paused(handle, processed, pause_after=1))
            try:
                await eventually(lambda: stream.idle.is_set() and stream.held)
                assert len(processed) == 1 and stream.delivered > len(processed[0])
                outcome = await handle.detach(epoch=1, timeout=.3, guarded=True)
                assert outcome.kind is DetachKind.DETACHED
                assert outcome.consumed == len(processed[0]) == stream.delivered - stream.held
                assert keeper.read_json(handle.run_dir / keeper.DETACH)["consumed"] == {"stdout": outcome.consumed}
                # Output resumes (the lease recovered after all): the handed-over stream lets nothing on.
                output_gate.resume()
                (tmp_path / "release").touch()
                await asyncio.sleep(.3)
                assert len(processed) == 1
            finally:
                output_gate.resume()  # a run that was not handed over is ended on the way out
                consumer.cancel()
                await asyncio.gather(consumer, return_exceptions=True)

    exercise(run())


def test_a_consumer_waiting_to_read_at_the_gate_is_detached_after_everything_it_read(tmp_path):
    async def run():
        async with opened(tmp_path, BURST) as handle:
            stream, processed = handle._process.stdout, []
            consumer = asyncio.create_task(_consume_until_paused(handle, processed, pause_after=4))
            try:
                await eventually(lambda: len(processed) == 4 and stream.idle.is_set())
                assert stream.held == 0
                outcome = await handle.detach(epoch=1, timeout=.3, guarded=True)
                assert outcome.kind is DetachKind.DETACHED
                assert outcome.consumed == sum(map(len, processed)) == stream.delivered
            finally:
                output_gate.resume()  # a run that was not handed over is ended on the way out
                consumer.cancel()
                await asyncio.gather(consumer, return_exceptions=True)

    exercise(run())


STREAM = """
import sys, time
n = 0
while True:
    print('{"type": "assistant", "n": %d}' % n, flush=True)
    n += 1
    time.sleep(.02)
"""


def test_a_detach_while_output_is_paused_does_not_wait_for_the_held_callbacks(tmp_path):
    async def run():
        async with opened(tmp_path, STREAM) as handle:
            stream, processed = handle._process.stdout, []

            async def consume():
                async for line in iter_lines(stream):
                    processed.append(line)
                    if len(processed) == 2:
                        output_gate.pause()

            consumer = asyncio.create_task(consume())
            try:
                await eventually(lambda: stream.idle.is_set() and len(processed) == 2)
                await asyncio.sleep(.3)  # the child keeps writing: the client queues frames at the gate
                outcome = await asyncio.wait_for(handle.detach(epoch=1, timeout=.3, guarded=True), 3)
                assert outcome.kind is DetachKind.DETACHED
                assert outcome.consumed == sum(map(len, processed))
                assert (handle.run_dir / keeper.STDOUT).stat().st_size > outcome.consumed
            finally:
                output_gate.resume()  # a run that was not handed over is ended on the way out
                consumer.cancel()
                await asyncio.gather(consumer, return_exceptions=True)

    exercise(run())


def test_a_guarded_detach_writes_nothing_once_the_keeper_names_another_controller(tmp_path):
    async def run():
        async with opened(tmp_path, BURST) as handle:  # its keeper names epoch 1 as its controller
            processed = []
            consumer = asyncio.create_task(_consume_until_paused(handle, processed, pause_after=4))
            try:
                await eventually(lambda: handle._process.stdout.idle.is_set() and len(processed) == 4)
                outcome = await handle.detach(epoch=2, timeout=.3, guarded=True)
                assert outcome.kind is DetachKind.SUPERSEDED
                assert not (handle.run_dir / keeper.DETACH).exists()
                assert not handle._process.stdout.handed_off
            finally:
                output_gate.resume()  # a run that was not handed over is ended on the way out
                consumer.cancel()
                await asyncio.gather(consumer, return_exceptions=True)

    exercise(run())


def test_a_guarded_detach_never_replaces_an_existing_record(tmp_path):
    async def run():
        async with opened(tmp_path, BURST) as handle:
            processed = []
            consumer = asyncio.create_task(_consume_until_paused(handle, processed, pause_after=4))
            try:
                await eventually(lambda: handle._process.stdout.idle.is_set() and len(processed) == 4)
                existing = {"format": 1, "epoch": 1, "consumed": {"stdout": 0}, "stdin_offset": 0, "at": "earlier"}
                keeper.write_json(handle.run_dir / keeper.DETACH, existing)
                outcome = await handle.detach(epoch=1, timeout=.3, guarded=True)
                assert outcome.kind is DetachKind.SUPERSEDED
                assert keeper.read_json(handle.run_dir / keeper.DETACH) == existing
                assert not list(handle.run_dir.glob(".detach.json.*"))
            finally:
                output_gate.resume()  # a run that was not handed over is ended on the way out
                consumer.cancel()
                await asyncio.gather(consumer, return_exceptions=True)

    exercise(run())


def test_a_write_dropped_while_the_detach_waits_makes_it_busy(tmp_path):
    async def run():
        async with opened(tmp_path, BURST) as handle:
            processed, handling, release = [], asyncio.Event(), asyncio.Event()

            async def drop_a_write():
                handling.set()
                await release.wait()
                handle.mark_dirty()  # this event's write was refused and dropped

            consumer = asyncio.create_task(_consume_until_paused(handle, processed, pause_after=1,
                                                                 during=drop_a_write))
            try:
                await handling.wait()
                assert handle.clean
                detaching = asyncio.create_task(handle.detach(epoch=1, timeout=2, guarded=True))
                await asyncio.sleep(.1)
                release.set()
                outcome = await detaching
                assert outcome.kind is DetachKind.BUSY
                assert not (handle.run_dir / keeper.DETACH).exists()
            finally:
                output_gate.resume()  # a run that was not handed over is ended on the way out
                consumer.cancel()
                await asyncio.gather(consumer, return_exceptions=True)

    exercise(run())


def test_a_run_that_is_not_clean_is_not_detached(tmp_path):
    async def run():
        async with opened(tmp_path, BURST) as handle:
            processed = []
            consumer = asyncio.create_task(_consume_until_paused(handle, processed, pause_after=4))
            try:
                await eventually(lambda: handle._process.stdout.idle.is_set() and len(processed) == 4)
                handle.mark_dirty()
                outcome = await handle.detach(epoch=1, timeout=.3, guarded=True)
                assert outcome.kind is DetachKind.BUSY
                assert not (handle.run_dir / keeper.DETACH).exists()
            finally:
                output_gate.resume()  # a run that was not handed over is ended on the way out
                consumer.cancel()
                await asyncio.gather(consumer, return_exceptions=True)

    exercise(run())


def test_the_gate_wait_marks_idle_with_what_the_consumer_holds_until_it_goes_on():
    async def run():
        stream = KeptStream()
        stream.feed(0, b'{"n": 0}\n{"n": 1}\n')
        assert await stream.read(9) == b'{"n": 0}\n'
        output_gate.pause()
        waiting = asyncio.create_task(stream.wait_at_gate(4))
        await asyncio.sleep(0)
        # Unread bytes were never delivered: the consumer processed everything before delivered - held.
        assert stream.idle.is_set() and stream.held == 4 and stream.delivered == 9
        output_gate.resume()
        await waiting
        assert not stream.idle.is_set() and stream.held == 0  # it goes on with what it held and what is unread
        assert await stream.read() == b'{"n": 1}\n'

    asyncio.run(run())


class _Pool:
    def __init__(self, events: list, detached: list[str]):
        self.events, self.detached = events, detached

    def fence_kept(self):
        self.events.append("kept fenced")

    async def detach_kept(self, *, epoch, guarded):
        self.events.append(("workers detached", epoch, guarded))
        return {DetachKind.DETACHED: list(self.detached)} if self.detached else {}


class _Explorers:
    def __init__(self, events: list):
        self.events, self.stopped = events, None

    async def detach(self, *, epoch, timeout, guarded, stop):
        self.stopped = stop()
        self.events.append(("explorers detached", epoch, guarded))
        return 0


def _fence(monkeypatch, tmp_path, events, *, kind, detached=("worker-1",), restart_release=None):
    monkeypatch.setattr(proc_tree, "_spawns_fenced", False)
    monkeypatch.setattr(proc_tree, "fence_spawns", lambda: events.append("spawns fenced"))
    monkeypatch.setattr(connection, "fence", lambda: events.append("database fenced"))

    async def end_owned(*, deadline):
        events.append("owned ended")
    monkeypatch.setattr(proc_tree, "end_owned", end_owned)

    async def close(*, handover=False):
        events.append(("proxy closed", handover))

    async def release():
        events.append("lock released")

    lease = SimpleNamespace(loss_kind=kind, epoch=5, release=restart_release or release)
    fence = serve.Fence(exit_now=lambda code: events.append(("exit", code)), runtime_root=tmp_path, lease=lease)
    fence.worker_pool = _Pool(events, list(detached))
    fence.explorers = _Explorers(events)
    fence.recording_proxy = SimpleNamespace(close=close)
    fence.http_server = SimpleNamespace(close_listener=lambda: events.append("listener closed"))
    return fence


async def _finish(fence):
    await fence._ending
    fence._backstop.cancel()


@pytest.mark.parametrize("paused", [True, False])
def test_proof_of_loss_never_hands_runs_over(monkeypatch, tmp_path, paused):
    async def run():
        events = []
        fence = _fence(monkeypatch, tmp_path, events, kind=control.LossKind.PROVEN)
        if paused:
            output_gate.pause()
        fence.lost("health check found no lock")
        assert events == ["spawns fenced", "database fenced", "kept fenced", "listener closed"]
        await _finish(fence)
        assert not any(isinstance(event, tuple) and "detached" in event[0] for event in events)
        assert ("proxy closed", False) in events and events[-1] == ("exit", 75)

    asyncio.run(run())


@pytest.mark.parametrize("detached", [("worker-1",), ()])
def test_an_unconfirmed_loss_hands_clean_runs_over_with_its_own_epoch(monkeypatch, tmp_path, detached):
    async def run():
        events = []
        fence = _fence(monkeypatch, tmp_path, events, kind=control.LossKind.UNCONFIRMED, detached=detached)
        output_gate.pause()  # an unconfirmed loss only comes out of the degraded state
        fence.lost("lock could not be confirmed")
        # The database is fenced at once; the runs stay attached until they are handed over.
        assert events == ["spawns fenced", "database fenced", "listener closed"]
        await _finish(fence)
        handed = [event for event in events if event not in ("owned ended",)]
        assert handed[3:] == [("workers detached", 5, True), ("explorers detached", 5, True), "kept fenced",
                              ("proxy closed", bool(detached)), ("exit", 75)]
        assert fence.explorers.stopped is False

    asyncio.run(run())


def test_an_unconfirmed_loss_with_output_flowing_does_not_hand_over(monkeypatch, tmp_path):
    async def run():
        events = []
        fence = _fence(monkeypatch, tmp_path, events, kind=control.LossKind.UNCONFIRMED)
        fence.lost("lock could not be confirmed")
        assert "kept fenced" in events
        await _finish(fence)
        assert not any(isinstance(event, tuple) and "detached" in event[0] for event in events)

    asyncio.run(run())


def test_a_long_degraded_state_restarts_the_planned_way(monkeypatch, tmp_path):
    async def run():
        events = []
        fence = _fence(monkeypatch, tmp_path, events, kind=None)
        output_gate.pause()
        fence.restart()
        assert events == ["spawns fenced", "listener closed"]
        assert json.loads((tmp_path / overload_recovery.FILE).read_text())["kind"] == "degraded_restart"
        await _finish(fence)
        ordered = [event for event in events[2:] if event != "owned ended"]
        assert ordered == [("workers detached", 5, True), ("explorers detached", 5, True), "database fenced",
                           "kept fenced", ("proxy closed", True), "lock released", ("exit", 75)]
        assert "owned ended" in events

    asyncio.run(run())


def test_proof_of_loss_during_a_restart_stops_the_hand_over(monkeypatch, tmp_path):
    async def run():
        events = []
        fence = _fence(monkeypatch, tmp_path, events, kind=None)
        output_gate.pause()
        fence.restart()
        restarting = fence._ending
        fence.lease.loss_kind = control.LossKind.PROVEN
        fence.lost("lock connection closed")
        assert "kept fenced" in events  # fenced runs cannot detach
        await restarting
        await _finish(fence)
        assert fence.explorers.stopped is True

    asyncio.run(run())


def test_the_lease_restarts_only_after_the_bound_while_a_fresh_connection_shows_it(monkeypatch):
    async def run():
        _fast(monkeypatch)
        monkeypatch.setattr(control, "DEGRADED_RESTART_SECONDS", 0.3)
        holder_checks, restarts, reasons = [], [], []

        async def query(*args):
            await asyncio.sleep(6)

        async def holder():
            holder_checks.append(time.monotonic())
            return 4242

        conn = Mock(fetchval=query, close=AsyncMock(), is_closed=Mock(return_value=False))
        started = time.monotonic()
        lease = _lease(conn, reasons, holder_check=holder)
        lease.on_restart = lambda: restarts.append(time.monotonic())
        try:
            await _until(lambda: restarts, limit=3.0)
            await asyncio.sleep(.1)
            assert len(restarts) == 1 and lease._health_task.done()
            assert restarts[0] - started >= 0.3
            # Confirmed as the holder inside the bound, it stayed degraded first.
            assert sum(check < restarts[0] for check in holder_checks) >= 2
            assert lease.state is control.LeaseState.UNCERTAIN and not reasons
        finally:
            await lease.release()

    asyncio.run(run())


@pytest.mark.parametrize("holder, exits", [(9999, True), (None, True), ("hang", False),
                                           (OSError("connection refused"), False)])
def test_only_a_positive_fresh_read_ends_the_server_with_75(monkeypatch, tmp_path, holder, exits):
    async def run():
        _fast(monkeypatch)
        events, checks = [], []
        fence = _fence(monkeypatch, tmp_path, events, kind=None, detached=())

        async def query(*args):
            await asyncio.sleep(6)  # the lock connection never answers in time

        async def check():
            checks.append(1)
            if holder == "hang":
                await asyncio.sleep(6)
            if isinstance(holder, Exception):
                raise holder
            return holder

        conn = Mock(fetchval=query, close=AsyncMock(), is_closed=Mock(return_value=False),
                    get_server_pid=Mock(return_value=4242))
        lease = control.ControlPlaneLease(conn, fence.lost, holder_check=check)
        fence.lease = lease
        lease._health_task = asyncio.create_task(lease._health())
        try:
            if exits:
                await _until(lambda: ("exit", 75) in events, limit=3.0)
                assert lease.loss_kind is control.LossKind.UNCONFIRMED and len(checks) == 1
            else:
                await _until(lambda: len(checks) >= 3, limit=3.0)
                assert lease.state is control.LeaseState.UNCERTAIN and lease.loss_kind is None
                assert not any(isinstance(event, tuple) and event[0] == "exit" for event in events)
                assert "spawns fenced" not in events and "database fenced" not in events
        finally:
            await lease.release()
            if fence._ending is not None:
                await fence._ending
            if fence._backstop is not None:
                fence._backstop.cancel()

    asyncio.run(run())


def _dead_keeper_dir(root: Path) -> Path:
    directory = root / keeper.RUNS_DIR / "worker-late"
    directory.mkdir(parents=True)
    keeper.write_json(directory / keeper.STATE, {
        "format": keeper.STATE_FORMAT, "keeper_pid": 999999, "keeper_started": "never", "child_pid": None,
        "child_started": None, "state": "exited", "end_reason": "exited", "controller_epoch": 1, "socket": None})
    return directory


@pytest.mark.parametrize("late", [1, 3])
def test_the_start_scan_tolerates_a_late_file_in_a_directory_it_removes(monkeypatch, tmp_path, late, caplog):
    directory = _dead_keeper_dir(tmp_path)
    real, calls = kept_dirs.shutil.rmtree, []

    def rmtree(path, *args, **kwargs):
        calls.append(path)
        if len(calls) <= late:
            raise OSError(errno.ENOTEMPTY, "Directory not empty", str(path))
        real(path, *args, **kwargs)

    monkeypatch.setattr(kept_dirs, "shutil", SimpleNamespace(rmtree=rmtree))
    scan = asyncio.run(kept_dirs.scan_at_start(tmp_path))
    assert scan.released == 1
    assert directory.exists() is (late == 3)
    assert ("for the next start's scan" in caplog.text) is (late == 3)


def test_the_start_scan_still_fails_on_other_removal_errors(monkeypatch, tmp_path):
    _dead_keeper_dir(tmp_path)

    def rmtree(path, *args, **kwargs):
        raise PermissionError(errno.EACCES, "Permission denied", str(path))

    monkeypatch.setattr(kept_dirs, "shutil", SimpleNamespace(rmtree=rmtree))
    with pytest.raises(PermissionError):
        asyncio.run(kept_dirs.scan_at_start(tmp_path))
