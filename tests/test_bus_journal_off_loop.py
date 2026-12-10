"""The message journal's delivered marks, replay and compaction never run on the event loop.

On a slow filesystem every ``open()`` held the whole loop for 0.2-0.5 s, and a mark is written for each message a
Manager, a channel or a Planner takes. Each site test wraps the journal's blocking operations, notes the thread of
every call and checks that the loop thread made none while the same calls did happen (so the wrapper is proven to
see them). The ordering tests pin the contract that moved with the IO: a mark is on disk before it counts, marks
for one journal never interleave, and compaction never loses a mark.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from looper.agents import bus as bus_module
from looper.agents.bus import CONSUMED_INTO, MessageBus, MessageJournal
from looper.agents.message import (
    MANAGER_ADDRESS,
    MessageEnvelope,
    MessageType,
    channel_address,
    planner_address,
)

_OPERATIONS = ("mark_delivered", "mark_delivered_many", "transition", "undelivered", "compact")


class _Threads:
    """The thread of every blocking journal operation."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.loop_thread: int | None = None
        self.on_loop: list[str] = []
        self.seen: set[str] = set()
        for name in _OPERATIONS:
            monkeypatch.setattr(MessageJournal, name, self._wrap(name, getattr(MessageJournal, name)))

    def _wrap(self, name: str, real: Any) -> Any:
        def call(*args: Any, **kwargs: Any) -> Any:
            self.seen.add(name)
            if threading.get_ident() == self.loop_thread:
                self.on_loop.append(name)
            return real(*args, **kwargs)

        return call

    def assert_off_loop(self, *expected: str) -> None:
        assert self.on_loop == []
        assert set(expected) <= self.seen


def _user(target: Any = MANAGER_ADDRESS) -> MessageEnvelope:
    return MessageEnvelope.create(source=channel_address("web"), target=target,
                                  message_type=MessageType.USER_MESSAGE, payload={"text": "hi"})


def _delivered_lines(root: Path) -> list[str]:
    path = root / ".local" / "agent-bus" / "delivered.txt"
    return path.read_text().split() if path.exists() else []


def _run(coro: Any) -> None:
    asyncio.run(coro)


def test_settle_marks_off_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    threads = _Threads(monkeypatch)

    async def run() -> None:
        bus = MessageBus(tmp_path)
        await bus.start()
        envelope = _user()
        await bus.publish(envelope)
        threads.loop_thread = threading.get_ident()
        await bus.settle(envelope.message_id)
        threads.loop_thread = None
        assert _delivered_lines(tmp_path) == [envelope.message_id]
        await bus.shutdown()

    _run(run())
    threads.assert_off_loop("mark_delivered")


def test_settle_handled_marks_off_the_loop_and_skips_a_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    threads = _Threads(monkeypatch)

    async def run() -> None:
        bus = MessageBus(tmp_path)
        await bus.start()
        envelope = _user()
        status = MessageEnvelope.create(source=MANAGER_ADDRESS, target=channel_address("web"),
                                        message_type=MessageType.STATUS_UPDATE, payload={})
        await bus.publish(envelope)
        threads.loop_thread = threading.get_ident()
        await bus.settle_handled(status)  # transient: never journaled, never marked
        assert _delivered_lines(tmp_path) == []
        await bus.settle_handled(envelope)
        threads.loop_thread = None
        assert _delivered_lines(tmp_path) == [envelope.message_id]
        await bus.shutdown()

    _run(run())
    threads.assert_off_loop("mark_delivered")


def test_subscribe_marks_after_the_yield_off_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    threads = _Threads(monkeypatch)

    async def run() -> None:
        bus = MessageBus(tmp_path)
        await bus.start()
        envelope = _user()
        await bus.publish(envelope)
        threads.loop_thread = threading.get_ident()
        reader = bus.subscribe("manager")
        assert await anext(reader) == envelope
        assert _delivered_lines(tmp_path) == []  # taken, not yet settled
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(anext(reader), 0.3)  # resuming marks the first, then waits for the next
        threads.loop_thread = None
        assert _delivered_lines(tmp_path) == [envelope.message_id]
        await bus.shutdown()

    _run(run())
    threads.assert_off_loop("mark_delivered")


def test_drain_queue_marks_off_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    threads = _Threads(monkeypatch)

    async def run() -> None:
        bus = MessageBus(tmp_path)
        await bus.start()
        first, second = _user(), _user()
        await bus.publish(first)
        await bus.publish(second)
        threads.loop_thread = threading.get_ident()
        assert await bus.drain_queue("manager") == [first, second]
        threads.loop_thread = None
        assert _delivered_lines(tmp_path) == [first.message_id, second.message_id]
        await bus.shutdown()

    _run(run())
    threads.assert_off_loop("mark_delivered_many")


def test_a_consumer_takes_delivery_off_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    threads = _Threads(monkeypatch)

    async def run() -> None:
        bus = MessageBus(tmp_path)
        await bus.start()
        bus.subscribe_topic(MessageType.USER_MESSAGE, lambda envelope: True, consumes=True)
        envelope = _user()
        threads.loop_thread = threading.get_ident()
        await bus.publish(envelope)
        threads.loop_thread = None
        assert _delivered_lines(tmp_path) == [envelope.message_id]
        assert bus.pending_count("manager") == 0
        await bus.shutdown()

    _run(run())
    threads.assert_off_loop("mark_delivered")


def test_start_and_shutdown_replay_and_compact_off_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    journal = MessageJournal(tmp_path / ".local" / "agent-bus")
    dropped = _user(planner_address("t1"))
    consumed = _user()
    consumed.metadata[CONSUMED_INTO] = "turn-1"
    kept = _user()
    for envelope in (dropped, consumed, kept):
        journal.append(envelope)
    threads = _Threads(monkeypatch)

    async def run() -> None:
        threads.loop_thread = threading.get_ident()
        bus = MessageBus(tmp_path)
        await bus.start()
        assert bus.pending_count("manager") == 1  # only the message nobody took is replayed
        await bus.shutdown()
        threads.loop_thread = None

    _run(run())
    threads.assert_off_loop("transition", "undelivered", "mark_delivered", "compact")


def test_concurrent_marks_for_one_journal_never_overlap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    active, peak, order = 0, 0, []
    guard = threading.Lock()
    real = MessageJournal.mark_delivered

    def slow(self: MessageJournal, message_id: str) -> None:
        nonlocal active, peak
        with guard:
            active += 1
            peak = max(peak, active)
        time.sleep(0.02)
        real(self, message_id)
        with guard:
            active -= 1
            order.append(message_id)

    monkeypatch.setattr(MessageJournal, "mark_delivered", slow)
    ids = [f"m{i}" for i in range(12)]

    async def run() -> None:
        bus = MessageBus(tmp_path)
        await bus.start()
        tasks = []
        for message_id in ids:
            tasks.append(asyncio.ensure_future(bus.settle(message_id)))
            await asyncio.sleep(0)  # each reaches its turn before the next is created
        await asyncio.gather(*tasks)
        await bus.shutdown()

    _run(run())
    assert peak == 1
    assert order == ids  # the order the writes happened is the order they were issued


def test_a_mark_is_not_reported_before_it_is_durable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    journal = MessageJournal(tmp_path / "bus")
    envelope = _user()
    journal.append(envelope)
    started, release = threading.Event(), threading.Event()
    real = MessageJournal.mark_delivered

    def gated(self: MessageJournal, message_id: str) -> None:
        started.set()
        release.wait(5)
        real(self, message_id)

    monkeypatch.setattr(MessageJournal, "mark_delivered", gated)

    async def run() -> None:
        marking = asyncio.ensure_future(journal.mark_delivered_async(envelope.message_id))
        await asyncio.to_thread(started.wait, 5)
        assert not marking.done()  # the write is under way: nothing reports the message delivered
        assert envelope.message_id not in journal._delivered
        release.set()
        await marking
        assert envelope.message_id in journal._delivered

    _run(run())


def test_a_failed_write_leaves_the_message_undelivered(tmp_path: Path) -> None:
    journal = MessageJournal(tmp_path / "bus")
    envelope = _user()
    journal.append(envelope)
    (tmp_path / "bus" / "delivered.txt").mkdir()  # the append cannot open it

    async def run() -> None:
        with pytest.raises(OSError):
            await journal.mark_delivered_async(envelope.message_id)

    _run(run())
    assert envelope.message_id not in journal._delivered
    assert [e.message_id for e in journal.undelivered()] == [envelope.message_id]


def test_a_crash_between_the_write_and_the_memory_update_replays_consistently(tmp_path: Path) -> None:
    """The line is durable, the process dies before the in-memory set changed: the restart reads the line."""
    root = tmp_path / "bus"
    journal = MessageJournal(root)
    delivered, pending = _user(), _user()
    journal.append(delivered)
    journal.append(pending)

    class Crashing(set):
        def add(self, item: Any) -> None:
            raise SystemExit("crash")

    journal._delivered = Crashing()

    async def run() -> None:
        with pytest.raises(SystemExit):
            await journal.mark_delivered_async(delivered.message_id)

    _run(run())
    restarted = MessageJournal(root)
    assert [e.message_id for e in restarted.undelivered()] == [pending.message_id]
    restarted.compact()
    assert [json.loads(line)["message_id"] for line in (root / "journal.jsonl").read_text().splitlines()] == [
        pending.message_id]


def test_compaction_never_loses_a_mark_that_races_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    real_compact, real_mark = MessageJournal.compact, MessageJournal.mark_delivered
    inside = threading.Event()

    def compact(self: MessageJournal) -> None:
        events.append("compact-start")
        inside.set()
        time.sleep(0.15)
        real_compact(self)
        events.append("compact-end")

    def mark(self: MessageJournal, message_id: str) -> None:
        events.append("mark")
        real_mark(self, message_id)

    monkeypatch.setattr(MessageJournal, "compact", compact)
    monkeypatch.setattr(MessageJournal, "mark_delivered", mark)

    async def run() -> None:
        journal = MessageJournal(tmp_path / "bus")
        envelope = _user()
        journal.append(envelope)
        compacting = asyncio.ensure_future(journal.run_exclusive(journal.compact))
        await asyncio.to_thread(inside.wait, 5)
        marking = asyncio.ensure_future(journal.mark_delivered_async(envelope.message_id))
        await asyncio.gather(compacting, marking)
        assert events == ["compact-start", "compact-end", "mark"]
        assert envelope.message_id in _delivered_lines_of(journal)

    _run(run())


def _delivered_lines_of(journal: MessageJournal) -> list[str]:
    return journal._delivered_path().read_text().split()


def test_journal_writes_are_counted_per_window(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
                                               tmp_path: Path) -> None:
    rate = bus_module._WriteRate()
    monkeypatch.setattr(bus_module, "WRITES", rate)
    journal = MessageJournal(tmp_path / "bus")
    envelope = _user()
    journal.append(envelope)
    journal.mark_delivered(envelope.message_id)
    assert rate._counts == {"append": 1, "delivered": 1}
    monkeypatch.setattr(rate, "WINDOW", 0.0)
    with caplog.at_level(logging.INFO, logger="looper.agents.bus"):
        journal.mark_delivered("another")
    assert any("1 appended, 2 marked delivered" in record.getMessage() for record in caplog.records)
    assert rate._counts == {"append": 0, "delivered": 0}


def test_a_consumed_message_notifies_observers_before_its_mark(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []
    entered, release = threading.Event(), threading.Event()
    real = MessageJournal.mark_delivered

    def mark(self: MessageJournal, message_id: str) -> None:
        order.append("mark")
        entered.set()
        release.wait(5)
        real(self, message_id)

    monkeypatch.setattr(MessageJournal, "mark_delivered", mark)

    async def run() -> None:
        bus = MessageBus(tmp_path)
        await bus.start()
        bus.subscribe_topic(MessageType.USER_MESSAGE, lambda envelope: True, consumes=True)
        bus.subscribe_topic(MessageType.USER_MESSAGE, lambda envelope: order.append("observer"))
        publisher = asyncio.ensure_future(bus.publish(_user()))
        for _ in range(500):
            if entered.is_set():
                break
            await asyncio.sleep(0.01)
        assert entered.is_set()
        publisher.cancel()  # the publisher goes away while its mark is being written
        release.set()
        await asyncio.gather(publisher, return_exceptions=True)
        await bus.shutdown()

    _run(run())
    assert order == ["observer", "mark"]


def test_a_batched_mark_is_one_write_and_idempotent_per_id(tmp_path: Path) -> None:
    journal = MessageJournal(tmp_path / "bus")
    first, second, third = _user(), _user(), _user()
    for envelope in (first, second, third):
        journal.append(envelope)

    async def run() -> None:
        await journal.mark_delivered_many_async([first.message_id, second.message_id])
        await journal.mark_delivered_many_async([])

    _run(run())
    assert (tmp_path / "bus" / "delivered.txt").read_text().split() == [first.message_id, second.message_id]
    assert [e.message_id for e in journal.undelivered()] == [third.message_id]


def test_a_mark_taken_without_waiting_is_written_before_shutdown_returns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Write-through settlement does not report delivered before ``delivered.txt`` flushes; once flushed a fresh
    journal reads the mark, and shutdown waits for an in-flight batch."""
    async def run() -> None:
        bus = MessageBus(tmp_path)
        first, second = _user(), _user()
        bus.journal.append(first)
        bus.journal.append(second)
        entered = threading.Event()
        release = threading.Event()
        real = MessageJournal.mark_delivered_many

        def held(self: MessageJournal, ids: Any) -> None:
            entered.set()
            assert release.wait(5)
            real(self, ids)

        monkeypatch.setattr(MessageJournal, "mark_delivered_many", held)
        settlement = bus.settle_soon([first.message_id])
        assert settlement is not None
        await asyncio.to_thread(entered.wait, 5)
        assert not settlement.done and not settlement.ok
        assert [e.message_id for e in bus.journal.undelivered()] == [first.message_id, second.message_id]
        assert [e.message_id for e in MessageJournal(tmp_path / ".local" / "agent-bus").undelivered()] == [
            first.message_id, second.message_id]
        release.set()
        assert await settlement is True
        assert settlement.done and settlement.ok
        assert [e.message_id for e in MessageJournal(tmp_path / ".local" / "agent-bus").undelivered()] == [
            second.message_id]
        await bus.shutdown()
        assert [e.message_id for e in MessageJournal(tmp_path / ".local" / "agent-bus").undelivered()] == [
            second.message_id]

    _run(run())


def test_draining_an_empty_queue_does_not_yield_the_event_loop(tmp_path: Path) -> None:
    """Nothing to mark means no hop to the file-IO pool: a caller that drains an empty queue (a task assignment)
    keeps the loop, as it did when the drain was synchronous."""
    async def run() -> None:
        bus = MessageBus(tmp_path)
        ran: list[str] = []
        asyncio.get_running_loop().call_soon(ran.append, "other")
        assert await bus.drain_queue("nobody") == []
        assert ran == []  # the other callback has not had a turn
        await asyncio.sleep(0)
        assert ran == ["other"]

    _run(run())


def test_wait_for_delivered_returns_after_every_queued_mark(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The barrier a strict ``undelivered`` read awaits: a fire-and-forget stop mark and a handled message's mark
    are both on disk (and in memory) when it returns, even while each write is held on the pool in turn."""
    async def run() -> None:
        bus = MessageBus(tmp_path)
        first, second = _user(), _user()
        bus.journal.append(first)
        bus.journal.append(second)
        entered = threading.Event()
        release = threading.Event()
        real_many = MessageJournal.mark_delivered_many
        real_one = MessageJournal.mark_delivered

        def held_many(self: MessageJournal, ids: Any) -> None:
            entered.set()
            release.wait(5)
            real_many(self, ids)

        def held_one(self: MessageJournal, message_id: str) -> None:
            release.wait(5)
            real_one(self, message_id)

        monkey = pytest.MonkeyPatch()
        monkey.setattr(MessageJournal, "mark_delivered_many", held_many)
        monkey.setattr(MessageJournal, "mark_delivered", held_one)
        try:
            bus.settle_soon([first.message_id])  # stop path: not awaited
            handled = asyncio.ensure_future(bus.settle_handled(second))
            await asyncio.to_thread(entered.wait, 5)
            assert [e.message_id for e in bus.journal.undelivered()] == [first.message_id, second.message_id]  # not flushed yet
            barrier = asyncio.ensure_future(bus.wait_for_delivered())
            await asyncio.sleep(0.2)
            assert not barrier.done()  # the held writes have not run yet
            release.set()
            await barrier
            await handled
        finally:
            monkey.undo()
        assert [e.message_id for e in bus.journal.undelivered()] == []
        assert _delivered_lines(tmp_path) == [first.message_id, second.message_id]
        await bus.shutdown()

    _run(run())


def test_a_queued_mark_lands_on_disk_before_shutdown_returns(tmp_path: Path) -> None:
    """Read back with a fresh journal (a restart without compaction): the mark is on disk, and shutdown waited for a
    write that was held on the pool."""
    async def run() -> None:
        bus = MessageBus(tmp_path)
        first, second = _user(), _user()
        bus.journal.append(first)
        bus.journal.append(second)
        release = threading.Event()
        real = MessageJournal.mark_delivered_many

        def held(self: MessageJournal, ids: Any) -> None:
            release.wait(5)
            real(self, ids)

        monkey = pytest.MonkeyPatch()
        monkey.setattr(MessageJournal, "mark_delivered_many", held)
        try:
            bus.settle_soon([first.message_id])
            shutdown = asyncio.ensure_future(bus.shutdown())
            await asyncio.sleep(0.2)
            assert not shutdown.done()  # waiting for the held write
            release.set()
            await shutdown
        finally:
            monkey.undo()
        restarted = MessageJournal(tmp_path / ".local" / "agent-bus")
        assert [e.message_id for e in restarted.undelivered()] == [second.message_id]

    _run(run())


def test_write_through_settlement_failure_keeps_state_until_shutdown_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed marker append reports False, keeps reply progress intact, and retries on graceful shutdown."""
    async def run() -> None:
        bus = MessageBus(tmp_path)
        await bus.start()
        first, second = _user(), _user()
        await bus.publish(first)
        await bus.publish(second)
        bus.note_send_returned(first.message_id)
        bus.note_reply_part(first.message_id, "text")
        bus.note_reply_part_stage(first.message_id, "card:0", "in_flight")
        calls = 0
        real = MessageJournal.mark_delivered_many

        def fail_once(self: MessageJournal, ids: Any) -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OSError("synthetic write failure")
            real(self, ids)

        monkeypatch.setattr(MessageJournal, "mark_delivered_many", fail_once)
        settlement = bus.settle_soon([first.message_id])
        assert await settlement is False
        assert settlement.done and not settlement.ok
        assert first.message_id not in bus.journal._delivered
        assert first.message_id in bus._send_returned
        assert bus._reply_parts.get(first.message_id) == {"text"}
        assert bus._reply_part_stages.get(first.message_id) == {"card:0": "in_flight"}
        assert [e.message_id for e in MessageJournal(tmp_path / ".local" / "agent-bus").undelivered()] == [
            first.message_id, second.message_id]
        await bus.shutdown()
        assert calls == 2
        assert [e.message_id for e in MessageJournal(tmp_path / ".local" / "agent-bus").undelivered()] == [
            second.message_id]

    _run(run())


def test_write_through_settlement_empty_batch_does_no_io(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    def fail_if_called(self: MessageJournal, ids: Any) -> None:
        nonlocal calls
        calls += 1
        raise AssertionError("empty batch must not touch the journal")

    monkeypatch.setattr(MessageJournal, "mark_delivered_many", fail_if_called)

    async def run() -> None:
        bus = MessageBus(tmp_path)
        ran: list[str] = []
        asyncio.get_running_loop().call_soon(ran.append, "other")
        settlement = bus.settle_soon([])
        assert settlement.done and settlement.ok
        assert await settlement is True
        assert ran == []  # no hop to the pool
        assert not (tmp_path / ".local" / "agent-bus" / "delivered.txt").exists()
        await bus.shutdown()

    _run(run())
    assert calls == 0


def test_write_through_settlement_survives_caller_cancel_and_races_compact_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling the awaiting caller before the path lock is acquired still flushes after an in-flight compact."""
    async def run() -> None:
        bus = MessageBus(tmp_path)
        first, second = _user(), _user()
        bus.journal.append(first)
        bus.journal.append(second)
        bus.journal.transition()
        compacting = asyncio.Event()
        release = threading.Event()
        real_replace = bus.journal._replace
        loop = asyncio.get_running_loop()

        def paused_replace(path: Path, text: str) -> None:
            loop.call_soon_threadsafe(compacting.set)
            assert release.wait(5)
            real_replace(path, text)

        monkeypatch.setattr(bus.journal, "_replace", paused_replace)
        compact_task = asyncio.create_task(bus.journal.run_exclusive(bus.journal.compact))
        await compacting.wait()
        settlement = bus.settle_soon([first.message_id])
        waiter = asyncio.create_task(settlement.wait())
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        release.set()
        await compact_task
        assert await settlement is True
        restarted = MessageJournal(tmp_path / ".local" / "agent-bus")
        assert [e.message_id for e in restarted.undelivered()] == [second.message_id]
        await bus.shutdown()

    _run(run())


@pytest.mark.parametrize("phase", ["after_marker_on_disk", "before_marker_on_disk"])
def test_sigkill_around_write_through_marker_decides_replay(tmp_path: Path, phase: str) -> None:
    """A real SIGKILL after the marker is flushed suppresses replay; before flush, replay happens as today."""
    import signal
    import subprocess
    import sys

    ready = tmp_path / "ready.txt"
    child_code = """
import asyncio, pathlib, sys, threading
from looper.agents.bus import MessageBus, MessageJournal
from looper.agents.message import MANAGER_ADDRESS, MessageEnvelope, MessageType, channel_address

root = pathlib.Path(sys.argv[1])
ready = pathlib.Path(sys.argv[2])
phase = sys.argv[3]

async def main() -> None:
    bus = MessageBus(root)
    await bus.start()
    env = MessageEnvelope.create(
        source=MANAGER_ADDRESS,
        target=channel_address("web"),
        message_type=MessageType.AGENT_REPLY,
        payload={"text": "sigkill-probe"},
    )
    await bus.publish(env)
    if phase == "after_marker_on_disk":
        assert await bus.settle_soon([env.message_id]) is True
        ready.write_text(env.message_id, encoding="utf-8")
        await asyncio.Event().wait()
    else:
        entered = threading.Event()
        hold = threading.Event()
        real = MessageJournal.mark_delivered_many
        def blocked(self, ids):
            entered.set()
            hold.wait(30)
            real(self, ids)
        MessageJournal.mark_delivered_many = blocked
        bus.settle_soon([env.message_id])
        await asyncio.to_thread(entered.wait, 5)
        ready.write_text(env.message_id, encoding="utf-8")
        await asyncio.Event().wait()

asyncio.run(main())
"""
    proc = subprocess.Popen([sys.executable, "-c", child_code, str(tmp_path), str(ready), phase])
    try:
        deadline = time.monotonic() + 10.0
        while not ready.exists() or not ready.read_text(encoding="utf-8"):
            assert proc.poll() is None, f"child exited early with code {proc.returncode}"
            assert time.monotonic() < deadline, "timed out waiting for child barrier"
            time.sleep(0.01)
        message_id = ready.read_text(encoding="utf-8").strip()
        proc.send_signal(signal.SIGKILL)
        proc.wait(timeout=5)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    async def verify() -> list[str]:
        restarted = MessageBus(tmp_path)
        await restarted.start()
        replayed = [env.message_id for env in restarted.take_queue("channel-web")]
        await restarted.shutdown()
        return replayed

    replayed = asyncio.run(verify())
    if phase == "after_marker_on_disk":
        assert replayed == []
    else:
        assert replayed == [message_id]


def test_shutdown_waits_for_cancelled_delivered_write_even_without_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A bus that was never started still drains in-flight delivered marks before shutdown returns,
    so temporary directory cleanup cannot race a late write into agent-bus/."""
    import shutil

    async def run() -> None:
        root = tmp_path / "ephemeral"
        root.mkdir()
        bus = MessageBus(root)
        envelope = _user()
        await bus.publish(envelope)
        entered = threading.Event()
        release = threading.Event()
        real = MessageJournal.mark_delivered

        def held(self: MessageJournal, message_id: str) -> None:
            entered.set()
            release.wait(5)
            real(self, message_id)

        monkeypatch.setattr(MessageJournal, "mark_delivered", held)
        marking = asyncio.create_task(bus.settle_handled(envelope))
        await asyncio.to_thread(entered.wait, 5)
        marking.cancel()
        await asyncio.gather(marking, return_exceptions=True)

        shutdown = asyncio.create_task(bus.shutdown())
        await asyncio.sleep(0.1)
        assert not shutdown.done()
        release.set()
        await shutdown
        shutil.rmtree(root)
        assert not root.exists()

    _run(run())


def test_wait_for_delivered_and_shutdown_do_not_livelock_on_done_settling_task(tmp_path: Path) -> None:
    """An already-done task still in ``_settling`` before its done-callback runs must not spin the loop."""
    async def run() -> None:
        bus = MessageBus(tmp_path)
        await bus.start()
        first, second = _user(), _user()
        await bus.publish(first)
        await bus.publish(second)

        first_settlement = bus.settle_soon([first.message_id])
        assert await first_settlement is True
        first_task = first_settlement._task
        assert first_task is not None and first_task.done()
        # Same-tick state: task finished before loop.call_soon ran its _settling.discard callback.
        bus._settling.add(first_task)
        asyncio.get_running_loop().call_soon(bus._settling.discard, first_task)
        assert first_task in bus._settling and first_task.done()
        async with asyncio.timeout(1.0):
            await bus.wait_for_delivered()
        assert first_task not in bus._settling

        second_settlement = bus.settle_soon([second.message_id])
        assert await second_settlement is True
        second_task = second_settlement._task
        assert second_task is not None and second_task.done()
        bus._settling.add(second_task)
        asyncio.get_running_loop().call_soon(bus._settling.discard, second_task)
        assert second_task in bus._settling and second_task.done()
        async with asyncio.timeout(1.0):
            await bus.shutdown()
        assert second_task not in bus._settling
        assert MessageJournal(tmp_path / ".local" / "agent-bus").undelivered() == []

    _run(run())


def test_cancelling_wait_for_delivered_does_not_cancel_inflight_settlement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling a caller of ``wait_for_delivered`` shields bus-owned settlement writes."""
    async def run() -> None:
        bus = MessageBus(tmp_path)
        await bus.start()
        envelope = _user()
        await bus.publish(envelope)
        entered = threading.Event()
        release = threading.Event()
        real = MessageJournal.mark_delivered_many

        def held(self: MessageJournal, ids: Any) -> None:
            entered.set()
            assert release.wait(5)
            real(self, ids)

        monkeypatch.setattr(MessageJournal, "mark_delivered_many", held)
        settlement = bus.settle_soon([envelope.message_id])
        waiter = asyncio.create_task(bus.wait_for_delivered())
        await asyncio.to_thread(entered.wait, 5)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        release.set()
        assert await settlement is True
        assert _delivered_lines(tmp_path) == [envelope.message_id]
        await bus.shutdown()

    _run(run())
