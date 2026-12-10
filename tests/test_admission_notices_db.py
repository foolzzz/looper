"""Freeze notices use the actual channel boundary and retry unsuccessful sends."""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from looper.agents import admission_notices, gate_service
from looper.agents.channels.base import PostReceipt
from looper.agents.channels.registry import ChannelRegistry
from looper.agents.gate_service import GateChat
from looper.agents.task_notice import NotifyChannel, NotifyTarget, TargetKind
from looper.db import system_settings
from tests.db_support import DSN, run_db

pytestmark = pytest.mark.skipif(
    not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL"
)
PROVIDER = "prov-claude-subscription"
KEY = "admission_alert_sent:91"


class Adapter:
    def __init__(self):
        self.calls = []
        self.failure = None
        self.block = False
        self.started = asyncio.Event()

    async def notify(self, chat, text, *, idempotency_key=None):
        self.calls.append((chat, text, idempotency_key))
        self.started.set()
        if self.block:
            await asyncio.Future()
        if isinstance(self.failure, Exception):
            raise self.failure
        return PostReceipt(not self.failure, error=self.failure)


def configure(monkeypatch, adapter):
    registry = ChannelRegistry(SimpleNamespace())
    registry._channels["channel-telegram"] = adapter
    monkeypatch.setattr(admission_notices, "_sender", registry.notify)

    async def target():
        return GateChat(
            NotifyChannel.TELEGRAM,
            NotifyTarget(TargetKind.CHAT, "synthetic-notice-chat"),
            "channel-telegram",
        )

    monkeypatch.setattr(gate_service, "dashboard_target", target)
    return registry


async def alert():
    await admission_notices.freeze_alert(
        PROVIDER, 91, until=datetime.now(timezone.utc), until_known=False, waiting=2
    )


def test_real_registry_delivers_once_with_stable_idempotency_key(monkeypatch):
    async def check(pool):
        adapter = Adapter()
        configure(monkeypatch, adapter)
        await alert()
        # A new registry after restart still honors the durable event claim.
        configure(monkeypatch, adapter)
        await alert()
        assert len(adapter.calls) == 1
        assert adapter.calls[0][0] == "synthetic-notice-chat"
        assert adapter.calls[0][2] == "admission-freeze:91"
        assert "重置时间未知" in adapter.calls[0][1]
        assert await system_settings.get_settings([KEY]) == {KEY: "sent"}

    run_db(check, monkeypatch)


@pytest.mark.parametrize("failure", ["channel unavailable", RuntimeError("transport failed")])
def test_failed_send_releases_claim_and_can_retry_after_reconfiguration(monkeypatch, failure):
    async def check(pool):
        adapter = Adapter()
        adapter.failure = failure
        configure(monkeypatch, adapter)
        await alert()
        assert await system_settings.get_settings([KEY]) == {}
        adapter.failure = None
        configure(monkeypatch, adapter)
        await alert()
        assert len(adapter.calls) == 2
        assert {call[2] for call in adapter.calls} == {"admission-freeze:91"}
        assert await system_settings.get_settings([KEY]) == {KEY: "sent"}

    run_db(check, monkeypatch)


def test_cancelled_send_releases_claim_for_retry(monkeypatch):
    async def check(pool):
        adapter = Adapter()
        adapter.block = True
        configure(monkeypatch, adapter)
        task = asyncio.create_task(alert())
        try:
            await asyncio.wait_for(adapter.started.wait(), 1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert await system_settings.get_settings([KEY]) == {}
            adapter.block = False
            await alert()
            assert len(adapter.calls) == 2
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    run_db(check, monkeypatch)


@pytest.mark.parametrize("missing", ["sender", "target"])
def test_unconfigured_delivery_does_not_claim_notice(monkeypatch, missing):
    async def check(pool):
        adapter = Adapter()
        configure(monkeypatch, adapter)
        if missing == "sender":
            monkeypatch.setattr(admission_notices, "_sender", None)
        else:
            async def no_target():
                return None
            monkeypatch.setattr(gate_service, "dashboard_target", no_target)
        await alert()
        assert await system_settings.get_settings([KEY]) == {}
        assert adapter.calls == []

    run_db(check, monkeypatch)


def test_production_body_operator_notice_does_not_record_not_sent(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from looper.agents import body_delivery, gate_service
    from tests.db_support import run_db

    async def check(pool):
        monkeypatch.setattr(gate_service, "dashboard_target", AsyncMock(return_value=None))
        record = body_delivery._record("x" * 1201, run_no=1, failed_message="part:1")
        result = await body_delivery._tell_operator(SimpleNamespace(_task_id="notice-task"), record)
        assert result.operator_notified is False

    run_db(check, monkeypatch)


@pytest.mark.parametrize("interrupt", ["before_send", "receipt_write"])
def test_interrupted_operator_notice_claim_recovers_with_a_durable_receipt(monkeypatch, interrupt):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from looper.agents import admission_notices, body_delivery, chat_settings, gate_service
    from looper.agents.channels import outbound
    from looper.agents.channels.allowlist import SenderAllowlist
    from looper.agents.channels.registry import ChannelRegistry
    from looper.agents.channels.telegram import TelegramChannelAdapter
    from looper.agents.channels.telegram_request import TelegramOutboxTransport
    from looper.agents.task_notice import NotifyChannel, NotifyTarget, TargetKind
    from looper.db import system_settings
    from tests.db_support import run_db

    async def check(pool):
        reached, release = asyncio.Event(), asyncio.Event()
        target = NotifyTarget(TargetKind.CHAT, "7")
        gate = gate_service.GateChat(NotifyChannel.TELEGRAM, target)
        monkeypatch.setattr(gate_service, "dashboard_target", AsyncMock(return_value=gate))
        monkeypatch.setattr(chat_settings, "_outbound_enabled", False)
        platform = AsyncMock(return_value=SimpleNamespace(message_id=1))
        adapter = TelegramChannelAdapter(bot_token="0:synthetic",
                                         allowlist=SenderAllowlist("channel-telegram", frozenset()))
        adapter._app = SimpleNamespace(bot=SimpleNamespace(send_message=platform))
        gateway = outbound.Gateway(adapter.channel_id)
        outbox = adapter._channel_outbox = outbound.Outbox(
            adapter.channel_id, TelegramOutboxTransport(lambda: adapter._app.bot), gateway,
            protocol=outbound.OutboundProtocol.TELEGRAM)
        registry = ChannelRegistry(AsyncMock())
        registry._channels[adapter.channel_id] = adapter
        agent = SimpleNamespace(_task_id="notice-task")
        record = body_delivery._record("x" * 1201, run_no=1, failed_message="part:1")
        key = "body-delivery:notice-task:1:part:1"

        posts = 0

        async def first_send(*args, **kwargs):
            nonlocal posts
            posts += 1
            if interrupt == "before_send" and not reached.is_set():
                reached.set()
                await release.wait()
            return await registry.post(*args, **kwargs)

        async def legacy(channel_id, chat_id, text, **kwargs):
            result = await first_send(channel_id, target, text, idempotency_key=kwargs["idempotency_key"])
            return result.success, result.error

        monkeypatch.setattr(admission_notices, "_sender", legacy)
        monkeypatch.setattr(admission_notices, "_receipt_sender", first_send, raising=False)
        try:
            if interrupt == "before_send":
                first = asyncio.create_task(body_delivery._tell_operator(agent, record))
                try:
                    async with asyncio.timeout(5):
                        await reached.wait()
                        assert not (await body_delivery._tell_operator(agent, record)).operator_notified
                        first.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await first
                finally:
                    release.set()
                    await asyncio.gather(first, return_exceptions=True)
                platform.assert_not_awaited()
            else:
                with monkeypatch.context() as patch:
                    failed = AsyncMock(side_effect=ConnectionError("receipt write interrupted"))
                    patch.setattr(system_settings, "put_settings", failed)
                    patch.setattr(system_settings, "finish_lease", failed, raising=False)
                    await body_delivery._tell_operator(agent, record)
                    failed.assert_awaited_once()
                assert platform.await_count == 1
            assert posts == 1
            assert (await system_settings.get_settings([key]))[key].startswith("sending")
            await pool.execute("UPDATE system_settings SET updated_at=now()-interval '1 hour' WHERE key=$1", key)
            recovered = await body_delivery._tell_operator(agent, record)
            assert recovered.operator_notified
            assert platform.await_count == 1
            assert posts == (2 if interrupt == "before_send" else 1)
            assert (await system_settings.get_settings([key]))[key] == "sent"
            assert await pool.fetchval("SELECT count(*) FROM channel_outbox WHERE state='sent'") == 1
        finally:
            await outbox.stop()
            await gateway.stop()

    run_db(check, monkeypatch)


def test_expired_operator_notice_lease_can_only_be_finished_by_its_current_owner(monkeypatch):
    async def check(pool):
        key = "notice:lease"
        before, after = "sending:before:route", "sending:after:route"
        assert await system_settings.claim_lease(key, before, expired_pattern="sending:%:route", seconds=120)
        assert not await system_settings.claim_lease(key, after, expired_pattern="sending:%:route", seconds=120)
        await pool.execute("UPDATE system_settings SET updated_at=now()-interval '1 hour' WHERE key=$1", key)
        assert not await system_settings.claim_lease(
            key, "sending:other:different-route", expired_pattern="sending:%:different-route", seconds=120)
        assert await system_settings.claim_lease(key, after, expired_pattern="sending:%:route", seconds=120)
        assert not await system_settings.finish_lease(key, before, receipt="sent")
        assert not await system_settings.finish_lease(key, before, receipt=None)
        assert (await system_settings.get_settings([key]))[key] == after
        assert await system_settings.finish_lease(key, after, receipt="sent")

    run_db(check, monkeypatch)


@pytest.mark.parametrize("available", [True, False])
def test_lark_operator_notice_uses_durable_receipt_when_gateway_is_off(tmp_path, monkeypatch, available):
    from unittest.mock import AsyncMock

    from looper.agents import chat_settings
    from looper.agents.channels.allowlist import SenderAllowlist
    from looper.agents.channels.lark import LarkChannelAdapter

    async def check(pool):
        platform = AsyncMock(return_value="message")
        adapter = LarkChannelAdapter(allowlist=SenderAllowlist("channel-lark", frozenset()), runtime_root=tmp_path,
                                     transport=SimpleNamespace(send=platform, reply=platform))
        registry = ChannelRegistry(AsyncMock())
        registry._channels[adapter.channel_id] = adapter
        target = GateChat(NotifyChannel.LARK, NotifyTarget(TargetKind.CHAT, "oc_operator"))
        monkeypatch.setattr(gate_service, "dashboard_target", AsyncMock(return_value=target))
        monkeypatch.setattr(chat_settings, "_outbound_enabled", False)
        monkeypatch.setattr(admission_notices, "_receipt_sender", registry.post)
        if not available:
            adapter._transport.outbox = None
        try:
            receipt = await admission_notices.operator_notice_receipt("notice:lark", "Alert")
            if available:
                assert receipt is admission_notices.NoticeReceipt.CONFIRMED
                platform.assert_awaited_once()
                assert await pool.fetchval("SELECT state FROM channel_outbox") == "sent"
            else:
                assert receipt is admission_notices.NoticeReceipt.NOT_SENT
                platform.assert_not_awaited()
        finally:
            await adapter._channel_outbox.stop()
            await adapter._gateway.stop()

    run_db(check, monkeypatch)


def test_legacy_operator_notice_claim_reuses_a_persistent_receipt(monkeypatch):
    from unittest.mock import AsyncMock

    from looper.db import channel_outbox

    async def check(pool):
        key = "notice:legacy"
        target = GateChat(NotifyChannel.TELEGRAM, NotifyTarget(TargetKind.CHAT, "7"))
        sender = AsyncMock()
        monkeypatch.setattr(gate_service, "dashboard_target", AsyncMock(return_value=target))
        monkeypatch.setattr(admission_notices, "_receipt_sender", sender)
        await system_settings.put_settings({key: "sending"})
        assert await admission_notices.operator_notice_receipt(key, "Alert") is admission_notices.NoticeReceipt.NOT_SENT
        row = await channel_outbox.insert_or_get({
            "channel_id": target.channel_id, "chat": target.target.id, "idempotency_key": key,
            "body": {"text": "Alert"}, "kind": "send", "source": "notify",
        })
        await channel_outbox.mark_sent(row["id"], "message")
        assert await admission_notices.operator_notice_receipt(
            key, "Alert") is admission_notices.NoticeReceipt.PREVIOUSLY_CONFIRMED
        sender.assert_not_awaited()
        assert (await system_settings.get_settings([key]))[key] == "sent"

    run_db(check, monkeypatch)
