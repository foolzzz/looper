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
    adapters = {cls.__name__ for cls in _all_subclasses(ChannelAdapter) if cls.__module__.startswith("looper.")}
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


def test_stopping_task_revokes_unsent_outbox_rows_and_preserves_settled_and_inflight(tmp_path, monkeypatch):
    """Stopping a task revokes queued and claimed-not-yet-sent rows while keeping sent, uncertain, and in-flight rows."""
    from datetime import datetime, timezone
    from uuid import uuid4
    from looper.agents import body_delivery
    from looper.agents.message import MessageEnvelope, MessageType, TASK_ROUTER_ADDRESS
    from looper.agents.tiers.task import STOP_RUN_NO, Task, TaskRouter

    async def check(pool):
        await pool.execute("UPDATE tasks SET status = 'running', phase = 'executing' WHERE id = $1", TASK)

        def make_row(key: str, *, chat: str = "oc_stop") -> dict:
            return {
                "channel_id": "channel-lark",
                "idempotency_key": key,
                "kind": "send",
                "chat": chat,
                "reply_to": None,
                "body": {"text": key},
                "source": "post",
                "task_id": TASK,
                "run_no": 1,
            }

        row_sent = await channel_outbox.insert_or_get(make_row("stop-sent"))
        tok_sent = uuid4()
        assert await channel_outbox.mark_sending(row_sent["id"], claim_token=tok_sent)
        await channel_outbox.mark_sent(row_sent["id"], "msg-sent", claim_token=tok_sent)

        row_uncertain = await channel_outbox.insert_or_get(make_row("stop-uncertain"))
        tok_unc = uuid4()
        assert await channel_outbox.mark_sending(row_uncertain["id"], claim_token=tok_unc)
        await channel_outbox.mark_uncertain(row_uncertain["id"], "timeout", claim_token=tok_unc)

        row_inflight = await channel_outbox.insert_or_get(make_row("stop-inflight", chat="oc_stop_inflight"))
        tok_inflight = uuid4()
        assert await channel_outbox.mark_sending(row_inflight["id"], claim_token=tok_inflight)
        assert await channel_outbox.mark_attempted(
            row_inflight["id"], datetime.now(timezone.utc), claim_token=tok_inflight) is not None

        row_claimed_pre = await channel_outbox.insert_or_get(make_row("stop-claimed-pre", chat="oc_stop_pre"))
        tok_pre = uuid4()
        assert await channel_outbox.mark_sending(row_claimed_pre["id"], claim_token=tok_pre)

        row_pending = await channel_outbox.insert_or_get(make_row("stop-pending"))

        router = TaskRouter(runtime_root=tmp_path)
        router._bus = SimpleNamespace(publish=AsyncMock(), reply=lambda env: None)
        router._tasks[TASK] = Task.from_row(TASK, await tasks.get_task(TASK))
        await router._handle_stop(MessageEnvelope.create(
            source=TASK_ROUTER_ADDRESS, target=TASK_ROUTER_ADDRESS,
            message_type=MessageType.TASK_STOP,
            payload={"task_id": TASK},
            metadata={STOP_RUN_NO: 1},
        ))

        # Pending and claimed-not-yet-in-platform rows are retired immediately.
        assert (await channel_outbox.get(row_pending["id"]))["state"] == "superseded"
        assert (await channel_outbox.get(row_claimed_pre["id"]))["state"] == "superseded"
        assert not await channel_outbox.can_dispatch(row_claimed_pre["id"], tok_pre)
        with pytest.raises(SupersededDelivery):
            await outbound.authorize_send(owner=(TASK, 1))

        # Confirmed and uncertain receipts stay untouched.
        sent_after = await channel_outbox.get(row_sent["id"])
        assert sent_after["state"] == "sent" and sent_after["external_id"] == "msg-sent"
        assert (await channel_outbox.get(row_uncertain["id"]))["state"] == "uncertain"

        # Already-in-flight row stays 'sending' and records its true receipt once the platform responds.
        assert (await channel_outbox.get(row_inflight["id"]))["state"] == "sending"
        await channel_outbox.mark_sent(row_inflight["id"], "msg-inflight", claim_token=tok_inflight)
        inflight_after = await channel_outbox.get(row_inflight["id"])
        assert inflight_after["state"] == "sent" and inflight_after["external_id"] == "msg-inflight"

        # Any new send attempt or resend on the stopped task is refused.
        gw = outbound.Gateway("channel-lark")
        platform_send = AsyncMock(side_effect=AssertionError("stopped task must not send"))
        box = Outbox("channel-lark", SimpleNamespace(send=platform_send, reply=platform_send), gw)
        try:
            with body_post(retry_rejected=False, owner=(TASK, 1)):
                late = await box.send("send", "oc_stop", {"text": "late"}, None, "stop-late", "post",
                                      require_persistence=True)
            assert late.result is PostOutcome.SUPERSEDED
            platform_send.assert_not_awaited()
        finally:
            await box.stop()
            await gw.stop()

        with pytest.raises(body_delivery.DeliverySuperseded):
            await body_delivery.resend_missing(TASK)

    run_db(check, monkeypatch, setup=_seed_task)


def test_lark_cli_spawn_does_not_launch_after_restart_between_auth_and_popen(monkeypatch):
    """Even if a restart commits after authorize_send returns and before Popen runs, Popen never starts."""

    async def check(pool):
        auth_done = threading.Event()
        release = threading.Event()
        real_auth = outbound.authorize_send
        popen_calls: list[tuple] = []

        async def observing_auth(*, owner=None, conn=None):
            await real_auth(owner=owner, conn=conn)
            auth_done.set()
            await asyncio.to_thread(release.wait, 5.0)

        def forbidden_popen(*args, **kwargs):
            popen_calls.append(args)
            raise AssertionError("Popen must not run after restart revoked the run")

        monkeypatch.setattr(outbound, "authorize_send", observing_auth)
        monkeypatch.setattr(subprocess, "Popen", forbidden_popen)

        async def run_spawn():
            with body_post(retry_rejected=False, owner=(TASK, 1)):
                return await lark_cli._spawn("echo", "stale", env={}, authorize=True)

        pending = asyncio.create_task(run_spawn())
        try:
            assert await asyncio.to_thread(auth_done.wait, 5.0)
            async with pool.acquire() as conn:
                await _restart_task(conn)
            release.set()
            with pytest.raises(SupersededDelivery):
                await pending
        finally:
            release.set()
            await asyncio.gather(pending, return_exceptions=True)

        assert popen_calls == []

    run_db(check, monkeypatch, setup=_seed_task)


def test_web_channel_query_failure_does_not_publish_sse_for_task_body(monkeypatch):
    """A DB error during task-bound chat save must not leak the body to live SSE subscribers."""
    from looper.agents.message import MessageEnvelope, MessageType, TASK_ROUTER_ADDRESS
    from looper.db import chat as db_chat

    async def check(pool):
        async def broken_save(**kwargs):
            raise RuntimeError("synthetic authorization query failure")

        monkeypatch.setattr(db_chat, "save_message", broken_save)
        web = WebChannelAdapter(port=18076)
        sse = web._chats.subscribe("thread-1")
        try:
            envelope = MessageEnvelope.create(
                source=TASK_ROUTER_ADDRESS, target=TASK_ROUTER_ADDRESS,
                message_type=MessageType.AGENT_REPLY,
                payload={"chat_session_id": "thread-1", "text": "old run body"},
            )
            with body_post(retry_rejected=False, owner=(TASK, 1)):
                receipt = await web._add_to_chat("thread-1", envelope)
            assert receipt.success is False
            assert sse.empty()
        finally:
            web._chats.unsubscribe("thread-1", sse)

    run_db(check, monkeypatch, setup=_seed_task)


def test_live_outbox_scanner_during_stop_preserves_inflight_receipt_and_marks_possible_uncertain(
    tmp_path, monkeypatch,
):
    """A live Outbox scanner running during stop must not supersede an in-flight row with first_possible_at set,
    and must mark a stale pending row that already recorded first_possible_at as uncertain."""
    from datetime import datetime, timedelta, timezone
    from looper.agents.message import MessageEnvelope, MessageType, TASK_ROUTER_ADDRESS
    from looper.agents.tiers.task import STOP_RUN_NO, Task, TaskRouter

    async def check(pool):
        await pool.execute("UPDATE tasks SET status = 'running', phase = 'executing' WHERE id = $1", TASK)
        entered_transport = asyncio.Event()
        release_transport = asyncio.Event()

        async def blocking_send(**body):
            entered_transport.set()
            await release_transport.wait()
            return "msg-live-inflight"

        gw = outbound.Gateway("channel-lark")
        box = Outbox("channel-lark", SimpleNamespace(send=blocking_send, reply=blocking_send), gw)

        async def send_inflight():
            with body_post(retry_rejected=False, owner=(TASK, 1)):
                return await box.send("send", "oc_live_inflight", {"text": "in-flight"},
                                      None, "live-inflight-1", "post", require_persistence=True)

        inflight_task = asyncio.create_task(send_inflight())
        try:
            async with asyncio.timeout(5):
                await entered_transport.wait()

            # Seed one stale pending row with first_possible_at=NULL and one with first_possible_at NOT NULL.
            pending_unsent = await channel_outbox.insert_or_get({
                "channel_id": "channel-lark", "idempotency_key": "live-pending-unsent",
                "kind": "send", "chat": "oc_other_a", "reply_to": None,
                "body": {"text": "unsent"}, "source": "post", "task_id": TASK, "run_no": 1,
            })
            pending_possible = await channel_outbox.insert_or_get({
                "channel_id": "channel-lark", "idempotency_key": "live-pending-possible",
                "kind": "send", "chat": "oc_other_b", "reply_to": None,
                "body": {"text": "possible"}, "source": "post", "task_id": TASK, "run_no": 1,
            })
            await pool.execute(
                "UPDATE channel_outbox SET first_possible_at = now() WHERE id = $1",
                pending_possible["id"],
            )

            # Stop the task AND exercise next_due() directly while inflight_task is still inside transport.
            router = TaskRouter(runtime_root=tmp_path)
            router._bus = SimpleNamespace(publish=AsyncMock(), reply=lambda env: None)
            router._tasks[TASK] = Task.from_row(TASK, await tasks.get_task(TASK))
            await router._handle_stop(MessageEnvelope.create(
                source=TASK_ROUTER_ADDRESS, target=TASK_ROUTER_ADDRESS,
                message_type=MessageType.TASK_STOP,
                payload={"task_id": TASK},
                metadata={STOP_RUN_NO: 1},
            ))
            await channel_outbox.next_due("channel-lark", datetime.now(timezone.utc) + timedelta(seconds=1))

            inflight_mid = await pool.fetchrow(
                "SELECT state, first_possible_at FROM channel_outbox WHERE idempotency_key = 'live-inflight-1'"
            )
            assert inflight_mid["state"] == "sending"
            assert inflight_mid["first_possible_at"] is not None
            assert (await channel_outbox.get(pending_unsent["id"]))["state"] == "superseded"
            assert (await channel_outbox.get(pending_possible["id"]))["state"] == "uncertain"

            # Release the in-flight platform call: it lands cleanly and preserves its real receipt.
            release_transport.set()
            async with asyncio.timeout(5):
                receipt = await inflight_task
            assert receipt.success is True
            assert receipt.external_ids == ("msg-live-inflight",)
            inflight_done = await pool.fetchrow(
                "SELECT state, external_id FROM channel_outbox WHERE idempotency_key = 'live-inflight-1'"
            )
            assert (inflight_done["state"], inflight_done["external_id"]) == ("sent", "msg-live-inflight")
        finally:
            release_transport.set()
            await asyncio.gather(inflight_task, return_exceptions=True)
            await box.stop()
            await gw.stop()

    run_db(check, monkeypatch, setup=_seed_task)


def test_outbox_deliver_superseded_after_mark_attempted_clears_possible_and_wakes_waiter(monkeypatch):
    """When SupersededDelivery fires after mark_attempted on a first attempt, mark_superseded clears
    first_possible_at, marks the row superseded, and wakes the waiter immediately."""

    async def check(pool):
        await pool.execute("UPDATE tasks SET status = 'running', phase = 'executing' WHERE id = $1", TASK)
        entered_auth = asyncio.Event()
        release_auth = asyncio.Event()
        real_auth = outbound.authorize_send

        async def paused_auth(*, owner=None, conn=None):
            if not entered_auth.is_set():
                entered_auth.set()
                await release_auth.wait()
            return await real_auth(owner=owner, conn=conn)

        monkeypatch.setattr(outbound, "authorize_send", paused_auth)
        platform_send = AsyncMock(side_effect=AssertionError("platform send must not run"))
        gw = outbound.Gateway("channel-lark")
        box = Outbox("channel-lark", SimpleNamespace(send=platform_send, reply=platform_send), gw)

        async def enqueue():
            with body_post(retry_rejected=False, owner=(TASK, 1)):
                return await box.send("send", "oc_wake", {"text": "superseded after mark_attempted"},
                                      None, "wake-superseded-1", "post", require_persistence=True)

        pending = asyncio.create_task(enqueue())
        try:
            async with asyncio.timeout(5):
                await entered_auth.wait()
                # Change run_no directly in SQL (without cancelling the row) so mark_attempted already stamped it.
                await pool.execute("UPDATE tasks SET run_no = 2 WHERE id = $1", TASK)
                release_auth.set()
                receipt = await pending
        finally:
            release_auth.set()
            await asyncio.gather(pending, return_exceptions=True)
            await box.stop()
            await gw.stop()

        assert receipt.result is PostOutcome.SUPERSEDED
        platform_send.assert_not_awaited()
        row = await pool.fetchrow(
            "SELECT state, first_possible_at, claim_token FROM channel_outbox WHERE idempotency_key = 'wake-superseded-1'"
        )
        assert row["state"] == "superseded"
        assert row["first_possible_at"] is None
        assert row["claim_token"] is None

    run_db(check, monkeypatch, setup=_seed_task)


def test_lark_cli_spawn_runs_db_authorize_send_with_propagated_contextvars(monkeypatch):
    """_spawn propagates contextvars into run_coroutine_threadsafe so DB-level authorize_send catches
    a run_no change even when in-memory revocation was never touched."""

    async def check(pool):
        # Change run_no directly in PostgreSQL without calling revoke_send_authorization.
        await pool.execute("UPDATE tasks SET run_no = 2 WHERE id = $1", TASK)
        assert not outbound.is_send_revoked(TASK, 1)

        popen_calls: list[tuple] = []
        monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: popen_calls.append(a))

        with body_post(retry_rejected=False, owner=(TASK, 1)):
            with pytest.raises(SupersededDelivery):
                await lark_cli._spawn("echo", "stale-db-only", env={}, authorize=True)

        assert popen_calls == []

    run_db(check, monkeypatch, setup=_seed_task)


def test_outbox_send_with_expired_deadline_does_not_insert_row(monkeypatch):
    """An already-expired body_deadline returns UNKNOWN before insert_or_get so no pending row is leaked."""
    import time

    async def check(pool):
        platform_send = AsyncMock(side_effect=AssertionError("expired budget must not send"))
        gw = outbound.Gateway("channel-lark")
        box = Outbox("channel-lark", SimpleNamespace(send=platform_send, reply=platform_send), gw)
        try:
            with body_post(retry_rejected=False, owner=(TASK, 1), deadline=time.monotonic() - 1.0):
                receipt = await box.send("send", "oc_exp", {"text": "expired"},
                                         None, "expired-budget-1", "post", require_persistence=True)
            assert receipt.success is False
            assert receipt.result is PostOutcome.UNKNOWN
            assert "budget" in (receipt.error or "")
            count = await pool.fetchval(
                "SELECT count(*) FROM channel_outbox WHERE idempotency_key = 'expired-budget-1'"
            )
            assert count == 0
            platform_send.assert_not_awaited()
        finally:
            await box.stop()
            await gw.stop()

    run_db(check, monkeypatch, setup=_seed_task)
