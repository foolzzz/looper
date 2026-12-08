import asyncio
import json
import logging
from contextlib import asynccontextmanager
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents.channels import lark_cli, lark_settings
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
                if stage == "send":
                    with pytest.raises(asyncio.CancelledError):
                        await task
                    assert not accepted
                    assert await inbox.pending_sent_route("om_sent") is None
                else:
                    assert await task == "om_sent"
                    assert accepted[0] == "accepted"
                    assert await inbox.pending_sent_route("om_sent") == ("oc_chat", "")
        finally:
            await inbox.close()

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
        finally:
            await inbox.close()

        inbox = await LarkInbox.open(path)
        try:
            transport = CliTransport()
            transport.thread_inbox = inbox
            item = {"message_id": "om_sent", "thread_id": "omt_thread"}
            async def read(message_id, *, timeout):
                return [item] if message_id == "om_sent" else [{"message_id": message_id, "chat_id": "oc_chat"}]

            monkeypatch.setattr(transport, "_read_message", read)
            assert await transport.get_message("om_sent", timeout=1) == [item]
            assert await inbox.recent_threads("oc_chat", time()) == ["omt_thread"]
            assert await inbox.pending_sent_route("om_sent") is None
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
def test_sent_thread_fast_receipt_needs_no_read(monkeypatch, tmp_path, sent_id):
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
            read.assert_not_awaited()
            assert await inbox.recent_threads("oc_chat", time()) == ["omt_thread"]

    asyncio.run(run())
