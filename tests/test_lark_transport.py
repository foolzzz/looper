"""The shared Lark adapter through an in-memory transport; no platform or CLI calls."""

from __future__ import annotations

import asyncio
import json
import shutil
from datetime import datetime
from collections.abc import AsyncIterator, Iterable
from pathlib import Path
from typing import Any

import pytest

from looper.agents.bus import MessageBus
from looper.agents.channels.allowlist import SenderAllowlist
from looper.agents.channels.lark import LarkChannelAdapter
from looper.agents.channels.lark_cli import LarkCliError
from looper.agents.channels.lark_transport import CliTransport
from looper.agents.message import MANAGER_ADDRESS, MessageEnvelope, MessageType, channel_address
from looper.agents.task_notice import NotifyTarget, TargetKind
from tests.time_scale_support import time_scale

OPEN_ID = "ou_abcdefgh12"
OTHER_ID = "ou_otheruser12"
BOT_ID = "ou_helperbot12"
BOT_MENTION = {"id": BOT_ID, "key": "@_user_1", "name": "HelperBot"}
USER = NotifyTarget(TargetKind.USER, OPEN_ID)
GROUP = NotifyTarget(TargetKind.CHAT, "oc_team", mention=OPEN_ID)


class StubTransport:
    """Record sends and hold an event stream open until the adapter stops it."""

    def __init__(self, *, available: bool = True, stream_failure: bool = False) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.can_run = available
        self.stream_failure = stream_failure
        self.stream_count = 0
        self.third_stream = asyncio.Event()
        self.stream_closed = asyncio.Event()
        self.closed = False
        self.error: LarkCliError | None = None
        self.message_id: str | None = "om_sent"

    async def _call(self, method: str, **kwargs: Any) -> str | None:
        self.calls.append((method, {key: value for key, value in kwargs.items() if value is not None}))
        if self.error:
            raise self.error
        return self.message_id

    async def send(self, *, chat_id: str | None = None, user_id: str | None = None,
                   text: str | None = None, markdown: str | None = None,
                   idempotency_key: str | None = None, return_id: bool = False) -> str | None:
        return await self._call("send", chat_id=chat_id, user_id=user_id, text=text, markdown=markdown,
                                idempotency_key=idempotency_key, **({"return_id": True} if return_id else {}))

    async def reply(self, message_id: str, *, text: str | None = None, markdown: str | None = None,
                    idempotency_key: str | None = None, return_id: bool = False) -> str | None:
        return await self._call("reply", message_id=message_id, text=text, markdown=markdown,
                                idempotency_key=idempotency_key, **({"return_id": True} if return_id else {}))

    async def edit(self, message_id: str, *, text: str | None = None, markdown: str | None = None) -> None:
        await self._call("edit", message_id=message_id, text=text, markdown=markdown)

    async def react(self, message_id: str) -> None:
        await self._call("react", message_id=message_id)

    async def events(self) -> AsyncIterator[dict[str, Any]]:
        self.stream_count += 1
        if self.stream_count < 3:
            if self.stream_failure:
                raise ConnectionError("the connection broke")
            return
        self.third_stream.set()
        try:
            await asyncio.Event().wait()
            yield {}
        finally:
            self.stream_closed.set()

    async def names(self, open_ids: Iterable[str]) -> dict[str, str]:
        await self._call("names", open_ids=list(open_ids))
        return {OPEN_ID: "Ada Lovelace"}

    def available(self) -> bool:
        return self.can_run

    async def aclose(self) -> None:
        self.closed = True


def _adapter(tmp_path: Path, transport: StubTransport, **kwargs: Any) -> LarkChannelAdapter:
    return LarkChannelAdapter(runtime_root=tmp_path, channel_type="lark_bot", transport=transport,
                              allowlist=SenderAllowlist("channel-lark_bot", frozenset({OPEN_ID})),
                              bot_open_id=BOT_ID, **kwargs)


def _event(**fields: Any) -> dict[str, Any]:
    return {"type": "im.message.receive_v1", "chat_id": "oc_dm", "chat_type": "p2p", "message_id": "om_in",
            "message_type": "text", "sender_type": "user", "sender_id": OPEN_ID, "content": "hello", **fields}


def _envelope(correlation_id: str, message_type: MessageType = MessageType.AGENT_REPLY,
              **payload: Any) -> MessageEnvelope:
    return MessageEnvelope.create(source=MANAGER_ADDRESS, target=channel_address("lark_bot"), message_type=message_type,
                                  correlation_id=correlation_id, payload=payload)


def test_ingress_attributes_download_and_lock_wait_to_the_right_message(tmp_path, monkeypatch, caplog):
    from looper.agents import chat_settings

    monkeypatch.setattr(chat_settings, "_metrics_enabled", True)
    clock = [100.0]
    monkeypatch.setattr("looper.agents.channels.lark.monotonic", lambda: clock[0])
    caplog.set_level("INFO", logger="looper.agents.channels.lark")

    async def main():
        downloading, release = asyncio.Event(), asyncio.Event()
        transport = StubTransport()

        async def download(message_id, ref, part, *, max_bytes):
            downloading.set()
            await release.wait()
            part.write_bytes(b"\x89PNG\r\n\x1a\n")

        async def names(ids):
            clock[0] += 0.5
            return {OPEN_ID: "Synthetic Sender"}

        transport.download, transport.names = download, names
        adapter = _adapter(tmp_path, transport)
        bus = MessageBus(runtime_root=tmp_path)
        adapter._bus = bus
        first = asyncio.create_task(adapter._handle_lark_event(_event(
            message_id="om_first", chat_type="group", mentions=[BOT_MENTION],
            message_type="image", content="[Image: img_synthetic]")))
        second = None
        try:
            await asyncio.wait_for(downloading.wait(), 2)
            # Same-chat message waits behind the in-flight attachment download to preserve FIFO order.
            clock[0] = 101.0
            second = asyncio.create_task(adapter._handle_lark_event(_event(
                message_id="om_second", chat_type="group", mentions=[BOT_MENTION])))
            await asyncio.sleep(0)
            assert not second.done()
            clock[0] = 103.0
            release.set()
            assert await asyncio.gather(first, second) == ["handled", "handled"]
            messages = bus.journal.undelivered()
            assert [m.payload["channel_context"]["message_id"] for m in messages] == ["om_first", "om_second"]
            one, two = [m.metadata["lark_ingress"] for m in messages]
            assert one["attachment_download_ms"] == 3000
            assert two["attachment_download_ms"] == 0
            assert one["lock_wait_ms"] == 0
            assert two["lock_wait_ms"] == 2500
            assert one["sender_name_lookup_ms"] == two["sender_name_lookup_ms"] == 500
            for metrics in (one, two):
                assert "platform_sent_at" not in metrics
                assert "platform_to_stdout_ms" not in metrics
                assert "stdout_read_at" not in metrics
                assert datetime.fromisoformat(metrics["lock_acquired_at"]).tzinfo is not None
                assert datetime.fromisoformat(metrics["route_decided_at"]).tzinfo is not None
            lines = [r.message for r in caplog.records if r.message.startswith("lark_ingress ")]
            assert len(lines) == 2
            for line, message in zip(lines, messages):
                record = json.loads(line.removeprefix("lark_ingress "))
                assert record == {"channel_id": adapter.channel_id,
                                  "message_id": message.payload["channel_context"]["message_id"],
                                  **message.metadata["lark_ingress"]}
                assert "hello" not in line and "Synthetic Sender" not in line
        finally:
            release.set()
            await asyncio.gather(first, *([second] if second else []), return_exceptions=True)
            await adapter.stop()
            await bus.shutdown()

    asyncio.run(main())


def test_same_chat_text_waits_behind_slow_image_download_in_fifo_order(tmp_path: Path) -> None:
    async def main() -> None:
        timeout = 2 * time_scale()
        downloading, release = asyncio.Event(), asyncio.Event()
        probe_published = asyncio.Event()
        incoming: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        transport = StubTransport()

        async def download(message_id: str, ref: Any, part: Path, *, max_bytes: int) -> None:
            downloading.set()
            await release.wait()
            part.write_bytes(b"\x89PNG\r\n\x1a\n")

        async def events() -> AsyncIterator[dict[str, Any]]:
            while (item := await incoming.get()) is not None:
                yield item

        transport.download = download
        transport.events = events  # type: ignore[method-assign]
        adapter = _adapter(tmp_path, transport)
        bus = MessageBus(runtime_root=tmp_path)
        adapter._bus = bus
        adapter._running = True
        published: list[str] = []

        def on_msg(env: MessageEnvelope) -> None:
            mid = env.payload["channel_context"]["message_id"]
            published.append(mid)
            if mid == "om_probe":
                probe_published.set()

        bus.subscribe_topic(MessageType.USER_MESSAGE, on_msg)
        consumer = asyncio.create_task(adapter._run_event_consumer())
        try:
            await incoming.put(_event(
                chat_id="oc_a", message_id="om_slow_img", message_type="image", content="[Image: img_slow]",
            ))
            await asyncio.wait_for(downloading.wait(), timeout)
            # Follow-up text in the same chat must not overtake the in-flight image.
            await incoming.put(_event(chat_id="oc_a", message_id="om_followup", content="what is this error?"))
            # A probe in another chat proves the consumer already pulled and queued om_followup.
            await incoming.put(_event(chat_id="oc_probe", message_id="om_probe", content="probe"))
            await asyncio.wait_for(probe_published.wait(), timeout)
            assert published == ["om_probe"]
            release.set()
            await incoming.put(None)
            await asyncio.wait_for(consumer, timeout)
            ids = [m.payload["channel_context"]["message_id"] for m in bus.journal.undelivered()]
            assert ids == ["om_probe", "om_slow_img", "om_followup"]
        finally:
            release.set()
            await incoming.put(None)
            consumer.cancel()
            await asyncio.gather(consumer, return_exceptions=True)
            await adapter.stop()
            await bus.shutdown()

    asyncio.run(main())


def test_same_chat_images_publish_in_arrival_order_even_with_reversed_download_times(tmp_path: Path) -> None:
    async def main() -> None:
        timeout = 2 * time_scale()
        first_started, release_first = asyncio.Event(), asyncio.Event()
        second_downloaded, probe_published = asyncio.Event(), asyncio.Event()
        incoming: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        transport = StubTransport()

        async def download(message_id: str, ref: Any, part: Path, *, max_bytes: int) -> None:
            if message_id == "om_img_1":
                first_started.set()
                await release_first.wait()
            part.write_bytes(b"\x89PNG\r\n\x1a\n")
            if message_id == "om_img_2":
                second_downloaded.set()

        async def events() -> AsyncIterator[dict[str, Any]]:
            while (item := await incoming.get()) is not None:
                yield item

        transport.download = download
        transport.events = events  # type: ignore[method-assign]
        adapter = _adapter(tmp_path, transport)
        bus = MessageBus(runtime_root=tmp_path)
        adapter._bus = bus
        adapter._running = True
        bus.subscribe_topic(
            MessageType.USER_MESSAGE,
            lambda env: probe_published.set() if env.payload["channel_context"]["message_id"] == "om_probe" else None,
        )
        consumer = asyncio.create_task(adapter._run_event_consumer())
        try:
            await incoming.put(_event(
                chat_id="oc_a", message_id="om_img_1", message_type="image", content="[Image: img_1]",
            ))
            await asyncio.wait_for(first_started.wait(), timeout)
            await incoming.put(_event(
                chat_id="oc_a", message_id="om_img_2", message_type="image", content="[Image: img_2]",
            ))
            # Second image prefetches concurrently while first is still blocked, but does not publish first.
            await asyncio.wait_for(second_downloaded.wait(), timeout)
            await incoming.put(_event(chat_id="oc_probe", message_id="om_probe", content="probe"))
            await asyncio.wait_for(probe_published.wait(), timeout)
            assert [m.payload["channel_context"]["message_id"] for m in bus.journal.undelivered()] == ["om_probe"]
            release_first.set()
            await incoming.put(None)
            await asyncio.wait_for(consumer, timeout)
            ids = [m.payload["channel_context"]["message_id"] for m in bus.journal.undelivered()]
            assert ids == ["om_probe", "om_img_1", "om_img_2"]
        finally:
            release_first.set()
            await incoming.put(None)
            consumer.cancel()
            await asyncio.gather(consumer, return_exceptions=True)
            await adapter.stop()
            await bus.shutdown()

    asyncio.run(main())


def test_other_chat_text_is_not_blocked_by_slow_image_download(tmp_path: Path) -> None:
    async def main() -> None:
        timeout = 2 * time_scale()
        downloading, release = asyncio.Event(), asyncio.Event()
        incoming: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        transport = StubTransport()

        async def download(message_id: str, ref: Any, part: Path, *, max_bytes: int) -> None:
            downloading.set()
            await release.wait()
            part.write_bytes(b"\x89PNG\r\n\x1a\n")

        async def events() -> AsyncIterator[dict[str, Any]]:
            while (item := await incoming.get()) is not None:
                yield item

        transport.download = download
        transport.events = events  # type: ignore[method-assign]
        adapter = _adapter(tmp_path, transport)
        bus = MessageBus(runtime_root=tmp_path)
        adapter._bus = bus
        adapter._running = True
        published_b = asyncio.Event()
        bus.subscribe_topic(
            MessageType.USER_MESSAGE,
            lambda env: published_b.set() if env.payload["channel_context"]["message_id"] == "om_chat_b" else None,
        )
        consumer = asyncio.create_task(adapter._run_event_consumer())
        try:
            await incoming.put(_event(
                chat_id="oc_a", message_id="om_slow_img", message_type="image", content="[Image: img_slow]",
            ))
            await asyncio.wait_for(downloading.wait(), timeout)
            # A different chat's text message publishes immediately without waiting for chat A's download.
            await incoming.put(_event(chat_id="oc_b", message_id="om_chat_b", content="hello from chat B"))
            await asyncio.wait_for(published_b.wait(), timeout)
            assert not release.is_set()
            release.set()
            await incoming.put(None)
            await asyncio.wait_for(consumer, timeout)
            ids = [m.payload["channel_context"]["message_id"] for m in bus.journal.undelivered()]
            assert ids == ["om_chat_b", "om_slow_img"]
        finally:
            release.set()
            await incoming.put(None)
            consumer.cancel()
            await asyncio.gather(consumer, return_exceptions=True)
            await adapter.stop()
            await bus.shutdown()

    asyncio.run(main())


def test_stop_command_overtakes_slow_image_download_in_same_chat(tmp_path: Path) -> None:
    from looper.agents.channels.lark_inbox import LarkInbox

    async def main() -> None:
        timeout = 2 * time_scale()
        downloading, release = asyncio.Event(), asyncio.Event()
        probe_published = asyncio.Event()
        incoming: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        transport = StubTransport()

        async def download(message_id: str, ref: Any, part: Path, *, max_bytes: int) -> None:
            downloading.set()
            await release.wait()
            part.write_bytes(b"\x89PNG\r\n\x1a\n")

        async def events() -> AsyncIterator[dict[str, Any]]:
            while (item := await incoming.get()) is not None:
                yield item

        transport.download = download
        transport.events = events  # type: ignore[method-assign]
        adapter = _adapter(tmp_path, transport)
        adapter._inbox = await LarkInbox.open(tmp_path / "inbox.sqlite3")
        bus = MessageBus(runtime_root=tmp_path)
        adapter._bus = bus
        adapter._running = True
        stop_published = asyncio.Event()

        def on_msg(env: MessageEnvelope) -> None:
            mid = env.payload["channel_context"]["message_id"]
            if mid == "om_stop":
                stop_published.set()
            elif mid == "om_probe":
                probe_published.set()

        bus.subscribe_topic(MessageType.USER_MESSAGE, on_msg)
        consumer = asyncio.create_task(adapter._run_event_consumer())
        try:
            img_event = _event(
                chat_id="oc_a", message_id="om_slow_img", message_type="image", content="[Image: img_slow]",
            )
            followup_event = _event(chat_id="oc_a", message_id="om_pre_stop_text", content="apply this")
            await adapter._inbox.accept(img_event)
            await adapter._inbox.accept(followup_event)
            await incoming.put(img_event)
            await asyncio.wait_for(downloading.wait(), timeout)
            await incoming.put(followup_event)
            await incoming.put(_event(chat_id="oc_probe", message_id="om_probe", content="probe"))
            await asyncio.wait_for(probe_published.wait(), timeout)
            # /stop in the same chat bypasses and invalidates earlier unpublished queued messages.
            await incoming.put(_event(chat_id="oc_a", message_id="om_stop", content="/stop"))
            await asyncio.wait_for(stop_published.wait(), timeout)
            assert not release.is_set()
            # A new message sent after /stop still publishes normally.
            await incoming.put(_event(chat_id="oc_a", message_id="om_after_stop", content="fresh turn"))
            release.set()
            await incoming.put(None)
            await asyncio.wait_for(consumer, timeout)
            ids = [m.payload["channel_context"]["message_id"] for m in bus.journal.undelivered()]
            assert ids == ["om_probe", "om_stop", "om_after_stop"]
            assert await adapter._inbox.processed("om_slow_img")
            assert await adapter._inbox.processed("om_pre_stop_text")
            assert await adapter._inbox.pending_events() == []
        finally:
            release.set()
            await incoming.put(None)
            consumer.cancel()
            await asyncio.gather(consumer, return_exceptions=True)
            await adapter.stop()
            await bus.shutdown()

    asyncio.run(main())


@pytest.mark.parametrize("route", ["admitted", "silent", "off"])
def test_unsupported_group_messages_follow_routing_before_replying(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str,
) -> None:
    from looper.agents.channels.chat_routing import RouteAction, RouteDecision
    from looper.agents.tiers.manager import TURNED_OFF_REPLY

    async def main() -> None:
        observed: list[bool] = []

        async def observe(*args: Any, suppressed: bool) -> None:
            observed.append(suppressed)

        monkeypatch.setattr("looper.agents.channels.lark.observe_chat", observe)
        transport = StubTransport()
        adapter = _adapter(tmp_path, transport, resolve_chat=lambda *_: RouteDecision(
            RouteAction.SILENT if route == "silent" else RouteAction.ADMIT, "manager-helper", True),
            manager_running=lambda _: route != "off")
        bus = MessageBus(runtime_root=tmp_path)
        adapter._bus = bus
        try:
            await adapter._handle_lark_event(_event(chat_type="group", chat_id="oc_team", content="",
                                                   message_type="share_chat", mentions=[BOT_MENTION]))
            assert observed == [route == "silent"]
            assert bus.journal.undelivered() == []
            expected = (TURNED_OFF_REPLY if route == "off" else
                        "暂不支持这类飞书消息（share_chat），请发文字、富文本、图片或文件。")
            assert transport.calls == ([] if route == "silent" else [
                ("reply", {"message_id": "om_in", "text": expected})])
        finally:
            await adapter.stop()
            await bus.shutdown()

    asyncio.run(main())


def test_an_unsupported_reply_failure_does_not_stop_the_next_event(tmp_path: Path) -> None:
    async def main() -> None:
        transport = StubTransport()
        adapter = _adapter(tmp_path, transport)
        bus = MessageBus(runtime_root=tmp_path)
        adapter._bus = bus
        try:
            transport.error = LarkCliError("reply failed")
            await adapter._handle_lark_event(_event(chat_type="group", chat_id="oc_team",
                                                   message_type="share_chat", mentions=[BOT_MENTION]))
            assert transport.calls == [("reply", {"message_id": "om_in", "text":
                                                   "暂不支持这类飞书消息（share_chat），请发文字、富文本、图片或文件。"})]
            transport.error = None
            await adapter._handle_lark_event(_event(message_id="om_next"))
            (message,) = bus.journal.undelivered()
            assert message.payload["text"] == "hello"
            await asyncio.gather(*adapter._reactions._pending)
            assert transport.calls[-1] == ("react", {"message_id": "om_next"})
        finally:
            await adapter.stop()
            await bus.shutdown()

    asyncio.run(main())


@pytest.mark.parametrize(("content", "reply_to", "delivered"), [
    ("@@HelperBot ", None, False), ("@@HelperBot ", "om_parent", True), (" ", "om_parent", False),
    ("[Rich text message]", None, True),
])
def test_posts_keep_the_empty_message_and_reply_rules(
    tmp_path: Path, content: str, reply_to: str | None, delivered: bool,
) -> None:
    async def main() -> None:
        transport = StubTransport()
        adapter = _adapter(tmp_path, transport)
        bus = MessageBus(runtime_root=tmp_path)
        adapter._bus = bus
        try:
            await adapter._handle_lark_event(_event(message_type="post", chat_type="group",
                                                   content=content, mentions=[BOT_MENTION], reply_to=reply_to))
            assert bool(bus.journal.undelivered()) is delivered
        finally:
            await adapter.stop()
            await bus.shutdown()

    asyncio.run(main())


@pytest.mark.parametrize("printed", ["", "sent, without JSON"])
@pytest.mark.parametrize("reply", [False, True])
def test_cli_ordinary_messages_ignore_successful_stdout(
    lark_cli_stand_in: Path, printed: str, reply: bool,
) -> None:
    executable = Path(f"{shutil.which('lark-cli')}.py")
    executable.write_text(executable.read_text().replace("print(json.dumps(value))", f"print({printed!r}, end='')"))

    async def main() -> None:
        transport = CliTransport()
        if reply:
            assert await transport.reply("om_parent", text="hello") is None
        else:
            assert await transport.send(chat_id="oc_dm", text="hello") is None

    asyncio.run(main())
    assert len(lark_cli_stand_in.read_text().splitlines()) == 1


@pytest.mark.parametrize("reply", [False, True])
def test_cli_posts_and_status_require_json_even_when_stdout_is_empty(
    tmp_path: Path, lark_cli_stand_in: Path, reply: bool,
) -> None:
    executable = Path(f"{shutil.which('lark-cli')}.py")
    executable.write_text(executable.read_text().replace("print(json.dumps(value))", "print('', end='')"))

    async def main() -> None:
        adapter = LarkChannelAdapter(runtime_root=tmp_path,
                                     allowlist=SenderAllowlist("channel-lark", frozenset({OPEN_ID})))
        adapter._correlation_chat["c1"] = "oc_dm"
        if reply:
            adapter._group_message["c1"] = "om_parent"
        try:
            receipt = await adapter.post(USER, "question", reply_to="om_parent" if reply else None)
            assert not receipt.success
            assert "not JSON" in (receipt.error or "")
            with pytest.raises(LarkCliError, match="not JSON"):
                await adapter._send_status("c1", "thinking")
        finally:
            await adapter.stop()

    asyncio.run(main())


@pytest.mark.parametrize("group", [False, True])
def test_bot_messages_keep_their_channel_and_route_the_answer(tmp_path: Path, group: bool) -> None:
    async def main() -> None:
        transport = StubTransport()
        adapter = _adapter(tmp_path, transport)
        bus = MessageBus(runtime_root=tmp_path)
        adapter._bus = bus
        event = _event(chat_id="oc_team" if group else "oc_dm", chat_type="group" if group else "p2p",
                       content="@HelperBot hello" if group else "hello", mentions=[BOT_MENTION] if group else [],
                       reply_to="om_card", root_id="om_root")
        try:
            await adapter._handle_lark_event(event)
            (message,) = bus.journal.undelivered()
            assert message.source == channel_address("lark_bot")
            assert message.metadata["origin_channel_id"] == "channel-lark_bot"
            assert message.payload["text"] == "hello"
            context = message.payload["channel_context"]
            assert context["reply_to"] == "om_card" and context["root_id"] == "om_root"
            if group:
                assert context["sender_name"] == "Ada Lovelace"
                assert ("names", {"open_ids": [OPEN_ID]}) in transport.calls
            await asyncio.gather(*adapter._reactions._pending)
            assert ("react", {"message_id": "om_in"}) in transport.calls
            receipt = await adapter.deliver(_envelope(message.correlation_id, text="answer"))
            assert receipt.success and receipt.channel == "lark_bot"
            destination = ("reply", {"message_id": "om_in", "markdown": "answer"}) if group else (
                "send", {"chat_id": "oc_dm", "markdown": "answer"})
            assert destination in transport.calls
        finally:
            await adapter.stop()
            await bus.shutdown()

    asyncio.run(main())


@pytest.mark.parametrize(("group", "mention", "sender", "rejected"), [
    (False, False, OTHER_ID, [(OTHER_ID, None)]),
    (True, True, OTHER_ID, [(OTHER_ID, "oc_team")]),
    (True, False, OTHER_ID, []),
    (True, False, OPEN_ID, []),
])
def test_unlisted_and_unaddressed_messages_have_no_side_effects(
    tmp_path: Path, group: bool, mention: bool, sender: str, rejected: list[tuple[str, str | None]],
) -> None:
    async def main() -> None:
        transport = StubTransport()
        seen: list[tuple[str, str | None]] = []

        async def record(sender_id: str, chat_id: str | None) -> None:
            seen.append((sender_id, chat_id))

        adapter = _adapter(tmp_path, transport, on_rejected=record)
        bus = MessageBus(runtime_root=tmp_path)
        adapter._bus = bus
        try:
            await adapter._handle_lark_event(_event(sender_id=sender, chat_type="group" if group else "p2p",
                                                   chat_id="oc_team" if group else "oc_dm",
                                                   content="@HelperBot hello" if mention else "hello",
                                                   mentions=[BOT_MENTION] if mention else []))
            assert bus.journal.undelivered() == []
            assert transport.calls == []
            assert seen == rejected
        finally:
            await adapter.stop()
            await bus.shutdown()

    asyncio.run(main())


@pytest.mark.parametrize("group", [False, True])
def test_status_is_sent_once_then_edited_while_progress_and_answer_stay_messages(tmp_path: Path, group: bool) -> None:
    async def main() -> None:
        transport = StubTransport()
        adapter = _adapter(tmp_path, transport)
        adapter._correlation_chat["c1"] = "oc_team" if group else "oc_dm"
        if group:
            adapter._group_message["c1"] = "om_in"
        try:
            receipt = await adapter.deliver(_envelope("c1", MessageType.STATUS_UPDATE, phase="thinking",
                                                       activity="thinking"))
            assert receipt.success and receipt.channel == "lark_bot"
            method, fields = transport.calls[0]
            assert method == ("reply" if group else "send")
            assert fields.get("message_id" if group else "chat_id") == ("om_in" if group else "oc_dm")
            assert fields["text"].startswith("⏳")
            assert fields["return_id"] is True
            receipt = await adapter.deliver(_envelope("c1", MessageType.STATUS_UPDATE, text="task progress"))
            assert receipt.success and receipt.channel == "lark_bot"
            assert transport.calls[-1] == ("send", {"chat_id": "oc_team" if group else "oc_dm",
                                                    "markdown": "task progress"})
            await adapter.deliver(_envelope("c1", text="done"))
            assert transport.calls[-1][0] == "edit"
            assert transport.calls[-1][1]["message_id"] == "om_sent"
            assert transport.calls[-1][1]["text"].startswith("✅")
        finally:
            await adapter.stop()

    asyncio.run(main())


@pytest.mark.parametrize(("target", "reply_to", "method", "destination", "markdown"), [
    (USER, None, "send", {"user_id": OPEN_ID}, "gate question"),
    (GROUP, None, "send", {"chat_id": "oc_team"}, f'<at user_id="{OPEN_ID}"></at> gate question'),
    (GROUP, "om_parent", "reply", {"message_id": "om_parent"}, "gate question"),
])
def test_posts_keep_the_target_reply_and_idempotency_key(
    tmp_path: Path, target: NotifyTarget, reply_to: str | None, method: str, destination: dict[str, str], markdown: str,
) -> None:
    async def main() -> None:
        transport = StubTransport()
        adapter = _adapter(tmp_path, transport)
        receipt = await adapter.post(target, "gate question", reply_to=reply_to, idempotency_key="gate-42")
        assert receipt.success and receipt.external_ids == ("om_sent",)
        assert transport.calls == [(method, {**destination, "markdown": markdown, "idempotency_key": "gate-42",
                                             "return_id": True})]
        await adapter.stop()

    asyncio.run(main())


def test_notifications_and_task_notices_use_the_transport(tmp_path: Path) -> None:
    async def main() -> None:
        transport = StubTransport()
        adapter = _adapter(tmp_path, transport)
        receipt = await adapter.notify(OPEN_ID, "scheduled work")
        assert receipt.success and receipt.channel == "lark_bot"
        assert transport.calls[-1] == ("send", {"user_id": OPEN_ID, "text": "scheduled work"})
        for target in (USER, GROUP):
            receipt = await adapter.deliver(_envelope("notice", MessageType.CHAT_NOTICE, channel="lark_bot",
                                                       kind=target.kind.value, chat=target.id, mention=target.mention,
                                                       text="task finished"))
            assert receipt.success and receipt.channel == "lark_bot"
            body = f'<at user_id="{OPEN_ID}"></at> task finished' if target is GROUP else "task finished"
            destination = {"chat_id": "oc_team"} if target is GROUP else {"user_id": OPEN_ID}
            assert transport.calls[-1] == ("send", {**destination, "markdown": body})
        await adapter.stop()

    asyncio.run(main())


@pytest.mark.parametrize(("code", "reply_to", "gone"), [(230011, "om_parent", True), (999, "om_parent", False),
                                                         (230011, None, False)])
def test_platform_reply_errors_report_whether_the_parent_is_gone(
    tmp_path: Path, code: int, reply_to: str | None, gone: bool,
) -> None:
    from looper.agents.channels.lark_api import LarkApiError

    async def main() -> None:
        transport = StubTransport()
        transport.error = LarkApiError("the platform refused the message", code=code)
        adapter = _adapter(tmp_path, transport)
        receipt = await adapter.post(USER, "gate question", reply_to=reply_to)
        assert not receipt.success and receipt.parent_gone is gone
        assert "the platform refused" in (receipt.error or "")
        await adapter.stop()

    asyncio.run(main())


@pytest.mark.parametrize(("code", "send_error", "success"), [
    (230011, None, True), (999, None, False), (None, None, False), (230011, "send refused", False),
])
def test_recovered_progress_falls_back_only_when_the_original_message_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int | None, send_error: str | None, success: bool,
) -> None:
    async def main() -> None:
        transport = StubTransport()
        call = transport._call

        async def failing_call(method: str, **kwargs: Any) -> str | None:
            result = await call(method, **kwargs)
            if method == "reply":
                raise LarkCliError("reply refused", code=code)
            if send_error:
                raise LarkCliError(send_error)
            return result

        monkeypatch.setattr(transport, "_call", failing_call)
        adapter = _adapter(tmp_path, transport)
        envelope = MessageEnvelope.create(
            source=MANAGER_ADDRESS, target=channel_address("lark_bot"), message_type=MessageType.STATUS_UPDATE,
            correlation_id="recovered", payload={"kind": "progress", "text": "task progress"},
            metadata={"reply_route": {"chat_id": "oc_original", "reply_to": "om_recalled"}},
        )
        try:
            receipt = await adapter.deliver(envelope)
            assert receipt.success is success
            assert receipt.error == (None if success else send_error or "reply refused")
            expected = [("reply", {"message_id": "om_recalled", "markdown": "task progress"})]
            if code == 230011:
                expected.append(("send", {"chat_id": "oc_original", "markdown": "task progress"}))
            assert transport.calls == expected
            assert not adapter._correlation_chat and not adapter._group_message
        finally:
            await adapter.stop()

    asyncio.run(main())


def test_a_post_the_platform_took_without_a_message_id_was_sent(tmp_path: Path) -> None:
    async def main() -> None:
        transport = StubTransport()
        transport.message_id = None  # the answer was a success (ok / code 0) and gave no id
        adapter = _adapter(tmp_path, transport)
        receipt = await adapter.post(USER, "gate question")
        assert receipt.success and receipt.external_ids == () and receipt.error is None
        await adapter.stop()

    asyncio.run(main())


@pytest.mark.parametrize("operation", ["answer", "group_answer", "notify", "group_notify"])
def test_transport_send_failures_are_returned_as_receipts(tmp_path: Path, operation: str) -> None:
    async def main() -> None:
        transport = StubTransport()
        transport.error = LarkCliError("the platform refused the message")
        adapter = _adapter(tmp_path, transport)
        adapter._correlation_chat["c1"] = "oc_dm"
        if operation == "group_answer":
            adapter._group_message["c1"] = "om_in"
        receipt = (await adapter.notify("oc_team" if operation == "group_notify" else OPEN_ID, "notice")
                   if operation in ("notify", "group_notify") else
                   await adapter.deliver(_envelope("c1", text="answer")))
        assert not receipt.success and receipt.channel == "lark_bot"
        assert "the platform refused" in (receipt.error or "")
        await adapter.stop()

    asyncio.run(main())


@pytest.mark.parametrize("target,field", [(OPEN_ID, "user_id"), ("oc_team", "chat_id")])
def test_schedule_notification_uses_the_native_destination(tmp_path, target, field):
    async def main():
        transport = StubTransport()
        adapter = _adapter(tmp_path, transport)
        try:
            receipt = await adapter.notify(target, "Project progress report")
            assert receipt.success
            assert transport.calls == [("send", {field: target, "text": "Project progress report"})]
        finally:
            await adapter.stop()

    asyncio.run(main())


def test_a_keyed_notice_uses_one_stable_key_per_part(tmp_path: Path) -> None:
    from looper.agents.channels.base import PostOutcome
    from looper.agents.channels.outbound import derived_key

    long_text = "a" * 2000 + "\n" + "b" * 2000

    async def main() -> None:
        transport = StubTransport()
        adapter = _adapter(tmp_path, transport)
        try:
            assert (await adapter.notify(OPEN_ID, "scheduled work", idempotency_key="looper-notice-4")).success
            assert transport.calls[-1] == ("send", {"user_id": OPEN_ID, "text": "scheduled work",
                                                    "idempotency_key": "looper-notice-4"})
            await adapter.notify("oc_team", long_text, idempotency_key="looper-notice-4")
            await adapter.notify("oc_team", long_text, idempotency_key="looper-notice-4")
            expect = [derived_key(adapter.channel_id, "looper-notice-4", part) for part in (0, 1)]
            parts = [call[1]["idempotency_key"] for call in transport.calls if call[1].get("chat_id") == "oc_team"]
            assert parts == expect + expect
            transport.error = LarkCliError("name not resolved", error_type="network", not_sent=True)
            refused = await adapter.notify(OPEN_ID, "告警", idempotency_key="looper-notice-4")
            assert refused.outcome is PostOutcome.REJECTED
            transport.error = LarkCliError("connection failed", error_type="network", not_sent=False)
            unknown = await adapter.notify(OPEN_ID, "告警", idempotency_key="looper-notice-4")
            assert unknown.outcome is PostOutcome.UNKNOWN
        finally:
            await adapter.stop()

    asyncio.run(main())


def test_unkeyed_oversized_notify_is_split_into_multiple_messages(tmp_path: Path) -> None:
    long_text = "a" * 2000 + "\n" + "b" * 2000 + "\n" + "c" * 2000

    async def main() -> None:
        transport = StubTransport()
        adapter = _adapter(tmp_path, transport)
        try:
            receipt = await adapter.notify("oc_team", long_text)
            assert receipt.success
            sent = [call[1] for call in transport.calls if call[0] == "send"]
            assert len(sent) >= 2
            assert all("idempotency_key" not in item for item in sent)
            assert "\n".join(item["text"] for item in sent) == long_text
        finally:
            await adapter.stop()

    asyncio.run(main())


def test_schedule_notification_refuses_unknown_id_prefix(tmp_path):
    async def main():
        transport = StubTransport()
        adapter = _adapter(tmp_path, transport)
        try:
            receipt = await adapter.notify("on_unknown", "Project progress report")
            assert not receipt.success
            assert "oc_" in receipt.error and "ou_" in receipt.error
            assert transport.calls == []
        finally:
            await adapter.stop()

    asyncio.run(main())


@pytest.mark.parametrize("failure", [False, True])
def test_streams_restart_after_ending_or_raising_and_stop_closes_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: bool,
) -> None:
    monkeypatch.setattr(LarkChannelAdapter, "_RESTART_SECONDS", 0.01)

    async def main() -> None:
        transport = StubTransport(stream_failure=failure)
        adapter = _adapter(tmp_path, transport)
        bus = MessageBus(runtime_root=tmp_path)
        try:
            await adapter.start(bus)
            await asyncio.wait_for(transport.third_stream.wait(), 1)
            assert transport.stream_count == 3
            health = adapter.healthcheck()
            assert health["channel"] == "lark_bot" and health["healthy"]
            assert "transport" in health and "lark_cli_available" not in health
        finally:
            await adapter.stop()
            await bus.shutdown()
        assert transport.closed and transport.stream_closed.is_set()
        assert adapter._collector_task is not None and adapter._collector_task.done()
        assert adapter._outbound_task is not None and adapter._outbound_task.done()
        assert not adapter.healthcheck()["healthy"]
        assert transport.stream_count == 3

    asyncio.run(main())


def test_an_unavailable_transport_does_not_start_the_adapter(tmp_path: Path) -> None:
    async def main() -> None:
        transport = StubTransport(available=False)
        adapter = _adapter(tmp_path, transport)
        bus = MessageBus(runtime_root=tmp_path)
        await adapter.start(bus)
        assert adapter._collector_task is None and adapter._outbound_task is None
        assert not adapter.healthcheck()["healthy"] and transport.stream_count == 0
        await adapter.stop()
        await bus.shutdown()
        assert transport.closed

    asyncio.run(main())


def test_one_event_handler_failure_does_not_drop_later_events(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def main() -> None:
        transport = StubTransport()
        handled: list[str] = []

        async def events() -> AsyncIterator[dict[str, Any]]:
            yield {"message_id": "broken"}
            yield {"message_id": "next"}

        async def handle(event: dict[str, Any]) -> None:
            handled.append(event["message_id"])
            if event["message_id"] == "broken":
                raise ValueError("one malformed message")

        monkeypatch.setattr(transport, "events", events)
        adapter = _adapter(tmp_path, transport)
        monkeypatch.setattr(adapter, "_handle_lark_event", handle)
        adapter._running = True
        await adapter._run_event_consumer()
        assert handled == ["broken", "next"]
        await adapter.stop()

    asyncio.run(main())


def test_bot_transport_delegates_calls_and_reuses_seen_events_across_connections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from looper.agents.channels import lark_api, lark_stream
    from looper.agents.channels.lark_bot import BotTransport

    transport_calls: list[tuple[str, dict[str, Any]]] = []
    connections: list[tuple[Any, Any, Any, Any]] = []
    made: list[tuple[str, str, Any]] = []

    class Api(StubTransport):
        def __init__(self, app_id: str, app_secret: str, *, base_url: str) -> None:
            super().__init__()
            self.calls = transport_calls
            made.append((app_id, app_secret, base_url))

    class Seen:
        pass

    async def events(api: Any, *, seen: Any, admit: Any, stats: Any) -> AsyncIterator[dict[str, Any]]:
        connections.append((api, seen, admit, stats))
        yield _event()

    monkeypatch.setattr(lark_api, "LarkApi", Api)
    monkeypatch.setattr(lark_stream, "SeenEvents", Seen)
    monkeypatch.setattr(lark_stream, "stream_events", events)

    async def main() -> None:
        def admit(event: dict[str, Any]) -> bool:
            return event["sender_id"] == OPEN_ID

        transport = BotTransport("cli_example", "example-secret", base_url="https://platform.invalid", admit=admit)
        assert transport.available()
        assert await transport.send(user_id=OPEN_ID, markdown="hello", idempotency_key="send-1", return_id=True) == "om_sent"
        assert await transport.reply("om_parent", text="reply", idempotency_key="reply-1", return_id=True) == "om_sent"
        await transport.edit("om_edit", text="updated")
        await transport.edit("om_post", markdown="**updated**")
        await transport.react("om_in")
        assert await transport.names(iter([OPEN_ID])) == {OPEN_ID: "Ada Lovelace"}
        for _ in range(2):
            assert [event async for event in transport.events()] == [_event()]
        assert made == [("cli_example", "example-secret", "https://platform.invalid")]
        assert transport_calls == [
            ("send", {"user_id": OPEN_ID, "markdown": "hello", "idempotency_key": "send-1"}),
            ("reply", {"message_id": "om_parent", "text": "reply", "idempotency_key": "reply-1"}),
            ("edit", {"message_id": "om_edit", "text": "updated"}),
            ("edit", {"message_id": "om_post", "markdown": "**updated**"}),
            ("react", {"message_id": "om_in"}),
            ("names", {"open_ids": [OPEN_ID]}),
        ]
        (api, seen, policy, stats), (next_api, next_seen, next_policy, next_stats) = connections
        assert isinstance(seen, Seen) and seen is next_seen and api is next_api
        assert policy is next_policy is admit
        assert isinstance(stats, lark_stream.StreamStats) and stats is next_stats and stats.dropped == 0
        await transport.aclose()
        assert api.closed
        other = BotTransport("cli_other", "other-secret", base_url="https://platform.invalid")
        assert [event async for event in other.events()] == [_event()]
        assert connections[-1][1] is not seen
        assert connections[-1][2] is None and connections[-1][3] is not stats
        await other.aclose()

    asyncio.run(main())


@pytest.mark.parametrize(("domain", "base_url", "expected"), [
    ("feishu", None, "https://open.feishu.cn"),
    ("lark", None, "https://open.larksuite.com"),
    ("lark", "https://platform.invalid", "https://platform.invalid"),
])
def test_make_adapter_selects_the_domain_and_keeps_the_bot_channel_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, domain: str, base_url: str | None, expected: str,
) -> None:
    from looper.agents.channels import lark_api, lark_bot

    made: list[tuple[str, str, str]] = []

    class Api(StubTransport):
        def __init__(self, app_id: str, app_secret: str, *, base_url: str) -> None:
            super().__init__()
            made.append((app_id, app_secret, base_url))

    monkeypatch.setattr(lark_api, "LarkApi", Api)

    async def main() -> None:
        async def rejected(sender_id: str, chat_id: str | None) -> None:
            pass

        adapter = lark_bot.make_adapter({"app_id": " cli_example ", "domain": domain}, "example-secret",
                                        runtime_root=tmp_path,
                                        allowlist=SenderAllowlist("channel-lark_bot", frozenset({OPEN_ID})),
                                        on_rejected=rejected, bot_open_id=BOT_ID, base_url=base_url)
        assert adapter.channel_type == "lark_bot" and adapter.channel_id == "channel-lark_bot"
        assert adapter.healthcheck()["channel"] == "lark_bot"
        assert made == [("cli_example", "example-secret", expected)]
        assert "example-secret" not in str(adapter.healthcheck())
        assert adapter._backoff is True
        assert adapter._transport.inner._admit({"sender_id": OPEN_ID}) is True
        assert adapter._transport.inner._admit({"sender_id": OTHER_ID}) is False
        await adapter.stop()

    asyncio.run(main())


@pytest.mark.parametrize(("allowlist", "problem", "starts"), [
    ([OPEN_ID], None, True),
    ([OPEN_ID], "the platform rejected the app credentials: invalid credentials", False),
    ([], None, False),
    (["not-an-open-id"], None, False),
])
def test_serve_checks_bot_credentials_and_allowlist_before_building_the_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    allowlist: list[str], problem: str | None, starts: bool,
) -> None:
    from types import SimpleNamespace

    from looper.agents import serve
    from looper.agents.channels import lark_bot, lark_bot_settings
    from looper.agents.channels.lark_api import BotInfo
    from looper.db import channel_configs

    config = {"app_id": "cli_example", "domain": "feishu", "allowed_open_ids": allowlist}
    checked: list[tuple[Any, str, bool]] = []
    built: list[dict[str, Any]] = []
    rejected_rows: list[tuple[str, str, str | None]] = []
    sentinel = SimpleNamespace(channel_type="lark_bot", channel_id="channel-lark_bot")

    async def check(row: dict[str, Any], app_secret: str, *, fresh: bool = False) -> tuple[Any, Any]:
        checked.append((row, app_secret, fresh))
        return problem, None if problem else BotInfo("HelperBot", BOT_ID)

    def make_adapter(row: dict[str, Any], app_secret: str, **kwargs: Any) -> Any:
        built.append({"config": row, "secret": app_secret, **kwargs})
        return sentinel

    async def record_rejected(channel_id: str, sender_id: str, *, chat_id: str | None = None) -> None:
        rejected_rows.append((channel_id, sender_id, chat_id))

    monkeypatch.setattr(lark_bot_settings, "check", check)
    monkeypatch.setattr(lark_bot, "make_adapter", make_adapter)
    monkeypatch.setattr(channel_configs, "record_rejected", record_rejected)

    async def main() -> None:
        result = await serve._lark_bot_adapter(config, "example-secret", tmp_path)
        assert (result is sentinel) is starts
        if starts:
            assert checked == [(config, "example-secret", True)]
            (call,) = built
            assert call["config"] == config and call["secret"] == "example-secret"
            assert call["runtime_root"] == tmp_path and call["bot_open_id"] == BOT_ID
            assert call["allowlist"].ids == frozenset({OPEN_ID})
            assert call["allowlist"].channel_id == "channel-lark_bot"
            await call["on_rejected"](OTHER_ID, "oc_team")
            assert rejected_rows == [("channel-lark_bot", OTHER_ID, "oc_team")]
        else:
            assert built == []
            assert checked == ([(config, "example-secret", True)] if allowlist == [OPEN_ID] else [])
            assert "channel-lark_bot not started" in caplog.text

    with caplog.at_level("INFO"):
        asyncio.run(main())
    assert "example-secret" not in caplog.text
    if starts:
        assert "HelperBot" in caplog.text and "cli_example" in caplog.text


@pytest.mark.parametrize('target', [USER, GROUP])
def test_delivery_record_is_escaped_only_at_lark_markdown_rendering(tmp_path, target):
    from looper.agents.task_notice import NotifyChannel, notice_text
    from looper.agents.tiers.journal import JournalKind
    from looper.agents.workflow_reporting import process_record
    from tests.test_workflow_process_record import entry, task

    fragment = 'write_api `run_cmd` __main__'
    summary = process_record(task(), [entry(JournalKind.ESCALATION, reason=fragment)], [])['delivery_summary']
    text = notice_text('t1', 'Delivery', 'completed', '**Done**', channel=NotifyChannel.LARK_BOT,
                       dashboard_url='https://example.org', delivery_summary=summary)
    assert fragment in text and '\\' not in text

    async def run():
        transport = StubTransport()
        adapter = _adapter(tmp_path, transport)
        try:
            receipt = await adapter.deliver(_envelope('notice', MessageType.CHAT_NOTICE, channel='lark_bot',
                kind=target.kind.value, chat=target.id, mention=target.mention, text=text))
            assert receipt.success
            rendered = transport.calls[-1][1]['markdown']
            assert r'write\_api \`run\_cmd\` \_\_main\_\_' in rendered
            assert '**Done**' in rendered and '## Process record\n\n- Roles:' in rendered
            assert '[https://example.org/#tasks/t1](https://example.org/#tasks/t1)' in rendered
            if target.mention:
                assert rendered.startswith(f'<at user_id="{OPEN_ID}"></at> ')
        finally:
            await adapter.stop()

    asyncio.run(run())


@pytest.mark.parametrize("entry", ["answer", "progress", "recovered", "post", "post_reply", "notice", "notify"])
def test_all_lark_text_delivery_redacts_attachment_paths(tmp_path: Path, entry: str) -> None:
    from looper.agents import chat_attachments as files

    async def main() -> None:
        item, = files.store_upload(tmp_path, "channel-lark_bot", "om_1", [("my 笔记.txt", b"hello")])
        text = f"See `{item.path}` now"
        transport = StubTransport()
        adapter = _adapter(tmp_path, transport)
        try:
            if entry in {"post", "post_reply"}:
                receipt = await adapter.post(USER, text, reply_to="om_parent" if entry == "post_reply" else None)
            elif entry == "notify":
                receipt = await adapter.notify(OPEN_ID, text)
            elif entry == "notice":
                receipt = await adapter._send_notice(USER, text)
            else:
                envelope = _envelope("c1", MessageType.AGENT_REPLY if entry == "answer" else MessageType.STATUS_UPDATE,
                                     text=text)
                envelope.metadata.update({"attachment_paths": [item.path]})
                if entry == "recovered":
                    envelope.metadata.update({"reply_route": {"chat_id": "oc_team", "reply_to": "om_parent"}})
                else:
                    adapter._correlation_chat["c1"] = "oc_dm"
                # Metadata keeps exact names available when retention already removed a file.
                Path(item.path).unlink()
                receipt = await adapter.deliver(envelope)
            assert receipt.success
            method, payload = transport.calls[0]
            assert payload.get("text", payload.get("markdown")) == "See `[attachment]` now"
        finally:
            await adapter.stop()

    asyncio.run(main())


@pytest.mark.parametrize("reply_fails", [False, True])
def test_group_attachment_failure_notifies_once_and_failed_notice_still_publishes(
    tmp_path: Path, reply_fails: bool,
) -> None:
    async def main() -> None:
        transport = StubTransport()

        async def download(*args: Any, **kwargs: Any) -> None:
            raise OSError("cannot save resource")

        transport.download = download
        if reply_fails:
            transport.error = LarkCliError("cannot send reply")
        adapter = _adapter(tmp_path, transport)
        bus = MessageBus(runtime_root=tmp_path)
        adapter._bus = bus
        try:
            await adapter._handle_lark_event(_event(chat_type="group", chat_id="oc_team", mentions=[BOT_MENTION],
                message_type="post", content="@HelperBot ![Image](img_unknown) ![Image](img_other)"))
            message, = bus.journal.undelivered()
            assert len(message.payload["attachments"]) == 2
            assert all(item["state"] == "failed" and item["told"] is not reply_fails
                       for item in message.payload["attachments"])
            replies = [payload for method, payload in transport.calls if method == "reply"]
            assert len(replies) == 1 and replies[0]["message_id"] == "om_in"
            assert replies[0]["text"].startswith("有 2 个附件没有收下：")
        finally:
            await adapter.stop()
            await bus.shutdown()

    asyncio.run(main())


def test_gated_transport_preserves_cli_identity_and_reads():
    from looper.agents.channels.lark_transport import GatedLarkTransport, LarkTransportKind
    from looper.agents.channels.outbound import Gateway

    inner = CliTransport('synthetic')
    wrapped = GatedLarkTransport(inner, Gateway('channel-lark'), enabled=lambda: False)
    assert wrapped.kind is LarkTransportKind.CLI
    assert wrapped.consumer_started is inner.consumer_started
    assert wrapped.get_message == inner.get_message


def test_disabled_outbound_ignores_malformed_reply_route():
    from looper.agents.channels.base import DeliveryFailure

    async def check():
        adapter = LarkChannelAdapter(allowlist=SenderAllowlist('lark', frozenset([OPEN_ID])),
                                     transport=StubTransport())
        envelope = MessageEnvelope.create(source=MANAGER_ADDRESS, target=channel_address('lark'),
            message_type=MessageType.AGENT_REPLY, payload={'text': 'answer'}, metadata={'reply_route': 'invalid'})
        receipt = await adapter.deliver(envelope)
        assert receipt.success is False and receipt.failure is DeliveryFailure.NO_CHAT
    asyncio.run(check())


def test_protocol_writes_require_explicit_gateway_wrappers():
    from looper.agents.channels import lark_transport as transport

    reads = {'download', 'events', 'names', 'available', 'aclose'}
    methods = {name for name, value in vars(transport.LarkTransport).items()
               if not name.startswith('_') and callable(value)}
    # The card writes belong to the transports that have cards, not to the protocol every transport meets.
    assert (methods - reads) | transport.LARK_CARD_WRITE_METHODS == transport.LARK_WRITE_METHODS
    assert all(name in vars(transport.GatedLarkTransport) for name in transport.LARK_WRITE_METHODS)


def test_unknown_transport_write_cannot_bypass_gateway():
    from looper.agents.channels.lark_transport import GatedLarkTransport
    from looper.agents.channels.outbound import Gateway

    inner = CliTransport()
    inner.delete_message = lambda: None
    wrapped = GatedLarkTransport(inner, Gateway('synthetic'), enabled=lambda: True)
    with pytest.raises(AttributeError):
        wrapped.delete_message


def test_gated_transport_delete_routes_through_outbound_gateway():
    from looper.agents.channels.lark_transport import GatedLarkTransport
    from looper.agents.channels.outbound import Gateway

    async def main() -> None:
        deleted: list[str] = []

        class DeleteTransport(StubTransport):
            async def delete(self, message_id: str) -> None:
                deleted.append(message_id)

        gateway = Gateway("channel-lark")
        wrapped = GatedLarkTransport(DeleteTransport(), gateway, enabled=lambda: True)
        try:
            await wrapped.delete("om_transient_1")
            assert deleted == ["om_transient_1"]
        finally:
            await wrapped.aclose()

    asyncio.run(main())


def test_reconnect_catchup_coalesces_overlapping_triggers(tmp_path: Path) -> None:
    from looper.agents.channels.lark_inbox import LarkInbox

    async def main() -> None:
        transport = StubTransport()
        adapter = _adapter(tmp_path, transport)
        adapter._inbox = await LarkInbox.open(tmp_path / "inbox.sqlite3")
        adapter._running = True
        started_first = asyncio.Event()
        release_first = asyncio.Event()
        active = 0
        max_active = 0
        boundaries: list[float | None] = []

        async def fake_startup_catchup(boundary: float | None) -> None:
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            boundaries.append(boundary)
            try:
                if len(boundaries) == 1:
                    started_first.set()
                    await release_first.wait()
            finally:
                active -= 1

        adapter._startup_catchup = fake_startup_catchup  # type: ignore[method-assign]
        try:
            adapter._schedule_reconnect_catchup(100.0)
            first_task = adapter._catchup_task
            assert first_task is not None
            await asyncio.wait_for(started_first.wait(), 2)

            # Rapid overlapping reconnect triggers must coalesce into a single pending follow-up pass.
            adapter._schedule_reconnect_catchup(120.0)
            adapter._schedule_reconnect_catchup(110.0)
            adapter._schedule_reconnect_catchup(130.0)
            assert adapter._catchup_task is first_task

            release_first.set()
            await asyncio.wait_for(first_task, 2)
            assert max_active == 1
            # Initial pass (100.0) plus one coalesced follow-up pass at the earliest pending boundary (110.0).
            assert boundaries == [100.0, 110.0]
        finally:
            release_first.set()
            await adapter.stop()

    asyncio.run(main())


def test_unmentioned_group_message_or_outbound_notice_blocks_in_place_status_replace(tmp_path: Path) -> None:
    async def main() -> None:
        now = 100.0
        transport = StubTransport()
        adapter = _adapter(tmp_path, transport)
        adapter._status._clock = lambda: now
        bus = MessageBus(runtime_root=tmp_path)
        adapter._bus = bus
        try:
            # 1. Unmentioned message in the same group chat counts as intervening chat activity.
            adapter._correlation_chat["c_group"] = "oc_group"
            adapter._group_message["c_group"] = "om_q1"
            await adapter.deliver(_envelope(
                "c_group", MessageType.STATUS_UPDATE, phase=True, activity="thinking", text="thinking",
            ))
            await adapter._handle_lark_event(_event(
                chat_id="oc_group", chat_type="group", message_id="om_other_chat", content="side chatter",
            ))
            now = 103.0
            receipt = await adapter.deliver(_envelope("c_group", MessageType.AGENT_REPLY, text="group answer"))
            assert receipt.success
            assert [m for m, _ in transport.calls] == ["reply", "reply", "edit"]
            assert transport.calls[1][1]["markdown"] == "group answer"
            assert transport.calls[2][1]["text"].startswith("✅ 完成 · 用时 3s")

            # 2. Outbound notification to the same chat during a short turn also prevents in-place replacement.
            transport.calls.clear()
            now = 200.0
            adapter._correlation_chat["c_dm"] = "oc_dm"
            await adapter.deliver(_envelope(
                "c_dm", MessageType.STATUS_UPDATE, phase=True, activity="thinking", text="thinking",
            ))
            await adapter.notify("oc_dm", "background alert")
            now = 202.0
            receipt = await adapter.deliver(_envelope("c_dm", MessageType.AGENT_REPLY, text="dm answer"))
            assert receipt.success
            assert [m for m, _ in transport.calls] == ["send", "send", "send", "edit"]
            assert transport.calls[2][1]["markdown"] == "dm answer"
            assert transport.calls[3][1]["text"].startswith("✅ 完成 · 用时 2s")
        finally:
            await adapter.stop()
            await bus.shutdown()

    asyncio.run(main())


def test_lark_bot_prefilter_notes_unmentioned_group_activity_and_prevents_status_replace(tmp_path: Path) -> None:
    from looper.agents.channels import lark_bot
    from looper.agents.channels.lark_transport import GatedLarkTransport

    async def main() -> None:
        now = 100.0
        adapter = lark_bot.make_adapter(
            {"app_id": "cli_example", "domain": "feishu"},
            "example-secret",
            runtime_root=tmp_path,
            allowlist=SenderAllowlist("channel-lark_bot", frozenset({OPEN_ID})),
            on_rejected=None,
            bot_open_id=BOT_ID,
        )
        prefilter = adapter._transport.inner._prefilter
        assert prefilter is not None
        transport = StubTransport()
        adapter._transport = GatedLarkTransport(transport, adapter._gateway, enabled=lambda: False)
        adapter._status._clock = lambda: now
        try:
            adapter._correlation_chat["c_group"] = "oc_group"
            adapter._group_message["c_group"] = "om_q1"
            await adapter.deliver(_envelope(
                "c_group", MessageType.STATUS_UPDATE, phase=True, activity="thinking", text="thinking",
            ))

            # Own-bot echo is rejected without bumping chat activity.
            assert prefilter({
                "chat_id": "oc_group", "chat_type": "group", "sender_id": BOT_ID, "mentions": [],
            }) is False
            assert adapter._chat_activity.get("oc_group", 0) == 0

            # Unmentioned group message from another member is rejected by prefilter, but still notes chat activity.
            assert prefilter({
                "chat_id": "oc_group", "chat_type": "group", "sender_id": OTHER_ID, "mentions": [],
            }) is False
            assert adapter._chat_activity.get("oc_group", 0) == 1

            now = 102.0
            receipt = await adapter.deliver(_envelope("c_group", MessageType.AGENT_REPLY, text="group answer"))
            assert receipt.success
            assert [m for m, _ in transport.calls] == ["reply", "reply", "edit"]
            assert transport.calls[1][1]["markdown"] == "group answer"
            assert transport.calls[2][1]["text"].startswith("✅ 完成 · 用时 2s")
        finally:
            await adapter.stop()

    asyncio.run(main())


def test_reconnect_catchup_recovers_after_pass_exception_and_runs_coalesced_earliest_boundary(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    from looper.agents.channels.lark_inbox import LarkInbox

    caplog.set_level("ERROR", logger="looper.agents.channels.lark")

    async def main() -> None:
        transport = StubTransport()
        adapter = _adapter(tmp_path, transport)
        adapter._inbox = await LarkInbox.open(tmp_path / "inbox.sqlite3")
        adapter._running = True
        started_first = asyncio.Event()
        release_first = asyncio.Event()
        boundaries: list[float | None] = []

        async def flaky_startup_catchup(boundary: float | None) -> None:
            boundaries.append(boundary)
            if len(boundaries) == 1:
                started_first.set()
                await release_first.wait()
                raise RuntimeError("transient catchup failure")

        adapter._startup_catchup = flaky_startup_catchup  # type: ignore[method-assign]
        try:
            adapter._schedule_reconnect_catchup(100.0)
            task = adapter._catchup_task
            assert task is not None
            await asyncio.wait_for(started_first.wait(), 2)
            adapter._schedule_reconnect_catchup(130.0)
            adapter._schedule_reconnect_catchup(110.0)
            release_first.set()
            await asyncio.wait_for(task, 2)
            assert boundaries == [100.0, 110.0]
            assert any("catch-up pass failed" in r.message for r in caplog.records)
        finally:
            release_first.set()
            await adapter.stop()

    asyncio.run(main())


def test_reconnect_catchup_cancels_cleanly_on_stop(tmp_path: Path) -> None:
    from looper.agents.channels.lark_inbox import LarkInbox

    async def main() -> None:
        transport = StubTransport()
        adapter = _adapter(tmp_path, transport)
        adapter._inbox = await LarkInbox.open(tmp_path / "inbox.sqlite3")
        adapter._running = True
        started_first = asyncio.Event()
        boundaries: list[float | None] = []

        async def blocked_startup_catchup(boundary: float | None) -> None:
            boundaries.append(boundary)
            started_first.set()
            await asyncio.Event().wait()

        adapter._startup_catchup = blocked_startup_catchup  # type: ignore[method-assign]
        adapter._schedule_reconnect_catchup(100.0)
        assert adapter._catchup_task is not None
        await asyncio.wait_for(started_first.wait(), 2)
        adapter._schedule_reconnect_catchup(110.0)
        assert adapter._catchup_pending_boundary == 110.0

        await asyncio.wait_for(adapter.stop(), 3)
        assert adapter._catchup_task.cancelled()
        assert adapter._catchup_pending_boundary is None
        assert boundaries == [100.0]

    asyncio.run(main())


def test_live_text_does_not_stall_consumer_when_chat_lock_held_by_catchup(tmp_path: Path) -> None:
    async def main() -> None:
        timeout = 2 * time_scale()
        incoming: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        transport = StubTransport()

        async def events() -> AsyncIterator[dict[str, Any]]:
            while (item := await incoming.get()) is not None:
                yield item

        transport.events = events  # type: ignore[method-assign]
        adapter = _adapter(tmp_path, transport)
        bus = MessageBus(runtime_root=tmp_path)
        adapter._bus = bus
        adapter._running = True
        got_other = asyncio.Event()
        got_stop = asyncio.Event()

        def on_msg(env: MessageEnvelope) -> None:
            mid = env.payload["channel_context"]["message_id"]
            if mid == "om_chat_b":
                got_other.set()
            elif mid == "om_stop_a":
                got_stop.set()

        bus.subscribe_topic(MessageType.USER_MESSAGE, on_msg)
        consumer = asyncio.create_task(adapter._run_event_consumer())
        try:
            async with adapter._chat_ingress_guard("oc_a"):
                # Live text in oc_a must queue asynchronously rather than stall the consumer loop inline.
                await incoming.put(_event(chat_id="oc_a", message_id="om_text_a", content="waiting behind catchup"))
                await incoming.put(_event(chat_id="oc_b", message_id="om_chat_b", content="other chat text"))
                await incoming.put(_event(chat_id="oc_a", message_id="om_stop_a", content="/stop"))
                await asyncio.wait_for(got_other.wait(), timeout)
                await asyncio.wait_for(got_stop.wait(), timeout)
                assert [m.payload["channel_context"]["message_id"] for m in bus.journal.undelivered()] == [
                    "om_chat_b", "om_stop_a",
                ]
            await incoming.put(None)
            await asyncio.wait_for(consumer, timeout)
            # om_text_a arrived before /stop in oc_a so it is cancelled and not published after /stop.
            assert [m.payload["channel_context"]["message_id"] for m in bus.journal.undelivered()] == [
                "om_chat_b", "om_stop_a",
            ]
        finally:
            await incoming.put(None)
            consumer.cancel()
            await asyncio.gather(consumer, return_exceptions=True)
            await adapter.stop()
            await bus.shutdown()

    asyncio.run(main())


def test_group_mention_stop_overtakes_slow_image_download_in_same_chat(tmp_path: Path) -> None:
    async def main() -> None:
        timeout = 2 * time_scale()
        downloading, release = asyncio.Event(), asyncio.Event()
        incoming: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        transport = StubTransport()

        async def download(message_id: str, ref: Any, part: Path, *, max_bytes: int) -> None:
            downloading.set()
            await release.wait()
            part.write_bytes(b"\x89PNG\r\n\x1a\n")

        async def events() -> AsyncIterator[dict[str, Any]]:
            while (item := await incoming.get()) is not None:
                yield item

        transport.download = download
        transport.events = events  # type: ignore[method-assign]
        adapter = _adapter(tmp_path, transport)
        bus = MessageBus(runtime_root=tmp_path)
        adapter._bus = bus
        adapter._running = True
        stop_published = asyncio.Event()
        bus.subscribe_topic(
            MessageType.USER_MESSAGE,
            lambda env: stop_published.set() if env.payload["channel_context"]["message_id"] == "om_group_stop" else None,
        )
        consumer = asyncio.create_task(adapter._run_event_consumer())
        try:
            await incoming.put(_event(
                chat_id="oc_group", chat_type="group", mentions=[BOT_MENTION],
                message_id="om_group_img", message_type="image", content="[Image: img_slow]",
            ))
            await asyncio.wait_for(downloading.wait(), timeout)
            await incoming.put(_event(
                chat_id="oc_group", chat_type="group", mentions=[BOT_MENTION],
                message_id="om_group_stop", content="@HelperBot /stop",
            ))
            await asyncio.wait_for(stop_published.wait(), timeout)
            assert not release.is_set()
            release.set()
            await incoming.put(None)
            await asyncio.wait_for(consumer, timeout)
            ids = [m.payload["channel_context"]["message_id"] for m in bus.journal.undelivered()]
            assert ids == ["om_group_stop"]
        finally:
            release.set()
            await incoming.put(None)
            consumer.cancel()
            await asyncio.gather(consumer, return_exceptions=True)
            await adapter.stop()
            await bus.shutdown()

    asyncio.run(main())


def test_stop_and_other_chat_text_stay_unblocked_when_download_slots_are_saturated(tmp_path: Path) -> None:
    from looper.agents.channels.lark import _INGRESS_DOWNLOAD_CONCURRENCY

    async def main() -> None:
        timeout = 2 * time_scale()
        started_count = 0
        all_slots_busy = asyncio.Event()
        release = asyncio.Event()
        incoming: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        transport = StubTransport()

        async def download(message_id: str, ref: Any, part: Path, *, max_bytes: int) -> None:
            nonlocal started_count
            started_count += 1
            if started_count >= _INGRESS_DOWNLOAD_CONCURRENCY:
                all_slots_busy.set()
            await release.wait()
            part.write_bytes(b"\x89PNG\r\n\x1a\n")

        async def events() -> AsyncIterator[dict[str, Any]]:
            while (item := await incoming.get()) is not None:
                yield item

        transport.download = download
        transport.events = events  # type: ignore[method-assign]
        adapter = _adapter(tmp_path, transport)
        bus = MessageBus(runtime_root=tmp_path)
        adapter._bus = bus
        adapter._running = True
        got_stop = asyncio.Event()
        got_other = asyncio.Event()

        def on_msg(env: MessageEnvelope) -> None:
            mid = env.payload["channel_context"]["message_id"]
            if mid == "om_stop":
                got_stop.set()
            elif mid == "om_other_text":
                got_other.set()

        bus.subscribe_topic(MessageType.USER_MESSAGE, on_msg)
        consumer = asyncio.create_task(adapter._run_event_consumer())
        try:
            # Saturate all download slots across separate chats, plus one extra waiting attachment.
            for idx in range(_INGRESS_DOWNLOAD_CONCURRENCY + 1):
                await incoming.put(_event(
                    chat_id=f"oc_dl_{idx}", message_id=f"om_dl_{idx}",
                    message_type="image", content=f"[Image: img_{idx}]",
                ))
            await asyncio.wait_for(all_slots_busy.wait(), timeout)
            # Both /stop on a busy chat and plain text on another chat must pass immediately.
            await incoming.put(_event(chat_id="oc_dl_0", message_id="om_stop", content="/stop"))
            await incoming.put(_event(chat_id="oc_free", message_id="om_other_text", content="still responsive"))
            await asyncio.wait_for(got_stop.wait(), timeout)
            await asyncio.wait_for(got_other.wait(), timeout)
            assert not release.is_set()
            release.set()
            await incoming.put(None)
            await asyncio.wait_for(consumer, timeout)
            ids = [m.payload["channel_context"]["message_id"] for m in bus.journal.undelivered()]
            assert ids[:2] == ["om_stop", "om_other_text"]
            assert "om_dl_0" not in ids
        finally:
            release.set()
            await incoming.put(None)
            consumer.cancel()
            await asyncio.gather(consumer, return_exceptions=True)
            await adapter.stop()
            await bus.shutdown()

    asyncio.run(main())


def test_oversized_event_stays_fifo_behind_inflight_same_chat_attachment(tmp_path: Path) -> None:
    from looper.agents.channels.lark_transport import OVERSIZED_EVENT

    async def main() -> None:
        timeout = 2 * time_scale()
        downloading, release = asyncio.Event(), asyncio.Event()
        probe_published = asyncio.Event()
        incoming: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

        class OversizedStubTransport(StubTransport):
            async def download(self, message_id: str, ref: Any, part: Path, *, max_bytes: int) -> None:
                downloading.set()
                await release.wait()
                part.write_bytes(b"\x89PNG\r\n\x1a\n")

            async def get_message(self, message_id: str, *, timeout: float) -> list[dict[str, Any]]:
                return [{
                    "message_id": message_id,
                    "msg_type": "text",
                    "chat_id": "oc_a",
                    "sender": {"id": OPEN_ID, "sender_type": "user"},
                    "mentions": [],
                    "body": {"content": json.dumps({"text": "fetched oversized body"})},
                    "create_time": "1780000000000",
                }]

            async def _history_chat_type(self, chat_id: str) -> str:
                return "p2p"

            async def events(self) -> AsyncIterator[dict[str, Any]]:
                while (item := await incoming.get()) is not None:
                    yield item

        transport = OversizedStubTransport()
        adapter = _adapter(tmp_path, transport)
        bus = MessageBus(runtime_root=tmp_path)
        adapter._bus = bus
        adapter._running = True
        bus.subscribe_topic(
            MessageType.USER_MESSAGE,
            lambda env: probe_published.set() if env.payload["channel_context"]["message_id"] == "om_probe" else None,
        )
        consumer = asyncio.create_task(adapter._run_event_consumer())
        try:
            await incoming.put(_event(
                chat_id="oc_a", message_id="om_slow_img", message_type="image", content="[Image: img_slow]",
            ))
            await asyncio.wait_for(downloading.wait(), timeout)
            await incoming.put({
                "type": OVERSIZED_EVENT,
                "message_id": "om_big",
                "chat_id": "oc_a",
                "chat_type": "p2p",
                "sender_id": OPEN_ID,
                "size": 70_000,
                "limit": 65_536,
            })
            await incoming.put(_event(chat_id="oc_probe", message_id="om_probe", content="probe"))
            await asyncio.wait_for(probe_published.wait(), timeout)
            assert [m.payload["channel_context"]["message_id"] for m in bus.journal.undelivered()] == ["om_probe"]
            release.set()
            await incoming.put(None)
            await asyncio.wait_for(consumer, timeout)
            ids = [m.payload["channel_context"]["message_id"] for m in bus.journal.undelivered()]
            assert ids == ["om_probe", "om_slow_img", "om_big"]
        finally:
            release.set()
            await incoming.put(None)
            consumer.cancel()
            await asyncio.gather(consumer, return_exceptions=True)
            await adapter.stop()
            await bus.shutdown()

    asyncio.run(main())


def test_consumer_backpressure_bounds_pending_queued_tasks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from looper.agents.channels import lark as lark_module

    monkeypatch.setattr(lark_module, "_INGRESS_QUEUED_MAX", 2)

    async def main() -> None:
        timeout = 2 * time_scale()
        started = 0
        two_started = asyncio.Event()
        third_pulled = asyncio.Event()
        release = asyncio.Event()
        incoming: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        transport = StubTransport()

        async def download(message_id: str, ref: Any, part: Path, *, max_bytes: int) -> None:
            nonlocal started
            started += 1
            if started >= 2:
                two_started.set()
            await release.wait()
            part.write_bytes(b"\x89PNG\r\n\x1a\n")

        async def events() -> AsyncIterator[dict[str, Any]]:
            yielded = 0
            while (item := await incoming.get()) is not None:
                yielded += 1
                if yielded == 3:
                    third_pulled.set()
                yield item

        transport.download = download
        transport.events = events  # type: ignore[method-assign]
        adapter = _adapter(tmp_path, transport)
        bus = MessageBus(runtime_root=tmp_path)
        adapter._bus = bus
        adapter._running = True
        consumer = asyncio.create_task(adapter._run_event_consumer())
        try:
            for idx in range(4):
                await incoming.put(_event(
                    chat_id=f"oc_{idx}", message_id=f"om_img_{idx}",
                    message_type="image", content=f"[Image: img_{idx}]",
                ))
            await asyncio.wait_for(two_started.wait(), timeout)
            await asyncio.wait_for(third_pulled.wait(), timeout)
            # Consumer is blocked on queue_slots before spawning task 3, so at most 2 tasks exist.
            assert len(adapter._ingress_tasks) == 2
            release.set()
            await incoming.put(None)
            await asyncio.wait_for(consumer, timeout)
            ids = {m.payload["channel_context"]["message_id"] for m in bus.journal.undelivered()}
            assert ids == {"om_img_0", "om_img_1", "om_img_2", "om_img_3"}
        finally:
            release.set()
            await incoming.put(None)
            consumer.cancel()
            await asyncio.gather(consumer, return_exceptions=True)
            await adapter.stop()
            await bus.shutdown()

    asyncio.run(main())


def test_may_have_attachments_agrees_with_lark_content_parse(tmp_path: Path) -> None:
    adapter = _adapter(tmp_path, StubTransport())
    assert adapter._may_have_attachments(_event(message_type="image", content="[Image: img_v2_abc]")) is True
    assert adapter._may_have_attachments(_event(message_type="image", content="no valid key")) is False
    assert adapter._may_have_attachments(_event(message_type="post", content="look ![Image](img_v2_abc)")) is True
    assert adapter._may_have_attachments(_event(message_type="post", content="literal ![Image](not_a_key)")) is False
    assert adapter._may_have_attachments(_event(message_type="post", content='<file key="file_v2_1" name="a.txt"/>')) is True
    assert adapter._may_have_attachments(_event(message_type="post", content="<file bogus/>")) is False
    assert adapter._may_have_attachments(_event(message_type="text", content="[Image: img_v2_abc]")) is False


def test_chat_queue_wait_ms_logged_for_queued_consumer_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    from looper.agents import chat_settings

    monkeypatch.setattr(chat_settings, "_metrics_enabled", True)
    clock = [100.0]
    monkeypatch.setattr("looper.agents.channels.lark.monotonic", lambda: clock[0])
    caplog.set_level("INFO", logger="looper.agents.channels.lark")

    async def main() -> None:
        timeout = 2 * time_scale()
        downloading, release = asyncio.Event(), asyncio.Event()
        probe_published = asyncio.Event()
        incoming: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        transport = StubTransport()

        async def download(message_id: str, ref: Any, part: Path, *, max_bytes: int) -> None:
            downloading.set()
            await release.wait()
            part.write_bytes(b"\x89PNG\r\n\x1a\n")

        async def events() -> AsyncIterator[dict[str, Any]]:
            while (item := await incoming.get()) is not None:
                yield item

        transport.download = download
        transport.events = events  # type: ignore[method-assign]
        adapter = _adapter(tmp_path, transport)
        bus = MessageBus(runtime_root=tmp_path)
        adapter._bus = bus
        adapter._running = True
        bus.subscribe_topic(
            MessageType.USER_MESSAGE,
            lambda env: probe_published.set() if env.payload["channel_context"]["message_id"] == "om_probe" else None,
        )
        consumer = asyncio.create_task(adapter._run_event_consumer())
        try:
            await incoming.put(_event(
                chat_id="oc_a", message_id="om_img", message_type="image", content="[Image: img_1]",
            ))
            await asyncio.wait_for(downloading.wait(), timeout)
            clock[0] = 101.0
            await incoming.put(_event(chat_id="oc_a", message_id="om_queued_text", content="after image"))
            await incoming.put(_event(chat_id="oc_probe", message_id="om_probe", content="probe"))
            await asyncio.wait_for(probe_published.wait(), timeout)
            clock[0] = 103.5
            release.set()
            await incoming.put(None)
            await asyncio.wait_for(consumer, timeout)
            by_id = {m.payload["channel_context"]["message_id"]: m.metadata["lark_ingress"]
                     for m in bus.journal.undelivered()}
            assert by_id["om_queued_text"]["chat_queue_wait_ms"] == 2500
            records = [json.loads(r.message.removeprefix("lark_ingress "))
                       for r in caplog.records if r.message.startswith("lark_ingress ")]
            queued_log = next(r for r in records if r["message_id"] == "om_queued_text")
            assert queued_log["chat_queue_wait_ms"] == 2500
        finally:
            release.set()
            await incoming.put(None)
            consumer.cancel()
            await asyncio.gather(consumer, return_exceptions=True)
            await adapter.stop()
            await bus.shutdown()

    asyncio.run(main())


def test_user_id_notices_notify_and_post_block_in_place_status_replace(tmp_path: Path) -> None:
    from looper.agents.task_notice import Notice, NotifyChannel

    async def main() -> None:
        now = 100.0
        transport = StubTransport()
        resolved_chats: dict[str, str] = {}
        transport.user_chat_id = lambda uid: resolved_chats.get(uid)  # type: ignore[attr-defined]
        adapter = _adapter(tmp_path, transport)
        adapter._status._clock = lambda: now
        bus = MessageBus(runtime_root=tmp_path)
        adapter._bus = bus
        try:
            # 1. Notice sent to TargetKind.USER resolved via transport user_chat_id blocks in-place status edit.
            resolved_chats[OPEN_ID] = "oc_dm_api"
            adapter._correlation_chat["c_notice"] = "oc_dm_api"
            await adapter.deliver(_envelope(
                "c_notice", MessageType.STATUS_UPDATE, phase=True, activity="thinking", text="thinking",
            ))
            notice = Notice(NotifyChannel(adapter.channel_type), NotifyTarget(TargetKind.USER, OPEN_ID),
                            "task finished", adapter.channel_id)
            await adapter.deliver(MessageEnvelope.create(
                source=MANAGER_ADDRESS, target=channel_address(adapter.channel_type, adapter.channel_id),
                message_type=MessageType.CHAT_NOTICE, payload=notice.payload(),
            ))
            now = 102.0
            receipt = await adapter.deliver(_envelope("c_notice", MessageType.AGENT_REPLY, text="dm answer"))
            assert receipt.success
            assert [m for m, _ in transport.calls] == ["send", "send", "send", "edit"]
            assert transport.calls[2][1]["markdown"] == "dm answer"
            assert transport.calls[3][1]["text"].startswith("✅ 完成 · 用时 2s")

            # 2. notify("ou_...") and post(TargetKind.USER) also work via observed p2p inbound open_id -> chat_id map.
            resolved_chats.clear()
            transport.calls.clear()
            now = 200.0
            await adapter._handle_lark_event(_event(
                chat_id="oc_dm_obs", chat_type="p2p", sender_id=OTHER_ID, message_id="om_obs", content="hi",
            ))
            adapter._correlation_chat["c_notify"] = "oc_dm_obs"
            await adapter.deliver(_envelope(
                "c_notify", MessageType.STATUS_UPDATE, phase=True, activity="thinking", text="thinking",
            ))
            await adapter.notify(OTHER_ID, "reminder")
            now = 201.0
            receipt = await adapter.deliver(_envelope("c_notify", MessageType.AGENT_REPLY, text="answer 2"))
            assert receipt.success
            assert [m for m, _ in transport.calls] == ["send", "send", "send", "edit"]

            transport.calls.clear()
            now = 300.0
            adapter._correlation_chat["c_post"] = "oc_dm_obs"
            await adapter.deliver(_envelope(
                "c_post", MessageType.STATUS_UPDATE, phase=True, activity="thinking", text="thinking",
            ))
            await adapter.post(NotifyTarget(TargetKind.USER, OTHER_ID), "gate question")
            now = 301.0
            receipt = await adapter.deliver(_envelope("c_post", MessageType.AGENT_REPLY, text="answer 3"))
            assert receipt.success
            assert [m for m, _ in transport.calls] == ["send", "send", "send", "edit"]
        finally:
            await adapter.stop()
            await bus.shutdown()

    asyncio.run(main())


def test_pending_sent_threads_age_pruning_migration_and_healthcheck(tmp_path: Path) -> None:
    import sqlite3
    import time as _time
    from looper.agents.channels.lark_inbox import LarkInbox, PENDING_SENT_THREAD_MAX_AGE

    db_path = tmp_path / "inbox.sqlite3"
    # Seed a legacy database without created_at on pending_sent_threads.
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE pending_sent_threads (message_id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, parent_id TEXT NOT NULL)")
    conn.execute("INSERT INTO pending_sent_threads VALUES ('om_legacy', 'oc_1', 'om_p1')")
    conn.commit()
    conn.close()

    async def main() -> None:
        inbox = await LarkInbox.open(db_path)
        try:
            # Migration backfilled legacy row so it survives open and is visible in count.
            assert await inbox.pending_sent_thread_count() == 1
            assert await inbox.pending_sent_route("om_legacy") == ("oc_1", "om_p1")

            # No count cap: more than 1024 recent rows are all kept.
            now = _time.time()
            for idx in range(1_050):
                await inbox.defer_sent_thread(f"om_recent_{idx}", "oc_1", f"om_p_{idx}", at=now)
            assert await inbox.pending_sent_thread_count(at=now) == 1_051

            # Rows older than 7 days are pruned by age only, while rows within 7 days stay.
            await inbox.defer_sent_thread("om_stale", "oc_1", "om_p_stale", at=now - PENDING_SENT_THREAD_MAX_AGE - 10)
            assert await inbox.pending_sent_route("om_stale") is not None
            assert await inbox.pending_sent_thread_count(at=now) == 1_051
            assert await inbox.pending_sent_route("om_stale") is None

            # Healthcheck exposes pending_sent_threads count.
            adapter = _adapter(tmp_path, StubTransport())
            adapter._inbox = inbox
            assert adapter.healthcheck()["pending_sent_threads"] == 1_051
            await inbox.finish_sent_thread("om_legacy", "oc_1", "omt_1", now)
            assert adapter.healthcheck()["pending_sent_threads"] == 1_050
        finally:
            await inbox.close()

    asyncio.run(main())


def test_queued_non_fast_stop_and_catchup_stop_do_not_drop_queued_messages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time as _time
    from looper.agents.channels.chat_routing import ManagerRouteInfo, PoolMember, RouteAction, RouteDecision
    from looper.agents.channels.lark import _HistoryTime
    from looper.agents.channels.lark_cli import RECEIVE_EVENT

    async def _noop_observe(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr("looper.agents.channels.lark.observe_chat", _noop_observe)

    async def main() -> None:
        timeout = 2 * time_scale()
        # (a) A non-fast /stop ("@Alpha /stop" in a multi-manager chat, which is not recognized as fast-stop
        # until resolve_message_route strips "@Alpha") followed by a newer message queued before it finishes
        # must NOT bump _chat_stop_gen or drop the newer message.
        first_started, release_first = asyncio.Event(), asyncio.Event()
        probe_published = asyncio.Event()
        incoming: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        transport = StubTransport()

        async def download(message_id: str, ref: Any, part: Path, *, max_bytes: int) -> None:
            if message_id == "om_stop_with_img":
                first_started.set()
                await release_first.wait()
            part.write_bytes(b"\x89PNG\r\n\x1a\n")

        async def events() -> AsyncIterator[dict[str, Any]]:
            while (item := await incoming.get()) is not None:
                yield item

        transport.download = download
        transport.events = events  # type: ignore[method-assign]
        adapter = _adapter(tmp_path, transport)
        bus = MessageBus(runtime_root=tmp_path)
        adapter._bus = bus
        adapter._running = True
        bus.subscribe_topic(
            MessageType.USER_MESSAGE,
            lambda env: probe_published.set() if env.payload["channel_context"]["message_id"] == "om_probe" else None,
        )
        consumer = asyncio.create_task(adapter._run_event_consumer())
        try:
            adapter._resolve_chat = lambda cid, chat_id: RouteDecision(
                RouteAction.ADMIT, "manager-alpha", explicit=True,
                pool=(PoolMember("manager-alpha"), PoolMember("manager-beta")),
            ) if chat_id == "oc_mm" else RouteDecision(RouteAction.ADMIT, "manager")

            async def _load_mgrs(ids: Any) -> dict[str, ManagerRouteInfo]:
                return {
                    "manager-alpha": ManagerRouteInfo(id="manager-alpha", name="Alpha"),
                    "manager-beta": ManagerRouteInfo(id="manager-beta", name="Beta"),
                }

            async def _return_none(*args: Any, **kwargs: Any) -> None:
                return None

            async def _return_operator(*args: Any, **kwargs: Any) -> str:
                return OPEN_ID

            adapter._manager_info_loader = _load_mgrs
            adapter._manager_running = lambda _: True
            adapter._operator_id_loader = _return_operator
            adapter._route_lookup = _return_none
            adapter._gate_lookup = _return_none
            adapter._router_runner = _return_none
            adapter._route_recorder = _return_none

            # Queue slow image -> non-fast "@Alpha /stop" -> newer message "om_after" in oc_mm.
            await incoming.put(_event(
                chat_id="oc_mm", message_id="om_stop_with_img", message_type="image", content="[Image: img_1]",
            ))
            await asyncio.wait_for(first_started.wait(), timeout)
            await incoming.put(_event(chat_id="oc_mm", message_id="om_nonfast_stop", content="@Alpha /stop"))
            await incoming.put(_event(chat_id="oc_mm", message_id="om_after", content="@Alpha follow up"))
            await incoming.put(_event(chat_id="oc_probe", message_id="om_probe", content="probe"))
            await asyncio.wait_for(probe_published.wait(), timeout)

            # (b) While oc_mm has queued messages, a catchup /stop replayed via _handle_lark_event
            # must NOT bump _chat_stop_gen or drop the queued live messages.
            catchup_stop = {
                "type": RECEIVE_EVENT,
                "chat_id": "oc_mm",
                "chat_type": "p2p",
                "message_id": "om_catchup_stop",
                "message_type": "text",
                "sender_id": OPEN_ID,
                "sender_type": "user",
                "content": "/stop",
                "_catchup_created_at": _HistoryTime(_time.time()),
            }
            assert await adapter._handle_lark_event(catchup_stop) == "handled"
            assert adapter._chat_stop_gen.get("oc_mm", 0) == 0

            release_first.set()
            await incoming.put(None)
            await asyncio.wait_for(consumer, timeout)
            ids = [m.payload["channel_context"]["message_id"] for m in bus.journal.undelivered()]
            assert ids == ["om_probe", "om_catchup_stop", "om_stop_with_img", "om_nonfast_stop", "om_after"]
            assert adapter._chat_stop_gen.get("oc_mm", 0) == 0
        finally:
            release_first.set()
            await incoming.put(None)
            consumer.cancel()
            await asyncio.gather(consumer, return_exceptions=True)
            await adapter.stop()
            await bus.shutdown()

    asyncio.run(main())


def test_cli_transport_user_id_send_captures_chat_id_without_return_id_or_inbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from looper.agents.channels import lark_cli

    outputs = [
        b'{"ok": true, "data": {"message_id": "om_cli_u1", "chat_id": "oc_dm_cli"}}',
        b"",
    ]

    async def fake_run(argv: list[str], **kwargs: Any) -> bytes:
        return outputs.pop(0)

    monkeypatch.setattr(lark_cli, "run", fake_run)

    async def main() -> None:
        transport = CliTransport()
        assert transport.thread_inbox is None and transport.on_thread_activity is None
        res = await transport.send(user_id="ou_user_cli", text="hello", return_id=False)
        assert res is None
        assert transport.user_chat_id("ou_user_cli") == "oc_dm_cli"
        # Empty stdout (e.g. minimal CLI stand-in) succeeds without raising.
        assert await transport.send(user_id="ou_user_empty", text="hello", return_id=False) is None
        assert transport.user_chat_id("ou_user_empty") is None

    asyncio.run(main())
