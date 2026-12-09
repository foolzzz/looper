"""A provably unsent Telegram notice part may be reopened a bounded number of times.

The count lives on the outbox row. Accepted parts and unknown outcomes are not sent again.
An answer that has exhausted its retries stays exhausted.
"""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import httpx
import pytest

from looper.agents import chat_settings
from looper.agents.bus import MessageBus
from looper.agents.channels.allowlist import SenderAllowlist
from looper.agents.message import MANAGER_ADDRESS, MessageEnvelope, MessageType, channel_address
from looper.agents.task_notice import Notice, NotifyChannel, NotifyTarget, TargetKind
from tests.db_support import DSN, run_db
from tests.test_telegram_outbound import adapter


@pytest.fixture
def telegram_http(monkeypatch):
    from telegram.request import HTTPXRequest

    class API:
        def __init__(self):
            self.calls = []

        async def request(self, url, request_data=None, **kwargs):
            method = url.rsplit('/', 1)[-1]
            data = request_data.parameters if request_data else {}
            if method == 'getUpdates':
                await asyncio.sleep(.01)
                result = []
            elif method == 'getMe':
                result = {'id': 1, 'is_bot': True, 'first_name': 'Synthetic', 'username': 'synthetic_bot'}
            elif method == 'sendMessage':
                self.calls.append((method, data))
                result = {'message_id': len(self.calls), 'date': 1,
                          'chat': {'id': data.get('chat_id', 0), 'type': 'private'}, 'text': data.get('text')}
            else:
                result = True
            return 200, json.dumps({'ok': True, 'result': result}).encode()

    api = API()

    async def request(transport, **kwargs):
        return await api.request(**kwargs)

    monkeypatch.setattr(HTTPXRequest, 'do_request', request)
    return api

pytestmark = pytest.mark.skipif(not DSN, reason='disposable PostgreSQL required')


def _notice(text='hello'):
    target = NotifyTarget(TargetKind.CHAT, '7')
    item = Notice(NotifyChannel.TELEGRAM, target, text, channel_id='channel-telegram')
    return MessageEnvelope.create(
        source=MANAGER_ADDRESS, target=channel_address('telegram'),
        message_type=MessageType.CHAT_NOTICE, payload=item.payload(),
        correlation_id='notice-reopen', metadata={'origin_channel_id': 'channel-telegram'})


async def _failed(db, *, source, error_class='transient', state='failed', key='part'):
    row = await db.insert_or_get(dict(channel_id='telegram-test', idempotency_key=key, kind='send',
                                     chat='123', body={'text': 'part'}, source=source))
    if state == 'sent':
        await db.mark_sent(row['id'], '44')
    elif state == 'uncertain':
        await db.mark_uncertain(row['id'], 'lost response')
    else:
        await db.mark_failed(row['id'], error_class, 'not connected')
    return await db.get(row['id'])


def test_notice_reopen_once_then_delivers(monkeypatch):
    from looper.agents.channels import outbound
    from looper.db import channel_outbox as db

    async def check(pool):
        row = await _failed(db, source='notice')
        transport = AsyncMock()
        transport.send.return_value = '45'
        box = outbound.Outbox('telegram-test', transport, outbound.Gateway('telegram-test'),
                              protocol=outbound.OutboundProtocol.TELEGRAM)
        try:
            receipt = await box.send('send', '123', {'text': 'part'}, None, 'part', 'notice',
                                     retry_transient=True)
            assert receipt.success and receipt.external_ids == ('45',)
            assert transport.send.await_count == 1
            stored = await db.get(row['id'])
            assert stored['state'] == 'sent' and stored['reopen_count'] == 1
        finally:
            await box.stop()

    run_db(check, monkeypatch, timeout=5)


def test_notice_reopen_stops_at_the_bound_and_is_recorded(monkeypatch):
    from looper.agents.attention import _delivery_item
    from looper.agents.channels import outbound
    from looper.db import attention as attention_store
    from looper.db import channel_outbox as db

    async def check(pool):
        row = await _failed(db, source='notice')
        bound = outbound.MAX_NOTICE_TRANSIENT_REOPENS
        early, _ = await attention_store.uncertain_deliveries(
            datetime.now(timezone.utc) - timedelta(hours=1), 20)
        assert [item for item in early if item['source'] == 'notice_send'] == []
        for expected in range(1, bound + 1):
            opened = await db.reopen_transient(row['id'], bound=bound)
            assert opened['state'] == 'pending' and opened['reopen_count'] == expected
            await db.mark_failed(row['id'], 'transient', 'not connected')
        transport = AsyncMock()
        transport.send.return_value = '46'
        box = outbound.Outbox('telegram-test', transport, outbound.Gateway('telegram-test'),
                              protocol=outbound.OutboundProtocol.TELEGRAM)
        try:
            receipt = await box.send('send', '123', {'text': 'part'}, None, 'part', 'notice',
                                     retry_transient=True)
            assert receipt.success is False and receipt.provably_unsent is False
            transport.send.assert_not_awaited()
        finally:
            await box.stop()
        stored = await db.get(row['id'])
        assert stored['state'] == 'failed' and stored['error_class'] == 'transient'
        assert stored['reopen_count'] == bound
        found, _ = await attention_store.uncertain_deliveries(
            datetime.now(timezone.utc) - timedelta(hours=1), 20)
        recorded = [item for item in found if item['source'] == 'notice_send']
        assert [item['key'] for item in recorded] == [str(row['id'])]
        shown = _delivery_item(recorded[0])
        assert shown['facts']['source'] == 'notice_send'
        assert '重开已达上限' in shown['title']

    run_db(check, monkeypatch, timeout=5)


@pytest.mark.parametrize('state,error_class', [
    ('sent', None),
    ('uncertain', 'unknown'),
    ('failed', 'rejected'),
    ('failed', 'rate_limited'),
])
def test_reopen_never_retries_sent_uncertain_rejected_or_rate_limited(monkeypatch, state, error_class):
    from looper.agents.channels import outbound
    from looper.db import channel_outbox as db

    async def check(pool):
        row = await _failed(db, source='notice', error_class=error_class or 'transient', state=state)
        transport = AsyncMock()
        transport.send.return_value = '47'
        box = outbound.Outbox('telegram-test', transport, outbound.Gateway('telegram-test'),
                              protocol=outbound.OutboundProtocol.TELEGRAM)
        try:
            receipt = await box.send('send', '123', {'text': 'part'}, None, 'part', 'notice',
                                     retry_transient=True)
            transport.send.assert_not_awaited()
            stored = await db.get(row['id'])
            assert stored['state'] == state and stored['reopen_count'] == 0
            assert receipt.success is (state == 'sent')
            assert receipt.provably_unsent is False
        finally:
            await box.stop()

    run_db(check, monkeypatch, timeout=5)


def test_answer_part_never_reopens(monkeypatch):
    from looper.agents.channels import outbound
    from looper.db import channel_outbox as db

    async def check(pool):
        row = await _failed(db, source='answer')
        transport = AsyncMock()
        transport.send.return_value = '48'
        box = outbound.Outbox('telegram-test', transport, outbound.Gateway('telegram-test'),
                              protocol=outbound.OutboundProtocol.TELEGRAM)
        try:
            receipt = await box.send('send', '123', {'text': 'part'}, None, 'part', 'answer',
                                     retry_transient=True)
            transport.send.assert_not_awaited()
            assert receipt.success is False and receipt.provably_unsent is False
            stored = await db.get(row['id'])
            assert stored['state'] == 'failed' and stored['reopen_count'] == 0
            direct = await db.reopen_transient(row['id'], bound=outbound.MAX_NOTICE_TRANSIENT_REOPENS)
            assert direct['state'] == 'failed' and direct['reopen_count'] == 0
        finally:
            await box.stop()

    run_db(check, monkeypatch, timeout=5)


def test_reopen_count_survives_a_restart(monkeypatch):
    from looper.agents.channels import outbound
    from looper.db import channel_outbox as db

    async def check(pool):
        row = await _failed(db, source='notice')
        opened = await db.reopen_transient(row['id'], bound=outbound.MAX_NOTICE_TRANSIENT_REOPENS)
        assert opened['reopen_count'] == 1 and opened['attempts'] == 0 and opened['state'] == 'pending'
        await db.mark_failed(row['id'], 'transient', 'not connected')
        async with pool.acquire() as restarted:
            count = await restarted.fetchval('SELECT reopen_count FROM channel_outbox WHERE id=$1', row['id'])
        assert count == 1
        transport = AsyncMock()
        transport.send.return_value = '49'
        box = outbound.Outbox('telegram-test', transport, outbound.Gateway('telegram-test'),
                              protocol=outbound.OutboundProtocol.TELEGRAM)
        try:
            receipt = await box.send('send', '123', {'text': 'part'}, None, 'part', 'notice',
                                     retry_transient=True)
            assert receipt.success and transport.send.await_count == 1
            assert (await db.get(row['id']))['reopen_count'] == 2
        finally:
            await box.stop()

    run_db(check, monkeypatch, timeout=5)


def test_reopen_count_column_is_added_on_upgrade(monkeypatch):
    from looper.db.migrations import channel_outbox_notice_reopen as migration
    from looper.db import channel_outbox as db

    async def check(pool):
        await pool.execute('ALTER TABLE channel_outbox DROP COLUMN IF EXISTS reopen_count')
        await pool.execute('DELETE FROM schema_migrations WHERE name=$1', migration.name)
        assert await migration.pending(pool) is True
        assert await migration.apply(pool, sql='', state='current') is True
        assert await migration.pending(pool) is False
        assert await migration.apply(pool, sql='', state='current') is False
        row = await db.insert_or_get(dict(channel_id='telegram-test', idempotency_key='fresh', kind='send',
                                         chat='123', body={'text': 'part'}, source='notice'))
        assert row['reopen_count'] == 0

    run_db(check, monkeypatch, migrate=True, timeout=20)


def test_exhausted_presend_notice_replays_only_the_unsent_part(tmp_path, monkeypatch, telegram_http):
    from telegram.error import TimedOut
    from looper.agents.channels import outbound

    async def check(pool):
        monkeypatch.setattr(chat_settings, '_outbound_enabled', True)
        monkeypatch.setattr(outbound, 'MAX_RETRIES', 0)
        monkeypatch.setattr(outbound, 'backoff', lambda *args, **kwargs: 0)
        bus, bot = MessageBus(tmp_path), adapter()
        seen = asyncio.Event()
        receipts = []
        original = telegram_http.request
        text = 'a' * 3996 + '\n' + 'b' * 100

        def record(envelope, receipt):
            receipts.append(receipt)
            seen.set()

        async def fail_second(**kwargs):
            if (kwargs['url'].endswith('/sendMessage')
                    and kwargs['request_data'].parameters['text'].startswith('b')):
                raise TimedOut('pre-send') from httpx.PoolTimeout('pool')
            return await original(**kwargs)

        bot.record_envelope_delivery = record
        telegram_http.request = fail_second
        await bus.start()
        await bot.start(bus)
        try:
            await bus.publish(_notice(text))
            async with asyncio.timeout(5):
                await seen.wait()
            assert receipts[0].provably_unsent is True
            rows = await pool.fetch('SELECT state, error_class, reopen_count FROM channel_outbox ORDER BY id')
            assert [tuple(row) for row in rows] == [('sent', None, 0), ('failed', 'transient', 0)]
            assert [data['text'][0] for method, data in telegram_http.calls if method == 'sendMessage'] == ['a']
        finally:
            bus.mark_send_returned()
            await bot.stop()
            await bus.shutdown()

        replay, receiver = MessageBus(tmp_path), adapter()
        pending = replay.journal.undelivered()
        assert len(pending) == 1
        telegram_http.calls.clear()
        telegram_http.request = original
        delivered = asyncio.Event()

        def record_replay(envelope, receipt):
            receipts.append(receipt)
            delivered.set()

        receiver.record_envelope_delivery = record_replay
        await replay.start()
        await receiver.start(replay)
        try:
            async with asyncio.timeout(5):
                await delivered.wait()
            assert receipts[-1].success
            assert [data['text'][0] for method, data in telegram_http.calls if method == 'sendMessage'] == ['b']
            rows = await pool.fetch('SELECT state, reopen_count FROM channel_outbox ORDER BY id')
            assert [tuple(row) for row in rows] == [('sent', 0), ('sent', 1)]
        finally:
            await receiver.stop()
            await replay.shutdown()

    run_db(check, monkeypatch)


def test_notice_past_the_reopen_bound_settles_without_another_send(tmp_path, monkeypatch, telegram_http):
    from looper.agents.channels import outbound
    from looper.agents.channels.outbound import derived_key
    from looper.db import attention as attention_store
    from looper.db import channel_outbox as db

    async def check(pool):
        monkeypatch.setattr(chat_settings, '_outbound_enabled', True)
        monkeypatch.setattr(outbound, 'MAX_RETRIES', 0)
        message = _notice('still down')
        key = derived_key('channel-telegram', message.message_id, 0)
        row = await db.insert_or_get(dict(
            channel_id='channel-telegram', idempotency_key=key, kind='send', chat='7',
            body={'chat_id': 7, 'text': 'still down'}, source='notice'))
        await db.mark_failed(row['id'], 'transient', 'not connected')
        await pool.execute('UPDATE channel_outbox SET reopen_count=$2 WHERE id=$1',
                           row['id'], outbound.MAX_NOTICE_TRANSIENT_REOPENS)
        bus, bot = MessageBus(tmp_path), adapter()
        # A crash left the notice in the journal. Replay queues it; the subscriber then delivers it.
        bus.journal.append(message)
        await bus.start()
        seen = asyncio.Event()
        receipts = []

        def record(envelope, receipt):
            receipts.append(receipt)
            seen.set()

        bot.record_envelope_delivery = record
        await bot.start(bus)
        try:
            async with asyncio.timeout(5):
                await seen.wait()
            assert receipts[0].success is False and receipts[0].provably_unsent is False
            assert [method for method, _ in telegram_http.calls if method == 'sendMessage'] == []
        finally:
            bus.mark_send_returned()
            await bot.stop()
            await bus.shutdown()
        again = MessageBus(tmp_path)
        assert again.journal.undelivered() == []
        found, _ = await attention_store.uncertain_deliveries(
            datetime.now(timezone.utc) - timedelta(hours=1), 20)
        assert any(item['source'] == 'notice_send' for item in found)

    run_db(check, monkeypatch)
