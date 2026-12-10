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


def test_telegram_notice_bounded_reopen_recovers_only_unsent_part_and_warns_past_bound(monkeypatch, caplog):
    from looper.agents.channels import outbound
    from looper.agents.channels.telegram_request import TelegramWriteError
    from looper.db import channel_outbox as db

    caplog.set_level('WARNING', logger='looper.agents.channels.outbound')

    async def check(pool):
        monkeypatch.setattr(outbound, 'MAX_RETRIES', 0)
        monkeypatch.setattr(outbound, 'backoff', lambda *args: 0)
        transport = AsyncMock()
        calls = []

        async def send(**body):
            calls.append(body['text'])
            if body['text'] == 'part-0':
                return '100'
            raise TelegramWriteError('connect timeout', outbound.ErrorClass.TRANSIENT)

        transport.send.side_effect = send
        box = outbound.Outbox('telegram-test', transport, outbound.Gateway('telegram-test'),
                              protocol=outbound.OutboundProtocol.TELEGRAM)
        try:
            # Initial run: part-0 succeeds, part-1 exhausts retries with transient pre-send failure -> pending=True.
            r0 = await box.send('send', '123', {'text': 'part-0'}, None, 'n:0', 'notice',
                                reopen_transient=True, max_reopens=2)
            r1 = await box.send('send', '123', {'text': 'part-1'}, None, 'n:1', 'notice',
                                reopen_transient=True, max_reopens=2)
            assert r0.success and r0.external_ids == ('100',)
            assert not r1.success and r1.pending is True
            row1 = await db.get((await pool.fetchval("SELECT id FROM channel_outbox WHERE idempotency_key='n:1'")))
            assert row1['state'] == 'failed' and row1['first_possible_at'] is None and row1['reopen_count'] == 0

            # Restart 1 (reopen_count -> 1): part-0 is NOT resent; part-1 reopens, fails again -> still pending.
            r0_again = await box.send('send', '123', {'text': 'part-0'}, None, 'n:0', 'notice',
                                      reopen_transient=True, max_reopens=2)
            r1_again = await box.send('send', '123', {'text': 'part-1'}, None, 'n:1', 'notice',
                                      reopen_transient=True, max_reopens=2)
            assert r0_again.success and not r1_again.success and r1_again.pending is True
            assert calls.count('part-0') == 1 and calls.count('part-1') == 2

            # Restart 2 (reopen_count -> 2 == max_reopens): fails again -> settled (pending=False) + warning logged.
            r1_final = await box.send('send', '123', {'text': 'part-1'}, None, 'n:1', 'notice',
                                      reopen_transient=True, max_reopens=2)
            assert not r1_final.success and r1_final.pending is False
            assert calls.count('part-1') == 3
            assert any('exhausted 2 reopens' in rec.message for rec in caplog.records)

            # Restart 3: past bound, never resent again.
            r1_capped = await box.send('send', '123', {'text': 'part-1'}, None, 'n:1', 'notice',
                                       reopen_transient=True, max_reopens=2)
            assert not r1_capped.success and r1_capped.pending is False
            assert calls.count('part-1') == 3

            # Verify a notice that succeeds on reopen completes cleanly without resending part-0.
            ok_calls = []

            async def flaky_then_ok(**body):
                ok_calls.append(body['text'])
                if len(ok_calls) == 1:
                    raise TelegramWriteError('connect failed', outbound.ErrorClass.TRANSIENT)
                return '200'

            transport.send.side_effect = flaky_then_ok
            first_try = await box.send('send', '123', {'text': 'recover-me'}, None, 'n:ok', 'notice',
                                       reopen_transient=True, max_reopens=2)
            assert not first_try.success and first_try.pending is True
            recovered = await box.send('send', '123', {'text': 'recover-me'}, None, 'n:ok', 'notice',
                                       reopen_transient=True, max_reopens=2)
            assert recovered.success and recovered.external_ids == ('200',)
            assert ok_calls == ['recover-me', 'recover-me']

            # Answers keep today's rule: never reopened.
            transport.send.side_effect = TelegramWriteError('connect failed', outbound.ErrorClass.TRANSIENT)
            ans = await box.send('send', '123', {'text': 'ans'}, None, 'a:0', 'answer')
            assert not ans.success and ans.pending is False
        finally:
            await box.stop()
    run_db(check, monkeypatch, timeout=10)


def test_telegram_outbox_preserves_plain_text_mode_across_restart(monkeypatch):
    from looper.agents.channels import outbound
    from looper.agents.channels.allowlist import SenderAllowlist
    from looper.agents.channels.telegram import TelegramChannelAdapter
    from looper.agents.channels.telegram_request import TelegramWriteError

    async def check(pool):
        monkeypatch.setattr(outbound, 'MAX_RETRIES', 0)
        monkeypatch.setattr(outbound, 'backoff', lambda *args: 0)
        sent_bodies: list[dict] = []
        fail_chunk1_once = True

        async def send(**body):
            nonlocal fail_chunk1_once
            sent_bodies.append({k: v for k, v in body.items() if k in {'text', 'parse_mode'}})
            if body['text'].startswith('a') and body.get('parse_mode'):
                raise TelegramWriteError('can not parse entities', outbound.ErrorClass.REJECTED)
            if body['text'].startswith('b') and fail_chunk1_once:
                fail_chunk1_once = False
                raise TelegramWriteError('connect failed', outbound.ErrorClass.TRANSIENT)
            return str(len(sent_bodies))

        transport = AsyncMock()
        transport.send.side_effect = send
        adapter = TelegramChannelAdapter(bot_token='0:test', allowlist=SenderAllowlist('channel-telegram', frozenset({'1'})))
        adapter._channel_outbox = outbound.Outbox('channel-telegram', transport, outbound.Gateway('channel-telegram'),
                                                  protocol=outbound.OutboundProtocol.TELEGRAM)
        adapter._split_message = lambda text, max_len=4000: text.split('|')  # type: ignore[method-assign]
        try:
            # First run: chunk 0 rejected as MarkdownV2 -> replaced as plain text (sent); chunk 1 fails transiently.
            first = await adapter._outbox_messages(
                '123', 'a-part|b-part', message_id='msg-plain', source=outbound.OutboxSource.NOTICE, formatted=True)
            assert not first.success and first.pending is True
            assert sent_bodies == [
                {'text': 'a-part', 'parse_mode': 'MarkdownV2'},
                {'text': 'a-part'},
                {'text': 'b-part'},
            ]

            # Restart: new _outbox_messages call starts with formatted=True, reads chunk 0's plain_text=True receipt,
            # skips chunk 0, and sends chunk 1 directly as plain text (no MarkdownV2 attempt).
            restarted_box = outbound.Outbox('channel-telegram', transport, outbound.Gateway('channel-telegram'),
                                            protocol=outbound.OutboundProtocol.TELEGRAM)
            await adapter._channel_outbox.stop()
            adapter._channel_outbox = restarted_box
            second = await adapter._outbox_messages(
                '123', 'a-part|b-part', message_id='msg-plain', source=outbound.OutboxSource.NOTICE, formatted=True)
            assert second.success
            assert sent_bodies == [
                {'text': 'a-part', 'parse_mode': 'MarkdownV2'},
                {'text': 'a-part'},
                {'text': 'b-part'},
                {'text': 'b-part'},
            ]
        finally:
            await adapter._channel_outbox.stop()
    run_db(check, monkeypatch, timeout=10)
