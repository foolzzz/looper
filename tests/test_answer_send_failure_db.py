"""Answer delivery through the adapters, journal, status line and Needs you."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from looper.agents import attention, attention_acks, card_actions, chat_settings
from looper.agents.bus import MessageBus
from looper.agents.channels import outbound
from looper.agents.channels.allowlist import SenderAllowlist
from looper.agents.channels.lark import LarkChannelAdapter
from looper.agents.channels.lark_cli import LarkCliError
from looper.agents.channels.telegram import TelegramChannelAdapter
from looper.agents.channels.telegram_request import TelegramOutboxTransport, TelegramWriteError
from looper.agents.message import MANAGER_ADDRESS, MessageEnvelope, MessageType, channel_address
from tests.db_support import DSN, run_db

pytestmark = pytest.mark.skipif(not DSN, reason="disposable PostgreSQL required")
ANSWER = "First line of the answer\nSecond line"


def setup(monkeypatch, channel, enabled, send):
    monkeypatch.setattr(chat_settings, "_outbound_enabled", enabled)
    allowlist = SenderAllowlist(f"channel-{channel}", frozenset())
    if channel == "lark":
        adapter = LarkChannelAdapter(allowlist=allowlist, transport=SimpleNamespace(send=send))
    else:
        adapter = TelegramChannelAdapter(allowlist=allowlist)
        adapter._app = SimpleNamespace(bot=SimpleNamespace(send_message=send))
        gateway = outbound.Gateway(adapter.channel_id)
        adapter._channel_outbox = outbound.Outbox(
            adapter.channel_id, TelegramOutboxTransport(lambda: adapter._app.bot), gateway,
            protocol=outbound.OutboundProtocol.TELEGRAM,
        )
    return adapter


def envelope(channel):
    return MessageEnvelope.create(
        source=MANAGER_ADDRESS, target=channel_address(channel), message_type=MessageType.AGENT_REPLY,
        payload={"text": ANSWER}, metadata={"reply_route": {"chat_id": "7"}},
    )


@pytest.mark.parametrize("enabled", [False, True], ids=["off", "on"])
@pytest.mark.parametrize("channel", ["lark", "telegram"])
@pytest.mark.parametrize("failure", ["rejected", "retry_success", "retry_exhausted", "unknown"])
def test_answer_failure_matrix(tmp_path, monkeypatch, channel, enabled, failure):
    kind = {
        "rejected": outbound.ErrorClass.REJECTED,
        "retry_success": outbound.ErrorClass.RATE_LIMITED,
        "retry_exhausted": outbound.ErrorClass.TRANSIENT,
        "unknown": outbound.ErrorClass.UNKNOWN,
    }[failure]
    calls = []
    sent = []

    async def send(**kwargs):
        calls.append(kwargs)
        if "Later answer" in str(kwargs):
            return "42" if channel == "lark" else SimpleNamespace(message_id=42)
        if failure == "retry_success" and len(calls) == 2:
            sent.append(kwargs)
            return "41" if channel == "lark" else SimpleNamespace(message_id=41)
        if channel == "telegram":
            raise TelegramWriteError("synthetic failure", kind)
        raise LarkCliError("synthetic failure", code={
            outbound.ErrorClass.REJECTED: 400,
            outbound.ErrorClass.RATE_LIMITED: 230020,
        }.get(kind), not_sent=kind == outbound.ErrorClass.TRANSIENT)

    async def check(pool):
        monkeypatch.setattr(outbound, "backoff", lambda *args: .05)
        monkeypatch.setattr(outbound, "SEND_WAIT_SECONDS", .01)
        monkeypatch.setattr(outbound, "MAX_RETRIES", 2)
        adapter = setup(monkeypatch, channel, enabled, send)
        bus = MessageBus(tmp_path)
        await bus.start()
        adapter._bus, adapter._running = bus, True
        adapter._status._send = AsyncMock(return_value="17")
        edit = adapter._status._edit = AsyncMock()
        adapter._status._clock = lambda: 0
        message = envelope(channel)
        await adapter._status.update(message.correlation_id, "7", {"phase": "thinking"})
        done = asyncio.Event()
        module = __import__(type(adapter).__module__, fromlist=["record_reply"])

        async def record(*args, **kwargs):
            done.set()

        monkeypatch.setattr(module, "record_reply", record)
        loop = asyncio.create_task(adapter._outbound_loop())
        try:
            await bus.publish(message)
            async with asyncio.timeout(5):
                await done.wait()
            success = failure == "retry_success"
            expected = 2 if success else 3 if failure == "retry_exhausted" or (
                failure == "unknown" and channel == "lark" and enabled) else 1
            if failure == "rejected" and channel == "telegram":
                expected = 2  # explicitly rejected Markdown may fall back to plain text
            assert len(calls) == expected
            if success and channel == "telegram":
                assert calls[0].get("parse_mode") == calls[1].get("parse_mode") == "MarkdownV2"
            if failure == "unknown" and channel == "lark" and enabled:
                assert {call["idempotency_key"] for call in calls} == {calls[0]["idempotency_key"]}
            assert len(sent) == int(success)
            assert (message.message_id in bus._journal._delivered) is success
            items, _ = await attention._deliveries(None)
            failures = [item for item in items if item["facts"]["source"] == "answer_send"]
            assert len(failures) == int(not success)
            if failures:
                assert channel in failures[0]["title"].lower()
                assert "7" in failures[0]["title"]
                assert ANSWER.splitlines()[0] in failures[0]["title"]
                assert failures[0]["since"]
                state = "uncertain" if failure == "unknown" else "failed"
                assert failures[0]["facts"]["state"] == state
                assert await pool.fetchval("SELECT state FROM channel_outbox") == state
                ack = await attention_acks.acknowledge(
                    keys=[failures[0]["key"]], via="web", operator="test",
                )
                assert ack["count"] == 1
                section = await attention.read_section("deliveries")
                assert failures[0]["key"] not in {item["key"] for item in section["pending"]}
            status = edit.await_args.args[-1]
            if success:
                assert status.encode() == "✅ 完成 · 用时 0s · 工具 0 次".encode()
            else:
                assert status == "❌ 发送失败"

        finally:
            loop.cancel()
            await loop
            await adapter._channel_outbox.stop()
            await bus.shutdown()
        if not success:
            if enabled and failure == "rejected":
                # A terminal journal checkpoint also survives outbox housekeeping.
                await pool.execute("DELETE FROM channel_outbox WHERE state='failed'")
            await restart(tmp_path, monkeypatch, channel, enabled, message, calls, send)

    run_db(check, monkeypatch, timeout=12)


@pytest.mark.parametrize(("channel", "mode"), [
    ("lark", "backoff"), ("telegram", "backoff"), ("telegram", "multipart"),
    ("telegram", "in_flight"),
])
def test_restart_preserves_answer_delivery_state(tmp_path, monkeypatch, channel, mode):
    calls = []
    stopping_point = asyncio.Event()
    first_part = 2 if mode == "multipart" else 1

    async def send(**kwargs):
        calls.append(kwargs)
        if len(calls) == first_part:
            if mode == "in_flight":
                stopping_point.set()
                await asyncio.Event().wait()
            if channel == "lark":
                raise LarkCliError("not connected", not_sent=True)
            raise TelegramWriteError("not connected", outbound.ErrorClass.TRANSIENT)
        return "41" if channel == "lark" else SimpleNamespace(message_id=41)

    async def check(pool):
        def hold_backoff(*args):
            stopping_point.set()
            return 60

        monkeypatch.setattr(outbound, "backoff", hold_backoff)
        message = envelope(channel)
        if mode == "multipart":
            message.payload["text"] = "x" * 4000 + "\n" + "next part"

        def adapter_at(bus):
            adapter = setup(monkeypatch, channel, False, send)
            adapter._bus, adapter._running = bus, True
            return adapter

        first_bus = MessageBus(tmp_path)
        await first_bus.start()
        first = adapter_at(first_bus)
        loop = asyncio.create_task(first._outbound_loop())
        try:
            await first_bus.publish(message)
            async with asyncio.timeout(3):
                await stopping_point.wait()
            assert len(calls) == first_part
        finally:
            loop.cancel()
            await loop
            await first_bus.shutdown()
        assert [pending.message_id for pending in first_bus.journal.undelivered()] == [message.message_id]

        second_bus = MessageBus(tmp_path)
        await second_bus.start()
        second = adapter_at(second_bus)
        delivered = asyncio.Future()
        second.delivery_observer = delivered.set_result
        loop = asyncio.create_task(second._outbound_loop())
        try:
            async with asyncio.timeout(3):
                assert await delivered is (mode != "in_flight")
            assert len(calls) == first_part + int(mode != "in_flight")
            if mode == "multipart":
                assert calls[1]["text"] == calls[2]["text"] == "next part"
            assert (message.message_id in second_bus.journal._delivered) is (mode != "in_flight")
            items, _ = await attention._deliveries(None)
            assert [item["facts"]["state"] for item in items if item["facts"]["source"] == "answer_send"] == (
                ["uncertain"] if mode == "in_flight" else [])
        finally:
            loop.cancel()
            await loop
            await second_bus.shutdown()

    run_db(check, monkeypatch, timeout=10)


async def restart(tmp_path, monkeypatch, channel, enabled, message, calls, send, card_send=None):
    before = len(calls)
    items, _ = await attention._deliveries(None)
    bus = MessageBus(tmp_path)
    await bus.start()
    adapter = setup(monkeypatch, channel, enabled, send)
    if card_send is not None:
        adapter._cards = SimpleNamespace(send=card_send)
    adapter._bus, adapter._running = bus, True
    seen = []
    module = __import__(type(adapter).__module__, fromlist=["record_reply"])
    observed = asyncio.Event()

    async def record(_channel, envelope, receipt, **kwargs):
        seen.append((envelope.message_id, receipt.success))
        observed.set()

    monkeypatch.setattr(module, "record_reply", record)
    loop = asyncio.create_task(adapter._outbound_loop())
    try:
        async with asyncio.timeout(3):
            await observed.wait()
            # A later answer must still advance through the same subscription.
            observed.clear()
            later = envelope(channel)
            later.payload["text"] = "Later answer"
            await bus.publish(later)
            await observed.wait()
        assert seen == [(message.message_id, False), (later.message_id, True)]
        assert [call for call in calls[before:] if "Later answer" not in str(call)] == []
        assert message.message_id not in bus.journal._delivered
        assert (await attention._deliveries(None))[0] == items
    finally:
        loop.cancel()
        await loop
        await adapter._channel_outbox.stop()
        await bus.shutdown()


@pytest.mark.parametrize("enabled", [False, True], ids=["off", "on"])
@pytest.mark.parametrize("channel", ["lark", "telegram"])
@pytest.mark.parametrize("success", [False, True], ids=["rejected", "sent"])
@pytest.mark.parametrize("intro", ["", "Introduction\n\n"], ids=["card-only", "body-and-card"])
def test_answer_card_text_fallback(tmp_path, monkeypatch, channel, enabled, success, intro):
    calls = []
    card = card_actions.Card(ANSWER, (card_actions.Button("Confirm", "synthetic:confirm"),))

    async def send(**kwargs):
        calls.append(kwargs)
        if kwargs.get("text", kwargs.get("markdown")) in {"Later answer", "Introduction"}:
            return "42" if channel == "lark" else SimpleNamespace(message_id=42)
        if channel == "lark":
            if success:
                return "41"
            raise LarkCliError("text rejected", code=400)
        if kwargs.get("reply_markup") or not success:
            raise TelegramWriteError("rejected", outbound.ErrorClass.REJECTED)
        return SimpleNamespace(message_id=41)

    async def send_card(*args, **kwargs):
        calls.append({"card": True})
        raise LarkCliError("card rejected", code=400)

    async def check(pool):
        adapter = setup(monkeypatch, channel, enabled, send)
        if channel == "lark":
            adapter._cards = SimpleNamespace(send=send_card)
        monkeypatch.setattr(card_actions, "bind", AsyncMock())
        message = envelope(channel)
        message.payload["text"] = intro + ANSWER
        message.metadata["cards"] = [card.to_dict()]
        bus = MessageBus(tmp_path)
        await bus.start()
        adapter._bus, adapter._running = bus, True
        adapter._status._send = AsyncMock(return_value="17")
        edit = adapter._status._edit = AsyncMock()
        adapter._status._clock = lambda: 0
        await adapter._status.update(message.correlation_id, "7", {"phase": "thinking"})
        observed = asyncio.Event()
        module = __import__(type(adapter).__module__, fromlist=["record_reply"])

        async def record(*args, **kwargs):
            observed.set()

        monkeypatch.setattr(module, "record_reply", record)
        settle = Mock()
        original = module.settle_sent

        def count_settle(*args):
            settle(*args)
            return original(*args)

        monkeypatch.setattr(module, "settle_sent", count_settle)
        monkeypatch.setattr(outbound, "SEND_WAIT_SECONDS", .01)
        loop = asyncio.create_task(adapter._outbound_loop())
        try:
            await bus.publish(message)
            async with asyncio.timeout(4):
                await observed.wait()
            assert edit.await_args.args[-1] == ("✅ 完成 · 用时 0s · 工具 0 次" if success else "❌ 发送失败")
            assert (message.message_id in bus.journal._delivered) is success
            assert settle.call_count == int(success)
            items, _ = await attention._deliveries(None)
            failures = [item for item in items if item["facts"]["source"] == "answer_send"]
            assert len(failures) == int(not success)
            assert len(calls) == 2 + bool(intro)
            if failures:
                assert ANSWER.splitlines()[0] in failures[0]["title"]
        finally:
            loop.cancel()
            await loop
            await adapter._channel_outbox.stop()
            await bus.shutdown()
        if not success:
            # Mixed replies also exercise a Lark restart without a card transport.
            await restart(tmp_path, monkeypatch, channel, enabled, message, calls, send,
                          send_card if channel == "lark" and not intro else None)
        else:
            restarted = MessageBus(tmp_path)
            await restarted.start()
            try:
                assert not list(restarted.journal.undelivered())
            finally:
                await restarted.shutdown()

    run_db(check, monkeypatch, timeout=12)
