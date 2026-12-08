"""One send-authorization function at every outbound transport's final boundary."""

from __future__ import annotations

import asyncio
import importlib
import inspect
import pkgutil
import subprocess
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.request import HTTPXRequest

import looper.agents.channels as channels_pkg
from looper.agents.channels import lark_cli, outbound
from looper.agents.channels.base import ChannelAdapter, PostOutcome
from looper.agents.channels.lark_bot import BotTransport
from looper.agents.channels.lark_transport import CliTransport
from looper.agents.channels.outbound import Outbox, SupersededDelivery, body_post
from looper.agents.channels.telegram_request import GatedRequest
from looper.agents.channels.web import WebChannelAdapter
from looper.agents.task_notice import NotifyTarget, TargetKind
from looper.db import channel_outbox, tasks
from tests.db_support import run_db

TASK = "auth-task"


def _all_subclasses(cls: type) -> set[type]:
    found: set[type] = set()
    for sub in cls.__subclasses__():
        if not inspect.isabstract(sub):
            found.add(sub)
        found.update(_all_subclasses(sub))
    return found


def _discover_channel_senders() -> tuple[set[str], set[str]]:
    """Import every module under ``looper.agents.channels`` and enumerate adapters and sending classes."""
    sender_classes: set[str] = set()
    for module_info in pkgutil.iter_modules(channels_pkg.__path__):
        mod = importlib.import_module(f"{channels_pkg.__name__}.{module_info.name}")
        for _, obj in inspect.getmembers(mod, inspect.isclass):
            if obj.__module__ != mod.__name__:
                continue
            if getattr(obj, "_is_protocol", False) or inspect.isabstract(obj):
                continue
            has_async_send = inspect.iscoroutinefunction(obj.__dict__.get("send"))
            if has_async_send or (issubclass(obj, HTTPXRequest) and obj is not HTTPXRequest):
                sender_classes.add(obj.__name__)
    adapters = {cls.__name__ for cls in _all_subclasses(ChannelAdapter)}
    return adapters, sender_classes


async def _seed_task(pool):
    await pool.execute("INSERT INTO projects (id, name) VALUES ('p', 'Project')")
    await tasks.create_task(task_id=TASK, requirement="Report", project_id="p", status="failed",
                            origin_channel_id="channel-web", origin_thread="thread-1")


async def _restart_task(conn):
    assert await tasks.reset_task_for_restart(TASK, keep_steps=True, expected_status="failed",
                                              pool=conn, notify=False)


def test_every_outbound_transport_calls_authorize_send(monkeypatch):
    """Walk every discovered channel adapter and sending transport and prove each invokes ``authorize_send``."""
    adapters, senders = _discover_channel_senders()
    assert adapters == {"WebChannelAdapter", "LarkChannelAdapter", "TelegramChannelAdapter"}

    # Every leaf transport that performs outbound I/O or writes chat_messages.
    leaf_transports = {"CliTransport", "BotTransport", "GatedRequest", "Outbox"}
    # Delegating wrappers that forward exclusively to a covered leaf transport above.
    delegating_wrappers = {"GatedLarkTransport", "TelegramOutboxTransport", "CardWrites", "LarkApi"}
    # PollingRequest is defined inside TelegramChannelAdapter.start (not module scope), so it is never a sender.
    assert senders == leaf_transports | delegating_wrappers, (
        f"Uncovered outbound transport class(es): {senders - (leaf_transports | delegating_wrappers)}"
    )

    async def check(pool):
        calls: list[str] = []

        async def refuse(*, owner=None, conn=None):
            calls.append("refused")
            raise SupersededDelivery

        monkeypatch.setattr(outbound, "authorize_send", refuse)

        # 1. WebChannelAdapter -> db.chat.save_message (must check inside transaction, no row, no SSE)
        web = WebChannelAdapter(port=18075)
        sse = web._chats.subscribe("thread-1")
        try:
            with body_post(retry_rejected=False, owner=(TASK, 1)):
                receipt = await web.post(NotifyTarget(TargetKind.WEB_SESSION, "thread-1"), "stale web",
                                         idempotency_key="w1")
            assert receipt.result is PostOutcome.SUPERSEDED
            assert len(calls) == 1
            assert await pool.fetchval("SELECT count(*) FROM chat_messages WHERE session_id = 'thread-1'") == 0
            assert sse.empty()
        finally:
            web._chats.unsubscribe("thread-1", sse)

        # 2. CliTransport -> lark_cli._spawn (inside worker thread immediately before Popen)
        popen_called = False

        def fail_popen(*args, **kwargs):
            nonlocal popen_called
            popen_called = True
            raise AssertionError("Popen must not run when authorize_send refuses")

        monkeypatch.setattr(subprocess, "Popen", fail_popen)
        monkeypatch.setattr(lark_cli, "environment", lambda: {})
        cli = CliTransport()
        before = len(calls)
        with pytest.raises(SupersededDelivery):
            with body_post(retry_rejected=False, owner=(TASK, 1)):
                await cli.send(chat_id="oc_test", text="stale cli", return_id=True)
        assert len(calls) == before + 1
        assert popen_called is False

        # 3. BotTransport -> LarkApi.call (immediately before HTTP _request)
        bot = BotTransport("app", "secret")
        bot._api._token = "tok"
        bot._api._refresh_at = float("inf")
        bot_req = AsyncMock(side_effect=AssertionError("HTTP _request must not run when authorize_send refuses"))
        bot._api._request = bot_req
        before = len(calls)
        with pytest.raises(SupersededDelivery):
            with body_post(retry_rejected=False, owner=(TASK, 1)):
                await bot.send(chat_id="oc_test", text="stale bot")
        assert len(calls) == before + 1
        bot_req.assert_not_awaited()

        # 4. Telegram GatedRequest (both outbound off and outbound on)
        for enabled in (False, True):
            tg_raw = AsyncMock(side_effect=AssertionError("Telegram raw HTTP must not run when authorize_send refuses"))
            gw = outbound.Gateway("channel-telegram")
            req = GatedRequest(gw, enabled=lambda e=enabled: e, inner=tg_raw)
            before = len(calls)
            with pytest.raises(SupersededDelivery):
                with body_post(retry_rejected=False, owner=(TASK, 1)):
                    await req.do_request("https://api.telegram.org/bot0/sendMessage")
            assert len(calls) == before + 1
            tg_raw.assert_not_awaited()
            await gw.stop()

        # 5. Outbox._call (immediately before platform transport.send)
        inner_transport = SimpleNamespace(send=AsyncMock(side_effect=AssertionError("transport.send must not run")))
        gw = outbound.Gateway("channel-lark")
        box = Outbox("channel-lark", inner_transport, gw)
        before = len(calls)
        with pytest.raises(SupersededDelivery):
            await box._call({
                "id": 1, "kind": "send", "chat": "oc_test", "body": {"text": "stale outbox"},
                "reply_to": None, "idempotency_key": "k1", "task_id": TASK, "run_no": 1,
            })
        assert len(calls) == before + 1
        inner_transport.send.assert_not_awaited()
        await gw.stop()

    run_db(check, monkeypatch, setup=_seed_task)


def test_web_barrier_at_save_transaction_blocks_insert_and_sse(monkeypatch):
    """Web checks the run inside the same transaction as the chat INSERT; ownerless chat keeps working."""

    async def check(pool):
        arrived, release = asyncio.Event(), asyncio.Event()
        real_auth = outbound.authorize_send
        saw_tx: list[bool] = []

        async def paused_auth(*, owner=None, conn=None):
            saw_tx.append(conn is not None and conn.is_in_transaction())
            if not arrived.is_set():
                arrived.set()
                await release.wait()
            return await real_auth(owner=owner, conn=conn)

        monkeypatch.setattr(outbound, "authorize_send", paused_auth)
        web = WebChannelAdapter(port=18075)
        sse = web._chats.subscribe("thread-1")
        try:
            async def send_stale():
                with body_post(retry_rejected=False, owner=(TASK, 1)):
                    return await web.post(NotifyTarget(TargetKind.WEB_SESSION, "thread-1"), "stale web body",
                                          idempotency_key="web-stale")

            pending = asyncio.create_task(send_stale())
            try:
                async with asyncio.timeout(5):
                    await arrived.wait()
                    async with pool.acquire() as other:
                        await _restart_task(other)
                    release.set()
                    receipt = await pending
            finally:
                release.set()
                await asyncio.gather(pending, return_exceptions=True)

            assert saw_tx == [True]
            assert receipt.result is PostOutcome.SUPERSEDED
            assert await pool.fetchval("SELECT count(*) FROM chat_messages WHERE session_id = 'thread-1'") == 0
            assert sse.empty()

            # A chat message with no task behind it still works.
            plain = await web.post(NotifyTarget(TargetKind.WEB_SESSION, "thread-1"), "hello user",
                                   idempotency_key="web-plain")
            assert plain.success
            assert await pool.fetchval("SELECT count(*) FROM chat_messages WHERE session_id = 'thread-1'") == 1
            event = sse.get_nowait()
            assert event["kind"] == "chat.message" and event["payload"]["content"] == "hello user"
        finally:
            web._chats.unsubscribe("thread-1", sse)

    run_db(check, monkeypatch, setup=_seed_task)


def test_lark_cli_barrier_inside_spawn_thread_blocks_popen(monkeypatch):
    """Lark CLI checks authorization inside the worker thread immediately before ``Popen``."""

    async def check(pool):
        arrived, release = asyncio.Event(), asyncio.Event()
        real_auth = outbound.authorize_send
        popen_called = False
        spawn_threads: list[str] = []

        def fake_popen(*args, **kwargs):
            nonlocal popen_called
            popen_called = True
            raise AssertionError("Popen must not run after restart")

        real_run_ct = asyncio.run_coroutine_threadsafe

        def tracked_run_ct(coro, loop):
            spawn_threads.append(threading.current_thread().name)
            return real_run_ct(coro, loop)

        async def paused_auth(*, owner=None, conn=None):
            if not arrived.is_set():
                arrived.set()
                await release.wait()
            return await real_auth(owner=owner, conn=conn)

        monkeypatch.setattr(subprocess, "Popen", fake_popen)
        monkeypatch.setattr(lark_cli, "environment", lambda: {})
        monkeypatch.setattr(asyncio, "run_coroutine_threadsafe", tracked_run_ct)
        monkeypatch.setattr(outbound, "authorize_send", paused_auth)

        cli = CliTransport()

        async def send_stale():
            with body_post(retry_rejected=False, owner=(TASK, 1)):
                return await cli.send(chat_id="oc_test", text="stale cli body", return_id=True)

        pending = asyncio.create_task(send_stale())
        try:
            async with asyncio.timeout(5):
                await arrived.wait()
                assert spawn_threads == ["lark-off-loop"]
                async with pool.acquire() as other:
                    await _restart_task(other)
                release.set()
                with pytest.raises(SupersededDelivery):
                    await pending
        finally:
            release.set()
            await asyncio.gather(pending, return_exceptions=True)

        assert popen_called is False

    run_db(check, monkeypatch, setup=_seed_task)


def test_lark_bot_api_barrier_before_http_request_blocks_send(monkeypatch):
    """Lark Bot API checks authorization after token acquisition, immediately before ``_request``."""

    async def check(pool):
        arrived, release = asyncio.Event(), asyncio.Event()
        real_auth = outbound.authorize_send

        async def paused_auth(*, owner=None, conn=None):
            if not arrived.is_set():
                arrived.set()
                await release.wait()
            return await real_auth(owner=owner, conn=conn)

        monkeypatch.setattr(outbound, "authorize_send", paused_auth)
        bot = BotTransport("app", "secret")
        bot._api._token = "tok"
        bot._api._refresh_at = float("inf")
        request_mock = AsyncMock(side_effect=AssertionError("HTTP _request must not run after restart"))
        bot._api._request = request_mock

        async def send_stale():
            with body_post(retry_rejected=False, owner=(TASK, 1)):
                return await bot.send(chat_id="oc_test", text="stale bot body")

        pending = asyncio.create_task(send_stale())
        try:
            async with asyncio.timeout(5):
                await arrived.wait()
                async with pool.acquire() as other:
                    await _restart_task(other)
                release.set()
                with pytest.raises(SupersededDelivery):
                    await pending
        finally:
            release.set()
            await asyncio.gather(pending, return_exceptions=True)

        request_mock.assert_not_awaited()

    run_db(check, monkeypatch, setup=_seed_task)


@pytest.mark.parametrize("enabled", [False, True])
def test_telegram_gated_request_barrier_before_http_blocks_send(monkeypatch, enabled):
    """Telegram ``GatedRequest`` checks authorization immediately before the raw HTTP send."""

    async def check(pool):
        arrived, release = asyncio.Event(), asyncio.Event()
        real_auth = outbound.authorize_send

        async def paused_auth(*, owner=None, conn=None):
            if not arrived.is_set():
                arrived.set()
                await release.wait()
            return await real_auth(owner=owner, conn=conn)

        monkeypatch.setattr(outbound, "authorize_send", paused_auth)
        raw_mock = AsyncMock(side_effect=AssertionError("Telegram HTTP must not run after restart"))
        gw = outbound.Gateway("channel-telegram")
        req = GatedRequest(gw, enabled=lambda: enabled, inner=raw_mock)

        async def send_stale():
            with body_post(retry_rejected=False, owner=(TASK, 1)):
                return await req.do_request("https://api.telegram.org/bot0/sendMessage")

        pending = asyncio.create_task(send_stale())
        try:
            async with asyncio.timeout(5):
                await arrived.wait()
                async with pool.acquire() as other:
                    await _restart_task(other)
                release.set()
                with pytest.raises(SupersededDelivery):
                    await pending
        finally:
            release.set()
            await asyncio.gather(pending, return_exceptions=True)
            await gw.stop()

        raw_mock.assert_not_awaited()

    run_db(check, monkeypatch, setup=_seed_task)


def test_outbox_worker_barrier_immediately_before_platform_call_blocks_send(monkeypatch):
    """The outbox worker checks authorization immediately before invoking its platform transport."""

    async def check(pool):
        arrived, release = asyncio.Event(), asyncio.Event()
        real_auth = outbound.authorize_send

        async def paused_auth(*, owner=None, conn=None):
            if not arrived.is_set():
                arrived.set()
                await release.wait()
            return await real_auth(owner=owner, conn=conn)

        monkeypatch.setattr(outbound, "authorize_send", paused_auth)
        platform_send = AsyncMock(side_effect=AssertionError("platform send must not run after restart"))
        gw = outbound.Gateway("channel-lark")
        box = Outbox("channel-lark", SimpleNamespace(send=platform_send, reply=platform_send), gw)

        async def enqueue():
            with body_post(retry_rejected=False, owner=(TASK, 1)):
                return await box.send("send", "oc_test", {"text": "stale outbox body"},
                                      None, "outbox-barrier-1", "post", require_persistence=True)

        pending = asyncio.create_task(enqueue())
        try:
            async with asyncio.timeout(5):
                await arrived.wait()
                async with pool.acquire() as other:
                    await _restart_task(other)
                release.set()
                receipt = await pending
        finally:
            release.set()
            await asyncio.gather(pending, return_exceptions=True)
            await box.stop()
            await gw.stop()

        assert receipt.result is PostOutcome.SUPERSEDED
        platform_send.assert_not_awaited()
        row = await pool.fetchrow("SELECT state FROM channel_outbox WHERE idempotency_key = 'outbox-barrier-1'")
        assert row["state"] == "superseded"

    run_db(check, monkeypatch, setup=_seed_task)
