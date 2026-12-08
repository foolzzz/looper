import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents.channels import lark_cli, lark_settings
from looper.agents.channels.base import transport_receipt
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
        elapsed = [r.elapsed_ms for r in caplog.records if r.name == lark_cli.__name__]
        assert len(calls) == len(elapsed) == 3
        assert all(value >= 0 for value in elapsed)
        if slow:
            assert elapsed[-1] >= 100

    asyncio.run(run())


@pytest.mark.parametrize("outcome", ["retry", "exhausted", "unexpected", "incomplete"])
@pytest.mark.parametrize("route", ["send", "reply"])
def test_sent_thread_lookup(monkeypatch, caplog, outcome, route):
    async def run():
        transport = CliTransport()
        transport.on_thread_activity = AsyncMock()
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
            transport.on_thread_activity.assert_awaited_once_with("oc_chat", "omt_thread")
            assert not warnings
            assert not transport._pending_sent_threads
        else:
            transport.on_thread_activity.assert_not_awaited()
            assert len(warnings) == 1
            assert transport._pending_sent_threads == {"om_sent": "oc_chat"}
            if outcome in ("exhausted", "incomplete"):
                monkeypatch.setattr(transport, "_read_message", AsyncMock(return_value=[item]))
                assert await transport.get_message("om_sent", timeout=1) == [item]
                transport.on_thread_activity.assert_awaited_once_with("oc_chat", "omt_thread")
                assert not transport._pending_sent_threads

    asyncio.run(run())
