"""Lark's binary event protocol against a local platform, without a real account."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator, Callable
from types import SimpleNamespace
from typing import Any

import pytest

from lark_platform_fake import FakeLarkPlatform
from looper.agents.channels import lark_stream
from looper.agents.channels.lark_api import LarkApi, LarkApiError
from looper.agents.channels.lark_stream import Frame, SeenEvents, stream_events


@pytest.mark.parametrize("frame", [
    Frame(),
    Frame(seq_id=150, log_id=2**63, service=42, method=1,
          headers=[("type", "event"), ("message_id", "m1"), ("type", "duplicate")],
          payload_encoding="json", payload_type="application/json", payload=b"", log_id_new="log-new"),
    Frame(seq_id=2**64 - 1, service=-1, method=1, payload=b"\x00\xff" * 100_000),
    Frame(headers=[("type", "事件"), ("trace_id", "追踪")], payload="你好".encode()),
])
def test_frame_round_trip(frame: Frame) -> None:
    assert Frame.decode(frame.encode()) == frame
    assert frame.header("missing") is None
    if frame.headers:
        assert frame.header(frame.headers[0][0]) == frame.headers[0][1]


def test_frame_matches_protobuf_wire_fields() -> None:
    encoded = (b"\x08\x96\x01\x10\x02\x18\x03\x20\x01"
               b"\x2a\x0d\x0a\x04type\x12\x05event"
               b"\x32\x04json\x3a\x04text\x42\x02{}\x4a\x03log")
    assert Frame.decode(encoded) == Frame(
        seq_id=150, log_id=2, service=3, method=1, headers=[("type", "event")],
        payload_encoding="json", payload_type="text", payload=b"{}", log_id_new="log")


@pytest.mark.parametrize("unknown", [
    b"\x50\x96\x01", b"\x59abcdefgh", b"\x62\x03abc", b"\x6dabcd",
    b"\x53\x58\x01\x54",
])
def test_frame_skips_unknown_wire_fields(unknown: bytes) -> None:
    frame = Frame(method=1, payload=b"event")
    assert Frame.decode(unknown + frame.encode() + unknown) == frame


@pytest.mark.parametrize("garbage", [
    b"\x00", b"\x08", b"\x08\x80", b"\x08" + b"\x80" * 11,
    b"\x42\x04abc", b"\x59abc", b"\x6dabc", b"\x56", b"\x2a\x04\x0a\x04ab",
    b"", b"\x08\x00", b"\x0a\x01x", b"\x28\x00", b"\x30\x00",
    b"\x2a\x02\x08\x00", b"\x2a\x03\x0a\x01k", b"\x32\x01\xff",
    b"\x08" + b"\xff" * 9 + b"\x02", b"\x53", b"\x53\x5c",
])
def test_frame_rejects_garbage_and_truncated_fields(garbage: bytes) -> None:
    with pytest.raises(ValueError):
        Frame.decode(garbage)


def test_seen_events_remembers_both_ids_even_for_a_duplicate() -> None:
    seen = SeenEvents()
    assert seen.first("event-1", "message-1")
    assert not seen.first("event-1", "message-2")
    assert not seen.first("event-2", "message-2")
    assert not seen.first("event-2", "message-3")
    assert seen.first("event-3", "message-4")


def test_seen_events_is_bounded_and_recent_duplicates_refresh_lru() -> None:
    seen = SeenEvents()
    for number in range(1000):
        assert seen.first(f"id-{number}")
    assert not seen.first("id-0")
    assert seen.first("id-1000")
    assert not seen.first("id-0")
    assert seen.first("id-1")


@contextlib.asynccontextmanager
async def _stream(fake: FakeLarkPlatform, **kwargs: Any) -> AsyncIterator[AsyncIterator[dict[str, Any]]]:
    api = LarkApi(fake.app_id, "test-secret", base_url=fake.base_url)
    events = stream_events(api, **kwargs)
    try:
        yield events
    finally:
        await events.aclose()
        await api.aclose()


@contextlib.asynccontextmanager
async def _memory_stream(monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> AsyncIterator[Any]:
    """Use platform message fixtures with an in-memory WebSocket boundary."""
    fake = FakeLarkPlatform()
    incoming = asyncio.Queue()

    class Server:
        async def send(self, raw: bytes) -> None:
            await incoming.put(raw)

    async def send_ack(raw: bytes) -> None:
        frame = Frame.decode(raw)
        fake.ack_frames.append(frame)
        fake.acks.append((frame.header("message_id"), json.loads(frame.payload)))
        await fake._notify()

    @contextlib.asynccontextmanager
    async def connect(*args: Any, **options: Any) -> AsyncIterator[Any]:
        fake.clients.add(Server())
        fake.connections += 1
        await fake._notify()
        yield SimpleNamespace(recv=incoming.get, send=send_ack)

    async def endpoint() -> tuple[str, dict]:
        return "ws://local.invalid/?service_id=7", {}

    monkeypatch.setattr(lark_stream, "connect", connect)
    events = stream_events(SimpleNamespace(stream_endpoint=endpoint), **kwargs)
    try:
        yield fake, events
    finally:
        await events.aclose()


async def _wait_until(predicate: Callable[[], bool]) -> None:
    async with asyncio.timeout(2):
        while not predicate():
            await asyncio.sleep(0.005)


def _event(*, event_id: str = "evt-1", message_id: str = "om_1", message_type: str = "text",
           content: str = '{"text":"hello"}') -> dict[str, Any]:
    return {"schema": "2.0", "header": {"event_id": event_id, "event_type": "im.message.receive_v1"},
            "event": {"sender": {"sender_id": {"open_id": "ou_sender"}, "sender_type": "user"},
                      "message": {"message_id": message_id, "chat_id": "oc_chat", "chat_type": "p2p",
                                  "message_type": message_type, "content": content}}}


def _event_frame(event: dict[str, Any], *, message_id: str = "wire-1", seq: int = 0,
                 total: int = 1, payload: bytes | None = None) -> Frame:
    return Frame(seq_id=17, log_id=23, service=42, method=1,
                 headers=[("type", "event"), ("message_id", message_id), ("trace_id", "trace-1"),
                          ("sum", str(total)), ("seq", str(seq))],
                 payload=json.dumps(event).encode() if payload is None else payload)


def test_message_is_flattened_and_acked_while_consumer_is_paused() -> None:
    async def main() -> None:
        async with FakeLarkPlatform() as fake, _stream(fake) as events:
            received = asyncio.create_task(anext(events))
            await fake.push_message(text="@_user_1 hi @_user_1", sender="ou_sender", chat_id="oc_group",
                                    chat_type="group", message_id="om_1", event_id="evt-1",
                                    mentions=[{"key": "@_user_1", "id": {"open_id": "ou_bot"}, "name": "Bot"}],
                                    parent_id="om_parent", root_id="om_root")
            event = await asyncio.wait_for(received, 2)
            await fake.wait_acks(1)
            assert event == {"type": "im.message.receive_v1", "event_id": "evt-1", "chat_id": "oc_group",
                             "chat_type": "group", "message_id": "om_1", "message_type": "text",
                             "sender_id": "ou_sender", "sender_type": "user",
                             "mentions": [{"id": "ou_bot", "key": "@_user_1", "name": "Bot"}],
                             "content": "@Bot hi @Bot", "reply_to": "om_parent", "root_id": "om_root"}
            assert fake.acks[0][1] == {"code": 200}
            assert int(fake.ack_frames[0].header("biz_rt")) >= 0
            await fake.push_message(text="while consumer is paused", message_id="om_2", event_id="evt-2")
            await fake.wait_acks(2)
            assert (await anext(events))["content"] == "while consumer is paused"
    asyncio.run(main())


def test_paused_consumer_bounds_queue_and_counts_drops(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    queues = []
    queue_type = asyncio.Queue

    class TrackingQueue(queue_type):
        peak = 0

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            queues.append(self)

        def put_nowait(self, item: Any) -> None:
            super().put_nowait(item)
            self.peak = max(self.peak, self.qsize())

    monkeypatch.setattr(lark_stream.asyncio, "Queue", TrackingQueue)
    caplog.set_level(logging.WARNING, logger=lark_stream.__name__)

    async def main() -> None:
        stats = lark_stream.StreamStats()
        async with _memory_stream(monkeypatch, stats=stats) as (fake, events):
            first = asyncio.create_task(anext(events))
            await fake.push_message(text="start", event_id="start", message_id="start")
            await asyncio.wait_for(first, 2)
            for number in range(300):
                await fake.push_message(text="private-overflow-content", sender="private-overflow-sender",
                                        event_id=f"event-{number}", message_id=f"message-{number}")
            await fake.wait_acks(301)
            await _wait_until(lambda: stats.dropped == 200)
            queue = next(queue for queue in queues if queue.maxsize == 100)
            assert queue.qsize() == queue.peak == 100
            codes = [payload["code"] for _, payload in fake.acks]
            assert codes.count(200) == 101
            assert codes.count(500) == 200
            warnings = [record for record in caplog.records if record.name == lark_stream.__name__]
            assert len(warnings) == 3
            assert "private-overflow-content" not in caplog.text
            assert "private-overflow-sender" not in caplog.text
    asyncio.run(main())


def test_queue_full_does_not_ack_200_or_mark_seen_and_accepts_redelivery(monkeypatch: pytest.MonkeyPatch) -> None:
    async def main() -> None:
        seen = SeenEvents()
        stats = lark_stream.StreamStats()
        async with _memory_stream(monkeypatch, seen=seen, stats=stats) as (fake, events):
            first = asyncio.create_task(anext(events))
            await fake.push_message(text="start", event_id="evt-start", message_id="msg-start")
            await asyncio.wait_for(first, 2)
            for number in range(100):
                await fake.push_message(text=f"fill-{number}", event_id=f"evt-fill-{number}",
                                        message_id=f"msg-fill-{number}")
            await fake.wait_acks(101)
            # Queue is now full: next message must get 500 (not 200) and must NOT be recorded in seen.
            await fake.push_message(text="operator-msg", event_id="evt-overflow", message_id="msg-overflow")
            await fake.wait_acks(102)
            assert fake.acks[-1][1] == {"code": 500}
            assert stats.dropped == 1
            assert not seen.seen("evt-overflow", "msg-overflow")
            # Free one slot and redeliver the exact same event_id/message_id: it must be accepted and ACKed 200.
            assert (await asyncio.wait_for(anext(events), 2))["content"] == "fill-0"
            await fake.push_message(text="operator-msg", event_id="evt-overflow", message_id="msg-overflow")
            await fake.wait_acks(103)
            assert fake.acks[-1][1] == {"code": 200}
            assert seen.seen("evt-overflow", "msg-overflow")
            drained = [await asyncio.wait_for(anext(events), 2) for _ in range(100)]
            assert drained[-1]["content"] == "operator-msg"

    asyncio.run(main())


def test_prefilter_drops_noise_before_queue_without_starving_relevant_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def main() -> None:
        seen = SeenEvents()
        stats = lark_stream.StreamStats()

        def only_dm_or_mentioned(event: dict[str, Any]) -> bool:
            if event.get("chat_type") == "group":
                return any(m.get("id") == "ou_bot" for m in event.get("mentions") or [])
            return event.get("chat_type") == "p2p"

        async with _memory_stream(monkeypatch, seen=seen, stats=stats, prefilter=only_dm_or_mentioned) as (fake, events):
            first = asyncio.create_task(anext(events))
            # Push 200 irrelevant group chatter messages (would overflow the 100-slot queue if not prefiltered).
            for number in range(200):
                await fake.push_message(text=f"chatter-{number}", chat_id="oc_busy_group", chat_type="group",
                                        event_id=f"evt-noise-{number}", message_id=f"msg-noise-{number}")
            await fake.push_message(text="important dm", chat_id="oc_dm", chat_type="p2p",
                                    event_id="evt-dm", message_id="msg-dm")
            await fake.push_message(text="@_user_1 ping", chat_id="oc_busy_group", chat_type="group",
                                    mentions=[{"key": "@_user_1", "id": {"open_id": "ou_bot"}, "name": "Bot"}],
                                    event_id="evt-mention", message_id="msg-mention")
            await fake.wait_acks(202)
            assert stats.dropped == 0
            assert all(payload == {"code": 200} for _, payload in fake.acks)
            assert (await asyncio.wait_for(first, 2))["message_id"] == "msg-dm"
            assert (await asyncio.wait_for(anext(events), 2))["message_id"] == "msg-mention"

    asyncio.run(main())


@pytest.mark.parametrize("message_type", ["text", "post"])
def test_admission_reduces_refused_event_before_queueing(monkeypatch: pytest.MonkeyPatch,
                                                        message_type: str) -> None:
    calls = []
    queued = []
    queue_type = asyncio.Queue

    class TrackingQueue(queue_type):
        def put_nowait(self, item: Any) -> None:
            if isinstance(item, dict):
                queued.append(item.copy())
            super().put_nowait(item)

    monkeypatch.setattr(lark_stream.asyncio, "Queue", TrackingQueue)

    def admit(event: dict[str, Any]) -> bool:
        calls.append(event["sender_id"])
        return event["sender_id"] == "allowed"

    async def main() -> None:
        async with _memory_stream(monkeypatch, admit=admit) as (fake, events):
            received = asyncio.create_task(anext(events))
            content = ({"text": "private refused text"} if message_type == "text"
                       else {"content": [[{"tag": "text", "text": "private refused text"}]]})
            refused_event = _event(message_type=message_type, content=json.dumps(content))
            refused_event["event"]["sender"]["sender_id"]["open_id"] = "refused"
            refused_event["event"]["message"].update({"parent_id": "parent", "root_id": "root",
                                                     "mentions": [{"id": {"open_id": "bot"}, "name": "Bot"}]})
            await fake.push_frame(_event_frame(refused_event))
            refused = await asyncio.wait_for(received, 2)
            assert refused == {"type": "im.message.receive_v1", "event_id": "evt-1", "message_id": "om_1",
                               "chat_id": "oc_chat", "chat_type": "p2p", "sender_id": "refused",
                               "sender_type": "user", "mentions": [{"id": "bot", "key": "", "name": "Bot"}],
                               "message_type": message_type, "content": "", "admitted": False}
            assert queued[0] == refused
            await fake.push_message(text="allowed text", sender="allowed", event_id="evt-2", message_id="om_2",
                                    parent_id="parent", root_id="root")
            await fake.wait_acks(2)
            admitted = await anext(events)
            assert admitted["content"] == "allowed text"
            assert admitted["reply_to"] == "parent" and admitted["root_id"] == "root"
            assert queued[1] == admitted
            assert calls == ["refused", "allowed"]
    asyncio.run(main())


def test_fragment_count_and_empty_payloads_are_rejected() -> None:
    fragments = lark_stream._Fragments()
    with pytest.raises(ValueError):
        fragments.add(_event_frame({}, total=65, payload=b"a"))
    for number in range(10_000):
        with pytest.raises(ValueError):
            fragments.add(_event_frame({}, message_id=f"empty-{number}", total=2, payload=b""))
    assert not fragments._groups


def test_assembled_fragment_bytes_cannot_cross_group_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lark_stream, "_MAX_BYTES", 8)
    fragments = lark_stream._Fragments()
    assert fragments.add(_event_frame({}, total=2, payload=b"12345")) is None
    with pytest.raises(ValueError, match="assembled frame is too large"):
        fragments.add(_event_frame({}, seq=1, total=2, payload=b"6789"))
    assert not fragments._groups


def test_global_fragment_cap_evicts_oldest_group(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lark_stream, "_MAX_BYTES", 8)
    fragments = lark_stream._Fragments()
    for key in ("oldest", "middle", "newest"):
        assert fragments.add(_event_frame({}, message_id=key, total=2, payload=b"123456")) is None
    assert list(fragments._groups) == ["middle", "newest"]
    assert fragments.add(_event_frame({}, message_id="middle", total=2, seq=1, payload=b"x")) == b"123456x"


def test_repeated_fragment_sequence_adjusts_assembled_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lark_stream, "_MAX_BYTES", 8)
    fragments = lark_stream._Fragments()
    assert fragments.add(_event_frame({}, total=2, payload=b"123456")) is None
    assert fragments._bytes == 6
    assert fragments.add(_event_frame({}, total=2, payload=b"1234")) is None
    assert fragments._bytes == 4
    assert fragments.add(_event_frame({}, total=2, seq=1, payload=b"5678")) == b"12345678"
    assert not fragments._groups
    assert fragments._bytes == 0


@pytest.mark.parametrize(("message_type", "content", "expected"), [
    ("text", "not JSON", ""), ("text", "[]", ""), ("text", "{}", ""),
    ("image", '{"image_key":"img_1"}', '[Image: img_1]'),
    ("sticker", '{}', '[Sticker]'),
    ("file", '{"file_key":"file_1"}', '<file key="file_1" name="file_1"/>'),
    ("audio", '{"file_key":"file_1"}', '<audio key="file_1"/>'),
    ("video", '{"file_key":"file_1","file_name":"clip.mp4"}',
     '<video key="file_1" name="clip.mp4"/>'),
    ("share_chat", '{}', '[share_chat]'),
    ("post", 'not JSON', ''),
])
def test_content_fallback_and_absent_thread_fields(message_type: str, content: str, expected: str) -> None:
    async def main() -> None:
        async with FakeLarkPlatform() as fake, _stream(fake) as events:
            received = asyncio.create_task(anext(events))
            await fake.push_frame(_event_frame(_event(message_type=message_type, content=content)))
            event = await asyncio.wait_for(received, 2)
            await fake.wait_acks(1)
            assert event["content"] == expected
            assert not {"reply_to", "root_id", "thread_id"} & event.keys()
    asyncio.run(main())


def test_post_renders_mentions_styles_code_and_escaped_attachments() -> None:
    post = {"title": "Weekly", "content": [[
        {"tag": "at", "user_id": "@_user_1", "user_name": ""},
        {"tag": "text", "text": "Hello", "style": ["lineThrough", "underline", "italic", "bold"]},
        {"tag": "a", "text": "Spec", "href": "https://example.com/spec"},
        {"tag": "img", "image_key": "img_1"},
    ], [{"tag": "code_block", "language": "go", "text": "    fmt.Println(1)\n\n    return"}]],
        "files": [{"file_key": "file_1", "file_name": 'a "q"\n\\.pdf'},
                  {"file_key": "folder_1", "file_name": "folder", "is_folder": True}]}
    event = _event(message_type="post", content=json.dumps(post))
    event["event"]["message"]["mentions"] = [
        {"id": {"open_id": "ou_bot"}, "key": "@_user_1", "name": "HelperBot"}]
    flat = lark_stream._flat_event(json.dumps(event).encode())
    assert flat is not None
    assert flat["content"] == (
        'Weekly\n@HelperBot~~<u>***Hello***</u>~~[Spec](https://example.com/spec)![Image](img_1)\n\n'
        '```go\n    fmt.Println(1)\n\n    return\n```\n'
        '<file key="file_1" name="a \\"q\\"\\n\\\\.pdf"/>\n'
        '<folder key="folder_1" name="folder"/>')


@pytest.mark.parametrize(("post", "expected"), [
    ({"en_us": {"title": "English"}, "zh_cn": {"title": "中文"}}, "中文"),
    ({"z": {"title": "last"}, "a": {"title": "first"}}, "first"),
    ({"content": [[{"tag": "text", "text": "old"}]],
      "content_v2": [[{"tag": "md", "text": "**new**"}]]}, "**new**"),
    ({"content": [[{"tag": "at", "user_id": "all"},
                    {"tag": "at", "user_id": "ou_person", "user_name": "Name"},
                    {"tag": "at", "user_id": "missing"}]]},
     '<at user_id="all"></at>@Name@missing'),
    ({"content": [[{"tag": "emotion", "emoji_type": "SMILE"},
                    {"tag": "media", "file_key": "file_2"},
                    {"tag": "hr"}, {"tag": "unknown", "text": "fallback"}]]},
     ':SMILE:[Media: file_2]\n---\nfallback'),
    ({}, "[Rich text message]"),
])
def test_post_locales_and_element_fallbacks(post: dict, expected: str) -> None:
    flat = lark_stream._flat_event(json.dumps(_event(message_type="post", content=json.dumps(post))).encode())
    assert flat is not None and flat["content"] == expected


def test_a_reply_in_a_thread_keeps_its_parent_root_and_thread() -> None:
    event = _event()
    event["event"]["message"].update(parent_id="om_parent", root_id="om_root", thread_id="omt_thread")
    flat = lark_stream._flat_event(json.dumps(event).encode())
    assert flat is not None
    assert (flat["reply_to"], flat["root_id"], flat["thread_id"]) == ("om_parent", "om_root", "omt_thread")


@pytest.mark.parametrize(("card", "expected"), [
    ({"title": "Build failed", "elements": [[{"tag": "text", "text": "step 3"}, {"tag": "a", "text": "logs"}]]},
     "Build failed\nstep 3\nlogs"),
    ({"header": {"title": {"tag": "plain_text", "content": "Deploy"}},
      "body": {"elements": [{"tag": "markdown", "content": "**done**"}]}}, "Deploy\n**done**"),
    ({"elements": [[{"tag": "img", "image_key": "img_1"}]]}, "[card message]"),
])
def test_a_card_becomes_a_message_with_its_title_and_text(card: dict[str, Any], expected: str) -> None:
    flat = lark_stream._flat_event(json.dumps(_event(message_type="interactive", content=json.dumps(card))).encode())
    assert flat is not None and flat["message_type"] == "interactive" and flat["content"] == expected


def test_cards_other_events_and_duplicate_events_are_acked_without_yielding() -> None:
    async def main() -> None:
        async with FakeLarkPlatform() as fake, _stream(fake) as events:
            first = asyncio.create_task(anext(events))
            await fake.push_message(text="first", event_id="evt-first", message_id="om_first")
            assert (await asyncio.wait_for(first, 2))["content"] == "first"
            next_event = asyncio.create_task(anext(events))
            await fake.push_frame(Frame(method=1, headers=[("type", "card"), ("message_id", "card-1")],
                                        payload=b"not an event"))
            await fake.push_frame(_event_frame({"header": {"event_type": "contact.user.updated_v3"}, "event": {}},
                                               message_id="other-1"))
            await fake.push_message(text="duplicate event", event_id="evt-first", message_id="om_changed")
            await fake.push_message(text="duplicate message", event_id="evt-changed", message_id="om_first")
            await fake.wait_acks(5)
            assert not next_event.done()
            await fake.push_message(text="next", event_id="evt-next", message_id="om_next")
            assert (await asyncio.wait_for(next_event, 2))["content"] == "next"
            await fake.wait_acks(6)
            assert all(payload == {"code": 200} for _, payload in fake.acks)
    asyncio.run(main())


def test_split_payload_acks_each_part_before_reassembly() -> None:
    async def main() -> None:
        async with FakeLarkPlatform() as fake, _stream(fake) as events:
            received = asyncio.create_task(anext(events))
            payload = json.dumps(_event(content=json.dumps({"text": "你好" * 20})), ensure_ascii=False).encode()
            pieces = [payload[:19], payload[19:127], payload[127:]]
            for ack_count, index in enumerate((2, 0), start=1):
                await fake.push_frame(_event_frame({}, message_id="split-1", seq=index, total=3,
                                                   payload=pieces[index]))
                await fake.wait_acks(ack_count)
                assert not received.done()
            await fake.push_frame(_event_frame({}, message_id="split-1", seq=1, total=3, payload=pieces[1]))
            assert (await asyncio.wait_for(received, 2))["content"] == "你好" * 20
            await fake.wait_acks(3)
            assert [message_id for message_id, _ in fake.acks] == ["split-1"] * 3
            for frame in fake.ack_frames:
                assert (frame.seq_id, frame.log_id, frame.service, frame.method) == (17, 23, 42, 1)
                assert frame.header("trace_id") == "trace-1"
                assert int(frame.header("biz_rt")) >= 0
    asyncio.run(main())


def test_fake_split_message_reassembles_three_frames() -> None:
    async def main() -> None:
        async with FakeLarkPlatform() as fake, _stream(fake) as events:
            received = asyncio.create_task(anext(events))
            await fake.push_message(text="split message", split=3)
            assert (await asyncio.wait_for(received, 2))["content"] == "split message"
            await fake.wait_acks(3)
    asyncio.run(main())


def test_client_sends_protocol_pings_and_applies_pong_config() -> None:
    async def main() -> None:
        async with FakeLarkPlatform() as fake:
            fake.ping_interval = 0.04
            async with _stream(fake) as events:
                received = asyncio.create_task(anext(events))
                await _wait_until(lambda: fake.pings >= 1)
                await fake.push_frame(Frame(method=0, headers=[("type", "pong")],
                                            payload=json.dumps({"PingInterval": 0.4}).encode()))
                await fake.push_message(text="config processed")
                await asyncio.wait_for(received, 2)
                await fake.wait_acks(1)
                count = fake.pings
                received = asyncio.create_task(anext(events))
                try:
                    await asyncio.sleep(0.15)
                    assert fake.pings <= count + 1
                    await _wait_until(lambda: fake.pings > count + 1)
                finally:
                    received.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await received
    asyncio.run(main())


def test_ping_override_beats_server_interval() -> None:
    async def main() -> None:
        async with FakeLarkPlatform() as fake, _stream(fake, ping_interval=0.05) as events:
            received = asyncio.create_task(anext(events))
            try:
                await _wait_until(lambda: fake.pings >= 2)
                assert not received.done()
                assert all((frame.seq_id, frame.log_id, frame.service, frame.method) == (0, 0, 7, 0)
                           and frame.header("type") == "ping" for frame in fake.ping_frames)
            finally:
                received.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await received
    asyncio.run(main())


def test_connection_drop_and_reconnect_keep_seen_ids() -> None:
    async def main() -> None:
        async with FakeLarkPlatform() as fake:
            seen = SeenEvents()
            async with _stream(fake, seen=seen) as events:
                received = asyncio.create_task(anext(events))
                await fake.push_message(text="first", event_id="evt-first", message_id="om_first")
                assert (await asyncio.wait_for(received, 2))["content"] == "first"
                received = asyncio.create_task(anext(events))
                await fake.drop_connections()
                try:
                    await asyncio.wait_for(received, 2)
                except (ConnectionError, LarkApiError, StopAsyncIteration):
                    pass
                else:
                    pytest.fail("a dropped connection yielded a message")
            await _wait_until(lambda: not fake.clients)
            async with _stream(fake, seen=seen) as events:
                received = asyncio.create_task(anext(events))
                await fake.push_message(text="redelivery", event_id="evt-first", message_id="om_first")
                await fake.wait_acks(2)
                assert not received.done()
                await fake.push_message(text="second", event_id="evt-second", message_id="om_second")
                assert (await asyncio.wait_for(received, 2))["content"] == "second"
                assert fake.connections == 2
    asyncio.run(main())


def test_normal_server_close_finishes_iterator() -> None:
    async def main() -> None:
        async with FakeLarkPlatform() as fake, _stream(fake) as events:
            received = asyncio.create_task(anext(events))
            await _wait_until(lambda: fake.connections == 1)
            await asyncio.gather(*(client.close(code=1000) for client in tuple(fake.clients)))
            with pytest.raises(StopAsyncIteration):
                await asyncio.wait_for(received, 2)
    asyncio.run(main())


def test_half_open_connection_without_frames_times_out() -> None:
    async def main() -> None:
        async with FakeLarkPlatform() as fake:
            fake.respond_pings = False
            async with _stream(fake, ping_interval=0.04) as events:
                with pytest.raises(ConnectionError):
                    await asyncio.wait_for(anext(events), 1)
                assert fake.pings >= 1
    asyncio.run(main())


def test_endpoint_refusal_keeps_platform_code() -> None:
    async def main() -> None:
        async with FakeLarkPlatform() as fake, _stream(fake) as events:
            fake.refuse_endpoint(10003, "invalid param")
            with pytest.raises(LarkApiError, match="invalid param") as caught:
                await anext(events)
            assert caught.value.code == 10003
            assert fake.connections == 0
    asyncio.run(main())


def test_cancellation_closes_socket_and_stops_ping_task() -> None:
    async def main() -> None:
        async with FakeLarkPlatform() as fake, _stream(fake, ping_interval=0.04) as events:
            received = asyncio.create_task(anext(events))
            await _wait_until(lambda: fake.pings >= 1)
            received.cancel()
            with pytest.raises(asyncio.CancelledError):
                await received
            await _wait_until(lambda: not fake.clients)
            count = fake.pings
            await asyncio.sleep(0.12)
            assert fake.pings == count
    asyncio.run(main())


def test_stream_logs_never_contain_payload_secret_or_ticket(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="looper.agents.channels.lark_stream")
    caplog.set_level(logging.DEBUG, logger="websockets.client")

    async def main() -> None:
        async with FakeLarkPlatform() as fake, _stream(fake) as events:
            received = asyncio.create_task(anext(events))
            await fake.push_message(text="private-message-sentinel")
            await asyncio.wait_for(received, 2)
            await fake.wait_acks(1)
            assert "test-secret" not in caplog.text
            assert fake.ws_url not in caplog.text
            assert "ticket=" not in caplog.text
            assert "private-message-sentinel" not in caplog.text
    asyncio.run(main())


def test_pending_fragment_groups_are_bounded() -> None:
    async def main() -> None:
        async with FakeLarkPlatform() as fake, _stream(fake) as events:
            received = asyncio.create_task(anext(events))
            payload = json.dumps(_event()).encode()
            midpoint = len(payload) // 2
            for number in range(33):
                await fake.push_frame(_event_frame({}, message_id=f"partial-{number}", total=2,
                                                   payload=payload[:midpoint]))
            await fake.wait_acks(33)
            await fake.push_frame(_event_frame({}, message_id="partial-0", seq=1, total=2,
                                               payload=payload[midpoint:]))
            await fake.wait_acks(34)
            assert not received.done()
            await fake.push_message(text="fresh complete event")
            assert (await asyncio.wait_for(received, 2))["content"] == "fresh complete event"
    asyncio.run(main())


def test_malformed_event_payload_is_acked_and_does_not_block_later_messages() -> None:
    async def main() -> None:
        async with FakeLarkPlatform() as fake, _stream(fake) as events:
            received = asyncio.create_task(anext(events))
            for index, payload in enumerate((b"not JSON", b"[]", b"\xff")):
                await fake.push_frame(_event_frame({}, message_id=f"malformed-{index}", payload=payload))
            await fake.wait_acks(3)
            assert not received.done()
            await fake.push_message(text="valid after malformed")
            assert (await asyncio.wait_for(received, 2))["content"] == "valid after malformed"
    asyncio.run(main())


def test_expired_fragment_group_cannot_reassemble(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [100.0]
    monkeypatch.setattr(lark_stream, "time", SimpleNamespace(monotonic=lambda: now[0]))

    async def main() -> None:
        async with FakeLarkPlatform() as fake, _stream(fake) as events:
            received = asyncio.create_task(anext(events))
            payload = json.dumps(_event()).encode()
            midpoint = len(payload) // 2
            await fake.push_frame(_event_frame({}, message_id="expired", total=2, payload=payload[:midpoint]))
            await fake.wait_acks(1)
            now[0] += 5.1
            await fake.push_frame(_event_frame({}, message_id="expired", seq=1, total=2,
                                               payload=payload[midpoint:]))
            await fake.wait_acks(2)
            assert not received.done()
            await fake.push_message(text="fresh after expired group")
            assert (await asyncio.wait_for(received, 2))["content"] == "fresh after expired group"
    asyncio.run(main())


def test_unknown_and_broken_frames_do_not_block_later_messages() -> None:
    async def main() -> None:
        async with FakeLarkPlatform() as fake, _stream(fake) as events:
            received = asyncio.create_task(anext(events))
            await fake.wait_connections()
            for raw in ("text frame", b"\x08\x80", Frame(method=9).encode(),
                        Frame(headers=[("type", "unknown")]).encode(),
                        Frame(headers=[("type", "pong")], payload=b"invalid JSON").encode()):
                await asyncio.gather(*(client.send(raw) for client in tuple(fake.clients)))
            await fake.push_message(text="after ignored frames")
            assert (await asyncio.wait_for(received, 2))["content"] == "after ignored frames"
            await fake.wait_acks(1)
            assert len(fake.acks) == 1
    asyncio.run(main())


def _answer(ack: dict[str, Any]) -> Any:
    import base64

    return json.loads(base64.b64decode(ack["data"])) if "data" in ack else None


def test_a_card_press_is_answered_in_its_acknowledgement_and_never_yielded() -> None:
    """A card press rides the same long connection as an ``event`` frame (``card.action.trigger``): its answer
    goes in the frame's acknowledgement as the official SDK sends it (``data``, base64 JSON), once per event."""
    presses: list[dict[str, Any]] = []

    async def on_card(event: dict[str, Any]) -> dict[str, Any]:
        presses.append(event)
        return {"toast": {"type": "success", "content": "已确认"}}

    async def main() -> None:
        async with FakeLarkPlatform() as fake, _stream(fake, on_card=on_card) as events:
            following = asyncio.create_task(anext(events))
            await fake.push_card_action("tok:confirm", operator="ou_a", chat_id="oc_dm", message_id="om_card",
                                        event_id="ev-card", frame_id="card-1")
            await fake.push_card_action("tok:confirm", event_id="ev-card", frame_id="card-2")  # redelivered
            await fake.push_event({"schema": "2.0", "header": {"event_id": "ev-foreign",  # a card Looper did not make
                                   "event_type": "card.action.trigger"},
                                   "event": {"action": {"tag": "button", "value": {"key": "v"}}}}, message_id="card-3")
            await fake.wait_acks(3)
            await fake.push_message(text="after", message_id="om_after")
            assert (await asyncio.wait_for(following, 2))["content"] == "after"
            await fake.wait_acks(4)
            acks = dict((frame, payload) for frame, payload in fake.acks)
            assert set(acks["card-1"]) == {"code", "headers", "data"} and acks["card-1"]["code"] == 200
            assert _answer(acks["card-1"]) == {"toast": {"type": "success", "content": "已确认"}}
            assert acks["card-2"] == acks["card-3"] == acks["om_after"] == {"code": 200}
            assert presses == [{"type": "card.action.trigger", "event_id": "ev-card", "operator_id": "ou_a",
                                "chat_id": "oc_dm", "message_id": "om_card", "value": "tok:confirm"}]
    asyncio.run(main())


def test_a_card_press_answered_too_late_or_failing_gets_a_plain_acknowledgement(
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lark_stream, "CARD_ANSWER_SECONDS", 0.05)

    async def on_card(event: dict[str, Any]) -> dict[str, Any]:
        if event["value"] == "slow:x":
            await asyncio.sleep(1)
        raise RuntimeError("broken")

    async def main() -> None:
        async with FakeLarkPlatform() as fake, _stream(fake, on_card=on_card) as events:
            pending = asyncio.create_task(anext(events))
            await fake.push_card_action("slow:x", frame_id="card-slow")
            await fake.push_card_action("fail:x", frame_id="card-fail")
            await fake.wait_acks(2)
            assert sorted(fake.acks) == [("card-fail", {"code": 200}), ("card-slow", {"code": 200})]
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
    asyncio.run(main())


def test_a_frame_of_the_old_card_callback_is_acknowledged_and_logged_once(caplog: pytest.LogCaptureFixture) -> None:
    async def main() -> None:
        async with FakeLarkPlatform() as fake, _stream(fake, on_card=None) as events:
            pending = asyncio.create_task(anext(events))
            for number in range(2):
                await fake.push_frame(Frame(method=1, headers=[("type", "card"), ("message_id", f"card-{number}")],
                                            payload=b"{}"))
            await fake.wait_acks(2)
            assert [payload for _, payload in fake.acks] == [{"code": 200}, {"code": 200}]
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
    with caplog.at_level(logging.INFO, logger="looper.agents.channels.lark_stream"):
        asyncio.run(main())
    assert [r.message for r in caplog.records if "old card callback" in r.message] == [
        "Lark stream ignored a frame of the old card callback; card buttons are answered as card.action.trigger "
        "events"]


def test_persist_runs_before_200_ack_and_failure_returns_500(monkeypatch: pytest.MonkeyPatch) -> None:
    async def main() -> None:
        seen = SeenEvents()
        order: list[str] = []
        fail_next = [True]

        async def persist(event: dict[str, Any]) -> bool:
            order.append(f"persist:{event['message_id']}")
            if fail_next[0]:
                fail_next[0] = False
                raise RuntimeError("sqlite busy")
            return True

        connected = asyncio.Event()
        async with _memory_stream(monkeypatch, seen=seen, persist=persist, connected=connected) as (fake, events):
            first = asyncio.create_task(anext(events))
            await asyncio.wait_for(connected.wait(), 2)
            # First delivery fails persistence -> 500 ACK, not marked seen, not yielded.
            await fake.push_message(text="important", event_id="evt-p1", message_id="msg-p1")
            await fake.wait_acks(1)
            assert fake.acks[-1][1] == {"code": 500}
            assert not seen.seen("evt-p1", "msg-p1")
            assert not first.done()
            # Redelivery persists cleanly -> 200 ACK and yielded.
            await fake.push_message(text="important", event_id="evt-p1", message_id="msg-p1")
            await fake.wait_acks(2)
            assert fake.acks[-1][1] == {"code": 200}
            got = await asyncio.wait_for(first, 2)
            assert got["message_id"] == "msg-p1"
            assert order == ["persist:msg-p1", "persist:msg-p1"]
        assert not connected.is_set()

    asyncio.run(main())
