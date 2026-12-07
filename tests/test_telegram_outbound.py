"""Telegram writes use a fake HTTP layer, including the real PTB lifecycle."""
import asyncio
import json
import time

import httpx
import pytest

from looper.agents import chat_settings
from looper.agents.bus import MessageBus
from looper.agents.channels.allowlist import SenderAllowlist
from looper.agents.channels.outbound import Gateway, derived_key
from looper.agents.channels.telegram import TelegramChannelAdapter
from looper.agents.message import MANAGER_ADDRESS, MessageEnvelope, MessageType, channel_address
from looper.agents.task_notice import NotifyTarget, TargetKind
from tests.db_support import DSN, run_db


@pytest.fixture
def telegram_http(monkeypatch):
    from telegram.error import TimedOut
    from telegram.request import HTTPXRequest

    class API:
        def __init__(self):
            self.calls = []
            self.mode = None
            self.updates = []

        async def request(self, url, request_data=None, **kwargs):
            method = url.rsplit('/', 1)[-1]
            data = request_data.parameters if request_data else {}
            if method == 'getUpdates':
                await asyncio.sleep(.01)
                offset = data.get('offset', 0)
                result = [u for u in self.updates if u['update_id'] >= offset]
            elif method == 'getMe':
                result = {'id': 1, 'is_bot': True, 'first_name': 'Synthetic', 'username': 'synthetic_bot'}
            else:
                self.calls.append((method, data))
                if method == 'sendMessage':
                    if self.mode == 'timeout' or (self.mode == 'timeout_card' and data.get('reply_markup')):
                        raise TimedOut('synthetic lost response')
                    if self.mode == 'reject_card' and data.get('reply_markup'):
                        return 400, b'{"ok":false,"description":"Bad Request: invalid keyboard"}'
                    if self.mode == 'reject' and data.get('parse_mode') and data['text'].startswith('b'):
                        return 400, b'{"ok":false,"description":"Bad Request: invalid formatting"}'
                    result = {'message_id': len(self.calls), 'date': 1,
                              'chat': {'id': data['chat_id'], 'type': 'private'}, 'text': data['text']}
                else:
                    if method == 'editMessageText' and self.mode == 'reject':
                        return 403, b'{"ok":false,"description":"Forbidden"}'
                    result = True
            return 200, json.dumps({'ok': True, 'result': result}).encode()

    api = API()

    async def request(transport, **kwargs):
        return await api.request(**kwargs)

    monkeypatch.setattr(HTTPXRequest, 'do_request', request)
    return api


def adapter():
    return TelegramChannelAdapter(bot_token='0:synthetic', allowlist=SenderAllowlist(
        'channel-telegram', frozenset({'7'})))


def answer(text):
    return MessageEnvelope('answer-id', 'corr', '', MANAGER_ADDRESS, channel_address('telegram'),
                           MessageType.AGENT_REPLY, {'text': text},
                           metadata={'reply_route': {'chat_id': '7'}})


def notice(group=False, text=None):
    from looper.agents.task_notice import Notice, NotifyChannel

    body = 'a' * 4000 + 'b' if text is None else text
    return MessageEnvelope(
        'unsent-notice', 'corr', '2026-12-06T00:00:00Z', MANAGER_ADDRESS, channel_address('telegram'),
        MessageType.CHAT_NOTICE, Notice(
            NotifyChannel.TELEGRAM, NotifyTarget(TargetKind.CHAT, '7', group=group),
            body, channel_id='channel-telegram').payload(),
    )


def test_request_retries_telegram_429_before_ptb_parsing():
    from telegram.request import RequestData
    from looper.agents.channels.telegram_request import GatedRequest

    async def run():
        now, waits, calls = 0., [], []

        async def sleep(delay):
            nonlocal now
            waits.append(delay)
            now += delay

        async def http(**kwargs):
            calls.append(kwargs)
            return ((429, b'{"ok":false,"parameters":{"retry_after":2}}') if len(calls) < 3
                    else (200, b'{"ok":true,"result":true}'))

        gateway = Gateway('channel-telegram', clock=lambda: now, sleep=sleep)
        request = GatedRequest(gateway, enabled=lambda: True, inner=http)
        try:
            assert await request.do_request('https://synthetic.invalid/bot0/sendMessage', method='POST',
                                            request_data=RequestData()) == (200, b'{"ok":true,"result":true}')
            assert len(calls) == 3 and len(waits) == 2 and all(delay >= 2 for delay in waits)
            assert gateway.counters.backoffs == 2
        finally:
            await request.shutdown()

    asyncio.run(run())


# Only failures that cannot reach Telegram are transient. A possibly written request stays unknown to avoid sending twice.
@pytest.mark.parametrize('failure,expected', [
    pytest.param(httpx.ConnectError, 'transient', id='connect-error-transient'),
    pytest.param(httpx.ConnectTimeout, 'transient', id='connect-timeout-transient'),
    pytest.param(httpx.PoolTimeout, 'transient', id='pool-timeout-transient'),
    pytest.param(httpx.ReadTimeout, 'unknown', id='read-timeout-unknown'),
    pytest.param(httpx.WriteError, 'unknown', id='write-error-unknown'),
    pytest.param(httpx.WriteTimeout, 'unknown', id='write-timeout-unknown'),
    pytest.param(httpx.ReadError, 'unknown', id='read-error-unknown'),
    pytest.param(httpx.RemoteProtocolError, 'unknown', id='remote-protocol-error-unknown'),
    pytest.param('rejected', 'rejected', id='http-400-rejected'),
])
def test_request_classifies_delivery_certainty(failure, expected):
    from telegram.error import NetworkError
    from looper.agents.channels.outbound import classify
    from looper.agents.channels.telegram_request import GatedRequest, TelegramWriteError

    async def run():
        async def http(**kwargs):
            if failure == 'rejected':
                return 400, b'{"ok":false,"description":"Bad Request"}'
            cause = failure('synthetic')
            raise NetworkError('synthetic network error') from cause

        class Once:
            async def write(self, kind, call):
                return await call()

        request = GatedRequest(Once(), enabled=lambda: True, inner=http)
        try:
            with pytest.raises(TelegramWriteError) as caught:
                await request.do_request('https://synthetic.invalid/sendMessage', method='POST')
            assert classify(caught.value)[0] == expected
        finally:
            await request.shutdown()
    asyncio.run(run())


def test_request_routes_all_writes_and_checks_switch_each_time():
    from types import SimpleNamespace
    from looper.agents.channels.telegram_request import GatedRequest

    async def run():
        enabled, routed, raw = False, [], []

        async def http(url, **kwargs):
            raw.append(url.rsplit('/', 1)[-1])
            return 200, b'{"ok":true,"result":true}'

        class Gate:
            async def write(self, kind, call):
                routed.append(kind)
                return await call()

            async def edit(self, key, call):
                routed.append(key)
                return await call()

        request = GatedRequest(Gate(), enabled=lambda: enabled, inner=http)
        data = SimpleNamespace(parameters={'chat_id': 7, 'message_id': 9})
        try:
            writes = ['sendMessage', 'editMessageText', 'setMessageReaction', 'sendDocument', 'sendPhoto',
                      'sendChatAction', 'setMyCommands', 'answerCallbackQuery']
            for enabled in [False, True]:
                for method in [*writes, 'getMe', 'getFile', 'getUpdates']:
                    await request.do_request('https://synthetic.invalid/' + method, method='POST', request_data=data)
            assert len(routed) == len(writes) and '7:9' in routed
            assert len(raw) == 2 * (len(writes) + 3)
        finally:
            await request.shutdown()
    asyncio.run(run())


def test_request_coalesces_edits_with_the_configured_floor():
    from types import SimpleNamespace
    from looper.agents.channels.telegram_request import GatedRequest

    async def run():
        now, edits = 0., []

        async def sleep(delay):
            nonlocal now
            now += delay
            await asyncio.sleep(0)

        async def http(url, request_data, **kwargs):
            edits.append((now, request_data.parameters['text']))
            return 200, b'{"ok":true,"result":true}'

        gateway = Gateway('channel-telegram', clock=lambda: now, sleep=sleep)
        request = GatedRequest(gateway, enabled=lambda: True, inner=http)

        async def edit(text):
            return await request.do_request('https://synthetic.invalid/editMessageText', method='POST',
                request_data=SimpleNamespace(parameters={'chat_id': 7, 'message_id': 9, 'text': text}))

        try:
            await edit('first')
            await asyncio.gather(edit('second'), edit('last'))
            assert edits == [(0., 'first'), (chat_settings.outbound_limits()['edit_interval_seconds'], 'last')]
        finally:
            await gateway.stop()
            await request.shutdown()
    asyncio.run(run())


@pytest.mark.skipif(not DSN, reason='disposable PostgreSQL required')
def test_chunks_fallback_once_and_replay_does_not_repeat_earlier_chunks(tmp_path, monkeypatch, telegram_http):
    async def check(pool):
        monkeypatch.setattr(chat_settings, '_outbound_enabled', True)
        bot = adapter()
        bus = MessageBus(tmp_path)
        telegram_http.mode = 'reject'
        try:
            await bot.start(bus)
            message = answer('a' * 4000 + 'b' * 10)
            assert (await bot.deliver(message)).success
            assert (await bot.deliver(message)).success
            sends = [data for method, data in telegram_http.calls if method == 'sendMessage']
            assert [(d['text'][0], bool(d.get('parse_mode'))) for d in sends] == [
                ('a', True), ('b', True), ('b', False)]
            rows = await pool.fetch('SELECT * FROM channel_outbox ORDER BY id')
            assert len(rows) == 2 and all(row['state'] == 'sent' for row in rows)
            assert [r['idempotency_key'] for r in rows] == [derived_key(bot.channel_id, message.message_id, i)
                                                           for i in range(2)]
        finally:
            await bot.stop()
            await bus.shutdown()
    run_db(check, monkeypatch)


@pytest.mark.skipif(not DSN, reason='disposable PostgreSQL required')
def test_timeout_chunk_is_uncertain_without_plain_resend(tmp_path, monkeypatch, telegram_http):
    async def check(pool):
        monkeypatch.setattr(chat_settings, '_outbound_enabled', True)
        bot, bus = adapter(), MessageBus(tmp_path)
        try:
            await bot.start(bus)
            telegram_http.mode = 'timeout'
            assert not (await bot.deliver(answer('lost answer'))).success
            assert not (await bot.deliver(answer('lost answer'))).success
            sends = [data for method, data in telegram_http.calls if method == 'sendMessage']
            assert len(sends) == 1
            row = await pool.fetchrow('SELECT * FROM channel_outbox')
            assert row['state'] == 'uncertain' and row['error_class'] == 'unknown'
        finally:
            await bot.stop()
            await bus.shutdown()
    run_db(check, monkeypatch)


@pytest.mark.skipif(not DSN, reason='disposable PostgreSQL required')
def test_public_posts_notifications_and_status_have_outbox_receipts(tmp_path, monkeypatch, telegram_http):
    async def check(pool):
        monkeypatch.setattr(chat_settings, '_outbound_enabled', True)
        monkeypatch.setitem(chat_settings._outbound_limits, 'max_in_flight', 1)
        bot, bus = adapter(), MessageBus(tmp_path)
        try:
            await bot.start(bus)
            target = NotifyTarget(TargetKind.CHAT, '7')
            posted = await bot.post(target, 'post', reply_to='4', idempotency_key='post-key')
            assert posted.success and posted.external_ids
            assert (await bot.post(target, 'post', reply_to='4', idempotency_key='post-key')) == posted
            notified = await bot.notify('7', 'notice', idempotency_key='notice-key')
            assert notified.success and notified.external_id
            assert (await bot.notify('7', 'notice', idempotency_key='notice-key')) == notified
            await bot._send_status('7', 'phase')
            rows = await pool.fetch('SELECT * FROM channel_outbox ORDER BY id')
            assert [row['source'] for row in rows] == ['post', 'notify', 'progress']
            assert len([m for m, _ in telegram_http.calls if m == 'sendMessage']) == 3
            telegram_http.mode = 'reject'
            from looper.agents.channels.base import PostOutcome
            assert (await bot.edit(target, posted.external_ids[0], 'edit')).result == PostOutcome.REJECTED
        finally:
            await bot.stop()
            await bus.shutdown()
    run_db(check, monkeypatch)


@pytest.mark.skipif(not DSN, reason='disposable PostgreSQL required')
def test_enabled_polling_bypasses_gateway_and_reaches_inbox(tmp_path, monkeypatch, telegram_http):
    from looper.agents.channels.outbound import WriteKind

    async def check(pool):
        monkeypatch.setattr(chat_settings, '_outbound_enabled', True)
        calls = []
        original = Gateway.write

        async def write(self, kind, call, **kwargs):
            calls.append(kind)
            return await original(self, kind, call, **kwargs)

        monkeypatch.setattr(Gateway, 'write', write)
        telegram_http.updates.append({'update_id': 31, 'message': {
            'message_id': 31, 'date': int(time.time()), 'text': 'hello',
            'chat': {'id': 7, 'type': 'private'},
            'from': {'id': 7, 'is_bot': False, 'first_name': 'Synthetic'}}})
        bot, bus = adapter(), MessageBus(tmp_path)
        try:
            await bot.start(bus)
            message = await asyncio.wait_for(bus.get_queue('manager').get(), 2)
            await asyncio.wait_for(bot._app.update_queue.join(), 2)
            assert message.payload['text'] == 'hello' and await bot._inbox.processed(31)
            assert calls and all(kind == WriteKind.REACT for kind in calls)
        finally:
            await bot.stop()
            await bus.shutdown()
    run_db(check, monkeypatch)


@pytest.mark.skipif(not DSN, reason='disposable PostgreSQL required')
def test_command_replies_enter_outbox_without_repeating_on_replay(tmp_path, monkeypatch, telegram_http):
    from telegram import Update

    async def check(pool):
        monkeypatch.setattr(chat_settings, '_outbound_enabled', True)
        bot, bus = adapter(), MessageBus(tmp_path)
        try:
            await bot.start(bus)
            for number, command in enumerate(['/start', '/help'], 40):
                raw = {'update_id': number, 'message': {
                    'message_id': number, 'date': int(time.time()), 'text': command,
                    'entities': [{'type': 'bot_command', 'offset': 0, 'length': len(command)}],
                    'chat': {'id': 7, 'type': 'private'},
                    'from': {'id': 7, 'is_bot': False, 'first_name': 'Synthetic'}}}
                for _ in range(2):
                    await bot._app.update_queue.put(Update.de_json(raw, bot._app.bot))
                    await asyncio.wait_for(bot._app.update_queue.join(), 2)
            assert await pool.fetchval("SELECT count(*) FROM channel_outbox WHERE state='sent'") == 2
            assert len([m for m, _ in telegram_http.calls if m == 'sendMessage']) == 2
        finally:
            await bot.stop()
            await bus.shutdown()
    run_db(check, monkeypatch)


@pytest.mark.skipif(not DSN, reason='disposable PostgreSQL required')
@pytest.mark.parametrize('mode', [None, 'reject_card', 'timeout_card'])
def test_card_delivery_uses_one_row_and_never_resends_an_unknown_card(tmp_path, monkeypatch, telegram_http, mode):
    from unittest.mock import AsyncMock
    from looper.agents import card_actions

    async def check(pool):
        monkeypatch.setattr(chat_settings, '_outbound_enabled', True)
        monkeypatch.setattr(card_actions, 'bind', AsyncMock())
        bot, bus = adapter(), MessageBus(tmp_path)
        card = card_actions.Card('card', (card_actions.Button('Confirm', 'synthetic:confirm'),))
        message = answer('intro\n\ncard')
        message.metadata['cards'] = [card.to_dict()]
        try:
            await bot.start(bus)
            telegram_http.mode = mode
            for _ in range(2):
                assert (await bot.deliver(message)).success == (mode != 'timeout_card')
            sends = [data for method, data in telegram_http.calls if method == 'sendMessage']
            assert [(d['text'], bool(d.get('reply_markup'))) for d in sends] == (
                [('intro', False), ('card', True), ('card', False)] if mode == 'reject_card'
                else [('intro', False), ('card', True)])
            rows = await pool.fetch('SELECT * FROM channel_outbox ORDER BY id')
            assert len(rows) == 2
            assert rows[1]['state'] == ('uncertain' if mode == 'timeout_card' else 'sent')
            assert rows[1]['idempotency_key'] == derived_key(bot.channel_id, f'card:{message.message_id}', 0)
            if mode != 'reject_card':
                assert json.loads(rows[1]['body'])['reply_markup']['inline_keyboard'][0][0]['callback_data'] == (
                    'synthetic:confirm')
        finally:
            await bot.stop()
            await bus.shutdown()
    run_db(check, monkeypatch)


@pytest.mark.skipif(not DSN, reason='disposable PostgreSQL required')
@pytest.mark.parametrize('change', ['disable', 'next_card_succeeds'])
def test_failed_card_keeps_its_uncertain_receipt_across_delivery_boundaries(
        tmp_path, monkeypatch, telegram_http, change):
    from telegram.error import TimedOut
    from unittest.mock import AsyncMock
    from looper.agents import card_actions

    async def check(pool):
        monkeypatch.setattr(chat_settings, '_outbound_enabled', True)
        monkeypatch.setattr(card_actions, 'bind', AsyncMock())
        bot, bus = adapter(), MessageBus(tmp_path)
        cards = [card_actions.Card('card', (card_actions.Button('Confirm', 'synthetic:confirm'),))]
        if change == 'next_card_succeeds':
            cards.append(card_actions.Card('next', (card_actions.Button('Confirm', 'another:confirm'),)))
        message = answer('\n\n'.join(card.text for card in cards))
        message.metadata['cards'] = [card.to_dict() for card in cards]
        original = telegram_http.request

        async def request(**kwargs):
            try:
                return await original(**kwargs)
            except TimedOut:
                if change == 'disable':
                    monkeypatch.setattr(chat_settings, '_outbound_enabled', False)
                telegram_http.mode = None
                raise

        telegram_http.request = request
        try:
            await bot.start(bus)
            telegram_http.mode = 'timeout_card'
            receipt = await bot.deliver(message)
            assert not receipt.success
            assert len([m for m, _ in telegram_http.calls if m == 'sendMessage']) == 1
            rows = await pool.fetch('SELECT state FROM channel_outbox')
            assert [r['state'] for r in rows] == ['uncertain']
        finally:
            await bot.stop()
            await bus.shutdown()
    run_db(check, monkeypatch)


def test_disabled_calls_match_main_script(tmp_path, monkeypatch, telegram_http):
    monkeypatch.setattr(chat_settings, '_outbound_enabled', False)

    async def run():
        bot, bus = adapter(), MessageBus(tmp_path)
        try:
            await bot.start(bus)
            telegram_http.calls.clear()
            await bot.deliver(answer('answer'))
            await bot.notify('7', 'notice', idempotency_key='ignored')
            await bot.post(NotifyTarget(TargetKind.CHAT, '7'), 'post', reply_to='4', idempotency_key='ignored')
            await bot._send_status('7', 'phase')
            await bot._edit_status('7', '4', 'edited')
            await bot._react('7', '4')
            assert telegram_http.calls == [
                ('sendMessage', {'chat_id': 7, 'text': 'answer', 'link_preview_options': {'is_disabled': True}, 'parse_mode': 'MarkdownV2'}),
                ('sendMessage', {'chat_id': 7, 'text': 'notice', 'link_preview_options': {'is_disabled': True}}),
                ('sendMessage', {'chat_id': 7, 'text': 'post', 'link_preview_options': {'is_disabled': True}, 'reply_parameters': {
                    'allow_sending_without_reply': True, 'message_id': 4}}),
                ('sendMessage', {'chat_id': 7, 'text': 'phase', 'link_preview_options': {'is_disabled': True}}),
                ('editMessageText', {'text': 'edited', 'link_preview_options': {'is_disabled': True}, 'chat_id': 7, 'message_id': 4}),
                ('setMessageReaction', {'chat_id': 7, 'message_id': 4,
                                        'reaction': [{'emoji': '👀', 'type': 'emoji'}]})]
        finally:
            await bot.stop()
            await bus.shutdown()
    asyncio.run(run())


@pytest.mark.parametrize('path', ['tracked', 'untracked', 'card_fallback'])
def test_direct_chunks_format_fallback_does_not_resend_delivered_parts(tmp_path, monkeypatch, telegram_http, path):
    from unittest.mock import AsyncMock
    from looper.agents import card_actions

    monkeypatch.setattr(chat_settings, '_outbound_enabled', False)
    monkeypatch.setattr(card_actions, 'bind', AsyncMock())

    async def run():
        bot, bus = adapter(), MessageBus(tmp_path)
        text = 'a' * 4000 + 'b' * 4000 + 'c' * 10
        try:
            await bot.start(bus)
            telegram_http.calls.clear()
            if path == 'card_fallback':
                original = telegram_http.request

                async def reject_card_and_chunk2(**kwargs):
                    data = kwargs['request_data'].parameters if kwargs.get('request_data') else {}
                    if kwargs['url'].endswith('/sendMessage'):
                        if data.get('reply_markup'):
                            telegram_http.calls.append(('sendMessage', data))
                            return 400, b'{"ok":false,"description":"Bad Request: invalid keyboard"}'
                        if data.get('parse_mode') and data['text'].startswith('b'):
                            telegram_http.calls.append(('sendMessage', data))
                            return 400, b'{"ok":false,"description":"Bad Request: invalid formatting"}'
                    return await original(**kwargs)

                telegram_http.request = reject_card_and_chunk2
                card = card_actions.Card(text, (card_actions.Button('Confirm', 'synthetic:confirm'),))
                message = answer(text)
                message.metadata['cards'] = [card.to_dict()]
                receipt = await bot.deliver(message)
            else:
                telegram_http.mode = 'reject'
                if path == 'tracked':
                    receipt = await bot.deliver(answer(text))
                else:
                    receipt = await bot._send_answer(7, text)
            assert receipt.success
            sends = [data for method, data in telegram_http.calls if method == 'sendMessage']
            expected = [('a', True), ('b', True), ('b', False), ('c', False)]
            if path == 'card_fallback':
                assert sends[0].get('reply_markup')
                sends = sends[1:]
            assert [(d['text'][0], bool(d.get('parse_mode'))) for d in sends] == expected
        finally:
            await bot.stop()
            await bus.shutdown()
    asyncio.run(run())


@pytest.mark.parametrize('path', ['tracked', 'untracked', 'card_fallback'])
def test_direct_chunks_write_timeout_does_not_fallback_or_resend(tmp_path, monkeypatch, telegram_http, path):
    from unittest.mock import AsyncMock
    from telegram.error import TimedOut
    from looper.agents import card_actions
    from looper.agents.channels.base import PostOutcome

    monkeypatch.setattr(chat_settings, '_outbound_enabled', False)
    monkeypatch.setattr(card_actions, 'bind', AsyncMock())

    async def run():
        bot, bus = adapter(), MessageBus(tmp_path)
        text = 'a' * 4000 + 'b' * 4000 + 'c' * 10
        timeout_chunk2 = True
        try:
            await bot.start(bus)
            telegram_http.calls.clear()
            original = telegram_http.request

            async def accept_then_timeout_chunk2(**kwargs):
                nonlocal timeout_chunk2
                data = kwargs['request_data'].parameters if kwargs.get('request_data') else {}
                if kwargs['url'].endswith('/sendMessage'):
                    if path == 'card_fallback' and data.get('reply_markup'):
                        telegram_http.calls.append(('sendMessage', data))
                        return 400, b'{"ok":false,"description":"Bad Request: invalid keyboard"}'
                    if timeout_chunk2 and data['text'].startswith('b'):
                        timeout_chunk2 = False
                        telegram_http.calls.append(('sendMessage', data))
                        raise TimedOut('synthetic write timeout after acceptance')
                return await original(**kwargs)

            telegram_http.request = accept_then_timeout_chunk2
            message = answer(text)
            if path == 'card_fallback':
                card = card_actions.Card(text, (card_actions.Button('Confirm', 'synthetic:confirm'),))
                message.metadata['cards'] = [card.to_dict()]
                receipt = await bot.deliver(message)
            elif path == 'tracked':
                receipt = await bot.deliver(message)
            else:
                receipt = await bot._send_answer(7, text)
            assert not receipt.success
            assert receipt.result is PostOutcome.UNKNOWN
            sends = [data for method, data in telegram_http.calls if method == 'sendMessage']
            if path == 'card_fallback':
                assert sends[0].get('reply_markup')
                sends = sends[1:]
            assert [(d['text'][0], bool(d.get('parse_mode'))) for d in sends] == [('a', True), ('b', True)]

            if path in {'tracked', 'card_fallback'}:
                timeout_chunk2 = False
                replayed = answer(text)
                replayed.metadata['delivered_reply_parts'] = sorted(bus._reply_parts.get(message.message_id, ()))
                replayed.metadata['reply_part_stages'] = {
                    part: str(stage) for part, stage in bus._reply_part_stages.get(message.message_id, {}).items()
                }
                if path == 'card_fallback':
                    replayed.metadata['cards'] = list(message.metadata['cards'])
                again = await bot.deliver(replayed)
                assert not again.success
                assert again.result is PostOutcome.UNKNOWN
                sends_after = [data for method, data in telegram_http.calls if method == 'sendMessage']
                if path == 'card_fallback':
                    sends_after = sends_after[1:]
                assert [(d['text'][0], bool(d.get('parse_mode'))) for d in sends_after] == [('a', True), ('b', True)]
        finally:
            await bot.stop()
            await bus.shutdown()
    asyncio.run(run())


@pytest.mark.skipif(not DSN, reason='disposable PostgreSQL required')
@pytest.mark.parametrize('use_outbox', [True, False], ids=['outbox', 'direct_journal'])
def test_http_408_does_not_fallback_to_plain_text(tmp_path, monkeypatch, telegram_http, use_outbox):
    from looper.agents.channels.answer_delivery import journal_answer
    from looper.agents.channels.base import PostOutcome

    async def check(pool):
        monkeypatch.setattr(chat_settings, '_outbound_enabled', use_outbox)
        bot, bus = adapter(), MessageBus(tmp_path)
        text = 'a' * 4000 + 'b' * 4000 + 'c' * 10
        original = telegram_http.request

        async def http_408_on_chunk2(**kwargs):
            data = kwargs['request_data'].parameters if kwargs.get('request_data') else {}
            if kwargs['url'].endswith('/sendMessage') and data['text'].startswith('b') and data.get('parse_mode'):
                telegram_http.calls.append(('sendMessage', data))
                return 408, b'{"ok":false,"description":"Request Timeout"}'
            return await original(**kwargs)

        telegram_http.request = http_408_on_chunk2
        try:
            await bus.start()
            await bot.start(bus)
            telegram_http.calls.clear()
            message = MessageEnvelope(
                f'http408-{use_outbox}', 'corr', '2026-12-06T00:00:00Z', MANAGER_ADDRESS,
                channel_address('telegram'), MessageType.AGENT_REPLY, {'text': text},
                metadata={'reply_route': {'chat_id': '7'}},
            )
            bus.journal.append(message)
            if use_outbox:
                receipt = await bot.deliver(message)
            else:
                with journal_answer(bus):
                    receipt = await bot.deliver(message)
            assert not receipt.success
            assert receipt.result is PostOutcome.UNKNOWN
            sends = [data for method, data in telegram_http.calls if method == 'sendMessage']
            assert [(d['text'][0], bool(d.get('parse_mode'))) for d in sends] == [('a', True), ('b', True)]
        finally:
            await bot.stop()
            await bus.shutdown()
    run_db(check, monkeypatch)


@pytest.mark.skipif(not DSN, reason='disposable PostgreSQL required')
@pytest.mark.parametrize('entry', ['answer', 'notice', 'group_notice'])
def test_replay_with_outbox_enabled_keeps_uncertain_direct_part(tmp_path, monkeypatch, telegram_http, entry):
    from telegram.error import TimedOut
    from looper.agents.channels.base import PostOutcome
    from looper.agents.task_notice import Notice, NotifyChannel

    async def check(pool):
        monkeypatch.setattr(chat_settings, '_outbound_enabled', False)
        text = 'a' * 4000 + 'b' * 10
        original = telegram_http.request

        async def timeout_chunk1(**kwargs):
            data = kwargs['request_data'].parameters if kwargs.get('request_data') else {}
            if kwargs['url'].endswith('/sendMessage') and data['text'].startswith('a'):
                telegram_http.calls.append(('sendMessage', data))
                raise TimedOut('synthetic write timeout after send')
            return await original(**kwargs)

        if entry == 'answer':
            message = MessageEnvelope(
                f'outbox-replay-{entry}', 'corr', '2026-12-06T00:00:00Z', MANAGER_ADDRESS,
                channel_address('telegram'), MessageType.AGENT_REPLY, {'text': text},
                metadata={'reply_route': {'chat_id': '7'}},
            )
        else:
            notice = Notice(
                NotifyChannel.TELEGRAM, NotifyTarget(TargetKind.CHAT, '7', group=entry == 'group_notice'),
                text, channel_id='channel-telegram',
            )
            message = MessageEnvelope(
                f'outbox-replay-{entry}', 'corr', '2026-12-06T00:00:00Z', MANAGER_ADDRESS,
                channel_address('telegram'), MessageType.CHAT_NOTICE, notice.payload(),
            )

        telegram_http.request = timeout_chunk1
        bus1, bot1 = MessageBus(tmp_path), adapter()
        await bus1.start()
        await bot1.start(bus1)
        telegram_http.calls.clear()
        bus1.journal.append(message)
        try:
            first = await bot1.deliver(message)
            assert not first.success and first.result is PostOutcome.UNKNOWN
        finally:
            bus1.mark_send_returned()
            await bot1.stop()
            await bus1.shutdown()

        monkeypatch.setattr(chat_settings, '_outbound_enabled', True)
        telegram_http.request = original
        bus2, bot2 = MessageBus(tmp_path), adapter()
        try:
            pending, = bus2.journal.undelivered()
            await bot2.start(bus2)
            second = await bot2.deliver(pending)
            assert not second.success
            assert second.result is PostOutcome.UNKNOWN
            sends = [data for method, data in telegram_http.calls if method == 'sendMessage']
            assert [(d['text'][0], bool(d.get('parse_mode'))) for d in sends] == [('a', True)]
            assert await pool.fetchval('SELECT count(*) FROM channel_outbox') == 0
        finally:
            await bot2.stop()
            await bus2.shutdown()
    run_db(check, monkeypatch)


@pytest.mark.skipif(not DSN, reason='disposable PostgreSQL required')
@pytest.mark.parametrize(('cause', 'written'), [
    (httpx.PoolTimeout, False),
    (httpx.ConnectTimeout, False),
    (httpx.ConnectError, False),
    (httpx.ReadTimeout, True),
    (httpx.WriteTimeout, True),
])
def test_replay_with_outbox_enabled_respects_direct_send_boundary(
    tmp_path, monkeypatch, telegram_http, cause, written,
):
    from telegram.error import NetworkError, TimedOut
    from looper.agents.channels.base import PostOutcome, ReplyPartStage

    async def check(pool):
        monkeypatch.setattr(chat_settings, '_outbound_enabled', False)
        message = MessageEnvelope(
            'outbox-replay-boundary', 'corr', '2026-12-06T00:00:00Z', MANAGER_ADDRESS,
            channel_address('telegram'), MessageType.AGENT_REPLY, {'text': 'a' * 4000 + 'b'},
            metadata={'reply_route': {'chat_id': '7'}},
        )
        original = telegram_http.request
        attempted_formats = []

        async def fail_send(**kwargs):
            if kwargs['url'].endswith('/sendMessage'):
                data = kwargs['request_data'].parameters
                attempted_formats.append(bool(data.get('parse_mode')))
                if written:
                    telegram_http.calls.append(('sendMessage', data))
                error = TimedOut if issubclass(cause, httpx.TimeoutException) else NetworkError
                raise error('synthetic transport failure') from cause('synthetic cause')
            return await original(**kwargs)

        def sends():
            return [(data['text'][0], bool(data.get('parse_mode')))
                    for method, data in telegram_http.calls if method == 'sendMessage']

        telegram_http.request = fail_send
        bus1, bot1 = MessageBus(tmp_path), adapter()
        try:
            await bus1.start()
            await bot1.start(bus1)
            bus1.journal.append(message)
            first = await bot1.deliver(message)
            assert not first.success
            assert attempted_formats == [True]
            assert sends() == ([('a', True)] if written else [])
        finally:
            bus1.mark_send_returned()
            await bot1.stop()
            await bus1.shutdown()

        monkeypatch.setattr(chat_settings, '_outbound_enabled', True)
        telegram_http.request = original
        bus2, bot2 = MessageBus(tmp_path), adapter()
        try:
            pending, = bus2.journal.undelivered()
            await bot2.start(bus2)
            receipt = await bot2.deliver(pending)
            if written:
                assert first.result is PostOutcome.UNKNOWN
                assert not receipt.success and receipt.result is PostOutcome.UNKNOWN
                assert pending.metadata['reply_part_stages']['text:0'] == ReplyPartStage.UNCERTAIN
                assert sends() == [('a', True)]
                assert await pool.fetchval('SELECT count(*) FROM channel_outbox') == 0
            else:
                assert receipt.success, (receipt, pending.metadata, sends())
                assert sends() == [('a', True), ('b', True)]
                assert await pool.fetchval("SELECT count(*) FROM channel_outbox WHERE state = 'sent'") == 2
        finally:
            await bot2.stop()
            await bus2.shutdown()
    run_db(check, monkeypatch)


def test_request_classifies_http_408_as_unknown():
    from looper.agents.channels.outbound import ErrorClass, classify
    from looper.agents.channels.telegram_request import GatedRequest, TelegramWriteError

    async def run():
        async def http(**kwargs):
            return 408, b'{"ok":false,"description":"Request Timeout"}'

        class Once:
            async def write(self, kind, call):
                return await call()

        request = GatedRequest(Once(), enabled=lambda: True, inner=http)
        try:
            with pytest.raises(TelegramWriteError) as caught:
                await request.do_request('https://synthetic.invalid/sendMessage', method='POST')
            assert classify(caught.value)[0] == ErrorClass.UNKNOWN
        finally:
            await request.shutdown()
    asyncio.run(run())


@pytest.mark.parametrize('group', [False, True], ids=['direct_notice', 'group_notice'])
def test_provably_unsent_notice_remains_replayable_after_bus_consumption(tmp_path, monkeypatch, telegram_http, group):
    from telegram.error import TimedOut
    from looper.agents.channels.base import ReplyPartStage

    monkeypatch.setattr(chat_settings, '_outbound_enabled', False)

    async def run():
        observed = asyncio.Event()
        bus, bot = MessageBus(tmp_path), adapter()
        original = telegram_http.request
        record = bot.record_envelope_delivery
        stages = []
        message = notice(group)

        def record_result(envelope, receipt):
            record(envelope, receipt)
            stages.extend(bus._reply_part_stages.get(envelope.message_id, {}).values())
            observed.set()

        async def pre_send_timeout(**kwargs):
            if kwargs['url'].endswith('/sendMessage'):
                raise TimedOut('synthetic pool timeout') from httpx.PoolTimeout('pool')
            return await original(**kwargs)

        bot.record_envelope_delivery = record_result
        telegram_http.request = pre_send_timeout
        await bus.start()
        await bot.start(bus)
        try:
            await bus.publish(message)
            async with asyncio.timeout(5):
                await observed.wait()
            assert ReplyPartStage.REJECTED in stages
            assert not [data for method, data in telegram_http.calls if method == 'sendMessage']
        finally:
            bus.mark_send_returned()
            await bot.stop()
            await bus.shutdown()

        pending = MessageBus(tmp_path).journal.undelivered()
        assert [item.message_id for item in pending] == [message.message_id], 'unsent notice was settled'

    asyncio.run(run())


@pytest.mark.parametrize('tracked', [True, False], ids=['tracked', 'untracked'])
@pytest.mark.parametrize('failure', ['reset', 'http408', 'http408_with_retry_after'])
def test_direct_send_write_failures_stay_unknown(tmp_path, monkeypatch, telegram_http, tracked, failure):
    from telegram.error import NetworkError
    from looper.agents.channels.base import PostOutcome, ReplyPartStage

    monkeypatch.setattr(chat_settings, '_outbound_enabled', False)

    async def run():
        bus, bot = MessageBus(tmp_path), adapter()
        original = telegram_http.request
        message = notice()

        async def timeout(**kwargs):
            if kwargs['url'].endswith('/sendMessage'):
                telegram_http.calls.append(('sendMessage', kwargs['request_data'].parameters))
                if failure == 'reset':
                    raise NetworkError('synthetic read error after write') from httpx.ReadError('reset')
                if failure == 'http408_with_retry_after':
                    return 408, b'{"ok":false,"description":"Request Timeout","parameters":{"retry_after":1}}'
                return 408, b'{"ok":false,"description":"Request Timeout"}'
            return await original(**kwargs)

        telegram_http.request = timeout
        await bus.start()
        await bot.start(bus)
        try:
            if tracked:
                bus.journal.append(message)
            receipt = await bot.deliver(message) if tracked else await bot._send_answer(7, message.payload['text'])
            assert not receipt.success
            sends = [data for method, data in telegram_http.calls if method == 'sendMessage']
            assert len(sends) == 1 and sends[0]['parse_mode']
        finally:
            bus.mark_send_returned()
            await bot.stop()
            await bus.shutdown()

        if tracked:
            replay, receiver = MessageBus(tmp_path), adapter()
            pending, = replay.journal.undelivered()
            telegram_http.request = original
            await receiver.start(replay)
            try:
                replayed = await receiver.deliver(pending)
                actual = [data['text'][0] for method, data in telegram_http.calls if method == 'sendMessage']
                assert actual == ['a'], (receipt.result, pending.metadata, replayed.result, actual)
                assert replayed.result is PostOutcome.UNKNOWN
                assert pending.metadata['reply_part_stages']['notice:0'] == ReplyPartStage.UNCERTAIN
            finally:
                await receiver.stop()
                await replay.shutdown()
        assert receipt.result is PostOutcome.UNKNOWN

    asyncio.run(run())


@pytest.mark.parametrize('status', [400, 429], ids=['platform_rejection', 'rate_limit'])
def test_terminal_notice_outcomes_stay_settled(tmp_path, monkeypatch, telegram_http, status):
    """A platform rejection still settles and falls back to plain text; a 429 does neither extra."""
    from looper.agents.channels.base import PostOutcome

    monkeypatch.setattr(chat_settings, '_outbound_enabled', False)

    async def run():
        observed = asyncio.Event()
        bus, bot = MessageBus(tmp_path), adapter()
        original = telegram_http.request
        record = bot.record_envelope_delivery
        seen = []
        message = notice(text='formatted notice')

        def record_result(envelope, receipt):
            record(envelope, receipt)
            seen.append(receipt)
            observed.set()

        async def answer_http(**kwargs):
            if kwargs['url'].endswith('/sendMessage'):
                data = kwargs['request_data'].parameters
                telegram_http.calls.append(('sendMessage', data))
                if status == 400:
                    return 400, b'{"ok":false,"description":"Bad Request: invalid formatting"}'
                return 429, b'{"ok":false,"description":"Too Many Requests","parameters":{"retry_after":1}}'
            return await original(**kwargs)

        bot.record_envelope_delivery = record_result
        telegram_http.request = answer_http
        await bus.start()
        await bot.start(bus)
        try:
            await bus.publish(message)
            async with asyncio.timeout(5):
                await observed.wait()
            sends = [data for method, data in telegram_http.calls if method == 'sendMessage']
            if status == 400:
                assert [(bool(data.get('parse_mode')), data['text']) for data in sends] == [
                    (True, 'formatted notice'), (False, 'formatted notice')]
                assert seen[0].result is PostOutcome.REJECTED
            else:
                assert [(bool(data.get('parse_mode')), data['text']) for data in sends] == [
                    (True, 'formatted notice')]
                assert seen[0].result is PostOutcome.REJECTED
        finally:
            bus.mark_send_returned()
            await bot.stop()
            await bus.shutdown()

        assert MessageBus(tmp_path).journal.undelivered() == []

    asyncio.run(run())


def test_presend_failure_keeps_accepted_notice_chunks(tmp_path, monkeypatch, telegram_http):
    from telegram.error import TimedOut
    from looper.agents.channels.base import ReplyPartStage

    monkeypatch.setattr(chat_settings, '_outbound_enabled', False)

    async def run():
        observed = asyncio.Event()
        bus, bot = MessageBus(tmp_path), adapter()
        original = telegram_http.request
        record = bot.record_envelope_delivery
        message = notice()
        stages = {}

        def record_result(envelope, receipt):
            record(envelope, receipt)
            stages.update(bus._reply_part_stages.get(envelope.message_id, {}))
            observed.set()

        async def fail_second_chunk(**kwargs):
            if kwargs['url'].endswith('/sendMessage'):
                data = kwargs['request_data'].parameters
                if data['text'] == 'b':
                    raise TimedOut('synthetic pool timeout') from httpx.PoolTimeout('pool')
            return await original(**kwargs)

        bot.record_envelope_delivery = record_result
        telegram_http.request = fail_second_chunk
        await bus.start()
        await bot.start(bus)
        try:
            await bus.publish(message)
            async with asyncio.timeout(5):
                await observed.wait()
            sends = [data['text'][0] for method, data in telegram_http.calls if method == 'sendMessage']
            assert sends == ['a']
            assert stages.get('notice:1') is ReplyPartStage.REJECTED
        finally:
            bus.mark_send_returned()
            await bot.stop()
            await bus.shutdown()

        replay = MessageBus(tmp_path)
        pending, = replay.journal.undelivered()
        assert pending.metadata['delivered_reply_parts'] == ['notice:0']
        assert pending.metadata['reply_part_stages']['notice:1'] == ReplyPartStage.REJECTED
        telegram_http.request = original
        telegram_http.calls.clear()
        receiver = adapter()
        await receiver.start(replay)
        try:
            again = await receiver.deliver(pending)
            assert again.success
            resent = [(data['text'], bool(data.get('parse_mode')))
                      for method, data in telegram_http.calls if method == 'sendMessage']
            assert resent == [('b', True)]
        finally:
            await receiver.stop()
            await replay.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize('cause', [httpx.PoolTimeout, httpx.ConnectTimeout, httpx.ConnectError],
                         ids=['PoolTimeout', 'ConnectTimeout', 'ConnectError'])
@pytest.mark.parametrize('group', [False, True], ids=['direct', 'group'])
def test_bus_replays_direct_presend_notice(tmp_path, monkeypatch, telegram_http, cause, group):
    from telegram.error import NetworkError, TimedOut

    monkeypatch.setattr(chat_settings, '_outbound_enabled', False)

    async def run():
        bus, bot = MessageBus(tmp_path), adapter()
        seen = asyncio.Event()
        original = telegram_http.request
        message = notice(group=group, text='a' * 3996 + '\n' + 'b' * 100)

        def record(envelope, receipt):
            seen.set()

        async def fail(**kwargs):
            if (kwargs['url'].endswith('/sendMessage')
                    and kwargs['request_data'].parameters['text'].startswith('b')):
                err = TimedOut if issubclass(cause, httpx.TimeoutException) else NetworkError
                raise err('pre-send') from cause('pre-send')
            return await original(**kwargs)

        bot.record_envelope_delivery = record
        telegram_http.request = fail
        await bus.start()
        await bot.start(bus)
        try:
            await bus.publish(message)
            async with asyncio.timeout(5):
                await seen.wait()
            assert [data['text'][0] for method, data in telegram_http.calls if method == 'sendMessage'] == ['a']
        finally:
            bus.mark_send_returned()
            await bot.stop()
            await bus.shutdown()

        replay, receiver = MessageBus(tmp_path), adapter()
        pending = replay.journal.undelivered()
        assert [item.message_id for item in pending] == [message.message_id]
        telegram_http.request = original
        replayed = asyncio.Event()
        receipts = []

        def record_replay(envelope, receipt):
            receipts.append(receipt)
            replayed.set()

        receiver.record_envelope_delivery = record_replay
        await replay.start()
        await receiver.start(replay)
        try:
            async with asyncio.timeout(5):
                await replayed.wait()
            assert receipts[0].success
            assert [data['text'][0] for method, data in telegram_http.calls if method == 'sendMessage'] == ['a', 'b']
        finally:
            replay.mark_send_returned()
            await receiver.stop()
            await replay.shutdown()

        assert MessageBus(tmp_path).journal.undelivered() == []

    asyncio.run(run())


@pytest.mark.skipif(not DSN, reason='disposable PostgreSQL required')
@pytest.mark.parametrize('group', [False, True], ids=['direct', 'group'])
def test_outbox_exhausted_presend_notice_stays_recoverable(tmp_path, monkeypatch, telegram_http, group):
    from telegram.error import TimedOut
    from looper.agents.channels import outbound

    async def check(pool):
        monkeypatch.setattr(chat_settings, '_outbound_enabled', True)
        monkeypatch.setattr(outbound, 'MAX_RETRIES', 0)
        bus, bot = MessageBus(tmp_path), adapter()
        seen = asyncio.Event()
        original = telegram_http.request
        message = notice(group=group, text='a' * 3996 + '\n' + 'b' * 100)
        receipts = []

        def record(envelope, receipt):
            receipts.append(receipt)
            seen.set()

        async def fail(**kwargs):
            if (kwargs['url'].endswith('/sendMessage')
                    and kwargs['request_data'].parameters['text'].startswith('b')):
                raise TimedOut('pre-send') from httpx.PoolTimeout('pool')
            return await original(**kwargs)

        bot.record_envelope_delivery = record
        telegram_http.request = fail
        await bus.start()
        await bot.start(bus)
        try:
            await bus.publish(message)
            async with asyncio.timeout(5):
                await seen.wait()
            rows = await pool.fetch('SELECT state, error_class FROM channel_outbox ORDER BY id')
            assert [tuple(row) for row in rows] == [('sent', None), ('failed', 'transient')]
            assert [data['text'][0] for method, data in telegram_http.calls if method == 'sendMessage'] == ['a']
        finally:
            bus.mark_send_returned()
            await bot.stop()
            await bus.shutdown()

        replay, receiver = MessageBus(tmp_path), adapter()
        pending = replay.journal.undelivered()
        assert len(pending) == 1, (pending, receipts[0])
        assert receipts[0].provably_unsent
        telegram_http.request = original
        await receiver.start(replay)
        try:
            assert (await receiver.deliver(pending[0])).success
            assert [data['text'][0] for method, data in telegram_http.calls if method == 'sendMessage'] == ['a', 'b']
            rows = await pool.fetch('SELECT state, error_class FROM channel_outbox ORDER BY id')
            assert [tuple(row) for row in rows] == [('sent', None), ('sent', None)]
        finally:
            await receiver.stop()
            await replay.shutdown()

    run_db(check, monkeypatch)


@pytest.mark.parametrize('enable_outbox_on_replay', [False, True])
@pytest.mark.parametrize('accepted_first', [False, True])
@pytest.mark.skipif(not DSN, reason='disposable PostgreSQL required')
def test_tracked_answer_replayed_through_bus_never_resends_unknown(
    tmp_path, monkeypatch, telegram_http, enable_outbox_on_replay, accepted_first
):
    from dataclasses import replace
    from telegram.error import TimedOut
    from looper.agents.channels.base import PostOutcome

    async def check(pool):
        monkeypatch.setattr(chat_settings, '_outbound_enabled', False)
        bus, bot = MessageBus(tmp_path), adapter()
        prefix = 'a' * 4000 if accepted_first else ''
        message = replace(answer(prefix + 'possibly written'), timestamp='2026-12-06T00:00:00Z')
        original = telegram_http.request

        async def fail(**kwargs):
            if kwargs['url'].endswith('/sendMessage'):
                data = kwargs['request_data'].parameters
                if data['text'] == 'possibly written':
                    telegram_http.calls.append(('sendMessage', data))
                    raise TimedOut('post-write read') from httpx.ReadTimeout('read')
            return await original(**kwargs)

        telegram_http.request = fail
        await bus.start()
        bus.journal.append(message)
        await bot.start(bus)
        try:
            assert (await bot.deliver(message)).result is PostOutcome.UNKNOWN
        finally:
            bus.mark_send_returned()
            await bot.stop()
            await bus.shutdown()

        monkeypatch.setattr(chat_settings, '_outbound_enabled', enable_outbox_on_replay)
        telegram_http.request = original
        replay, receiver = MessageBus(tmp_path), adapter()
        pending, = replay.journal.undelivered()
        if accepted_first:
            assert pending.metadata['delivered_reply_parts'] == ['text:0']
        assert pending.metadata['reply_part_stages'][f'text:{int(accepted_first)}'] == 'uncertain'
        seen = asyncio.Event()
        receipts = []

        def record(envelope, receipt):
            receipts.append(receipt)
            seen.set()

        receiver.record_envelope_delivery = record
        await replay.start()
        await receiver.start(replay)
        try:
            async with asyncio.timeout(5):
                await seen.wait()
            sends = [data['text'][0] for method, data in telegram_http.calls if method == 'sendMessage']
            assert sends == (['a', 'p'] if accepted_first else ['p']), (sends, receipts[0].result)
            assert receipts[0].result is PostOutcome.UNKNOWN
        finally:
            replay.mark_send_returned()
            await receiver.stop()
            await replay.shutdown()

    run_db(check, monkeypatch)


@pytest.mark.parametrize('enable_outbox_on_replay', [False, True])
@pytest.mark.skipif(not DSN, reason='disposable PostgreSQL required')
def test_tracked_answer_replayed_through_bus_sends_only_presend_part(
    tmp_path, monkeypatch, telegram_http, enable_outbox_on_replay
):
    from dataclasses import replace
    from telegram.error import TimedOut

    async def check(pool):
        monkeypatch.setattr(chat_settings, '_outbound_enabled', False)
        bus, bot = MessageBus(tmp_path), adapter()
        message = replace(answer('a' * 4000 + 'b' * 10), timestamp='2026-12-06T00:00:00Z')
        original = telegram_http.request

        async def fail(**kwargs):
            if kwargs['url'].endswith('/sendMessage'):
                data = kwargs['request_data'].parameters
                if data['text'].startswith('b'):
                    raise TimedOut('pre-send') from httpx.PoolTimeout('pool')
            return await original(**kwargs)

        telegram_http.request = fail
        await bus.start()
        bus.journal.append(message)
        await bot.start(bus)
        try:
            assert not (await bot.deliver(message)).success
        finally:
            bus.mark_send_returned()
            await bot.stop()
            await bus.shutdown()

        monkeypatch.setattr(chat_settings, '_outbound_enabled', enable_outbox_on_replay)
        telegram_http.request = original
        replay, receiver = MessageBus(tmp_path), adapter()
        pending, = replay.journal.undelivered()
        assert pending.metadata['delivered_reply_parts'] == ['text:0']
        assert pending.metadata['reply_part_stages']['text:1'] == 'rejected'
        seen = asyncio.Event()
        receipts = []

        def record(envelope, receipt):
            receipts.append(receipt)
            seen.set()

        receiver.record_envelope_delivery = record
        await replay.start()
        await receiver.start(replay)
        try:
            async with asyncio.timeout(5):
                await seen.wait()
            assert receipts[0].success
            sends = [data['text'][0] for method, data in telegram_http.calls if method == 'sendMessage']
            assert sends == ['a', 'b'], sends
        finally:
            replay.mark_send_returned()
            await receiver.stop()
            await replay.shutdown()

        assert MessageBus(tmp_path).journal.undelivered() == []

    run_db(check, monkeypatch)


@pytest.mark.parametrize('use_outbox', [False, True])
@pytest.mark.parametrize('with_retry_after', [False, True])
@pytest.mark.skipif(not DSN, reason='disposable PostgreSQL required')
def test_logged_408_replay_keeps_both_chunks_without_fallback(
    tmp_path, monkeypatch, telegram_http, use_outbox, with_retry_after
):
    from dataclasses import replace
    from looper.agents.channels.base import PostOutcome

    async def check(pool):
        monkeypatch.setattr(chat_settings, '_outbound_enabled', use_outbox)
        bus, bot = MessageBus(tmp_path), adapter()
        message = replace(answer('a' * 4000 + 'b' * 10), timestamp='2026-12-06T00:00:00Z')
        original = telegram_http.request
        seen = asyncio.Event()
        receipts = []

        def record(envelope, receipt):
            receipts.append(receipt)
            seen.set()

        async def http_408(**kwargs):
            if kwargs['url'].endswith('/sendMessage'):
                data = kwargs['request_data'].parameters
                if data['text'].startswith('b'):
                    telegram_http.calls.append(('sendMessage', data))
                    if with_retry_after:
                        return 408, b'{"ok":false,"description":"Request Timeout","parameters":{"retry_after":1}}'
                    return 408, b'{"ok":false,"description":"Request Timeout"}'
            return await original(**kwargs)

        bot.record_envelope_delivery = record
        telegram_http.request = http_408
        await bus.start()
        await bot.start(bus)
        try:
            await bus.publish(message)
            async with asyncio.timeout(5):
                await seen.wait()
            assert receipts[0].result is PostOutcome.UNKNOWN
            sends = [(data['text'][0], bool(data.get('parse_mode')))
                     for method, data in telegram_http.calls if method == 'sendMessage']
            assert sends == [('a', True), ('b', True)]
        finally:
            bus.mark_send_returned()
            await bot.stop()
            await bus.shutdown()

        telegram_http.request = original
        replay, receiver = MessageBus(tmp_path), adapter()
        seen_replay = asyncio.Event()
        replay_receipts = []

        def record_replay(envelope, receipt):
            replay_receipts.append(receipt)
            seen_replay.set()

        receiver.record_envelope_delivery = record_replay
        await replay.start()
        await receiver.start(replay)
        try:
            async with asyncio.timeout(5):
                await seen_replay.wait()
            assert replay_receipts[0].result is PostOutcome.UNKNOWN
            sends = [(data['text'][0], bool(data.get('parse_mode')))
                     for method, data in telegram_http.calls if method == 'sendMessage']
            assert sends == [('a', True), ('b', True)]
        finally:
            replay.mark_send_returned()
            await receiver.stop()
            await replay.shutdown()

    run_db(check, monkeypatch)
