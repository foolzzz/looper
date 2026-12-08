"""Telegram persists each send without relying on platform idempotency."""
import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from tests.db_support import DSN, run_db

pytestmark = pytest.mark.skipif(not DSN, reason='disposable PostgreSQL required')


def test_telegram_attempt_delivers_once_and_replay_keeps_receipt(monkeypatch):
    from looper.agents.channels import outbound

    async def check(pool):
        transport = AsyncMock()
        transport.send.return_value = '41'
        box = outbound.Outbox('telegram-test', transport, outbound.Gateway('telegram-test'),
                              protocol=outbound.OutboundProtocol.TELEGRAM)
        try:
            first = await box.send('send', '123', {'text': 'hello'}, None, 'answer', 'answer')
            replay = await box.send('send', '123', {'text': 'hello'}, None, 'answer', 'answer')
            assert first.success and replay == first
            assert first.external_ids == ('41',)
            assert transport.send.await_count == 1
        finally:
            await box.stop()
    run_db(check, monkeypatch, timeout=5)


@pytest.mark.parametrize('attempted', [False, True])
def test_telegram_restart_retries_only_an_unattempted_claim(monkeypatch, attempted):
    from looper.agents.channels import outbound
    from looper.db import channel_outbox as db

    async def check(pool):
        row = await db.insert_or_get(dict(channel_id='telegram-test', idempotency_key='interrupted',
                                         kind='send', chat='123', body={'text': 'hello'}, source='answer'))
        await db.mark_sending(row['id'])
        if attempted:
            await db.mark_attempted(row['id'], datetime.now(timezone.utc))
        transport = AsyncMock()
        transport.send.return_value = '41'
        box = outbound.Outbox('telegram-test', transport, outbound.Gateway('telegram-test'),
                              protocol=outbound.OutboundProtocol.TELEGRAM)
        try:
            await box.start()
            if attempted:
                assert (await db.get(row['id']))['state'] == 'uncertain'
                receipt = await box.send('send', '123', {'text': 'hello'}, None, 'interrupted', 'answer')
                assert receipt.result == outbound.PostOutcome.UNKNOWN
                assert (await db.get(row['id']))['state'] == 'uncertain'
                transport.send.assert_not_awaited()
            else:
                async def sent():
                    while (await db.get(row['id']))['state'] != 'sent':
                        await asyncio.sleep(0.01)
                await asyncio.wait_for(sent(), 5)
                assert transport.send.await_count == 1
                receipt = await box.send('send', '123', {'text': 'hello'}, None, 'interrupted', 'answer')
                assert receipt.success and transport.send.await_count == 1
        finally:
            await box.stop()
    run_db(check, monkeypatch, timeout=5)


def test_definite_failure_can_retry_without_becoming_uncertain(monkeypatch):
    from looper.agents.channels import outbound

    async def check(pool):
        transport = AsyncMock()
        transport.send.side_effect = [ConnectionError('not connected'), '42']
        original = outbound.classify
        monkeypatch.setattr(outbound, 'classify', lambda exc: (outbound.ErrorClass.TRANSIENT, None)
                            if isinstance(exc, ConnectionError) else original(exc))
        monkeypatch.setattr(outbound, 'backoff', lambda *args: 0)
        box = outbound.Outbox('telegram-test', transport, outbound.Gateway('telegram-test'),
                              protocol=outbound.OutboundProtocol.TELEGRAM)
        try:
            receipt = await box.send('send', '123', {'text': 'hello'}, None, 'retry', 'notify')
            assert receipt.success and receipt.external_ids == ('42',)
            assert transport.send.await_count == 2
            row, = await pool.fetch('SELECT * FROM channel_outbox')
            assert row['state'] == 'sent' and row['attempts'] == 2
        finally:
            await box.stop()
    run_db(check, monkeypatch, timeout=5)


def test_rejected_body_replacement_is_atomic_and_keeps_the_row(monkeypatch):
    from looper.agents.channels import outbound
    from looper.db import channel_outbox as db

    async def check(pool):
        transport = AsyncMock()
        transport.send.side_effect = [outbound.LarkCliError('bad HTML', code=400), '43']
        box = outbound.Outbox('telegram-test', transport, outbound.Gateway('telegram-test'),
                              protocol=outbound.OutboundProtocol.TELEGRAM)
        try:
            rejected = await box.send('send', '123', {'text': '<bad>', 'parse_mode': 'HTML'}, None,
                                      'chunk', 'answer')
            assert rejected.result == outbound.PostOutcome.REJECTED
            before, = await pool.fetch('SELECT * FROM channel_outbox')
            receipts = await asyncio.gather(*[
                box.send('send', '123', {'text': 'plain'}, None, 'chunk', 'answer', replace_rejected=True)
                for _ in range(2)])
            assert all(receipt.success for receipt in receipts)
            current = await db.get(before['id'])
            assert current['state'] == 'sent' and current['body'] == {'text': 'plain'}
            assert await pool.fetchval('SELECT count(*) FROM channel_outbox') == 1
            assert transport.send.await_count == 2
        finally:
            await box.stop()
    run_db(check, monkeypatch, timeout=5)


@pytest.mark.parametrize('state', ['uncertain', 'sent', 'rejected', 'unknown'])
def test_body_replacement_never_reopens_possible_or_repeated_delivery(monkeypatch, state):
    from looper.agents.channels import outbound
    from looper.db import channel_outbox as db

    async def check(pool):
        row = await db.insert_or_get(dict(channel_id='telegram-test', idempotency_key='chunk', kind='send',
                                         chat='123', body={'text': 'plain'}, source='answer'))
        if state == 'uncertain':
            await db.mark_uncertain(row['id'], 'response lost')
        elif state == 'sent':
            await db.mark_sent(row['id'], '44')
        else:
            await db.mark_failed(row['id'], state, 'plain refused too')
        transport = AsyncMock()
        box = outbound.Outbox('telegram-test', transport, outbound.Gateway('telegram-test'),
                              protocol=outbound.OutboundProtocol.TELEGRAM)
        try:
            await box.send('send', '123', {'text': 'plain'}, None, 'chunk', 'answer', replace_rejected=True)
            assert (await db.get(row['id']))['state'] == (state if state in {'sent', 'uncertain'} else 'failed')
            transport.send.assert_not_awaited()
        finally:
            await box.stop()
    run_db(check, monkeypatch, timeout=5)


def test_rejected_replacement_does_not_send_without_database_proof(monkeypatch):
    from looper.agents.channels import outbound
    from looper.db import channel_outbox as db

    async def check(pool):
        monkeypatch.setattr(db, 'insert_or_get', AsyncMock(side_effect=ConnectionError('unavailable')))
        transport = AsyncMock()
        box = outbound.Outbox('telegram-test', transport, outbound.Gateway('telegram-test'),
                              protocol=outbound.OutboundProtocol.TELEGRAM)
        receipt = await box.send('send', '123', {'text': 'plain'}, None, 'chunk', 'answer', replace_rejected=True)
        assert receipt.result == outbound.PostOutcome.UNKNOWN
        transport.send.assert_not_awaited()
    run_db(check, monkeypatch, timeout=5)


def test_rejected_replacement_database_failure_returns_unknown(monkeypatch, caplog):
    from looper.agents.channels import outbound
    from looper.db import channel_outbox as db

    async def check(pool):
        item = await db.insert_or_get(dict(channel_id='telegram-test', idempotency_key='chunk', kind='send',
                                          chat='123', body={'text': '<bad>', 'parse_mode': 'HTML'}, source='answer'))
        await db.mark_failed(item['id'], 'rejected', 'bad HTML')
        monkeypatch.setattr(db, 'replace_rejected_body', AsyncMock(side_effect=ConnectionError('unavailable')))
        transport = AsyncMock()
        box = outbound.Outbox('telegram-test', transport, outbound.Gateway('telegram-test'),
                              protocol=outbound.OutboundProtocol.TELEGRAM)
        receipt = await box.send('send', '123', {'text': 'plain'}, None, 'chunk', 'answer', replace_rejected=True)
        assert receipt.result == outbound.PostOutcome.UNKNOWN
        assert 'cannot verify rejected delivery' in receipt.error
        assert 'outbound rejected body replacement failed' in caplog.text
        assert (await db.get(item['id']))['state'] == 'failed'
        transport.send.assert_not_awaited()
    run_db(check, monkeypatch, timeout=5)


@pytest.mark.parametrize("failure", [None, "write", "read"])
def test_telegram_body_requires_outbox_with_global_outbound_off(monkeypatch, failure):
    from types import SimpleNamespace

    from looper.agents import chat_settings
    from looper.agents.channels import outbound
    from looper.agents.channels.allowlist import SenderAllowlist
    from looper.agents.channels.registry import ChannelRegistry
    from looper.agents.channels.telegram import TelegramChannelAdapter
    from looper.agents.channels.telegram_request import TelegramOutboxTransport
    from looper.agents.task_notice import NotifyTarget, TargetKind
    from looper.db import channel_outbox, tasks

    async def check(pool):
        await pool.execute("INSERT INTO projects (id, name) VALUES ('p', 'Project')")
        await tasks.create_task(task_id="body-task", requirement="Write", project_id="p")
        monkeypatch.setattr(chat_settings, "_outbound_enabled", False)
        platform = AsyncMock(return_value=SimpleNamespace(message_id=1))
        adapter = TelegramChannelAdapter(bot_token="0:synthetic",
                                         allowlist=SenderAllowlist("channel-telegram", frozenset()))
        adapter._app = SimpleNamespace(bot=SimpleNamespace(send_message=platform))
        gateway = outbound.Gateway(adapter.channel_id)
        box = adapter._channel_outbox = outbound.Outbox(
            adapter.channel_id, TelegramOutboxTransport(lambda: adapter._app.bot), gateway,
            protocol=outbound.OutboundProtocol.TELEGRAM)
        registry = ChannelRegistry(AsyncMock())
        registry._channels[adapter.channel_id] = adapter
        key = "body:body-task:1:1"
        if failure == "write":
            monkeypatch.setattr(channel_outbox, "insert_or_get", AsyncMock(side_effect=OSError("write unavailable")))
        if failure == "read":
            monkeypatch.setattr(channel_outbox, "get", AsyncMock(side_effect=OSError("read unavailable")))
            # This case observes the caller's routing. Leave the durable row pending
            # so a worker dispatch cannot be mistaken for a direct send.
            monkeypatch.setattr(box, "_run", AsyncMock())

        async def submit():
            with outbound.body_post(retry_rejected=False, owner=("body-task", 1)):
                return await registry.post(adapter.channel_id, NotifyTarget(TargetKind.CHAT, "7"),
                                           "body", idempotency_key=key)

        try:
            if failure == "read":
                with pytest.raises(OSError, match="read unavailable"):
                    await submit()
            else:
                result = await submit()
                assert result.success is (failure is None)
            if failure:
                platform.assert_not_awaited()
            else:
                platform.assert_awaited_once()
            row = await pool.fetchrow(
                "SELECT task_id, run_no, state FROM channel_outbox WHERE idempotency_key=$1", key)
            if failure == "write":
                assert row is None
            else:
                assert tuple(row) == ("body-task", 1, "pending" if failure == "read" else "sent")
        finally:
            await box.stop()
            await gateway.stop()

    run_db(check, monkeypatch)
