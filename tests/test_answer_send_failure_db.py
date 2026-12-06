"""Answer delivery through the adapters, journal, status line and Needs you."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import attention, chat_settings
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
            pending = failure == "retry_exhausted" and not enabled
            expected = 2 if success else 3 if failure == "retry_exhausted" or (
                failure == "unknown" and channel == "lark" and enabled) else 1
            if failure == "rejected" and channel == "telegram":
                expected = 2  # explicitly rejected Markdown may fall back to plain text
            assert len(calls) == expected
            if success and channel == "telegram":
                assert calls[0]["parse_mode"] == calls[1]["parse_mode"]
            assert len(sent) == int(success)
            assert (message.message_id in bus._journal._delivered) is not pending
            items, _ = await attention._deliveries(None)
            failures = [item for item in items if item["facts"]["source"] == "answer_send"]
            assert len(failures) == int(not success)
            if failures:
                assert channel in failures[0]["title"].lower()
                assert "7" in failures[0]["title"]
                assert ANSWER.splitlines()[0] in failures[0]["title"]
                assert failures[0]["since"]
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

    run_db(check, monkeypatch, timeout=12)


@pytest.mark.parametrize("channel", ["lark", "telegram"])
def test_restart_replays_an_answer_stopped_in_retry_backoff(tmp_path, monkeypatch, channel):
    calls = []
    sleeping = asyncio.Event()

    async def send(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            if channel == "lark":
                raise LarkCliError("not connected", not_sent=True)
            raise TelegramWriteError("not connected", outbound.ErrorClass.TRANSIENT)
        return "41" if channel == "lark" else SimpleNamespace(message_id=41)

    async def check(pool):
        def hold_backoff(*args):
            sleeping.set()
            return 60

        monkeypatch.setattr(outbound, "backoff", hold_backoff)
        message = envelope(channel)
        first_bus = MessageBus(tmp_path)
        await first_bus.start()
        first = setup(monkeypatch, channel, False, send)
        first._bus, first._running = first_bus, True
        loop = asyncio.create_task(first._outbound_loop())
        try:
            await first_bus.publish(message)
            async with asyncio.timeout(3):
                await sleeping.wait()
            assert len(calls) == 1
        finally:
            loop.cancel()
            await loop
            await first_bus.shutdown()
        assert [pending.message_id for pending in first_bus.journal.undelivered()] == [message.message_id]

        second_bus = MessageBus(tmp_path)
        await second_bus.start()
        second = setup(monkeypatch, channel, False, send)
        second._bus, second._running = second_bus, True
        delivered = asyncio.Event()
        second.delivery_observer = lambda success: delivered.set() if success else None
        loop = asyncio.create_task(second._outbound_loop())
        try:
            async with asyncio.timeout(3):
                await delivered.wait()
            assert len(calls) == 2
            assert message.message_id in second_bus.journal._delivered
            items, _ = await attention._deliveries(None)
            assert not any(item["facts"]["source"] == "answer_send" for item in items)
        finally:
            loop.cancel()
            await loop
            await second_bus.shutdown()

    run_db(check, monkeypatch, timeout=10)
