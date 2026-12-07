"""A stop landing after a channel finished sending a message, and before the message was marked delivered, must not
make a restart send it a second time (the Lark, Telegram and Web outbound loops).

The stand-in for ``deliver`` (where each adapter talks to its network) records the send and, as the send returns
success, cancels the outbound loop task: the cancellation lands at the loop's first suspension after the send. Where
that is depends on the case:

- ``mark-waits-for-journal``: another journal write holds the journal's ordered file-IO lock, so a mark that awaits the
  journal waits for the lock and the stop lands before its write was handed over.
- ``bookkeeping-suspends``: the bookkeeping after the send (``record_reply``, a chat-history write) suspends and the
  stop lands there (Lark and Telegram; Web has no step after the send).

Restart: a new bus and a new adapter on the same runtime root, after the first bus's graceful shutdown or (``crash``)
after the first bus's queued journal writes landed, without its shutdown. No sleeps: every wait is on an explicit
event, bounded by ``asyncio.timeout``.
"""

from __future__ import annotations

import asyncio
import importlib
import threading
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from lark_cli_stand_in import BOT_OPEN_ID, OPEN_ID
from looper.agents.bus import MessageBus, MessageJournal
from looper.agents.channels.allowlist import SenderAllowlist
from looper.agents.channels.base import DeliveryReceipt
from looper.agents.message import MANAGER_ADDRESS, MessageEnvelope, MessageType, channel_address

_BOUND = 10.0  # seconds: the bound of a wait on an explicit event; never reached when the code is right

CASES = [(kind, window, restart)
         for kind in ("lark", "telegram", "web")
         for window in ("mark-waits-for-journal", "bookkeeping-suspends")
         for restart in ("graceful", "crash")
         if not (kind == "web" and window == "bookkeeping-suspends")]


def _adapter(kind: str, runtime_root: Path) -> Any:
    if kind == "lark":
        from looper.agents.channels.lark import LarkChannelAdapter
        return LarkChannelAdapter(profile="", runtime_root=runtime_root, bot_open_id=BOT_OPEN_ID,
                                  allowlist=SenderAllowlist("channel-lark", frozenset({OPEN_ID})))
    if kind == "telegram":
        from looper.agents.channels.telegram import TelegramChannelAdapter
        adapter = TelegramChannelAdapter(bot_token="0:not-a-token",
                                         allowlist=SenderAllowlist("channel-telegram", frozenset({"7"})))
        adapter._app = SimpleNamespace(bot=None)
        return adapter
    from looper.agents.channels.web import WebChannelAdapter
    return WebChannelAdapter()


def _stand_in(adapter: Any, sends: list[str], sent: asyncio.Event,
              after_send: Callable[[], Awaitable[None]] | None = None) -> None:
    """Replace ``deliver`` with a transport that records each send; ``after_send`` runs once the send finished."""
    async def deliver(envelope: MessageEnvelope) -> DeliveryReceipt:
        sends.append(envelope.message_id)
        sent.set()
        if after_send is not None:
            await after_send()
        return DeliveryReceipt(channel=adapter.channel_type, success=True, external_id="om_synthetic")
    adapter.deliver = deliver


@pytest.mark.parametrize(("kind", "window", "restart"), CASES)
def test_a_message_sent_as_the_loop_stopped_is_not_sent_again_after_a_restart(
        tmp_path: Path, lark_cli_stand_in: Path, monkeypatch: pytest.MonkeyPatch,
        kind: str, window: str, restart: str) -> None:
    if window == "bookkeeping-suspends":
        async def suspending_record_reply(*args: Any, **kwargs: Any) -> None:
            await asyncio.Event().wait()  # never set: the stop lands here
        monkeypatch.setattr(importlib.import_module(f"looper.agents.channels.{kind}"), "record_reply",
                            suspending_record_reply)

    async def main() -> None:
        sends: list[str] = []
        release = threading.Event()  # ends the journal write that holds the journal's lock
        held: list[asyncio.Task[Any]] = []
        bus1 = MessageBus(runtime_root=tmp_path)
        await bus1.start()
        adapter = _adapter(kind, tmp_path)
        adapter._bus, adapter._running = bus1, True
        outbound: list[asyncio.Task[None]] = []

        async def stop_after_send() -> None:
            if window == "mark-waits-for-journal":
                loop = asyncio.get_running_loop()
                holding = asyncio.Event()

                def blocked() -> None:
                    loop.call_soon_threadsafe(holding.set)
                    release.wait(_BOUND)
                held.append(asyncio.create_task(bus1.journal.run_exclusive(blocked)))
                await holding.wait()  # the other write runs in the pool and holds the journal's lock
            outbound[0].cancel()  # the stop: lands at the loop's first suspension after this send returned

        _stand_in(adapter, sends, asyncio.Event(), stop_after_send)
        envelope = MessageEnvelope.create(
            source=MANAGER_ADDRESS, target=channel_address(kind, adapter.channel_id),
            message_type=MessageType.AGENT_REPLY, payload={"text": "synthetic reply"},
            metadata={"reply_route": {"chat_id": "oc_synthetic"}})
        await bus1.publish(envelope)
        outbound.append(asyncio.create_task(adapter._outbound_loop()))
        try:
            async with asyncio.timeout(_BOUND):
                await asyncio.wait(outbound)
        finally:
            release.set()
            await asyncio.gather(*held)
        assert sends == [envelope.message_id]
        if restart == "graceful":
            await bus1.shutdown()
        else:  # a crash after the journal writes already queued landed: no compaction, delivered.txt decides
            await bus1.journal.run_exclusive(lambda: None)

        bus2 = MessageBus(runtime_root=tmp_path)
        again = _adapter(kind, tmp_path)
        again._bus, again._running = bus2, True
        resent = asyncio.Event()
        _stand_in(again, sends, resent)
        try:
            await bus2.start()  # queues a replay synchronously
            if bus2.pending_count(again.channel_id):
                loop_task = asyncio.create_task(again._outbound_loop())
                try:
                    async with asyncio.timeout(_BOUND):
                        await resent.wait()
                finally:
                    loop_task.cancel()
                    await asyncio.wait({loop_task})
            assert sends == [envelope.message_id], f"{kind} sent the message {len(sends)} times"
            assert bus2.journal.undelivered() == []
        finally:
            await bus2.shutdown()
            if restart == "crash":
                await bus1.shutdown()

    asyncio.run(main())


def test_startup_shutdown_retries_returned_send_mark_after_compaction(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Compaction captured its input before the returned send was marked, and the queued mark fails."""
    async def main() -> None:
        bus = MessageBus(tmp_path)
        envelope = MessageEnvelope.create(
            source=MANAGER_ADDRESS, target=channel_address("web"), message_type=MessageType.AGENT_REPLY,
            payload={"text": "already sent"})
        journal = bus.journal
        journal.append(envelope)
        journal.transition()
        replacing = asyncio.Event()
        release = threading.Event()
        replace = journal._replace
        loop = asyncio.get_running_loop()
        marks = 0
        mark = journal.mark_delivered_many

        def pause_compaction(path: Path, text: str) -> None:
            loop.call_soon_threadsafe(replacing.set)
            assert release.wait(_BOUND)
            replace(path, text)

        def fail_first_mark(ids: tuple[str, ...]) -> None:
            nonlocal marks
            marks += 1
            if marks == 1:
                raise OSError("synthetic failure writing the first mark")
            mark(ids)

        monkeypatch.setattr(journal, "_replace", pause_compaction)
        monkeypatch.setattr(journal, "mark_delivered_many", fail_first_mark)
        starting = asyncio.create_task(bus.start())
        try:
            async with asyncio.timeout(_BOUND):
                await replacing.wait()
                bus.note_send_returned(envelope.message_id)
                bus.mark_send_returned()
        finally:
            release.set()
            await starting
            await bus.shutdown()
        assert MessageJournal(journal._dir).undelivered() == []

    asyncio.run(main())


def test_startup_shutdown_does_not_rewrite_succeeded_returned_send_and_saves_other_parts(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A returned send whose first write succeeded is not rewritten at shutdown; unsettled parts stay saved."""
    async def main() -> None:
        bus = MessageBus(tmp_path)
        settled_env = MessageEnvelope.create(
            source=MANAGER_ADDRESS, target=channel_address("web"), message_type=MessageType.AGENT_REPLY,
            payload={"text": "already sent"})
        partial_env = MessageEnvelope.create(
            source=MANAGER_ADDRESS, target=channel_address("lark"), message_type=MessageType.AGENT_REPLY,
            payload={"text": "still partial"})
        journal = bus.journal
        journal.append(settled_env)
        journal.append(partial_env)
        journal.transition()
        marks = 0
        real_mark = journal.mark_delivered_many

        def count_marks(ids: tuple[str, ...]) -> None:
            nonlocal marks
            marks += 1
            real_mark(ids)

        monkeypatch.setattr(journal, "mark_delivered_many", count_marks)
        await bus.start()
        bus.note_send_returned(settled_env.message_id)
        bus.note_reply_part(partial_env.message_id, "text")
        bus.note_reply_part_stage(partial_env.message_id, "card:0", "in_flight")
        bus.mark_send_returned()
        await bus.shutdown()
        assert marks == 1
        remaining = MessageJournal(journal._dir).undelivered()
        assert [e.message_id for e in remaining] == [partial_env.message_id]
        assert remaining[0].metadata["delivered_reply_parts"] == ["text"]
        assert remaining[0].metadata["reply_part_stages"] == {"card:0": "in_flight"}

    asyncio.run(main())


@pytest.mark.parametrize("kind", ["lark", "telegram", "web"])
def test_outbound_loop_waits_for_marker_flush_before_post_processing_and_next_send(
        tmp_path: Path, lark_cli_stand_in: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    """An outbound loop must not run post-processing or send the next envelope until ``delivered.txt`` flushes."""
    recorded: list[str] = []
    recorded_first = asyncio.Event()
    if kind != "web":
        async def fake_record_reply(channel: str, envelope: MessageEnvelope, receipt: Any, **kwargs: Any) -> None:
            recorded.append(envelope.message_id)
            recorded_first.set()

        monkeypatch.setattr(importlib.import_module(f"looper.agents.channels.{kind}"), "record_reply",
                            fake_record_reply)

    async def main() -> None:
        sends: list[str] = []
        observed: list[bool] = []
        second_sent = asyncio.Event()
        bus1 = MessageBus(runtime_root=tmp_path)
        await bus1.start()
        adapter = _adapter(kind, tmp_path)
        adapter.delivery_observer = observed.append
        adapter._bus, adapter._running = bus1, True

        async def deliver(envelope: MessageEnvelope) -> DeliveryReceipt:
            sends.append(envelope.message_id)
            if len(sends) == 2:
                second_sent.set()
            return DeliveryReceipt(channel=adapter.channel_type, success=True, external_id="om_synthetic")

        adapter.deliver = deliver
        entered = threading.Event()
        release = threading.Event()
        real_mark = bus1.journal.mark_delivered_many
        hold_first = True

        def gated_mark(ids: tuple[str, ...]) -> None:
            nonlocal hold_first
            if hold_first:
                hold_first = False
                entered.set()
                assert release.wait(_BOUND)
            real_mark(ids)

        monkeypatch.setattr(bus1.journal, "mark_delivered_many", gated_mark)
        first = MessageEnvelope.create(
            source=MANAGER_ADDRESS, target=channel_address(kind, adapter.channel_id),
            message_type=MessageType.AGENT_REPLY, payload={"text": "first"},
            metadata={"reply_route": {"chat_id": "oc_synthetic"}})
        second = MessageEnvelope.create(
            source=MANAGER_ADDRESS, target=channel_address(kind, adapter.channel_id),
            message_type=MessageType.AGENT_REPLY, payload={"text": "second"},
            metadata={"reply_route": {"chat_id": "oc_synthetic"}})
        await bus1.publish(first)
        await bus1.publish(second)
        loop_task = asyncio.create_task(adapter._outbound_loop())
        try:
            async with asyncio.timeout(_BOUND):
                await asyncio.to_thread(entered.wait, _BOUND)
                await asyncio.sleep(0.05)
                assert sends == [first.message_id]
                assert recorded == []
                assert observed == []
                assert [e.message_id for e in MessageJournal(bus1.journal._dir).undelivered()] == [
                    first.message_id, second.message_id]
                release.set()
                await second_sent.wait()
                if kind != "web":
                    await recorded_first.wait()
                    assert observed[:1] == [True]
                # Confirm directly from disk without waiting on bus1.shutdown() or bus1.wait_for_delivered().
                assert first.message_id not in {e.message_id for e in MessageJournal(bus1.journal._dir).undelivered()}
        finally:
            release.set()
            loop_task.cancel()
            await asyncio.gather(loop_task, return_exceptions=True)
            await bus1.shutdown()

    asyncio.run(main())


@pytest.mark.parametrize("kind", ["lark", "telegram", "web"])
def test_cancelling_outbound_loop_during_marker_wait_still_flushes_and_does_not_replay(
        tmp_path: Path, lark_cli_stand_in: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    """Cancelling the outbound loop while awaiting settlement still lets the bus-owned write finish on disk."""
    recorded: list[str] = []
    if kind != "web":
        async def fake_record_reply(channel: str, envelope: MessageEnvelope, receipt: Any, **kwargs: Any) -> None:
            recorded.append(envelope.message_id)

        monkeypatch.setattr(importlib.import_module(f"looper.agents.channels.{kind}"), "record_reply",
                            fake_record_reply)

    async def main() -> None:
        sends: list[str] = []
        observed: list[bool] = []
        bus1 = MessageBus(runtime_root=tmp_path)
        await bus1.start()
        adapter = _adapter(kind, tmp_path)
        adapter.delivery_observer = observed.append
        adapter._bus, adapter._running = bus1, True

        async def deliver(envelope: MessageEnvelope) -> DeliveryReceipt:
            sends.append(envelope.message_id)
            return DeliveryReceipt(channel=adapter.channel_type, success=True, external_id="om_synthetic")

        adapter.deliver = deliver
        entered = threading.Event()
        release = threading.Event()
        flushed = threading.Event()
        real_mark = bus1.journal.mark_delivered_many

        def gated_mark(ids: tuple[str, ...]) -> None:
            entered.set()
            assert release.wait(_BOUND)
            real_mark(ids)
            flushed.set()

        monkeypatch.setattr(bus1.journal, "mark_delivered_many", gated_mark)
        first = MessageEnvelope.create(
            source=MANAGER_ADDRESS, target=channel_address(kind, adapter.channel_id),
            message_type=MessageType.AGENT_REPLY, payload={"text": "first"},
            metadata={"reply_route": {"chat_id": "oc_synthetic"}})
        second = MessageEnvelope.create(
            source=MANAGER_ADDRESS, target=channel_address(kind, adapter.channel_id),
            message_type=MessageType.AGENT_REPLY, payload={"text": "second"},
            metadata={"reply_route": {"chat_id": "oc_synthetic"}})
        await bus1.publish(first)
        await bus1.publish(second)
        loop_task = asyncio.create_task(adapter._outbound_loop())
        try:
            async with asyncio.timeout(_BOUND):
                await asyncio.to_thread(entered.wait, _BOUND)
                loop_task.cancel()
                await loop_task
                assert sends == [first.message_id]
                assert recorded == []
                assert observed == ([] if kind == "web" else [True])
                release.set()
                await asyncio.to_thread(flushed.wait, _BOUND)
        finally:
            release.set()
        # Start a fresh bus directly from disk without shutting down bus1 first: first does not replay, second does.
        bus2 = MessageBus(runtime_root=tmp_path)
        try:
            await bus2.start()
            replayed = [env.message_id for env in bus2.take_queue(adapter.channel_id)]
            assert replayed == [second.message_id]
        finally:
            await bus2.shutdown()
            await bus1.shutdown()

    asyncio.run(main())


@pytest.mark.parametrize("kind", ["lark", "telegram"])
def test_stop_arriving_as_send_finishes_records_delivery_observer_once(
        tmp_path: Path, lark_cli_stand_in: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    """When adapter.stop() cancels the outbound loop on the same turn deliver() finishes, the observer records once."""
    recorded_replies: list[str] = []

    async def fake_record_reply(channel: str, envelope: MessageEnvelope, receipt: Any, **kwargs: Any) -> None:
        recorded_replies.append(envelope.message_id)

    monkeypatch.setattr(importlib.import_module(f"looper.agents.channels.{kind}"), "record_reply",
                        fake_record_reply)

    async def main() -> None:
        sent, release = asyncio.Event(), asyncio.Event()
        sends: list[str] = []
        observed: list[bool] = []
        bus = MessageBus(runtime_root=tmp_path)
        await bus.start()
        adapter = _adapter(kind, tmp_path)
        if kind == "telegram":
            adapter._app = None
        adapter.delivery_observer = observed.append
        adapter._bus, adapter._running = bus, True

        async def deliver(envelope: MessageEnvelope) -> DeliveryReceipt:
            sends.append(envelope.message_id)
            sent.set()
            await release.wait()
            return DeliveryReceipt(channel=adapter.channel_type, success=True, external_id="om_synthetic")

        adapter.deliver = deliver
        envelope = MessageEnvelope.create(
            source=MANAGER_ADDRESS, target=channel_address(kind, adapter.channel_id),
            message_type=MessageType.AGENT_REPLY, payload={"text": "synthetic reply"},
            metadata={"reply_route": {"chat_id": "oc_synthetic"}})
        await bus.publish(envelope)
        outbound = asyncio.create_task(adapter._outbound_loop())
        adapter._outbound_task = outbound
        stopping: asyncio.Task[None] | None = None
        try:
            async with asyncio.timeout(_BOUND):
                await sent.wait()
                # deliver() returns and adapter.stop() cancels _outbound_loop in the same event-loop turn.
                release.set()
                stopping = asyncio.create_task(adapter.stop())
                await stopping
            assert outbound.done()
            assert sends == [envelope.message_id]
            assert observed == [True]
            assert recorded_replies == []
            await bus.journal.run_exclusive(lambda: None)
            delivered_log = tmp_path / ".local" / "agent-bus" / "delivered.txt"
            assert delivered_log.read_text().splitlines() == [envelope.message_id]
            assert bus.journal.undelivered() == []
        finally:
            release.set()
            for task in (stopping, outbound):
                if task is not None and not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            await bus.shutdown()

    asyncio.run(main())


_BOUNDARY_CASES = [
    (kind, case)
    for kind in ("lark", "telegram", "web")
    for case in ("failed", "pending", "notice_failed", "transient", "marker_error")
    if not (kind == "web" and case in {"failed", "pending", "notice_failed"})
]


@pytest.mark.parametrize(("kind", "case"), _BOUNDARY_CASES)
def test_outbound_loop_settlement_boundaries(
        tmp_path: Path, lark_cli_stand_in: Path, monkeypatch: pytest.MonkeyPatch, kind: str, case: str) -> None:
    """Verify failed, pending, non-pending notice, transient, and marker-error boundaries."""

    done_event = asyncio.Event()
    if kind != "web":
        async def fake_record_reply(*args: Any, **kwargs: Any) -> None:
            done_event.set()

        monkeypatch.setattr(importlib.import_module(f"looper.agents.channels.{kind}"), "record_reply",
                            fake_record_reply)

    async def main() -> None:
        sends: list[str] = []
        bus = MessageBus(runtime_root=tmp_path)
        await bus.start()
        adapter = _adapter(kind, tmp_path)
        adapter._bus, adapter._running = bus, True

        async def deliver(envelope: MessageEnvelope) -> DeliveryReceipt:
            sends.append(envelope.message_id)
            if kind == "web" and len(sends) == 2:
                done_event.set()
            if case == "failed":
                return DeliveryReceipt(channel=adapter.channel_type, success=False, error="send failed")
            if case == "pending":
                return DeliveryReceipt(channel=adapter.channel_type, success=False, pending=True)
            if case == "notice_failed":
                return DeliveryReceipt(channel=adapter.channel_type, success=False, error="notice failed")
            return DeliveryReceipt(channel=adapter.channel_type, success=True, external_id="om_synthetic")

        adapter.deliver = deliver
        marker_calls = 0
        real_mark = bus.journal.mark_delivered_many

        def tracked_mark(ids: tuple[str, ...]) -> None:
            nonlocal marker_calls
            marker_calls += 1
            if case == "marker_error" and marker_calls == 1:
                raise OSError("synthetic disk error")
            real_mark(ids)

        monkeypatch.setattr(bus.journal, "mark_delivered_many", tracked_mark)
        msg_type = (MessageType.CHAT_NOTICE if case == "notice_failed"
                    else MessageType.STATUS_UPDATE if case == "transient"
                    else MessageType.AGENT_REPLY)
        first = MessageEnvelope.create(
            source=MANAGER_ADDRESS, target=channel_address(kind, adapter.channel_id),
            message_type=msg_type, payload={"text": "probe"},
            metadata={"reply_route": {"chat_id": "oc_synthetic"}})
        await bus.publish(first)
        if kind == "web":
            sentinel = MessageEnvelope.create(
                source=MANAGER_ADDRESS, target=channel_address(kind, adapter.channel_id),
                message_type=MessageType.STATUS_UPDATE, payload={"text": "sentinel"})
            await bus.publish(sentinel)
        loop_task = asyncio.create_task(adapter._outbound_loop())
        try:
            async with asyncio.timeout(_BOUND):
                await done_event.wait()
            fresh_undelivered = {e.message_id for e in MessageJournal(bus.journal._dir).undelivered()}
            if case in {"failed", "pending"}:
                assert marker_calls == 0
                assert first.message_id in fresh_undelivered
            elif case == "notice_failed":
                assert marker_calls == 1
                assert first.message_id not in fresh_undelivered
            elif case == "transient":
                assert marker_calls == 0
                assert not (bus.journal._dir / "delivered.txt").exists()
            elif case == "marker_error":
                assert sends == ([first.message_id, sentinel.message_id] if kind == "web" else [first.message_id])
                assert marker_calls == 1
                assert first.message_id in fresh_undelivered
        finally:
            loop_task.cancel()
            await asyncio.gather(loop_task, return_exceptions=True)
            await bus.shutdown()
        if case == "marker_error":
            assert marker_calls == 2
            assert MessageJournal(bus.journal._dir).undelivered() == []

    asyncio.run(main())
