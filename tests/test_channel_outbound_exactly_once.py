"""A stop landing after a channel finished sending a message, and before the message was marked delivered, must not
make a restart send it a second time (the Lark, Telegram and Web outbound loops).

The stand-in for ``deliver`` (where each adapter talks to its network) records the send and, as the send returns
success, cancels the outbound loop task: the cancellation lands at the loop's first suspension after the send. Where
that is depends on the case:

- ``mark-waits-for-journal``: another journal write holds the journal's ordered file-IO lock, so a mark that awaits the
  journal waits for the lock and the stop lands before its write was handed over.
- ``bookkeeping-suspends``: the bookkeeping after the send (``record_reply``, a chat-history write) suspends and the
  stop lands there (Lark and Telegram; Web has no step after the send).

Inside ``deliver`` itself (Lark and Telegram, the adapter's own ``deliver`` with only its network calls replaced), the
answer is sent and then followed up, and the stop lands in a follow-up:

- ``status-finish-suspends``: the edit that closes the message's status line suspends;
- ``card-follow-up-suspends``: the send of a card the answer carries, after its text, suspends. A restart sends that
  card once and does not send the answer text again.
- ``card-send-fails``: the card send fails. A restart sends that card once. On Telegram with the outbound gate, the
  chat record stays delivered and carries which cards did not go out; a replay that delivers one clears that index.
- ``record-reply-suspends``: the chat-record write after the answer's mark suspends. The missing card was journaled
  before that write, so a restart sends the card once and does not send the answer text again.
- An ungated Telegram card is marked when the platform accepts it, before button binding. A stop in that binding does
  not send the card again.

Restart: a new bus and a new adapter on the same runtime root, after the first bus's graceful shutdown or (``crash``)
after the first bus's queued journal writes landed, without its shutdown. No sleeps: every wait is on an explicit
event, bounded by ``asyncio.timeout``.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import shutil
import threading
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from lark_cli_stand_in import BOT_OPEN_ID, OPEN_ID
from looper.agents.bus import MessageBus
from looper.agents.channels.allowlist import SenderAllowlist
from looper.agents.channels.base import DeliveryReceipt, PostReceipt
from looper.agents.channels.status_line import StatusLines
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
    async def deliver(envelope: MessageEnvelope, *, on_sent: Any = None) -> DeliveryReceipt:
        # Ignores ``on_sent``, so these cases still cover the loop marking a message after ``deliver`` returns.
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
            await bus1.wait_for_delivered()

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


FOLLOW_UP_CASES = [(kind, window, restart)
                   for kind in ("lark", "telegram")
                   for window in ("status-finish-suspends", "card-follow-up-suspends")
                   for restart in ("graceful", "crash")]

_ANSWER = "synthetic reply"
_CARD = {"text": "synthetic question", "buttons": [{"label": "Yes", "value": "synthetic:yes"}]}
_CORR = "corr-synthetic"


def _card_text(*args: Any) -> str:
    for arg in args:
        text = getattr(arg, "text", None)
        if isinstance(text, str) and text:
            return text
    return ""


def _network_stand_ins(adapter: Any, kind: str, sends: list[str], sent: asyncio.Event, window: str | None = None,
                       stop: Callable[[], Awaitable[None]] | None = None,
                       cards: list[tuple[str, str | None]] | None = None,
                       card_done: asyncio.Event | None = None) -> None:
    """Keep the adapter's own ``deliver`` and replace its network calls: the answer's send records the text, the status
    line opens at once, and the follow-up ``window`` names (the status line's closing edit or the card's send) runs
    ``stop`` first. A card is recorded, with the idempotency key it was given, only when its send succeeded."""
    recorded = cards if cards is not None else []
    attempts = {"n": 0}

    async def send_answer(chat: Any, text: str, **kwargs: Any) -> DeliveryReceipt:
        sends.append(text)
        sent.set()
        return DeliveryReceipt(channel=adapter.channel_type, success=True, external_id="om_synthetic")

    async def open_status(chat: str, text: str) -> str:
        return "om_status_synthetic"

    async def edit_status(chat: str, message_id: str, text: str) -> None:
        if window == "status-finish-suspends" and stop is not None:
            await stop()

    async def send_card(*args: Any, **kwargs: Any) -> Any:
        attempts["n"] += 1
        if window == "card-follow-up-suspends" and stop is not None:
            await stop()
        if window == "second-card-suspends" and attempts["n"] >= 2 and stop is not None:
            await stop()
        if window == "card-send-fails":
            if card_done is not None:
                card_done.set()
            return (DeliveryReceipt(channel="lark", success=False, error="synthetic") if kind == "lark"
                    else PostReceipt(False, error="synthetic"))
        recorded.append((_card_text(*args), kwargs.get("idempotency_key")))
        sent.set()
        return (DeliveryReceipt(channel="lark", success=True) if kind == "lark"
                else PostReceipt(True, external_ids=("synthetic-card",)))

    adapter._status = StatusLines(channel=adapter.channel_id, send=open_status, edit=edit_status)
    if kind == "lark":
        adapter._send_message = send_answer
        adapter._send_reply = send_answer
        adapter._cards = SimpleNamespace()  # card buttons on; the card's send itself is replaced
        adapter._answer_card = send_card
    else:
        adapter._send_answer = send_answer
        adapter.post_card = send_card


async def _restart_and_replay(kind: str, tmp_path: Path, bus1: MessageBus, restart: str,
                              prepare: Callable[[Any, asyncio.Event], None], *,
                              before_cancel: Callable[[], Awaitable[None]] | None = None) -> MessageBus:
    """Restart on the same runtime root, after ``bus1``'s graceful shutdown or (``crash``) after its queued journal
    writes landed, and let a new adapter replay what is undelivered until it sent once; the new bus is still running.

    ``before_cancel`` runs after that send and before the replay loop is cancelled, so a step that follows the send
    (clearing one missing card) can finish.
    """
    if restart == "graceful":
        await bus1.shutdown()
    else:
        await bus1.wait_for_delivered()
    bus2 = MessageBus(runtime_root=tmp_path)
    again = _adapter(kind, tmp_path)
    again._bus, again._running = bus2, True
    resent = asyncio.Event()
    prepare(again, resent)
    await bus2.start()  # queues a replay synchronously
    if bus2.pending_count(again.channel_id):
        loop_task = asyncio.create_task(again._outbound_loop())
        try:
            async with asyncio.timeout(_BOUND):
                await resent.wait()
                if before_cancel is not None:
                    await before_cancel()
        finally:
            loop_task.cancel()
            await asyncio.wait({loop_task})
    return bus2


def _reply_spy(monkeypatch: pytest.MonkeyPatch, kind: str) -> list[tuple[bool, str]]:
    seen: list[tuple[bool, str]] = []

    async def spy(channel: str, envelope: MessageEnvelope, receipt: DeliveryReceipt, *,
                  runtime_root: Path | None = None) -> None:
        seen.append((receipt.success, str(envelope.payload.get("text") or "")))

    monkeypatch.setattr(importlib.import_module(f"looper.agents.channels.{kind}"), "record_reply", spy)
    return seen


@pytest.mark.parametrize(("kind", "window", "restart"), FOLLOW_UP_CASES)
def test_a_stop_in_an_answers_follow_ups_does_not_send_it_again(
        tmp_path: Path, lark_cli_stand_in: Path, monkeypatch: pytest.MonkeyPatch,
        kind: str, window: str, restart: str) -> None:
    async def main() -> None:
        sends: list[str] = []
        cards_sent: list[tuple[str, str | None]] = []
        reached = asyncio.Event()
        outbound: list[asyncio.Task[None]] = []
        replies = _reply_spy(monkeypatch, kind)

        async def stop() -> None:
            reached.set()
            outbound[0].cancel()  # the stop: lands on this follow-up's network call
            await asyncio.Event().wait()

        bus1 = MessageBus(runtime_root=tmp_path)
        await bus1.start()
        adapter = _adapter(kind, tmp_path)
        adapter._bus, adapter._running = bus1, True
        _network_stand_ins(adapter, kind, sends, asyncio.Event(), window, stop, cards_sent)
        chat = "oc_synthetic" if kind == "lark" else "12345"
        cards = window == "card-follow-up-suspends"
        if not cards:
            await adapter._status.update(_CORR, chat, {"phase": "thinking", "activity": "thinking"})
        body = f"{_ANSWER}\n\n{_CARD['text']}" if cards else _ANSWER
        envelope = MessageEnvelope.create(
            source=MANAGER_ADDRESS, target=channel_address(kind, adapter.channel_id),
            message_type=MessageType.AGENT_REPLY,
            payload={"text": body}, correlation_id=_CORR,
            metadata={"reply_route": {"chat_id": chat}, **({"cards": [_CARD]} if cards else {})})
        await bus1.publish(envelope)
        outbound.append(asyncio.create_task(adapter._outbound_loop()))
        async with asyncio.timeout(_BOUND):
            await asyncio.wait(outbound)
        assert reached.is_set(), f"the stop did not land in the {window} follow-up"
        assert sends == [_ANSWER]
        assert cards_sent == []  # the follow-up had not finished
        assert replies == [(True, body)]  # the answer was recorded at the mark, before the follow-up

        bus2 = await _restart_and_replay(
            kind, tmp_path, bus1, restart,
            lambda again, resent: _network_stand_ins(again, kind, sends, resent, cards=cards_sent))
        try:
            assert sends == [_ANSWER], f"{kind} sent the answer {len(sends)} times"
            if cards:
                from looper.agents.channels.outbound import derived_key
                assert cards_sent == [(_CARD["text"], derived_key(adapter.channel_id, f"card:{envelope.message_id}", 0))]
            else:
                assert cards_sent == []
            assert bus2.journal.undelivered() == []
        finally:
            await bus2.shutdown()
            if restart == "crash":
                await bus1.shutdown()

    asyncio.run(main())


_CARD_2 = {"text": "synthetic confirm", "buttons": [{"label": "No", "value": "synthetic:no"}]}


def _cards_envelope(kind: str, adapter: Any, chat: str, cards: list[dict[str, Any]]) -> MessageEnvelope:
    body = "\n\n".join([_ANSWER, *(card["text"] for card in cards)])
    return MessageEnvelope.create(
        source=MANAGER_ADDRESS, target=channel_address(kind, adapter.channel_id),
        message_type=MessageType.AGENT_REPLY, payload={"text": body}, correlation_id=_CORR,
        metadata={"reply_route": {"chat_id": chat}, "cards": cards,
                  "chat_record": {"session_id": "sess-synthetic", "message_id": "msg-synthetic"}})


@pytest.mark.parametrize(("kind", "restart"), [(kind, restart) for kind in ("lark", "telegram")
                                               for restart in ("graceful", "crash")])
def test_a_failed_card_is_delivered_once_after_a_restart(
        tmp_path: Path, lark_cli_stand_in: Path, monkeypatch: pytest.MonkeyPatch, kind: str, restart: str) -> None:
    """The answer text stays delivered. Only the card that failed is sent after the restart."""
    from looper.agents import chat_settings
    from looper.agents.channels import chat_history
    from looper.agents.channels.outbound import derived_key

    if kind == "telegram":
        monkeypatch.setattr(chat_settings, "_outbound_enabled", True)
    saved: list[dict[str, Any]] = []
    noted: list[tuple[str, str, int]] = []

    async def save(**kwargs: Any) -> None:
        saved.append(kwargs)

    noted_done = asyncio.Event()
    cleared: list[tuple[str, str, int]] = []
    cleared_done = asyncio.Event()

    async def note(session_id: str, message_id: str, count: int, *, pool: Any = None) -> None:
        noted.append((session_id, message_id, count))
        noted_done.set()

    async def clear(session_id: str, message_id: str, index: int, *, pool: Any = None) -> None:
        cleared.append((session_id, message_id, index))
        cleared_done.set()

    monkeypatch.setattr(chat_history.db_chat, "save_channel_message", save)
    monkeypatch.setattr(chat_history.db_chat, "set_cards_undelivered", note)
    monkeypatch.setattr(chat_history.db_chat, "clear_delivered_card", clear)

    async def main() -> None:
        sends: list[str] = []
        cards_sent: list[tuple[str, str | None]] = []
        health: list[bool] = []
        card_done = asyncio.Event()
        bus1 = MessageBus(runtime_root=tmp_path)
        await bus1.start()
        adapter = _adapter(kind, tmp_path)
        adapter._bus, adapter._running = bus1, True
        adapter.delivery_observer = health.append
        _network_stand_ins(adapter, kind, sends, asyncio.Event(), "card-send-fails", cards=cards_sent,
                           card_done=card_done)
        chat = "oc_synthetic" if kind == "lark" else "12345"
        envelope = _cards_envelope(kind, adapter, chat, [_CARD])
        await bus1.publish(envelope)
        outbound = asyncio.create_task(adapter._outbound_loop())
        try:
            async with asyncio.timeout(_BOUND):
                # Telegram records the gap after the card attempt returns; waiting on that record is what proves it.
                await (noted_done if kind == "telegram" else card_done).wait()
        finally:
            outbound.cancel()
            await asyncio.wait({outbound})
        assert sends == [_ANSWER]
        assert cards_sent == []
        assert saved and saved[0]["content"] == envelope.payload["text"]
        assert saved[0]["delivery_failure"] is None
        assert "cards not delivered" not in saved[0]["content"]
        if kind == "telegram":
            assert noted == [("sess-synthetic", "msg-synthetic", 1)]
            assert health == [True, False]
        else:
            assert noted == []
            assert False not in health

        async def wait_until_cleared() -> None:
            await cleared_done.wait()

        bus2 = await _restart_and_replay(
            kind, tmp_path, bus1, restart,
            lambda again, resent: _network_stand_ins(again, kind, sends, resent, cards=cards_sent),
            before_cancel=wait_until_cleared if kind == "telegram" else None)
        try:
            assert sends == [_ANSWER], f"{kind} sent the answer {len(sends)} times"
            assert cards_sent == [(_CARD["text"], derived_key(adapter.channel_id, f"card:{envelope.message_id}", 0))]
            assert bus2.journal.undelivered() == []
            if kind == "telegram":
                assert noted == [("sess-synthetic", "msg-synthetic", 1)]
                assert cleared == [("sess-synthetic", "msg-synthetic", 0)]
            else:
                assert cleared == []
        finally:
            await bus2.shutdown()
            if restart == "crash":
                await bus1.shutdown()

    asyncio.run(main())


@pytest.mark.parametrize(("kind", "restart"), [(kind, restart) for kind in ("lark", "telegram")
                                               for restart in ("graceful", "crash")])
def test_a_stop_between_cards_resends_only_the_one_that_did_not_go_out(
        tmp_path: Path, lark_cli_stand_in: Path, kind: str, restart: str) -> None:
    async def main() -> None:
        sends: list[str] = []
        cards_sent: list[tuple[str, str | None]] = []
        reached = asyncio.Event()
        outbound: list[asyncio.Task[None]] = []

        async def stop() -> None:
            reached.set()
            outbound[0].cancel()
            await asyncio.Event().wait()

        bus1 = MessageBus(runtime_root=tmp_path)
        await bus1.start()
        adapter = _adapter(kind, tmp_path)
        adapter._bus, adapter._running = bus1, True
        _network_stand_ins(adapter, kind, sends, asyncio.Event(), "second-card-suspends", stop, cards_sent)
        chat = "oc_synthetic" if kind == "lark" else "12345"
        envelope = _cards_envelope(kind, adapter, chat, [_CARD, _CARD_2])
        await bus1.publish(envelope)
        outbound.append(asyncio.create_task(adapter._outbound_loop()))
        async with asyncio.timeout(_BOUND):
            await asyncio.wait(outbound)
        assert reached.is_set()
        from looper.agents.channels.outbound import derived_key
        assert sends == [_ANSWER]
        assert cards_sent == [(_CARD["text"], derived_key(adapter.channel_id, f"card:{envelope.message_id}", 0))]

        bus2 = await _restart_and_replay(
            kind, tmp_path, bus1, restart,
            lambda again, resent: _network_stand_ins(again, kind, sends, resent, cards=cards_sent))
        try:
            assert sends == [_ANSWER]
            assert cards_sent == [
                (_CARD["text"], derived_key(adapter.channel_id, f"card:{envelope.message_id}", 0)),
                (_CARD_2["text"], derived_key(adapter.channel_id, f"card:{envelope.message_id}", 1))]
            assert bus2.journal.undelivered() == []
        finally:
            await bus2.shutdown()
            if restart == "crash":
                await bus1.shutdown()

    asyncio.run(main())


@pytest.mark.parametrize(("kind", "restart"), [(kind, restart) for kind in ("lark", "telegram")
                                               for restart in ("graceful", "crash")])
def test_a_stop_during_the_chat_record_still_replays_the_missing_card(
        tmp_path: Path, lark_cli_stand_in: Path, monkeypatch: pytest.MonkeyPatch, kind: str, restart: str) -> None:
    """The card units are journaled with the answer's mark, before the chat-record write. A stop in that write leaves
    the missing card to send, and does not send the answer text again."""
    writing = asyncio.Event()

    async def suspending_record_reply(*args: Any, **kwargs: Any) -> None:
        writing.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(importlib.import_module(f"looper.agents.channels.{kind}"), "record_reply",
                        suspending_record_reply)

    async def main() -> None:
        sends: list[str] = []
        cards_sent: list[tuple[str, str | None]] = []
        outbound: list[asyncio.Task[None]] = []
        bus1 = MessageBus(runtime_root=tmp_path)
        await bus1.start()
        adapter = _adapter(kind, tmp_path)
        adapter._bus, adapter._running = bus1, True
        _network_stand_ins(adapter, kind, sends, asyncio.Event(), cards=cards_sent)
        chat = "oc_synthetic" if kind == "lark" else "12345"
        envelope = _cards_envelope(kind, adapter, chat, [_CARD])
        await bus1.publish(envelope)
        outbound.append(asyncio.create_task(adapter._outbound_loop()))
        try:
            async with asyncio.timeout(_BOUND):
                await writing.wait()
        finally:
            outbound[0].cancel()
            await asyncio.wait(set(outbound))
        assert sends == [_ANSWER]
        assert cards_sent == []
        assert [item.message_id for item in bus1.journal.undelivered()] == [f"{envelope.message_id}:card:0"]

        bus2 = await _restart_and_replay(
            kind, tmp_path, bus1, restart,
            lambda again, resent: _network_stand_ins(again, kind, sends, resent, cards=cards_sent))
        try:
            from looper.agents.channels.outbound import derived_key
            assert sends == [_ANSWER], f"{kind} sent the answer {len(sends)} times"
            assert cards_sent == [(_CARD["text"], derived_key(adapter.channel_id, f"card:{envelope.message_id}", 0))]
            assert bus2.journal.undelivered() == []
        finally:
            await bus2.shutdown()
            if restart == "crash":
                await bus1.shutdown()

    asyncio.run(main())


@pytest.mark.parametrize("restart", ["graceful", "crash"])
def test_an_ungated_telegram_card_marked_before_binding_is_not_sent_again(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restart: str) -> None:
    """Ungated transport ignores the stored key. The card is marked when the platform accepts it, before binding."""
    from looper.agents import card_actions, chat_settings

    monkeypatch.setattr(chat_settings, "_outbound_enabled", False)
    bound = asyncio.Event()

    async def holding_bind(card: Any, message_id: str | None, chat: str | None = None) -> None:
        bound.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(card_actions, "bind", holding_bind)

    class _Bot:
        def __init__(self, sent: list[str], done: asyncio.Event | None = None) -> None:
            self._sent, self._done, self._n = sent, done, 0

        async def send_message(self, **kwargs: Any) -> SimpleNamespace:
            self._n += 1
            self._sent.append(str(kwargs.get("text") or ""))
            if self._done is not None:
                self._done.set()
            return SimpleNamespace(message_id=self._n, chat_id=kwargs.get("chat_id"))

    async def main() -> None:
        sends: list[str] = []
        bus1 = MessageBus(runtime_root=tmp_path)
        await bus1.start()
        adapter = _adapter("telegram", tmp_path)
        adapter._bus, adapter._running = bus1, True
        adapter._app = SimpleNamespace(bot=_Bot(sends))
        envelope = _cards_envelope("telegram", adapter, "12345", [_CARD])
        await bus1.publish(envelope)
        outbound = asyncio.create_task(adapter._outbound_loop())
        try:
            async with asyncio.timeout(_BOUND):
                await bound.wait()
        finally:
            outbound.cancel()
            await asyncio.wait({outbound})
        assert sends == [_ANSWER, _CARD["text"]]

        bus2 = await _restart_and_replay(
            "telegram", tmp_path, bus1, restart,
            lambda again, resent: setattr(again, "_app", SimpleNamespace(bot=_Bot(sends, resent))) or None)
        try:
            assert sends == [_ANSWER, _CARD["text"]], f"telegram sent {sends}"
            assert bus2.journal.undelivered() == []
        finally:
            await bus2.shutdown()
            if restart == "crash":
                await bus1.shutdown()

    asyncio.run(main())


def test_cards_not_delivered_is_a_typed_needs_you_fact() -> None:
    from datetime import datetime, timezone

    from looper.agents import attention

    # 3 is bits 0 and 1. The column is a bitset; Needs you shows how many bits are set.
    item = attention._cards_item({"session_id": "sess-synthetic", "message_id": "msg-synthetic",
                                  "channel": "telegram", "cards_undelivered": 3,
                                  "created_at": datetime.now(timezone.utc)})
    assert item["facts"]["source"] == "cards"
    assert item["facts"]["cards_undelivered"] == 2
    assert isinstance(item["facts"]["cards_undelivered"], int)
    assert item["title"] == "2 cards not delivered"
    assert item["href"] == "#chat"
    text = attention._line("deliveries", item, datetime.now(timezone.utc))
    assert "卡片未送达" in text and "2 cards not delivered" in text


class _ContendedLock(asyncio.Lock):
    """The journal lock, plus an event set when a second acquire finds it held."""

    def __init__(self) -> None:
        super().__init__()
        self.contended = asyncio.Event()

    async def acquire(self) -> bool:
        if self.locked():
            self.contended.set()
        return await super().acquire()


def _snapshot_runtime(source: Path, dest: Path) -> None:
    """Copy the journal as a crash would leave it, without the process that still holds it."""
    journal = source / ".local" / "agent-bus"
    target = dest / ".local" / "agent-bus"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(journal, target)


async def _replay_until_sent(kind: str, runtime: Path, sends: list[str], cards_sent: list[tuple[str, str | None]]) -> MessageBus:
    bus = MessageBus(runtime_root=runtime)
    again = _adapter(kind, runtime)
    again._bus, again._running = bus, True
    resent = asyncio.Event()
    _network_stand_ins(again, kind, sends, resent, cards=cards_sent)
    await bus.start()
    if bus.pending_count(again.channel_id):
        loop_task = asyncio.create_task(again._outbound_loop())
        try:
            async with asyncio.timeout(_BOUND):
                await resent.wait()
        finally:
            loop_task.cancel()
            await asyncio.wait({loop_task})
    return bus


@pytest.mark.parametrize(("kind", "restart"), [(kind, restart) for kind in ("lark", "telegram")
                                               for restart in ("graceful", "crash")])
def test_a_stop_while_the_journal_lock_is_held_still_replays_the_missing_card(
        tmp_path: Path, lark_cli_stand_in: Path, kind: str, restart: str) -> None:
    """The answer's delivered mark and its card units commit together. A stop while that write waits for the journal
    lock still leaves the missing card to send, and does not send the answer text again. A crash at the same wait
    finishes the same commit on the next start."""

    async def main() -> None:
        sends: list[str] = []
        cards_sent: list[tuple[str, str | None]] = []
        bus1 = MessageBus(runtime_root=tmp_path)
        bus1._journal_lock = _ContendedLock()
        await bus1.start()
        adapter = _adapter(kind, tmp_path)
        adapter._bus, adapter._running = bus1, True
        _network_stand_ins(adapter, kind, sends, asyncio.Event(), cards=cards_sent)
        chat = "oc_synthetic" if kind == "lark" else "12345"
        envelope = _cards_envelope(kind, adapter, chat, [_CARD])
        await bus1.publish(envelope)
        assert isinstance(bus1._journal_lock, _ContendedLock)
        await bus1._journal_lock.acquire()
        outbound = asyncio.create_task(adapter._outbound_loop())
        try:
            async with asyncio.timeout(_BOUND):
                await bus1._journal_lock.contended.wait()
            outbound.cancel()
            await asyncio.wait({outbound})
            assert sends == [_ANSWER]
            assert cards_sent == []
            snap = tmp_path / "crash-copy"
            if restart == "crash":
                _snapshot_runtime(tmp_path, snap)
            bus1._journal_lock.release()
            if restart == "graceful":
                await bus1.shutdown()
                runtime = tmp_path
            else:
                await bus1.shutdown()
                runtime = snap
            bus2 = await _replay_until_sent(kind, runtime, sends, cards_sent)
            try:
                from looper.agents.channels.outbound import derived_key
                assert sends == [_ANSWER], f"{kind} sent the answer {len(sends)} times"
                assert cards_sent == [(_CARD["text"], derived_key(adapter.channel_id, f"card:{envelope.message_id}", 0))]
                assert bus2.journal.undelivered() == []
            finally:
                await bus2.shutdown()
        finally:
            if bus1._journal_lock.locked():
                bus1._journal_lock.release()

    asyncio.run(main())


@pytest.mark.parametrize("restart", ["graceful", "crash"])
def test_a_replayed_telegram_card_stopped_while_binding_still_clears_the_missing_bit(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restart: str) -> None:
    """A replay the platform has accepted stays accepted if binding is stopped. The restart does not send the card
    again, and it still clears that card's missing bit."""
    from looper.agents import card_actions, chat_settings
    from looper.agents.channels import chat_history
    from looper.agents.channels.base import PostReceipt

    monkeypatch.setattr(chat_settings, "_outbound_enabled", True)
    noted: list[tuple[str, str, int]] = []
    noted_done = asyncio.Event()
    cleared: list[tuple[str, str, int]] = []
    cleared_done = asyncio.Event()

    async def note(session_id: str, message_id: str, count: int, *, pool: Any = None) -> None:
        noted.append((session_id, message_id, count))
        noted_done.set()

    async def clear(session_id: str, message_id: str, index: int, *, pool: Any = None) -> None:
        cleared.append((session_id, message_id, index))
        cleared_done.set()

    monkeypatch.setattr(chat_history.db_chat, "set_cards_undelivered", note)
    monkeypatch.setattr(chat_history.db_chat, "clear_delivered_card", clear)
    hold_bind = {"on": False}
    bound = asyncio.Event()

    async def bind(card: Any, message_id: str | None, chat: str | None = None) -> None:
        if hold_bind["on"]:
            bound.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(card_actions, "bind", bind)

    class _Outbox:
        def __init__(self) -> None:
            self.sent: dict[str, PostReceipt] = {}
            self.transport: list[str] = []

        async def send(self, kind: str, chat: str, body: dict[str, Any], reply_to: str | None, key: str,
                       source: str, **kwargs: Any) -> PostReceipt:
            if key in self.sent:
                return self.sent[key]
            self.transport.append(key)
            receipt = PostReceipt(True, external_ids=("tg-card",))
            self.sent[key] = receipt
            return receipt

    async def main() -> None:
        sends: list[str] = []
        cards_sent: list[tuple[str, str | None]] = []
        bus1 = MessageBus(runtime_root=tmp_path)
        await bus1.start()
        adapter = _adapter("telegram", tmp_path)
        adapter._bus, adapter._running = bus1, True
        _network_stand_ins(adapter, "telegram", sends, asyncio.Event(), "card-send-fails", cards=cards_sent)
        envelope = _cards_envelope("telegram", adapter, "12345", [_CARD])
        await bus1.publish(envelope)
        outbound = asyncio.create_task(adapter._outbound_loop())
        try:
            async with asyncio.timeout(_BOUND):
                await noted_done.wait()
        finally:
            outbound.cancel()
            await asyncio.wait({outbound})
        assert sends == [_ANSWER]
        assert noted == [("sess-synthetic", "msg-synthetic", 1)]
        await bus1.shutdown()

        outbox = _Outbox()
        hold_bind["on"] = True
        bus2 = MessageBus(runtime_root=tmp_path)
        again = _adapter("telegram", tmp_path)
        again._bus, again._running = bus2, True
        again._channel_outbox = outbox
        await bus2.start()
        replay = asyncio.create_task(again._outbound_loop())
        try:
            async with asyncio.timeout(_BOUND):
                await bound.wait()
        finally:
            replay.cancel()
            await asyncio.wait({replay})
        assert outbox.transport, "the replay never reached the platform"
        if restart == "graceful":
            await bus2.shutdown()
        else:
            await bus2.wait_for_delivered()
        hold_bind["on"] = False

        bus3 = MessageBus(runtime_root=tmp_path)
        third = _adapter("telegram", tmp_path)
        third._bus, third._running = bus3, True
        third._channel_outbox = outbox
        await bus3.start()
        if bus3.pending_count(third.channel_id):
            final = asyncio.create_task(third._outbound_loop())
            try:
                async with asyncio.timeout(_BOUND):
                    await cleared_done.wait()
            finally:
                final.cancel()
                await asyncio.wait({final})
        try:
            assert outbox.transport == outbox.transport[:1]
            assert len(outbox.transport) == 1
            assert cleared == [("sess-synthetic", "msg-synthetic", 0)]
            assert noted == [("sess-synthetic", "msg-synthetic", 1)]
        finally:
            await bus3.shutdown()
            if restart == "crash":
                await bus2.shutdown()

    asyncio.run(main())


@pytest.mark.parametrize("restart", ["graceful", "crash"])
def test_a_lark_card_replay_keeps_the_thread_it_was_answered_in(
        tmp_path: Path, lark_cli_stand_in: Path, restart: str) -> None:
    """A card answered in a thread is replayed in that thread. A new process does not have the thread set in memory."""

    async def main() -> None:
        sends: list[str] = []
        failed = asyncio.Event()
        bus1 = MessageBus(runtime_root=tmp_path)
        await bus1.start()
        adapter = _adapter("lark", tmp_path)
        adapter._bus, adapter._running = bus1, True
        adapter._cards = SimpleNamespace()
        adapter._thread_messages["om_parent"] = None

        async def send_answer(chat: Any, text: str, **kwargs: Any) -> DeliveryReceipt:
            sends.append(text)
            return DeliveryReceipt(channel="lark", success=True, external_id="om_answer")

        async def fail_card(*args: Any, **kwargs: Any) -> DeliveryReceipt:
            failed.set()
            return DeliveryReceipt(channel="lark", success=False, error="synthetic")

        adapter._send_message = send_answer
        adapter._send_reply = send_answer
        adapter._answer_card = fail_card
        envelope = MessageEnvelope.create(
            source=MANAGER_ADDRESS, target=channel_address("lark", adapter.channel_id),
            message_type=MessageType.AGENT_REPLY,
            payload={"text": f"{_ANSWER}\n\n{_CARD['text']}"}, correlation_id=_CORR,
            metadata={"reply_route": {"chat_id": "oc_synthetic", "reply_to": "om_parent"}, "cards": [_CARD]})
        await bus1.publish(envelope)
        outbound = asyncio.create_task(adapter._outbound_loop())
        try:
            async with asyncio.timeout(_BOUND):
                await failed.wait()
        finally:
            outbound.cancel()
            await asyncio.wait({outbound})
        assert sends == [_ANSWER]

        flags: list[bool] = []
        seen = asyncio.Event()

        async def reply(message_id: str, content: dict[str, Any], *, reply_in_thread: bool = False,
                        idempotency_key: str | None = None) -> tuple[str, str]:
            flags.append(reply_in_thread)
            seen.set()
            return ("om_card", "oc_synthetic")

        bus2 = MessageBus(runtime_root=tmp_path)
        again = _adapter("lark", tmp_path)
        again._bus, again._running = bus2, True
        again._cards = SimpleNamespace(reply=reply, send=reply)
        again._send_message = send_answer
        again._send_reply = send_answer
        if restart == "graceful":
            await bus1.shutdown()
        else:
            await bus1.wait_for_delivered()
        await bus2.start()
        replay = asyncio.create_task(again._outbound_loop())
        try:
            async with asyncio.timeout(_BOUND):
                await seen.wait()
            assert flags == [True]
            assert sends == [_ANSWER]
        finally:
            replay.cancel()
            await asyncio.wait({replay})
            await bus2.shutdown()
            if restart == "crash":
                await bus1.shutdown()

    asyncio.run(main())


def _card_unit(adapter: Any, *, message_id: str, index: int, reply_in_thread: bool = False) -> MessageEnvelope:
    """One journaled card. ``message_id`` is fixed so a torn append can be recognised on the next start."""
    thread = {"reply_in_thread": True} if reply_in_thread else {}
    return replace(MessageEnvelope.create(
        source=MANAGER_ADDRESS, target=channel_address(adapter.channel_type, adapter.channel_id),
        message_type=MessageType.AGENT_REPLY, payload={}, correlation_id=_CORR,
        metadata={"reply_route": {"chat_id": "oc_synthetic" if adapter.channel_type == "lark" else "12345",
                                  "reply_to": "om_parent"},
                  "card_follow_up": {"parent_id": "parent-synthetic", "index": index, "card": _CARD,
                                     "key": f"card-{index}", **thread}}),
        message_id=message_id)


def test_a_partial_second_card_still_reaches_the_outbound_queue(tmp_path: Path) -> None:
    """A crash while the second card is being appended leaves a torn journal line and the intent. The next start
    recovers every complete card before it validates the journal, and the outbound queue receives each card once."""

    async def main() -> None:
        bus = MessageBus(runtime_root=tmp_path)
        adapter = _adapter("telegram", tmp_path)
        first = _card_unit(adapter, message_id="parent-synthetic:card:0", index=0)
        second = _card_unit(adapter, message_id="parent-synthetic:card:1", index=1)
        bus.journal.stage_sent_with_cards("parent-synthetic", [first.to_dict(), second.to_dict()])
        bus.journal.append(first)
        with bus.journal._journal_path.open("a", encoding="utf-8") as stream:
            stream.write('{"message_id":')  # the second card's line, torn before its newline
        await bus.start()
        try:
            assert bus.pending_count(adapter.channel_id) == 2
            assert [item.message_id for item in bus.take_queue(adapter.channel_id)] == [
                first.message_id, second.message_id]
            stored = [json.loads(line)["message_id"] for line in
                      bus.journal._journal_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            assert stored == [first.message_id, second.message_id]
            assert [item.message_id for item in bus.journal.undelivered()] == [first.message_id, second.message_id]
            assert list(bus.journal._sent_with_cards_dir().glob("*.json")) == []
        finally:
            await bus.shutdown()

    asyncio.run(main())


def test_a_torn_journal_line_without_an_intent_still_refuses_replay(tmp_path: Path) -> None:
    """A torn line that no card intent can explain is still corruption. Startup refuses it instead of dropping it."""

    async def main() -> None:
        bus = MessageBus(runtime_root=tmp_path)
        adapter = _adapter("telegram", tmp_path)
        kept = _card_unit(adapter, message_id="parent-synthetic:card:0", index=0)
        bus.journal.append(kept)
        with bus.journal._journal_path.open("a", encoding="utf-8") as stream:
            stream.write('{"message_id":')
        before = bus.journal._journal_path.read_bytes()
        with pytest.raises(ValueError, match="invalid journal envelope"):
            await bus.start()
        assert bus.journal._journal_path.read_bytes() == before
        await bus.shutdown()
        assert bus.journal._journal_path.read_bytes() == before

    asyncio.run(main())


class _RecordingBot:
    def __init__(self, sends: list[str], *, refuse_cards: bool) -> None:
        self._sends, self._refuse = sends, refuse_cards

    async def send_message(self, **kwargs: Any) -> SimpleNamespace:
        if self._refuse and kwargs.get("reply_markup") is not None:
            raise RuntimeError("synthetic refusal")
        self._sends.append(str(kwargs.get("text") or ""))
        return SimpleNamespace(message_id=len(self._sends), chat_id=kwargs.get("chat_id"))


@pytest.mark.parametrize("restart", ["graceful", "crash"])
@pytest.mark.parametrize("path", ["card", "text"])
def test_a_stop_while_telegram_acceptance_waits_on_the_journal_lock_does_not_resend(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restart: str, path: str) -> None:
    """The platform has the card, or its plain-text fallback. Acceptance is durable before the journal lock is
    waited on, so a stop in that wait does not send the same card again."""
    from looper.agents import chat_settings
    from looper.agents.channels import telegram as telegram_module

    monkeypatch.setattr(chat_settings, "_outbound_enabled", False)
    finished = asyncio.Event()
    arm = {"on": False}
    real_settle = telegram_module.settle_sent

    def spy(bus: MessageBus, envelope: MessageEnvelope) -> None:
        real_settle(bus, envelope)
        if arm["on"]:
            finished.set()

    monkeypatch.setattr(telegram_module, "settle_sent", spy)

    async def main() -> None:
        sends: list[str] = []
        bus1 = MessageBus(runtime_root=tmp_path)
        bus1._journal_lock = _ContendedLock()
        await bus1.start()
        adapter = _adapter("telegram", tmp_path)
        adapter._bus, adapter._running = bus1, True
        adapter._app = SimpleNamespace(bot=_RecordingBot(sends, refuse_cards=path == "text"))
        unit = _card_unit(adapter, message_id="parent-synthetic:card:0", index=0)
        await bus1.publish(unit)
        assert isinstance(bus1._journal_lock, _ContendedLock)
        await bus1._journal_lock.acquire()
        outbound = asyncio.create_task(adapter._outbound_loop())
        try:
            async with asyncio.timeout(_BOUND):
                await bus1._journal_lock.contended.wait()
            outbound.cancel()
            await asyncio.wait({outbound})
            assert sends == [_CARD["text"]]
            snap = tmp_path / "crash-copy"
            if restart == "crash":
                _snapshot_runtime(tmp_path, snap)
            bus1._journal_lock.release()
            if restart == "graceful":
                await bus1.shutdown()
                runtime = tmp_path
            else:
                await bus1.shutdown()
                runtime = snap
            bus2 = MessageBus(runtime_root=runtime)
            again = _adapter("telegram", runtime)
            again._bus, again._running = bus2, True
            again._app = SimpleNamespace(bot=_RecordingBot(sends, refuse_cards=path == "text"))
            arm["on"] = True
            await bus2.start()
            if bus2.pending_count(again.channel_id):
                replay = asyncio.create_task(again._outbound_loop())
                try:
                    async with asyncio.timeout(_BOUND):
                        await finished.wait()
                finally:
                    replay.cancel()
                    await asyncio.wait({replay})
            try:
                assert sends == [_CARD["text"]], f"telegram sent {sends}"
            finally:
                await bus2.shutdown()
        finally:
            if bus1._journal_lock.locked():
                bus1._journal_lock.release()

    asyncio.run(main())


@pytest.mark.parametrize("path", ["card", "text"])
@pytest.mark.parametrize("persisted", [True, False])
def test_a_lark_card_uses_the_thread_flag_stored_on_it_when_the_chat_is_cached(
        tmp_path: Path, lark_cli_stand_in: Path, path: str, persisted: bool) -> None:
    """The chat was already restored for this correlation, without this card's thread flag. The card and its text
    fallback use the flag stored on the card."""
    from looper.agents.channels.lark_cli import LarkCliError

    async def main() -> None:
        flags: list[bool] = []
        seen = asyncio.Event()
        bus = MessageBus(runtime_root=tmp_path)
        await bus.start()
        adapter = _adapter("lark", tmp_path)
        adapter._bus, adapter._running = bus, True
        adapter._correlation_chat[_CORR] = "oc_synthetic"
        adapter._group_message[_CORR] = "om_parent"
        if not persisted:
            adapter._thread_messages["om_parent"] = None

        async def card_reply(message_id: str, content: dict[str, Any], *, reply_in_thread: bool = False,
                             idempotency_key: str | None = None) -> tuple[str, str]:
            if path == "text":
                raise LarkCliError("synthetic")
            flags.append(reply_in_thread)
            seen.set()
            return ("om_card", "oc_synthetic")

        async def text_reply(message_id: str, **kwargs: Any) -> str:
            flags.append(bool(kwargs.get("reply_in_thread")))
            seen.set()
            return "om_fallback"

        adapter._cards = SimpleNamespace(reply=card_reply, send=card_reply)
        adapter._transport.reply = text_reply
        unit = _card_unit(adapter, message_id="parent-synthetic:card:0", index=0, reply_in_thread=persisted)
        await bus.publish(unit)
        outbound = asyncio.create_task(adapter._outbound_loop())
        try:
            async with asyncio.timeout(_BOUND):
                await seen.wait()
            assert flags == [persisted]
        finally:
            outbound.cancel()
            await asyncio.wait({outbound})
            await bus.shutdown()

    asyncio.run(main())
