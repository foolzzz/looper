"""Restart a real outbox after graceful cancellation at the transport boundary."""
import asyncio
from datetime import timedelta
import json

import pytest
from telegram import Bot

from looper.agents.channels import outbound
from looper.agents.channels.telegram_request import GatedRequest, TelegramOutboxTransport
from looper.db import channel_outbox as db
from tests.db_support import run_db


@pytest.mark.parametrize(
    'protocol, phase, downtime, expected',
    [
        ('telegram', 'before_write', 0, 'uncertain'),
        ('telegram', 'before_response', 0, 'uncertain'),
        ('telegram', 'before_commit', 0, 'uncertain'),
        ('lark', 'before_write', 0, 'sent'),
        ('lark', 'before_response', 0, 'sent'),
        ('lark', 'before_commit', 0, 'sent'),
        ('lark', 'before_response', outbound.DELIVERY_DEADLINE, 'uncertain'),
        pytest.param('lark', 'before_response', outbound.KEYED_DEDUPE_WINDOW, 'uncertain',
                     id='lark-dedupe-expired-deadline-open'),
    ],
)
def test_graceful_stop_during_send(monkeypatch, protocol, phase, downtime, expected):
    async def check(pool):
        paused = asyncio.Event()
        requests = []
        # The first scan must see the row inserted with PostgreSQL's real clock.
        now = await pool.fetchval("SELECT clock_timestamp() + interval '10 seconds'")
        channel = f'{protocol}-test'
        gateway = outbound.Gateway(channel)
        original_mark_sent = db.mark_sent
        external_id = '41' if protocol == 'telegram' else 'om-41'

        async def pause():
            paused.set()
            await asyncio.Event().wait()

        async def platform_write(chat, text, key):
            if phase == 'before_write' and not paused.is_set():
                await pause()
            requests.append((str(chat), text, key))
            if phase == 'before_response' and not paused.is_set():
                await pause()

        async def mark_sent(row_id, message_id):
            if phase == 'before_commit' and not paused.is_set():
                assert message_id == external_id
                await pause()
            await original_mark_sent(row_id, message_id)

        async def telegram_request(url, *, request_data, **kwargs):
            assert url.endswith('/sendMessage')
            data = request_data.parameters
            await platform_write(data['chat_id'], data['text'], None)
            return 200, json.dumps({'ok': True, 'result': {
                'message_id': 41, 'date': 0, 'chat': {'id': 123, 'type': 'private'},
            }}).encode()

        class LarkTransport:
            async def send(self, *, chat_id, text, idempotency_key, return_id):
                assert return_id
                await platform_write(chat_id, text, idempotency_key)
                return external_id

        request = None
        if protocol == 'telegram':
            request = GatedRequest(gateway, enabled=lambda: True, inner=telegram_request)
            bot = Bot('123:test', request=request, get_updates_request=request)
            transport = TelegramOutboxTransport(lambda: bot)
        else:
            transport = LarkTransport()
        monkeypatch.setattr(db, 'mark_sent', mark_sent)

        async def submit(box):
            return await box.send('send', '123', {'text': 'hello'}, None, 'stable-key', 'notify')

        box = outbound.Outbox(channel, transport, gateway, protocol=protocol, clock=lambda: now)
        restarted = None
        try:
            async with asyncio.TaskGroup() as tasks:
                sending = tasks.create_task(submit(box))
                try:
                    await paused.wait()
                    row, = await pool.fetch('SELECT * FROM channel_outbox')
                    assert row['state'] == 'sending'
                    assert row['first_possible_at'] == now
                    assert row['external_id'] is None
                    key = 'stable-key' if protocol == 'lark' else None
                    write = ('123', 'hello', key)
                    before_stop = [] if phase == 'before_write' else [write]
                    assert requests == before_stop
                finally:
                    await box.stop()
            assert sending.cancelled()
            stopped = await db.get(row['id'])
            assert stopped['state'] == 'sending'
            assert stopped['external_id'] is None
            assert requests == before_stop

            now += timedelta(seconds=downtime)
            dedupe_expired = downtime == outbound.KEYED_DEDUPE_WINDOW
            if dedupe_expired:
                # Isolate the dedupe boundary by backdating the attempt independently of creation.
                await pool.execute(
                    'UPDATE channel_outbox SET created_at=$1, first_possible_at=$2 WHERE id=$3',
                    now - timedelta(seconds=1),
                    now - timedelta(seconds=outbound.KEYED_DEDUPE_WINDOW),
                    row['id'],
                )
            restarted = outbound.Outbox(channel, transport, outbound.Gateway(channel),
                                        protocol=protocol, clock=lambda: now)
            receipt = await submit(restarted)
            recovered = await db.get(row['id'])
            assert recovered['state'] == expected
            if expected == 'sent':
                assert receipt.success and receipt.external_ids == (external_id,)
                assert recovered['external_id'] == external_id
                assert requests == [*before_stop, write]
            else:
                assert receipt.result == outbound.PostOutcome.UNKNOWN
                assert receipt.external_ids == () and recovered['external_id'] is None
                assert recovered['terminal_at'] is not None
                assert requests == before_stop
                if dedupe_expired:
                    assert recovered['error'] == 'interrupted while sending'
        finally:
            if restarted is not None:
                await restarted.stop()
            if request is not None:
                await request.shutdown()

    run_db(check, monkeypatch, timeout=5)


def test_committed_telegram_message_id_survives_restart(monkeypatch):
    async def check(pool):
        requests = []

        class Transport:
            async def send(self, *, chat_id, text, idempotency_key, return_id):
                requests.append((chat_id, text, idempotency_key))
                return '41'

        channel = 'telegram-test'
        transport = Transport()
        box = outbound.Outbox(channel, transport, outbound.Gateway(channel), protocol='telegram')
        try:
            receipt = await box.send('send', '123', {'text': 'hello'}, None, 'stable-key', 'notify')
            assert receipt.success and receipt.external_ids == ('41',)
            row, = await pool.fetch('SELECT id, state, external_id FROM channel_outbox')
            assert (row['state'], row['external_id']) == ('sent', '41')
        finally:
            await box.stop()

        restarted = outbound.Outbox(channel, transport, outbound.Gateway(channel), protocol='telegram')
        try:
            await restarted.start()
            receipt = await restarted.send('send', '123', {'text': 'hello'}, None, 'stable-key', 'notify')
            assert receipt.success and receipt.external_ids == ('41',)
            recovered = await db.get(row['id'])
            assert (recovered['state'], recovered['external_id']) == ('sent', '41')
            assert requests == [('123', 'hello', 'stable-key')]
        finally:
            await restarted.stop()

    run_db(check, monkeypatch, timeout=5)
