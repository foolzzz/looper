"""Fault recovery must never trade a lost acknowledgement for a duplicate send."""
import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from tests.db_support import DSN, run_db

pytestmark = pytest.mark.skipif(not DSN, reason='disposable PostgreSQL required')


@pytest.mark.parametrize('restart', [False, True])
def test_expired_unknown_pending_is_never_retried(monkeypatch, restart):
    from looper.agents.channels import outbound

    async def check(pool):
        async def wait_for_unknown_state(state):
            while True:
                row = await pool.fetchrow('SELECT * FROM channel_outbox')
                if row and row['state'] == state and row['error_class'] == 'unknown':
                    return row
                await asyncio.sleep(.01)

        now = datetime.now(timezone.utc) + timedelta(seconds=1)
        transport = AsyncMock()
        transport.send.side_effect = outbound.LarkCliError('response lost', error_type=outbound.TIMEOUT)
        box = outbound.Outbox('app', transport, outbound.Gateway('app'), clock=lambda: now)
        monkeypatch.setattr(outbound, 'SEND_WAIT_SECONDS', .1)
        monkeypatch.setattr(outbound, 'DELIVERY_DEADLINE', 3 * outbound.KEYED_DEDUPE_WINDOW)
        monkeypatch.setattr(outbound, 'backoff', lambda *args: 10)
        try:
            await box.send('send', 'chat', {'text': 'hello'}, None, 'stable-key', 'answer')
            # The caller's wait can expire before the background state write commits.
            original = await asyncio.wait_for(wait_for_unknown_state('pending'), 5)
            assert original['state'] == 'pending' and original['error_class'] == 'unknown'
            # Moving the clock across the dedupe boundary must also protect pending rows.
            now += timedelta(hours=2)
            transport.send.side_effect = None
            transport.send.return_value = 'duplicate'
            if restart:
                await box.stop()
                await box.start()
            else:
                box._wake.set()
            receipt = await box.send('send', 'chat', {'text': 'hello'}, None, 'stable-key', 'answer')
            current = await asyncio.wait_for(wait_for_unknown_state('uncertain'), 5)
            assert current['state'] == 'uncertain'
            assert not receipt.success
            assert transport.send.await_count == 1
            assert current['first_possible_at'] == original['first_possible_at']
        finally:
            await box.stop()
    run_db(check, monkeypatch)


@pytest.mark.parametrize('committed', [False, True])
def test_sent_state_failure_retries_only_persistence_and_releases_chat(monkeypatch, committed):
    from looper.agents.channels import outbound
    from looper.db import channel_outbox as db

    async def check(pool):
        transport = AsyncMock()
        transport.send.return_value = 'om_sent'
        original = db.mark_sent
        writes = 0
        async def fail_once(*args, **kwargs):
            nonlocal writes
            writes += 1
            if writes == 1:
                if committed:
                    await original(*args, **kwargs)
                raise ConnectionError('temporary state write failure')
            await original(*args, **kwargs)
        monkeypatch.setattr(db, 'mark_sent', fail_once)
        box = outbound.Outbox('app', transport, outbound.Gateway('app'))
        try:
            first = asyncio.create_task(box.send('send', 'chat', {'text': 'one'}, None, 'one', 'answer'))
            second = asyncio.create_task(box.send('send', 'chat', {'text': 'two'}, None, 'two', 'answer'))
            receipts = await asyncio.wait_for(asyncio.gather(first, second), 3)
            assert all(r.success for r in receipts)
            assert transport.send.await_count == 2
            assert writes == 3
            assert await db.counts('app') == dict(pending=0, sending=0, sent=2, failed=0, uncertain=0, superseded=0)
        finally:
            await box.stop()
    run_db(check, monkeypatch)


def test_total_deadline_releases_unsent_chat_head(monkeypatch, fixed_clock):
    from looper.agents.channels import outbound
    from looper.db import channel_outbox as db

    async def check(pool):
        now = fixed_clock()
        item = await db.insert_or_get(dict(channel_id='app', idempotency_key='old', kind='send',
                                          chat='chat', body={'text': 'old'}, source='answer'))
        await pool.execute('UPDATE channel_outbox SET created_at=$1, next_attempt_at=$2 WHERE id=$3',
                           now - timedelta(days=1), now + timedelta(days=1000), item['id'])
        following = await db.insert_or_get(dict(channel_id='app', idempotency_key='new', kind='send',
                                               chat='chat', body={'text': 'new'}, source='answer'))
        # SQL defaults use the real clock; make the following row due on the injected clock.
        await pool.execute('UPDATE channel_outbox SET created_at=$1, next_attempt_at=$1 WHERE id=$2',
                           now, following['id'])
        transport = AsyncMock()
        transport.send.return_value = 'om_new'
        box = outbound.Outbox('app', transport, outbound.Gateway('app'), clock=fixed_clock)
        try:
            # Bound delivery, not schema migration or cleanup on a loaded runner.
            result = await asyncio.wait_for(box.send('send', 'chat', {'text': 'new'}, None, 'new', 'answer'), 5)
            assert result.success
            expired = await db.get(item['id'])
            assert expired['state'] == 'failed' and expired['error'] == 'delivery deadline expired'
            assert expired['attempts'] == 0 and expired['first_possible_at'] is None
            assert (await db.get(following['id']))['state'] == 'sent'
            transport.send.assert_awaited_once_with(text='new', chat_id='chat', idempotency_key='new', return_id=True)
        finally:
            await box.stop()
    run_db(check, monkeypatch)


def test_lost_claim_acknowledgement_does_not_strand_chat(monkeypatch):
    from looper.agents.channels import outbound
    from looper.db import channel_outbox as db

    async def check(pool):
        original = db.mark_sending
        claims = 0
        async def lose_ack(*args, **kwargs):
            nonlocal claims
            claims += 1
            result = await original(*args, **kwargs)
            if claims == 1:
                raise ConnectionError('claim committed, acknowledgement lost')
            return result
        monkeypatch.setattr(db, 'mark_sending', lose_ack)
        transport = AsyncMock()
        transport.send.return_value = 'om_sent'
        box = outbound.Outbox('app', transport, outbound.Gateway('app'))
        try:
            # Bound claim recovery, not schema migration or cleanup on a loaded runner.
            result = await asyncio.wait_for(box.send('send', 'chat', {'text': 'one'}, None, 'one', 'answer'), 3)
            assert result.success
            assert transport.send.await_count == 1
            item, = await pool.fetch('SELECT * FROM channel_outbox')
            assert item['state'] == 'sent' and item['attempts'] == 1
        finally:
            await box.stop()
    run_db(check, monkeypatch)


def test_timestamp_write_wait_cannot_cross_dedupe_window(monkeypatch):
    from looper.agents.channels import outbound
    from looper.db import channel_outbox as db

    async def check(pool):
        now = datetime.now(timezone.utc) + timedelta(seconds=1)
        monkeypatch.setattr(outbound, 'DELIVERY_DEADLINE', 3 * outbound.KEYED_DEDUPE_WINDOW)
        item = await db.insert_or_get(dict(channel_id='app', idempotency_key='waiting', kind='send',
                                          chat='chat', body={'text': 'hello'}, source='answer'))
        await db.mark_sending(item['id'])
        await db.mark_attempted(item['id'], now-timedelta(seconds=outbound.KEYED_DEDUPE_WINDOW-1))
        await db.retry_later(item['id'], now, 'unknown', 'response lost')
        original = db.mark_attempted
        async def slow_write(*args):
            nonlocal now
            result = await original(*args)
            now += timedelta(seconds=2)
            return result
        monkeypatch.setattr(db, 'mark_attempted', slow_write)
        transport = AsyncMock()
        box = outbound.Outbox('app', transport, outbound.Gateway('app'), clock=lambda: now)
        try:
            result = await asyncio.wait_for(box.send('send', 'chat', {'text': 'hello'}, None, 'waiting', 'answer'), 5)
            assert not result.success
            assert (await db.get(item['id']))['state'] == 'uncertain'
            transport.send.assert_not_awaited()
        finally:
            await box.stop()
    run_db(check, monkeypatch)


@pytest.mark.parametrize('failure', ['hang', 'errors', 'lost_ack'])
def test_attempt_write_deadline_releases_app_slot_and_defers_without_sending(monkeypatch, failure):
    from looper.agents.channels import outbound
    from looper.db import channel_outbox as db

    async def check(pool):
        monkeypatch.setattr(outbound, 'STATE_WRITE_TIMEOUT', .05)
        monkeypatch.setattr(outbound, 'MAX_BACKOFF', .01)
        def limits():
            return dict(send_qps=100, write_qps=100, max_in_flight=1, edit_interval_seconds=0)
        gateway = outbound.Gateway('app', settings=limits, app_id='synthetic-deadline')
        sibling = outbound.Gateway('bot', settings=limits, app_id='synthetic-deadline')
        transport = AsyncMock()
        transport.send.return_value = 'om_sent'
        box = outbound.Outbox('app', transport, gateway)
        row = await db.insert_or_get(dict(channel_id='app', idempotency_key='same-key', kind='send',
                                         chat='chat', body={'text': 'hello'}, source='answer'))
        await db.mark_sending(row['id'])
        row['attempts'] = 1
        writing, db_available, deferring = asyncio.Event(), asyncio.Event(), asyncio.Event()
        original_attempt, original_defer = db.mark_attempted, db.defer_unsent
        async def unavailable(*args):
            writing.set()
            if failure == 'lost_ack':
                await original_attempt(*args)
            if failure == 'hang':
                await db_available.wait()
            raise ConnectionError('synthetic database unavailable')
        async def defer(*args):
            deferring.set()
            await db_available.wait()
            return await original_defer(*args)
        monkeypatch.setattr(db, 'mark_attempted', unavailable)
        monkeypatch.setattr(db, 'defer_unsent', defer)
        worker = asyncio.create_task(box._deliver(row))
        try:
            await asyncio.wait_for(writing.wait(), 1)
            # Even the defer write is blocked: a DB-free write on the sibling must proceed.
            reaction = AsyncMock(return_value='ok')
            assert await asyncio.wait_for(sibling.write('react', reaction), .3) == 'ok'
            await asyncio.wait_for(deferring.wait(), .3)
            assert gateway.breaker.state == 'closed'
            assert not gateway.counters.failures
            transport.send.assert_not_awaited()
            db_available.set()
            await asyncio.wait_for(worker, 1)
            current = await db.get(row['id'])
            assert current['state'] == 'pending' and current['attempts'] == 0
            assert current['next_attempt_at'] > current['created_at']
            monkeypatch.setattr(db, 'mark_attempted', original_attempt)
            receipt = await asyncio.wait_for(box.send('send', 'chat', {'text': 'hello'}, None,
                                                     'same-key', 'answer'), 2)
            assert receipt.success and transport.send.await_count == 1
            assert transport.send.call_args.kwargs['idempotency_key'] == 'same-key'
            if failure == 'lost_ack':
                assert (await db.get(row['id']))['first_possible_at'] == current['first_possible_at']
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
            await box.stop()
    run_db(check, monkeypatch)


async def _seed_owned_outbox(pool):
    from looper.db import tasks

    await pool.execute("INSERT INTO projects (id, name) VALUES ('p', 'Project')")
    await tasks.create_task(task_id="t", requirement="Write", project_id="p", status="failed")


async def _restart_outbox_task(conn):
    from looper.db import tasks

    await tasks.reset_task_for_restart("t", pool=conn, keep_steps=True, expected_status="failed", notify=False)
    assert (await tasks.get_task("t", pool=conn))["run_no"] == 2


def _outbox_restart_window(monkeypatch, location):
    from looper.agents.channels import outbound
    from looper.db import channel_outbox as db

    async def check(pool):
        arrival, release = asyncio.Event(), asyncio.Event()
        transport = AsyncMock()
        transport.send.return_value = "receipt"
        box = outbound.Outbox("app", transport, outbound.Gateway("app"))

        async def pause():
            arrival.set()
            await release.wait()

        if location == "scan":
            attempt = AsyncMock(wraps=db.mark_attempted)
            monkeypatch.setattr(db, "mark_attempted", attempt)
            gate = AsyncMock()

            async def after_scan(name):
                if name.endswith(".worker") and not arrival.is_set():
                    await pause()

            gate.wait.side_effect = after_scan
            box.startup_gate = gate
        elif location == "claim":
            mark_attempted = db.mark_attempted

            async def before_mark_attempted(*args, **kwargs):
                if not arrival.is_set():
                    await pause()
                return await mark_attempted(*args, **kwargs)

            monkeypatch.setattr(db, "mark_attempted", before_mark_attempted)
        else:
            call = box._call

            async def after_mark_attempted(row):
                if not arrival.is_set():
                    assert row["first_possible_at"] is not None
                    await pause()
                return await call(row)

            monkeypatch.setattr(box, "_call", after_mark_attempted)

        async def submit():
            with outbound.body_post(retry_rejected=False, owner=("t", 1)):
                return await box.send("send", "chat", {"text": "stale"}, None, "stale", "post")

        stale = asyncio.create_task(submit())
        try:
            async with asyncio.timeout(5):
                await arrival.wait()
                async with pool.acquire() as other:
                    await _restart_outbox_task(other)
                release.set()
                receipt = await stale
                assert receipt.result is outbound.PostOutcome.SUPERSEDED
                transport.send.assert_not_awaited()
                if location == "scan":
                    attempt.assert_not_awaited()
                if location == "claim":
                    timestamp = await pool.fetchval(
                        "SELECT first_possible_at FROM channel_outbox WHERE idempotency_key = 'stale'")
                    assert timestamp is None
                later = await box.send("send", "chat", {"text": "valid"}, None, "valid", "post")
                assert later.success
                assert transport.send.await_count == 1
        finally:
            release.set()
            stale.cancel()
            await asyncio.gather(stale, return_exceptions=True)
            await box.stop()

    run_db(check, monkeypatch, setup=_seed_owned_outbox)


def test_restart_after_outbox_scan_prevents_worker_claim(monkeypatch):
    _outbox_restart_window(monkeypatch, "scan")


@pytest.mark.parametrize("location", ["claim", "attempt"])
def test_restart_before_platform_call_blocks_claimed_body_outbox(monkeypatch, location):
    _outbox_restart_window(monkeypatch, location)


@pytest.mark.parametrize("accepted", [True, False])
def test_restart_during_platform_send_allows_only_the_inflight_slice(monkeypatch, accepted):
    from types import SimpleNamespace

    from looper.agents.channels.allowlist import SenderAllowlist
    from looper.agents.channels import outbound
    from looper.agents.channels.telegram import TelegramChannelAdapter
    from looper.agents.channels.telegram_request import TelegramOutboxTransport, TelegramWriteError
    from looper.agents.task_notice import NotifyTarget, TargetKind

    async def check(pool):
        arrival, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def send_message(*, text, **kwargs):
            calls.append(text)
            if len(calls) == 1:
                arrival.set()
                await release.wait()
                if not accepted:
                    raise TelegramWriteError("busy", outbound.ErrorClass.RATE_LIMITED)
            return SimpleNamespace(message_id=len(calls))

        adapter = TelegramChannelAdapter(bot_token="0:synthetic",
                                         allowlist=SenderAllowlist("channel-telegram", frozenset()))
        adapter._app = SimpleNamespace(bot=SimpleNamespace(send_message=send_message))
        gateway = outbound.Gateway(adapter.channel_id)
        box = adapter._channel_outbox = outbound.Outbox(
            adapter.channel_id, TelegramOutboxTransport(lambda: adapter._app.bot), gateway,
            protocol=outbound.OutboundProtocol.TELEGRAM)

        async def submit():
            with outbound.body_post(retry_rejected=False, owner=("t", 1)):
                return await adapter.post(NotifyTarget(TargetKind.CHAT, "7"), "x" * 4100,
                                          idempotency_key="body:t:1:1")

        pending = asyncio.create_task(submit())
        try:
            async with asyncio.timeout(5):
                await arrival.wait()
                async with pool.acquire() as other:
                    await _restart_outbox_task(other)
                release.set()
                assert (await pending).result is outbound.PostOutcome.SUPERSEDED
                assert calls == ["x" * 4000]
                # An already-accepted in-flight slice records its true 'sent' receipt; an unaccepted retryable failure becomes 'superseded'.
                assert await pool.fetchval("SELECT state FROM channel_outbox") == ("sent" if accepted else "superseded")
                assert await pool.fetchval("SELECT count(*) FROM channel_outbox") == 1
                later = await box.send("send", "7", {"chat_id": 7, "text": "valid"}, None, "next", "post")
                assert later.success
                assert calls[-1] == "valid"
        finally:
            release.set()
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            await box.stop()
            await gateway.stop()

    run_db(check, monkeypatch, setup=_seed_owned_outbox)
