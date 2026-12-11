"""Durable LarkInbox persistence and startup/reconnect catch-up for lark_bot channels."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from lark_platform_fake import FakeLarkPlatform
from looper.agents.bus import MessageBus
from looper.agents.channels import lark_bot
from looper.agents.channels.allowlist import SenderAllowlist
from looper.agents.channels.chat_routing import RouteAction, RouteDecision
from looper.agents.channels.lark import LarkChannelAdapter
from looper.agents.channels.lark_inbox import LarkInbox
from looper.agents.message import MessageType

OPEN_ID = "ou_owner123"
BOT_ID = "ou_bot123"


def _make_bot_adapter(tmp_path: Path, platform: FakeLarkPlatform, **kwargs: Any) -> LarkChannelAdapter:
    return lark_bot.make_adapter(
        {"app_id": platform.app_id, "domain": "feishu"},
        "test-secret",
        runtime_root=tmp_path,
        allowlist=SenderAllowlist("channel-lark_bot", frozenset({OPEN_ID})),
        on_rejected=None,
        bot_open_id=BOT_ID,
        base_url=platform.base_url,
        **kwargs,
    )


def test_lark_bot_persists_accepted_events_before_ack_and_replays_pending_on_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def noop_observe(*args: Any, **kwargs: Any) -> None:
        pass

    async def no_chats(self: LarkChannelAdapter) -> list[str]:
        return []

    monkeypatch.setattr("looper.agents.channels.lark.observe_chat", noop_observe)
    monkeypatch.setattr(LarkChannelAdapter, "_catchup_chats", no_chats, raising=False)

    async def main() -> None:
        async with FakeLarkPlatform() as platform:
            # First run: accept event and persist to SQLite LarkInbox before 200 ACK,
            # but simulate crash before _handle_lark_event finishes.
            inbox_path = tmp_path / ".local" / "lark" / "channel-lark_bot" / "inbox.sqlite3"
            adapter1 = _make_bot_adapter(tmp_path, platform)
            bus1 = MessageBus(runtime_root=tmp_path)
            entered = asyncio.Event()
            block = asyncio.Event()

            async def stalled_handle(event: dict[str, Any]) -> str:
                entered.set()
                await block.wait()
                return "handled"

            monkeypatch.setattr(adapter1, "_handle_lark_event", stalled_handle)
            try:
                await adapter1.start(bus1)
                await asyncio.wait_for(adapter1._transport.consumer_started.wait(), 3)
                await platform.push_message(
                    text="do not lose me",
                    sender=OPEN_ID,
                    chat_id="oc_dm",
                    chat_type="p2p",
                    message_id="om_crash_before_finish",
                    event_id="evt_crash_1",
                )
                await platform.wait_acks(1)
                assert platform.acks[-1][1] == {"code": 200}
                await asyncio.wait_for(entered.wait(), 2)
                assert adapter1._inbox is not None
                pending = await adapter1._inbox.pending_events()
                assert [item["message_id"] for item in pending] == ["om_crash_before_finish"]
                assert not await adapter1._inbox.processed("om_crash_before_finish")
            finally:
                block.set()
                await adapter1.stop()
                await bus1.shutdown()

            # Verify the pending event survived stop/restart in SQLite.
            check_inbox = await LarkInbox.open(inbox_path)
            try:
                assert [item["message_id"] for item in await check_inbox.pending_events()] == [
                    "om_crash_before_finish"
                ]
            finally:
                await check_inbox.close()

            # Second run: startup catch-up replays pending_events and delivers the message once.
            adapter2 = _make_bot_adapter(tmp_path, platform)
            bus2 = MessageBus(runtime_root=tmp_path)
            delivered = asyncio.Event()
            bus2.subscribe_topic(MessageType.USER_MESSAGE, lambda _: delivered.set())
            try:
                await adapter2.start(bus2)
                await asyncio.wait_for(delivered.wait(), 3)
                assert adapter2._catchup_task is not None
                await asyncio.wait_for(adapter2._catchup_task, 3)
                msgs = bus2.journal.undelivered()
                assert [m.payload["text"] for m in msgs] == ["do not lose me"]
                assert adapter2._inbox is not None
                assert await adapter2._inbox.pending_events() == []
                assert await adapter2._inbox.processed("om_crash_before_finish")
            finally:
                await adapter2.stop()
                await bus2.shutdown()

    asyncio.run(asyncio.wait_for(main(), 15))


def test_lark_bot_startup_and_reconnect_catchup_recovers_missed_messages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def noop_observe(*args: Any, **kwargs: Any) -> None:
        pass

    async def catchup_chats(self: LarkChannelAdapter) -> list[str]:
        return ["oc_dm"]

    monkeypatch.setattr("looper.agents.channels.lark.observe_chat", noop_observe)
    monkeypatch.setattr(LarkChannelAdapter, "_catchup_chats", catchup_chats, raising=False)
    monkeypatch.setattr(LarkChannelAdapter, "_bound_chats", catchup_chats, raising=False)
    monkeypatch.setattr(LarkChannelAdapter, "_RESTART_SECONDS", 0.05)

    async def main() -> None:
        now = time.time()
        inbox_path = tmp_path / ".local" / "lark" / "channel-lark_bot" / "inbox.sqlite3"
        inbox = await LarkInbox.open(inbox_path)
        try:
            await inbox.checkpoint(now - 60)
        finally:
            await inbox.close()

        history_items: list[dict[str, Any]] = [
            {
                "message_id": "om_missed_on_restart",
                "msg_type": "text",
                "create_time": str(int((now - 20) * 1000)),
                "sender": {"id": OPEN_ID, "sender_type": "user"},
                "body": {"content": json.dumps({"text": "missed during restart"})},
            }
        ]

        async with FakeLarkPlatform() as platform:
            adapter = _make_bot_adapter(
                tmp_path,
                platform,
                manager_running=lambda _: True,
                resolve_chat=lambda *_: RouteDecision(RouteAction.ADMIT, "manager", True),
            )
            inner = adapter._transport.inner

            # Wire BotTransport HTTP history calls to serve our fake history_items while
            # keeping the real WebSocket stream against FakeLarkPlatform.
            original_call = inner._api.call

            async def fake_api_call(method: str, path: str, *, params: Any = None, body: Any = None) -> dict[str, Any]:
                if method == "GET" and path == "/open-apis/im/v1/chats/oc_dm":
                    return {"code": 0, "data": {"chat_mode": "p2p"}}
                if method == "GET" and path == "/open-apis/im/v1/messages":
                    return {"code": 0, "data": {"items": list(history_items), "has_more": False}}
                return await original_call(method, path, params=params, body=body)

            monkeypatch.setattr(inner._api, "call", fake_api_call)

            bus = MessageBus(runtime_root=tmp_path)
            got_reconnect = asyncio.Event()
            bus.subscribe_topic(
                MessageType.USER_MESSAGE,
                lambda env: got_reconnect.set()
                if env.payload["channel_context"]["message_id"] == "om_missed_on_reconnect"
                else None,
            )
            try:
                await adapter.start(bus)
                await asyncio.wait_for(adapter._transport.consumer_started.wait(), 3)
                assert adapter._catchup_task is not None
                await asyncio.wait_for(adapter._catchup_task, 3)

                # Startup catch-up recovered the restart-window message.
                assert [m.payload["text"] for m in bus.journal.undelivered()] == ["missed during restart"]

                # Simulate a WebSocket disconnect window where a message arrived while offline.
                history_items.append({
                    "message_id": "om_missed_on_reconnect",
                    "msg_type": "text",
                    "create_time": str(int(time.time() * 1000)),
                    "sender": {"id": OPEN_ID, "sender_type": "user"},
                    "body": {"content": json.dumps({"text": "missed during reconnect"})},
                })
                for client in list(platform.clients):
                    await client.close(code=1011)

                await platform.wait_connections(2)
                await asyncio.wait_for(got_reconnect.wait(), 5)
                texts = [m.payload["text"] for m in bus.journal.undelivered()]
                assert texts == ["missed during restart", "missed during reconnect"]
            finally:
                await adapter.stop()
                await bus.shutdown()

    asyncio.run(asyncio.wait_for(main(), 15))


def test_bot_transport_history_and_delete_endpoints() -> None:
    async def main() -> None:
        calls: list[tuple[str, str, dict[str, str]]] = []

        def respond(request: httpx.Request) -> httpx.Response:
            if "auth/" in request.url.path:
                return httpx.Response(200, json={"code": 0, "tenant_access_token": "tok", "expire": 7200})
            calls.append((request.method, request.url.path, dict(request.url.params)))
            if request.method == "DELETE":
                return httpx.Response(200, json={"code": 0, "data": {}})
            if request.url.path.endswith("/chats/oc_group"):
                return httpx.Response(200, json={"code": 0, "data": {"chat_mode": "group"}})
            if request.url.path.endswith("/messages"):
                return httpx.Response(200, json={
                    "code": 0,
                    "data": {
                        "items": [{
                            "message_id": "om_1",
                            "msg_type": "text",
                            "create_time": "1700000000000",
                            "sender": {"id": OPEN_ID, "sender_type": "user"},
                            "body": {"content": '{"text":"hi"}'},
                            "thread_id": "omt_1",
                        }],
                        "has_more": False,
                    },
                })
            return httpx.Response(404, json={"code": 404, "msg": "not found"})

        transport = lark_bot.BotTransport("cli_app", "secret")
        await transport._api._http.aclose()
        transport._api._http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        try:
            page = await transport.list_messages("oc_group", start=100.0, end=200.2)
            assert page["chat_type"] == "group"
            assert [m["message_id"] for m in page["messages"]] == ["om_1"]
            assert page["messages"][0]["content"] == "hi"

            roots = await transport.list_threads("oc_group")
            assert [r["thread_id"] for r in roots["roots"]] == ["omt_1"]

            await transport.delete("om_1")
            assert ("DELETE", "/open-apis/im/v1/messages/om_1", {}) in calls
        finally:
            await transport.aclose()

    asyncio.run(main())
