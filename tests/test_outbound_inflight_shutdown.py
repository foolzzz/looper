"""Restart a real outbox after graceful cancellation at the transport boundary."""
import asyncio
from datetime import timedelta
import json
import logging

import pytest
from telegram import Bot

from looper.agents.channels import lark_cli, outbound
from looper.agents.channels.lark_transport import CliTransport
from looper.agents.supervisor import cancel_tasks
from looper.agents.channels.telegram_request import GatedRequest, TelegramOutboxTransport
from looper.db import channel_outbox as db
from looper.db import projects, tasks
from tests.db_support import run_db


@pytest.mark.parametrize("interrupt", ["stop", "deadline"])
@pytest.mark.parametrize("owned", [False, True], ids=["unowned", "claimed"])
def test_lark_outbox_keeps_the_id_when_bookkeeping_is_cancelled(monkeypatch, interrupt, owned):
    async def check(pool):
        reading = asyncio.Event()
        writing, finish_write = asyncio.Event(), asyncio.Event()
        sends = []

        async def run_json(argv, **kwargs):
            sends.append(argv)
            return {"data": {"message_id": "om_sent", "chat_id": "oc_test", "thread_id": "omt_test"}}

        async def remember(chat_id, thread_id):
            reading.set()
            await asyncio.Event().wait()

        mark_sent = db.mark_sent

        async def persist_receipt(row_id, external_id, **claim):
            writing.set()
            await finish_write.wait()
            await mark_sent(row_id, external_id, **claim)

        monkeypatch.setattr(lark_cli, "run_json", run_json)
        if interrupt == "stop":
            monkeypatch.setattr(db, "mark_sent", persist_receipt)
        else:
            monkeypatch.setattr(outbound, "DELIVERY_DEADLINE", 1)
        transport = CliTransport()
        transport.on_thread_activity = remember
        gateway = outbound.Gateway("channel-lark")
        outbox = outbound.Outbox("channel-lark", transport, gateway, protocol="lark")
        if owned:
            await projects.create_project(project_id="p", name="Project")
            await tasks.create_task(task_id="t", requirement="Deliver", project_id="p")
        owner = ("t", 1) if owned else None
        with outbound.body_post(retry_rejected=False, owner=owner):
            send = asyncio.create_task(outbox.send(
                "send", "oc_test", {"text": "example"}, None, "stable-key", "notify"))
        stopping = None
        try:
            async with asyncio.timeout(5):
                await reading.wait()
                claimed, = await pool.fetch("SELECT state, claim_token, task_id FROM channel_outbox")
                assert claimed["state"] == "sending" and claimed["claim_token"] is not None
                assert claimed["task_id"] == ("t" if owned else None)
                worker, = outbox._workers
                if interrupt == "stop":
                    stopping = asyncio.create_task(outbox.stop())
                    await writing.wait()
                    worker.cancel()
                    await asyncio.wait({worker})
                    finish_write.set()
                    await stopping
                    with pytest.raises(asyncio.CancelledError):
                        await send
                else:
                    await worker
                row, = await pool.fetch("SELECT state, external_id FROM channel_outbox")
                assert row["state"] != "superseded"
                assert (row["state"], row["external_id"]) == ("sent", "om_sent")
                if interrupt != "stop":
                    receipt = await send
                    assert receipt.success and receipt.external_ids == ("om_sent",)
                assert len(sends) == 1
        finally:
            finish_write.set()
            if stopping is not None:
                await stopping
            await outbox.stop()
            await asyncio.gather(send, return_exceptions=True)

    run_db(check, monkeypatch, timeout=10)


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
    monkeypatch.setattr(outbound, 'TELEGRAM_STOP_WAIT_SECONDS', .05 if protocol == 'telegram' else .5)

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
                    started = asyncio.get_running_loop().time()
                    await box.stop()
                    if protocol == 'lark':
                        assert asyncio.get_running_loop().time() - started < .3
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


@pytest.mark.parametrize('scenario', [
    'response', 'no_response', 'pending', 'global_deadline', 'shared_budget', 'idle', 'pre_transport', 'rate_limit',
])
def test_telegram_stop_waits_for_entered_sends(monkeypatch, scenario):
    from looper.agents.channels.allowlist import SenderAllowlist
    from looper.agents.channels.telegram import TelegramChannelAdapter
    from looper.agents.serve import shut_down_within

    async def check(pool):
        loop = asyncio.get_running_loop()
        now = await pool.fetchval("SELECT clock_timestamp() + interval '10 seconds'")
        channel = 'channel-telegram'
        gateway = outbound.Gateway(channel)
        entered = asyncio.Event()
        second_entered = asyncio.Event()
        response = asyncio.Event()
        calls = []

        if scenario == 'pre_transport':
            async def mark_attempted(*args, **kwargs):
                entered.set()
                await asyncio.Event().wait()

            monkeypatch.setattr(db, 'mark_attempted', mark_attempted)
            monkeypatch.setattr(outbound, 'TELEGRAM_STOP_WAIT_SECONDS', .5)

        async def telegram_request(url, *, request_data, **kwargs):
            assert url.endswith('/sendMessage')
            calls.append(str(request_data.parameters['chat_id']))
            (entered if len(calls) == 1 else second_entered).set()
            await response.wait()
            if scenario == 'rate_limit':
                return 429, b'{"ok":false,"error_code":429,"description":"Too Many Requests","parameters":{"retry_after":1}}'
            return 200, json.dumps({'ok': True, 'result': {
                'message_id': 41, 'date': 0, 'chat': {'id': 123, 'type': 'private'},
            }}).encode()

        request = GatedRequest(gateway, enabled=lambda: True, inner=telegram_request)
        bot = Bot('123:test', request=request, get_updates_request=request)
        transport = TelegramOutboxTransport(lambda: bot)
        box = outbound.Outbox(channel, transport, gateway, protocol='telegram', clock=lambda: now)
        adapter = TelegramChannelAdapter(allowlist=SenderAllowlist(channel, frozenset({'123'})),
                                         bot_token='123:test')
        adapter._channel_outbox = box
        adapter._requests = (request,)
        exits = []

        async def submit(target, chat='123'):
            return await target.send('send', chat, {'text': 'hello'}, None, f'key-{chat}', 'notify')

        elapsed = None

        async def stop():
            nonlocal elapsed
            started = loop.time()
            try:
                await adapter.stop()
            finally:
                elapsed = loop.time() - started

        await box.start()
        if scenario == 'idle':
            await stop()
            print(f'{scenario}: {elapsed:.3f}s')
            assert elapsed < .2
            assert calls == []
            return

        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(submit(box))
            await entered.wait()
            row, = await pool.fetch('SELECT * FROM channel_outbox')
            assert row['state'] == 'sending'
            if scenario == 'shared_budget':
                monkeypatch.setattr(outbound, 'TELEGRAM_STOP_WAIT_SECONDS', .4)
                other = outbound.Outbox('other-telegram', transport, outbound.Gateway('other-telegram'),
                                        protocol='telegram', clock=lambda: now)
                tasks.create_task(submit(other, '456'))
                await second_entered.wait()

                async def stop_both():
                    await box.stop()
                    await other.stop()

                started = loop.time()
                await shut_down_within(stop_both(), deadline=1.5, exit_now=exits.append)
                assert not exits
                assert .35 <= loop.time() - started < .7
                assert calls == ['123', '456']
                await request.shutdown()
                return
            if scenario == 'global_deadline':
                shutdown_task = None

                async def stop_late():
                    nonlocal shutdown_task
                    shutdown_task = asyncio.current_task()
                    await asyncio.sleep(.1)
                    await stop()

                started = loop.time()
                await shut_down_within(stop_late(), deadline=.6, exit_now=exits.append)
                total = loop.time() - started
                if exits:
                    await cancel_tasks([shutdown_task])
                assert not exits, 'the service hard deadline fired during Telegram stop'
                assert .1 <= elapsed < .5
                assert total < .6
            else:
                stopping = tasks.create_task(stop())
                # Let the stop coroutine run before the response or another submission.
                await asyncio.sleep(0)
                if scenario == 'pending':
                    pending = tasks.create_task(submit(box, '456'))
                    await asyncio.sleep(.1)
                    try:
                        assert not stopping.done(), 'the first response is still outstanding'
                        second, = await pool.fetch("SELECT * FROM channel_outbox WHERE chat = '456'")
                        assert second['state'] == 'pending' and second['attempts'] == 0
                        assert second['first_possible_at'] is None and calls == ['123']
                    finally:
                        response.set()
                if scenario in {'response', 'rate_limit'}:
                    response.set()
                await stopping
            print(f'{scenario}: {elapsed:.3f}s')

        if scenario == 'no_response':
            assert 4.9 <= elapsed < 5.8
        if scenario == 'pre_transport':
            assert elapsed < .3
            released = await db.get(row['id'])
            assert released['state'] == 'pending' and released['first_possible_at'] is None
            assert calls == []
            return
        if scenario == 'pending':
            assert pending.cancelled()
            assert await pool.fetchrow('SELECT * FROM channel_outbox WHERE id = $1', second['id']) == second
            assert calls == ['123']
            # Check the row before restarting, when normal scanning may deliver it.
            return
        restarted = outbound.Outbox(channel, transport, outbound.Gateway(channel),
                                    protocol='telegram', clock=lambda: now)
        try:
            if scenario == 'rate_limit':
                assert (await db.get(row['id']))['state'] == 'sending'
            receipt = await submit(restarted)
            recovered = await db.get(row['id'])
            if scenario == 'response':
                assert recovered['state'] == 'sent' and recovered['external_id'] == '41'
                assert receipt.external_ids == ('41',)
            else:
                assert recovered['state'] == 'uncertain' and recovered['external_id'] is None
                assert receipt.result == outbound.PostOutcome.UNKNOWN
            assert calls == ['123']
        finally:
            await restarted.stop()

    run_db(check, monkeypatch, timeout=9)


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


def _telegram_stop_logs(caplog):
    records = []
    for record in caplog.records:
        if record.name != outbound.__name__ or record.levelno != logging.INFO:
            continue
        message = record.getMessage()
        if 'telegram' not in message:
            continue
        if 'waiting' in message or 'wait ended' in message or 'timed out' in message:
            records.append(record)
    return records


@pytest.mark.parametrize('case', ['settles', 'times_out', 'idle'])
def test_telegram_stop_logs_the_in_flight_wait(monkeypatch, caplog, case):
    from looper.agents.channels.allowlist import SenderAllowlist
    from looper.agents.channels.telegram import TelegramChannelAdapter

    caplog.set_level(logging.INFO, logger=outbound.__name__)
    if case == 'times_out':
        monkeypatch.setattr(outbound, 'TELEGRAM_STOP_WAIT_SECONDS', 0.2)

    async def check(pool):
        now = await pool.fetchval("SELECT clock_timestamp() + interval '10 seconds'")
        channel = 'channel-telegram'
        gateway = outbound.Gateway(channel)
        entered = asyncio.Event()
        response = asyncio.Event()

        async def telegram_request(url, *, request_data, **kwargs):
            assert url.endswith('/sendMessage')
            entered.set()
            await response.wait()
            return 200, json.dumps({'ok': True, 'result': {
                'message_id': 41, 'date': 0, 'chat': {'id': 123, 'type': 'private'},
            }}).encode()

        request = GatedRequest(gateway, enabled=lambda: True, inner=telegram_request)
        bot = Bot('123:test', request=request, get_updates_request=request)
        transport = TelegramOutboxTransport(lambda: bot)
        box = outbound.Outbox(channel, transport, gateway, protocol='telegram', clock=lambda: now)
        adapter = TelegramChannelAdapter(allowlist=SenderAllowlist(channel, frozenset({'123'})),
                                         bot_token='123:test')
        adapter._channel_outbox = box
        adapter._requests = (request,)

        async def submit():
            return await box.send('send', '123', {'text': 'hello'}, None, 'stable-key', 'notify')

        try:
            await box.start()
            if case == 'idle':
                await adapter.stop()
                return
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(submit())
                await entered.wait()
                stopping = tasks.create_task(adapter.stop())
                await asyncio.sleep(0)
                if case == 'settles':
                    response.set()
                await stopping
        finally:
            await request.shutdown()

    run_db(check, monkeypatch, timeout=5)
    records = _telegram_stop_logs(caplog)
    if case == 'idle':
        assert records == []
        return
    assert [record.msg for record in records] == [
        'telegram stop: waiting up to %.1f s for %d in-flight send(s) to settle',
        'telegram stop wait ended after %.2f s: %d settled, %d still in flight' if case == 'settles'
        else 'telegram stop wait timed out after %.2f s: %d settled, %d still in flight',
    ]
    start, end = records
    assert start.levelno == logging.INFO and end.levelno == logging.INFO
    for banned in ('finished', 'timed out', 'drained', 'wait ended'):
        assert banned not in start.getMessage()
    assert 'waiting' in start.getMessage() and 'telegram' in start.getMessage()
    assert start.args[1] == 1
    expected_grace = 0.2 if case == 'times_out' else outbound.TELEGRAM_STOP_WAIT_SECONDS
    assert start.args[0] == pytest.approx(expected_grace, abs=0.05)
    assert end.args[1:] == ((1, 0) if case == 'settles' else (0, 1))
    assert ('wait ended' if case == 'settles' else 'timed out') in end.getMessage()
