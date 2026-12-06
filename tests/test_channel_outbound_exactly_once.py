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
