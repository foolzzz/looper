"""An event line over the cap reaches the Manager by id; when it cannot, the sender is told once and the operator
gets a content-free record. In-memory transport at the adapter; the real CLI transport is covered in
test_lark_large_events.py."""

from __future__ import annotations

import asyncio
import importlib
import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest

from looper.agents.bus import MessageBus
from looper.agents.channels import lark_transport
from looper.agents.channels.allowlist import SenderAllowlist
from looper.agents.channels.chat_routing import RouteAction, RouteDecision
from looper.agents.channels.lark import LarkChannelAdapter
from looper.agents.channels.lark_cli import LarkCliError
from test_lark_transport import BOT_ID, BOT_MENTION, OPEN_ID, OTHER_ID, StubTransport, _event

SECRET = "the-pasted-secret-text"
REPLY = "这条消息太大，没有处理"


def marker(message_id: str = "om_big", chat_id: str = "oc_dm", chat_type: str = "p2p", sender_id: str = OPEN_ID,
           size: int = 300_000) -> dict[str, Any]:
    return {"type": lark_transport.OVERSIZED_EVENT, "message_id": message_id, "chat_id": chat_id,
            "chat_type": chat_type, "sender_id": sender_id, "size": size, "limit": 65_536}


def raw_item(message_id: str, text: str, *, sender: str = OPEN_ID, mentions: list[dict[str, Any]] | None = None,
             chat_id: str = "oc_dm") -> dict[str, Any]:
    return {"message_id": message_id, "msg_type": "text", "chat_id": chat_id,
            "sender": {"id": sender, "sender_type": "user"}, "mentions": mentions or [],
            "body": {"content": json.dumps({"text": text})}, "create_time": "1780000000000"}


class OversizedTransport(StubTransport):
    """Delivers the given events once, then holds the stream open; `get_message` is scripted."""

    def __init__(self, events: list[dict[str, Any]],
                 read: Callable[[str], list[dict[str, Any]]] | None = None) -> None:
        super().__init__()
        self.to_deliver = events
        self.read = read
        self.reads: list[str] = []
        self.consumer_started = asyncio.Event()
        self.delivered = asyncio.Event()

    async def events(self) -> AsyncIterator[dict[str, Any]]:
        self.consumer_started.set()
        for event in self.to_deliver:
            yield event
        self.delivered.set()
        await asyncio.Event().wait()

    async def get_message(self, message_id: str, *, timeout: float) -> list[dict[str, Any]]:
        self.reads.append(message_id)
        if self.read is None:
            raise LarkCliError("the message read failed")
        return self.read(message_id)

    async def _history_chat_type(self, chat_id: str) -> str:
        return "p2p"

    def sent(self) -> list[dict[str, Any]]:
        return [args for method, args in self.calls if method in {"send", "reply"}]


@pytest.fixture(autouse=True)
def isolate(monkeypatch: pytest.MonkeyPatch) -> None:
    importlib.import_module("looper.agents.tiers.manager")

    async def observe(*args: Any, **kwargs: Any) -> None:
        pass

    async def chats(self: LarkChannelAdapter) -> list[str]:
        return []

    monkeypatch.setattr("looper.agents.channels.lark.observe_chat", observe)
    monkeypatch.setattr(LarkChannelAdapter, "_catchup_chats", chats, raising=False)
    monkeypatch.setattr("looper.agents.channels.lark._OVERSIZED_FETCH_SECONDS", 1.0)


def adapter(root: Path, transport: OversizedTransport, **kwargs: Any) -> LarkChannelAdapter:
    return LarkChannelAdapter(
        runtime_root=root, transport=transport, allowlist=SenderAllowlist("channel-lark", frozenset({OPEN_ID})),
        bot_open_id=BOT_ID, manager_running=lambda _: True,
        resolve_chat=lambda *_: RouteDecision(RouteAction.ADMIT, "manager-helper", True), **kwargs)


async def run(tmp_path: Path, transport: OversizedTransport, **kwargs: Any) -> tuple[LarkChannelAdapter, MessageBus]:
    instance = adapter(tmp_path, transport, **kwargs)
    bus = MessageBus(runtime_root=tmp_path)
    await instance.start(bus)
    await asyncio.wait_for(transport.delivered.wait(), 5)
    # The last event's handling follows its delivery.
    await asyncio.sleep(0.5)
    return instance, bus


def dropped_windows(instance: LarkChannelAdapter) -> list[dict[str, Any]]:
    return [w for w in instance.healthcheck()["catchup"]["windows"] if w["state"] == "dropped"]


def too_large_windows(instance: LarkChannelAdapter) -> list[dict[str, Any]]:
    return [w for w in dropped_windows(instance) if w["reason"] == "too_large"]


def test_an_over_cap_message_is_fetched_and_delivered_like_any_other_and_dedups(tmp_path: Path) -> None:
    async def scenario() -> None:
        transport = OversizedTransport(
            [marker(), _event(message_id="om_big", content="short copy"), _event(message_id="om_next", content="next")],
            read=lambda mid: [raw_item(mid, SECRET + " " + "x" * 70_000)])
        instance, bus = await run(tmp_path, transport)
        try:
            texts = [m.payload["text"] for m in bus.journal.undelivered()]
            assert transport.reads == ["om_big"]
            assert len(texts) == 2 and texts[0].startswith(SECRET) and len(texts[0]) > 70_000 and texts[1] == "next"
            assert transport.sent() == [] and too_large_windows(instance) == []
        finally:
            await instance.stop()
            await bus.shutdown()

    asyncio.run(asyncio.wait_for(scenario(), 20))


def test_a_failed_fetch_retries_once_then_replies_once_and_records_without_content(tmp_path: Path) -> None:
    async def scenario() -> None:
        transport = OversizedTransport([marker(), marker(), _event(message_id="om_next", content="next")])
        instance, bus = await run(tmp_path, transport)
        try:
            assert transport.reads == ["om_big", "om_big"]  # one attempt plus one retry, the repeat not fetched again
            assert [(c["chat_id"], c["text"]) for c in transport.sent()] == [("oc_dm", "未能读取这条消息，没有处理")]
            (window,) = dropped_windows(instance)
            assert window["chat_id"] == "oc_dm" and window["state"] == "dropped"
            assert window["reason"] == "retry_exhausted"
            assert window["note"] == "message_id=om_big size=300000 cause=fetch_error"
            assert too_large_windows(instance) == []
            assert SECRET not in json.dumps(instance.healthcheck())
            assert [m.payload["text"] for m in bus.journal.undelivered()] == ["next"]  # the stream went on
        finally:
            await instance.stop()
            await bus.shutdown()

    asyncio.run(asyncio.wait_for(scenario(), 20))


def test_a_fetched_message_still_over_the_cap_is_answered_and_recorded(tmp_path: Path) -> None:
    async def scenario() -> None:
        transport = OversizedTransport([marker()], read=lambda mid: [raw_item(mid, SECRET + "x" * 70_000)])
        instance, bus = await run(tmp_path, transport, max_event_bytes=65_536)
        try:
            assert transport.reads == ["om_big"]
            assert [c["text"] for c in transport.sent()] == [REPLY]
            assert len(too_large_windows(instance)) == 1 and bus.journal.undelivered() == []
            assert SECRET not in json.dumps(instance.healthcheck())  # the fetched text is never recorded
        finally:
            await instance.stop()
            await bus.shutdown()

    asyncio.run(asyncio.wait_for(scenario(), 20))


def test_an_unknown_chat_is_recorded_without_a_reply(tmp_path: Path) -> None:
    async def scenario() -> None:
        transport = OversizedTransport([marker(chat_id="", chat_type="")])
        instance, bus = await run(tmp_path, transport)
        try:
            assert transport.sent() == []
            (window,) = dropped_windows(instance)
            assert window["reason"] == "retry_exhausted" and too_large_windows(instance) == []
        finally:
            await instance.stop()
            await bus.shutdown()

    asyncio.run(asyncio.wait_for(scenario(), 20))


def test_an_unknown_id_is_not_fetched_and_the_stream_continues(tmp_path: Path) -> None:
    async def scenario() -> None:
        transport = OversizedTransport([marker(message_id=""), _event(message_id="om_next", content="next")])
        instance, bus = await run(tmp_path, transport)
        try:
            assert transport.reads == []
            (window,) = dropped_windows(instance)
            assert window["reason"] == "fetch_failed" and too_large_windows(instance) == []
            assert window["note"] == "message_id=unknown size=300000 cause=missing_message_id"
            assert [m.payload["text"] for m in bus.journal.undelivered()] == ["next"]
        finally:
            await instance.stop()
            await bus.shutdown()

    asyncio.run(asyncio.wait_for(scenario(), 20))


def test_a_sender_off_the_allowlist_gets_no_reply(tmp_path: Path) -> None:
    async def scenario() -> None:
        transport = OversizedTransport([marker(sender_id=OTHER_ID)])
        instance, bus = await run(tmp_path, transport)
        try:
            assert transport.sent() == []
            (window,) = dropped_windows(instance)
            assert window["reason"] == "retry_exhausted" and too_large_windows(instance) == []
        finally:
            await instance.stop()
            await bus.shutdown()

    asyncio.run(asyncio.wait_for(scenario(), 20))


def test_an_unaddressed_group_message_gets_no_reply_and_an_addressed_one_does(tmp_path: Path) -> None:
    async def scenario() -> None:
        items = {"om_quiet": raw_item("om_quiet", "x" * 70_000, chat_id="oc_group"),
                 "om_asked": raw_item("om_asked", "x" * 70_000, chat_id="oc_group", mentions=[BOT_MENTION])}
        transport = OversizedTransport(
            [marker("om_quiet", "oc_group", "group"), marker("om_asked", "oc_group", "group")],
            read=lambda mid: [items[mid]])
        instance, bus = await run(tmp_path, transport, max_event_bytes=65_536)
        try:
            assert [c["message_id"] for c in transport.sent()] == ["om_asked"]  # a group answer is a reply to it
            assert len(too_large_windows(instance)) == 2
        finally:
            await instance.stop()
            await bus.shutdown()

    asyncio.run(asyncio.wait_for(scenario(), 20))
