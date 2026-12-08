import asyncio
import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents.channels import down_alerts, lark_cli, lark_settings
from looper.agents.channels.base import transport_receipt
from looper.agents.channels.lark_inbox import LarkInbox
from looper.agents.channels.lark_transport import CliTransport
from looper.agents.v1_domains import channel_discovery


@pytest.mark.parametrize("deadline", ["complete", "budget", "names"])
def test_channels_status(monkeypatch, caplog, deadline):
    slow = deadline != "complete"
    async def run():
        channel = {"channel_type": "lark", "config": {"allowed_open_ids": ["ou_allowed0001"],
                                                         "allowlist_app_id": "app_test"}}
        monkeypatch.setattr(lark_settings.db_channel_configs, "get_config", AsyncMock(return_value=channel))
        monkeypatch.setattr(lark_settings.db_channel_configs, "rejected_senders", AsyncMock(return_value=[
            {"sender_id": "ou_allowed0001"},
            {"sender_id": "ou_refused0001", "count": 2, "last_at": "today", "chat_id": None},
        ]))
        monkeypatch.setattr(lark_settings, "STATUS_BUDGET_SECONDS", 5 if deadline == "names" else .15,
                            raising=False)
        monkeypatch.setattr(lark_settings, "NAME_LOOKUP_SECONDS", .15 if deadline == "names" else 5,
                            raising=False)
        answers = [
            {"profile": "test", "appId": "app_test"},
            {"data": {"app_name": "Bot", "open_id": "ou_bot"}},
            {"data": {"users": [{"open_id": "ou_allowed0001", "name": "Allowed"},
                                {"open_id": "ou_refused0001", "name": "Refused"}]}},
        ]
        calls = []

        async def spawn(*argv, **kwargs):
            calls.append(argv)
            return SimpleNamespace(returncode=0, number=len(calls))

        async def joined(process, timeout, **kwargs):
            if slow and process.number == 3:
                await asyncio.Event().wait()
            return json.dumps(answers[process.number - 1]).encode(), b""

        monkeypatch.setattr(lark_cli, "_spawn", spawn)
        monkeypatch.setattr(lark_cli, "_joined", joined)
        caplog.set_level(logging.INFO, logger=lark_cli.__name__)
        lark_cli.forget()
        try:
            async with asyncio.timeout(1):
                answer = await channel_discovery.run(None, SimpleNamespace(operation_id="channels.status"),
                                                     {"channel_type": "lark"}, None, {})
        finally:
            lark_cli.forget()
        assert answer == {
            "bot": {"name": "Bot", "app_id": "app_test", "open_id": "ou_bot", "profile": "test"},
            "problem": None,
            "allowlist_app_id": "app_test",
            "names": {} if slow else {"ou_allowed0001": "Allowed", "ou_refused0001": "Refused"},
            "rejected": [{"open_id": "ou_refused0001", "name": None if slow else "Refused",
                          "count": 2, "last_at": "today", "chat_id": None}],
        }
        if lark_settings._status_tasks:
            await asyncio.wait(tuple(lark_settings._status_tasks))
        elapsed = [r.elapsed_ms for r in caplog.records if r.name == lark_cli.__name__]
        assert len(calls) == len(elapsed) == 3
        assert all(value >= 0 for value in elapsed)
        if slow:
            assert elapsed[-1] >= 100

    asyncio.run(run())


@pytest.mark.parametrize("outcome", ["retry", "exhausted", "unexpected", "incomplete"])
@pytest.mark.parametrize("route", ["send", "reply"])
def test_sent_thread_lookup(monkeypatch, caplog, tmp_path, outcome, route):
    async def run(inbox):
        transport = CliTransport()
        transport.thread_inbox = inbox
        accepted = []
        sends = []
        reads = []
        item = {"message_id": "om_sent", "chat_id": "oc_chat", "thread_id": "omt_thread"}

        async def command(argv, **kwargs):
            if f"+messages-{route}" not in argv:
                raise lark_cli.LarkCliError("synthetic metadata unavailable")
            sends.append(argv)
            return {"data": {"message_id": "om_sent", "chat_id": "oc_chat"}}

        async def read(message_id, *, timeout):
            assert accepted == [True]
            reads.append(message_id)
            if outcome == "unexpected":
                raise RuntimeError("synthetic unexpected read error")
            if outcome == "incomplete":
                return [{"message_id": message_id, "rendered": "shortcut without routing metadata"}]
            if outcome == "exhausted" or len(reads) == 1:
                raise lark_cli.LarkCliError("synthetic platform timeout", error_type=lark_cli.TIMEOUT)
            return [item]

        monkeypatch.setattr(lark_cli, "run_json", command)
        monkeypatch.setattr(transport, "_read_message", read)
        with transport_receipt(lambda: accepted.append(True)):
            sent = (await transport.send(chat_id="oc_chat", text="example", return_id=True) if route == "send"
                    else await transport.reply("om_parent", text="example", return_id=True))
        assert sent == "om_sent"

        assert len(sends) == 1
        assert accepted == [True]
        assert reads == ["om_sent"] * (1 if outcome == "unexpected" else 2)
        warnings = [r for r in caplog.records if r.message == "could not remember sent Lark thread"]
        if outcome == "retry":
            assert await inbox.recent_threads("oc_chat", time()) == ["omt_thread"]
            assert not warnings
            assert await inbox.pending_sent_route("om_sent") is None
        else:
            assert await inbox.recent_threads("oc_chat", time()) == []
            assert len(warnings) == 1
            assert await inbox.pending_sent_route("om_sent") == ("oc_chat", "om_parent" if route == "reply" else "")
            if outcome in ("exhausted", "incomplete"):
                monkeypatch.setattr(transport, "_read_message", AsyncMock(return_value=[item]))
                assert await transport.get_message("om_sent", timeout=1) == [item]
                assert await inbox.recent_threads("oc_chat", time()) == ["omt_thread"]
                assert await inbox.pending_sent_route("om_sent") is None

    async def check():
        async with opened_inbox(tmp_path / "inbox.sqlite3") as inbox:
            await run(inbox)

    asyncio.run(check())


@asynccontextmanager
async def opened_inbox(path):
    inbox = await LarkInbox.open(path)
    try:
        yield inbox
    finally:
        await inbox.close()


@pytest.mark.parametrize("stage", ["send", "first-read", "retry"])
def test_sent_thread_cancelled(monkeypatch, tmp_path, stage):

    async def run():
        inbox = await LarkInbox.open(tmp_path / "inbox.sqlite3")
        try:
            transport = CliTransport()
            transport.thread_inbox = inbox
            accepted = []
            reading = asyncio.Event()

            async def command(*args, **kwargs):
                if stage == "send":
                    reading.set()
                    await asyncio.Event().wait()
                return {"data": {"message_id": "om_sent"}}

            async def read(message_id, *, timeout):
                if stage == "retry" and not accepted[1:]:
                    accepted.append("first attempt")
                    raise lark_cli.LarkCliError("first attempt failed")
                reading.set()
                await asyncio.Event().wait()

            monkeypatch.setattr(lark_cli, "run_json", command)
            monkeypatch.setattr(transport, "get_message", read)
            with transport_receipt(lambda: accepted.append("accepted")):
                task = asyncio.create_task(transport.send(chat_id="oc_chat", text="example", return_id=True))
            async with asyncio.timeout(2):
                await reading.wait()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                if stage == "send":
                    assert not accepted
                    assert await inbox.pending_sent_route("om_sent") is None
                else:
                    assert accepted[0] == "accepted"
                    # Fence the submitted write without closing or flushing the first connection.
                    await inbox.pending_sent_route("om_sent")
                    async with opened_inbox(tmp_path / "inbox.sqlite3") as reopened:
                        assert await reopened.pending_sent_route("om_sent") == ("oc_chat", "")
        finally:
            await inbox.close()

    asyncio.run(run())


@pytest.mark.parametrize("resolved", [False, True], ids=["pending-write", "resolved-write"])
def test_sent_thread_sqlite_write_survives_cancellation(monkeypatch, tmp_path, resolved):
    async def run():
        path = tmp_path / "inbox.sqlite3"
        async with opened_inbox(path) as inbox:
            transport = CliTransport()
            transport.thread_inbox = inbox
            item = {"message_id": "om_sent", "chat_id": "oc_chat"}
            if resolved:
                item["thread_id"] = "omt_thread"
            monkeypatch.setattr(lark_cli, "run_json", AsyncMock(return_value={"data": item}))
            monkeypatch.setattr(transport, "get_message", AsyncMock(return_value=[item]))
            method = "finish_sent_thread" if resolved else "defer_sent_thread"
            store = getattr(inbox, method)
            entered, release = asyncio.Event(), asyncio.Event()
            writes = []

            def submit(*args):
                async def write():
                    entered.set()
                    await release.wait()
                    await store(*args)

                writes.append(asyncio.create_task(write()))
                return writes[-1]

            monkeypatch.setattr(inbox, method, submit)
            send = asyncio.create_task(transport.send(chat_id="oc_chat", text="example", return_id=True))
            try:
                async with asyncio.timeout(2):
                    await entered.wait()
                    send.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await send
            finally:
                release.set()
                await asyncio.gather(*writes, return_exceptions=True)
            async with opened_inbox(path) as reopened:
                assert await reopened.pending_sent_route("om_sent") == (None if resolved else ("oc_chat", ""))
                assert await reopened.recent_threads("oc_chat", time()) == (["omt_thread"] if resolved else [])

    asyncio.run(run())


@pytest.mark.parametrize("route", ["send", "reply-with-parent-only"])
def test_sent_thread_pending_survives_restart(monkeypatch, tmp_path, route):

    async def run():
        path = tmp_path / "inbox.sqlite3"
        inbox = await LarkInbox.open(path)
        try:
            transport = CliTransport()
            transport.thread_inbox = inbox
            monkeypatch.setattr(lark_cli, "run_json", AsyncMock(return_value={"data": {"message_id": "om_sent"}}))
            monkeypatch.setattr(transport, "get_message", AsyncMock(side_effect=lark_cli.LarkCliError("unavailable")))
            sent = (await transport.send(chat_id="oc_chat", text="example", return_id=True) if route == "send"
                    else await transport.reply("om_parent", text="example", return_id=True))
            assert sent == "om_sent"
            async with opened_inbox(path) as reopened:
                expected = ("oc_chat", "") if route == "send" else ("", "om_parent")
                assert await reopened.pending_sent_route("om_sent") == expected
                transport = CliTransport()
                transport.thread_inbox = reopened
                item = {"message_id": "om_sent", "thread_id": "omt_thread"}

                async def read(message_id, *, timeout):
                    return [item] if message_id == "om_sent" else [{"message_id": message_id, "chat_id": "oc_chat"}]

                monkeypatch.setattr(transport, "_read_message", read)
                assert await transport.get_message("om_sent", timeout=1) == [item]
                assert await reopened.recent_threads("oc_chat", time()) == ["omt_thread"]
                assert await reopened.pending_sent_route("om_sent") is None
        finally:
            await inbox.close()

    asyncio.run(run())


def test_sent_thread_pending_reply_uses_destination_chat(monkeypatch, tmp_path):
    from looper.agents.channels.lark import LarkChannelAdapter
    from looper.agents.channels.allowlist import SenderAllowlist

    async def run():
        adapter = LarkChannelAdapter(allowlist=SenderAllowlist("channel-lark", frozenset()), runtime_root=tmp_path)
        inbox = await LarkInbox.open(tmp_path / "inbox.sqlite3")
        try:
            transport = adapter._transport.inner
            transport.thread_inbox = inbox
            monkeypatch.setattr(lark_cli, "run_json", AsyncMock(return_value={"data": {"message_id": "om_sent"}}))
            monkeypatch.setattr(transport, "get_message", AsyncMock(side_effect=lark_cli.LarkCliError("unavailable")))
            adapter._correlation_chat["correlation"] = "oc_destination"
            adapter._group_message["correlation"] = "om_parent"
            assert await adapter._answer("correlation", text="example", return_id=True) == "om_sent"
            assert await inbox.pending_sent_route("om_sent") == ("oc_destination", "om_parent")
        finally:
            await inbox.close()

    asyncio.run(run())


def test_down_alert_wait_for_raises_timeout_after_lark_acceptance(monkeypatch, tmp_path, caplog):
    async def run():
        async with opened_inbox(tmp_path / "inbox.sqlite3") as inbox:
            transport = CliTransport()
            transport.thread_inbox = inbox
            reading = asyncio.Event()

            async def read(*args, **kwargs):
                reading.set()
                await asyncio.Event().wait()

            monkeypatch.setattr(lark_cli, "run_json", AsyncMock(return_value={"data": {"message_id": "om_sent"}}))
            monkeypatch.setattr(transport, "get_message", read)
            now = datetime.now(timezone.utc)
            configs = [
                {"channel_id": "down", "channel_type": "telegram", "enabled": True},
                {"channel_id": "lark", "channel_type": "lark", "enabled": True,
                 "config": {"operator_sender_id": "oc_chat"}},
            ]
            monkeypatch.setattr(down_alerts.channel_configs, "list_configs", AsyncMock(return_value=configs))
            outage = down_alerts.Outage(since=now - timedelta(days=1))
            monkeypatch.setattr(down_alerts.system_settings, "get_settings",
                                AsyncMock(return_value={down_alerts.STATE_KEY + "down": outage.dump()}))
            monkeypatch.setattr(down_alerts.system_settings, "put_settings", AsyncMock())
            monkeypatch.setattr(down_alerts.schedules, "channel_delivery_streak", AsyncMock(return_value={
                "success_at": None, "failed_since": None, "last_failed_at": None,
            }))

            async def notify(target, operator, text):
                sent = await transport.send(chat_id=operator, text=text, return_id=True)
                return bool(sent), None

            registry = SimpleNamespace(
                delivery_events=lambda channel: [], acknowledge_deliveries=lambda *args: None,
                get=lambda channel: SimpleNamespace(healthcheck=lambda: {"healthy": True}) if channel == "lark" else None,
                start_state=lambda channel: None, notify=notify,
            )
            wait_for = asyncio.wait_for

            async def shorten_budget(awaitable, timeout):
                assert timeout == 20
                return await wait_for(awaitable, .1)

            monkeypatch.setattr(asyncio, "wait_for", shorten_budget)
            await down_alerts.Monitor(registry, clock=lambda: now).tick()
            assert reading.is_set()
            failures = [record.exc_info for record in caplog.records if record.name == down_alerts.__name__]
            assert len(failures) == 1 and isinstance(failures[0][1], TimeoutError)

    asyncio.run(run())


def test_lark_notice_cancellation_checkpoints_only_the_accepted_part(monkeypatch, tmp_path):
    from looper.agents.channels import lark
    from looper.agents.channels.allowlist import SenderAllowlist
    from looper.agents.channels.base import ReplyProgress, direct_reply
    from looper.agents.task_notice import NotifyTarget, TargetKind

    async def run():
        adapter = lark.LarkChannelAdapter(
            allowlist=SenderAllowlist("channel-lark", frozenset()), runtime_root=tmp_path)
        command = AsyncMock(return_value={"data": {
            "message_id": "om_sent", "chat_id": "oc_chat", "thread_id": "omt_thread",
        }})
        monkeypatch.setattr(lark_cli, "run_json", command)
        monkeypatch.setattr(lark, "split_message", lambda text: text.splitlines())
        adapter._transport.inner.on_thread_activity = AsyncMock(side_effect=asyncio.CancelledError)
        accepted = []
        progress = ReplyProgress(SimpleNamespace(note_reply_part=lambda _, part: accepted.append(part)),
                                 SimpleNamespace(message_id="notice", metadata={}))
        target = NotifyTarget(TargetKind.CHAT, "oc_chat", group=True)
        with direct_reply(progress), pytest.raises(asyncio.CancelledError):
            await adapter._send_notice(target, "first\nsecond")
        command.assert_awaited_once()
        assert accepted == ["notice:0"]

    asyncio.run(run())


@pytest.mark.parametrize(("receipt", "pending"), [
    ({"chat_id": "oc_chat", "thread_id": "omt_thread"}, None),
    ({"chat_id": "oc_chat"}, ("oc_chat", "om_parent")),
    ({"thread_id": "omt_thread"}, ("", "om_parent")),
    ({}, ("", "om_parent")),
], ids=["both", "chat-only", "thread-only", "neither"])
def test_sent_thread_receipt_shapes(monkeypatch, tmp_path, receipt, pending):
    """A pending row exists exactly when the thread association is still unresolved."""
    async def run():
        path = tmp_path / "inbox.sqlite3"
        async with opened_inbox(path) as inbox:
            transport = CliTransport()
            transport.thread_inbox = inbox
            item = {"message_id": "om_sent", **receipt}
            monkeypatch.setattr(lark_cli, "run_json", AsyncMock(return_value={"data": item}))
            monkeypatch.setattr(transport, "get_message", AsyncMock(return_value=[item]))
            assert await transport.reply("om_parent", text="example", return_id=True) == "om_sent"
            async with opened_inbox(path) as reopened:
                assert await reopened.pending_sent_route("om_sent") == pending
                assert await reopened.recent_threads("oc_chat", time()) == ([] if pending else ["omt_thread"])

    asyncio.run(run())


def test_batch_parent_read_uses_original_deadline(monkeypatch, tmp_path):
    async def run():
        async with opened_inbox(tmp_path / "inbox.sqlite3") as inbox:
            await inbox.defer_sent_thread("om_sent", "", "om_parent")
            transport = CliTransport()
            transport.thread_inbox = inbox
            item = {"message_id": "om_sent", "thread_id": "omt_thread"}
            parent_started = asyncio.Event()
            parent_cancelled, release_cleanup, cleaned = asyncio.Event(), asyncio.Event(), asyncio.Event()
            loop = asyncio.get_running_loop()
            budget = .15

            async def command(argv, *, timeout):
                if argv == lark_cli.batch_message_command("om_sent"):
                    await asyncio.sleep(.05)
                    return {"data": {"items": [item]}}
                if argv == lark_cli.message_command("om_parent"):
                    assert 0 < timeout < budget
                    parent_started.set()
                    try:
                        await asyncio.Event().wait()
                    finally:
                        parent_cancelled.set()
                        await release_cleanup.wait()
                        cleaned.set()
                await asyncio.Event().wait()

            monkeypatch.setattr(lark_cli, "run_json", command)
            started = loop.time()
            try:
                async with asyncio.timeout(.5):
                    assert await transport.get_message("om_sent", timeout=budget) == [item]
                assert loop.time() - started <= budget + .05
                assert not cleaned.is_set()
            finally:
                release_cleanup.set()
            assert parent_started.is_set()
            async with asyncio.timeout(1):
                await parent_cancelled.wait()
                await cleaned.wait()
            assert await inbox.pending_sent_route("om_sent") == ("", "om_parent")

    asyncio.run(run())


@pytest.mark.parametrize("limiter", ["overall", "names"])
def test_channels_status_deadline_excludes_cli_cleanup(monkeypatch, limiter):
    async def run():
        from time import monotonic

        bot = SimpleNamespace(bot_name="Bot", app_id="app_test", bot_open_id="ou_bot", profile="test")
        monkeypatch.setattr(lark_settings.db_channel_configs, "get_config", AsyncMock(return_value={
            "channel_type": "lark", "config": {"allowed_open_ids": ["ou_allowed0001"]},
        }))
        monkeypatch.setattr(lark_settings.db_channel_configs, "rejected_senders", AsyncMock(return_value=[]))
        monkeypatch.setattr(lark_settings.lark_cli, "check", AsyncMock(return_value=(None, bot)))
        monkeypatch.setattr(lark_settings, "STATUS_BUDGET_SECONDS", lark_settings.STATUS_BUDGET_SECONDS)
        monkeypatch.setattr(lark_settings, "NAME_LOOKUP_SECONDS", lark_settings.NAME_LOOKUP_SECONDS if limiter == "names" else 30)
        cleanup = asyncio.Event()
        cleaned = asyncio.Event()

        async def names(*args):
            try:
                await asyncio.Event().wait()
            finally:
                await cleanup.wait()
                cleaned.set()

        monkeypatch.setattr(lark_settings.lark_cli, "names", names)
        bound = min(lark_settings.STATUS_BUDGET_SECONDS, lark_settings.NAME_LOOKUP_SECONDS)
        started = monotonic()
        try:
            async with asyncio.timeout(bound + .25):
                answer = await channel_discovery.run(None, SimpleNamespace(operation_id="channels.status"),
                                                     {"channel_type": "lark"}, None, {})
            elapsed = monotonic() - started
            print(f"{limiter} status elapsed={elapsed:.4f}s budget={bound}s")
            assert elapsed <= bound + .05
            assert answer["bot"]["name"] == "Bot"
            assert answer["names"] == {}
            assert not cleaned.is_set()
        finally:
            cleanup.set()
        async with asyncio.timeout(1):
            await cleaned.wait()

    asyncio.run(run())


@pytest.mark.parametrize("sent_id", ["om_sent", None], ids=["receipt-id", "no-receipt-id"])
def test_sent_thread_receipt_records_activity(monkeypatch, tmp_path, sent_id):
    async def run():
        async with opened_inbox(tmp_path / "inbox.sqlite3") as inbox:
            transport = CliTransport()
            transport.thread_inbox = inbox
            transport.on_thread_activity = AsyncMock()
            command = AsyncMock(return_value={"data": {"message_id": sent_id, "thread_id": "omt_thread"}})
            read = AsyncMock(return_value=[{
                "message_id": "om_sent", "chat_id": "oc_chat", "thread_id": "omt_thread",
            }])
            monkeypatch.setattr(lark_cli, "run_json", command)
            monkeypatch.setattr(transport, "get_message", read)
            assert await transport.send(chat_id="oc_chat", text="example", return_id=True) == sent_id
            command.assert_awaited_once()
            if sent_id is not None:
                read.assert_not_awaited()
            assert await inbox.recent_threads("oc_chat", time()) == ["omt_thread"]

    asyncio.run(run())
