"""Wave IM-3 tests: Telegram live streaming, typing heartbeats, group reactions, deduped inbox, concurrent outbound, steer."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from looper.agents import chat_settings
from looper.agents.bus import MessageBus
from looper.agents.channels.allowlist import SenderAllowlist
from looper.agents.channels.answer_delivery import journal_answer
from looper.agents.channels.chat_routing import RouteAction, RouteDecision
from looper.agents.channels.telegram import (
    DEFAULT_CONCURRENT_UPDATES,
    TelegramChannelAdapter,
)
from looper.agents.channels.telegram_inbox import TelegramInbox
from looper.agents.channels.telegram_stream import (
    DEFAULT_THROTTLE_INTERVAL_SEC,
    MAX_STREAM_PREVIEW_CHARS,
    TelegramStreamTracker,
    TelegramTypingTracker,
)
from looper.agents.message import (
    MANAGER_ADDRESS,
    MessageEnvelope,
    MessageType,
    channel_address,
)


def _envelope(
    message_type: MessageType,
    payload: dict[str, Any],
    *,
    correlation_id: str = "corr-1",
    chat_id: str | None = None,
    message_id: str = "msg-1",
) -> MessageEnvelope:
    metadata: dict[str, Any] = {}
    if chat_id is not None:
        metadata["reply_route"] = {"chat_id": chat_id}
    return MessageEnvelope(
        message_id=message_id,
        correlation_id=correlation_id,
        timestamp="2026-01-01T00:00:00Z",
        source=MANAGER_ADDRESS,
        target=channel_address("telegram"),
        message_type=message_type,
        payload=payload,
        metadata=metadata,
    )


def _tg_update(
    *,
    update_id: int = 1,
    user_id: int = 7,
    chat_id: int = 7,
    chat_type: str = "private",
    message_id: int = 10,
    text: str = "hello",
) -> Any:
    return SimpleNamespace(
        update_id=update_id,
        effective_user=SimpleNamespace(id=user_id, username="operator", is_bot=False),
        effective_chat=SimpleNamespace(id=chat_id, type=chat_type),
        message=SimpleNamespace(
            message_id=message_id,
            text=text,
            reply_to_message=None,
            sender_chat=None,
            entities=(),
            reply_text=AsyncMock(),
        ),
    )


# --- 1. TelegramStreamTracker unit & integration tests ---


def test_stream_tracker_thinking_tool_delta_and_in_place_single_message_finalize() -> None:
    async def run() -> None:
        now = 100.0
        sent: list[tuple[int, str, bool, int | None]] = []
        edits: list[tuple[int, str, str, bool]] = []

        async def send(chat_id: int, text: str, formatted: bool, reply_to: int | None) -> str:
            sent.append((chat_id, text, formatted, reply_to))
            return f"m-{len(sent)}"

        async def edit(chat_id: int, message_id: str, text: str, formatted: bool) -> None:
            edits.append((chat_id, message_id, text, formatted))

        tracker = TelegramStreamTracker(
            send=send,
            edit=edit,
            throttle_seconds=0.8,
            clock=lambda: now,
        )

        # Long thinking_delta -> concise tail-truncated preview (<= ~120 chars + prefix).
        long_thought = "step " + ("reasoning-token-" * 20) + "FINAL_THOUGHT"
        assert await tracker.handle_status("c1", 7, {"kind": "thinking_delta", "text": long_thought})
        assert len(sent) == 1
        assert sent[0][1].startswith("💭 思考中：…")
        assert sent[0][1].endswith("FINAL_THOUGHT")
        assert len(sent[0][1]) <= 130
        assert sent[0][2] is False  # status-only preview stays plain text

        # Advance past 0.8s throttle; tool_start shows 🔧 <tool_name> immediately.
        now += 0.85
        assert await tracker.handle_status("c1", 7, {"kind": "tool_start", "name": "Read"})
        assert len(edits) == 1
        assert edits[-1][2] == "🔧 Read"

        # Answer text arrives -> hides thinking_delta and clears stale tool banner.
        now += 0.85
        assert await tracker.handle_status("c1", 7, {"kind": "delta", "text": "Part 1. "})
        assert len(edits) == 2
        assert "💭" not in edits[-1][2]
        assert edits[-1][2] == "Part 1. "

        # A subsequent tool call mid-stream shows 🔧 Grep above accumulated text until text resumes.
        now += 0.85
        assert await tracker.handle_status("c1", 7, {"kind": "tool_start", "name": "Grep"})
        assert edits[-1][2] == "🔧 Grep\n\nPart 1. "

        now += 0.85
        assert await tracker.handle_status("c1", 7, {"text": "Part 2.", "delta": True})
        assert edits[-1][2] == "Part 1. Part 2."

        # Finalize <= 4096 chars -> edits existing streaming bubble in-place (ONE message total!).
        outcome = await tracker.finalize("c1", "Final clean answer.")
        assert outcome.handled and outcome.success and not outcome.used_fallback
        assert outcome.message_ids == ("m-1",)
        assert len(sent) == 1  # NO second duplicate message!
        assert edits[-1] == (7, "m-1", "Final clean answer.", True)
        assert "✅ 完成" not in edits[-1][2]
        await tracker.stop()

    asyncio.run(run())


def test_stream_tracker_throttles_at_0_8s_with_trailing_flush_and_no_18_edit_cap() -> None:
    async def run() -> None:
        now = 0.0
        sleep_calls: list[float] = []
        sent: list[str] = []
        edits: list[str] = []

        async def fake_sleep(delay: float) -> None:
            nonlocal now
            sleep_calls.append(delay)
            now += delay
            await asyncio.sleep(0)

        async def send(chat_id: int, text: str, formatted: bool, reply_to: int | None) -> str:
            sent.append(text)
            return "m-1"

        async def edit(chat_id: int, message_id: str, text: str, formatted: bool) -> None:
            edits.append(text)

        tracker = TelegramStreamTracker(
            send=send,
            edit=edit,
            throttle_seconds=DEFAULT_THROTTLE_INTERVAL_SEC,
            clock=lambda: now,
            sleep=fake_sleep,
        )
        assert DEFAULT_THROTTLE_INTERVAL_SEC == pytest.approx(0.8)

        # First delta sends immediately.
        await tracker.on_text_delta("c1", 7, "t0")
        assert sent == ["t0"]
        assert edits == []

        # Burst of deltas within 0.8s window -> coalesced into a single trailing edit.
        now = 0.2
        await tracker.on_text_delta("c1", 7, "-t1")
        now = 0.4
        await tracker.on_text_delta("c1", 7, "-t2")
        assert edits == []  # still inside throttle window
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert edits == ["t0-t1-t2"]
        assert sleep_calls and sleep_calls[0] == pytest.approx(0.6)

        # Verify NO artificial 18-edit Lark cap: push 25 more throttled edits cleanly.
        for i in range(25):
            now += 0.9
            await tracker.on_text_delta("c1", 7, f"+{i}")
        assert len(edits) == 26
        assert tracker.edit_count("c1") == 26
        await tracker.stop()

    asyncio.run(run())


def test_stream_tracker_429_retry_after_backs_off_without_dropping_text() -> None:
    from telegram.error import RetryAfter

    async def run() -> None:
        now = 10.0
        sleeps: list[float] = []
        sent: list[str] = []
        edits: list[str] = []
        fail_once = True

        async def fake_sleep(delay: float) -> None:
            nonlocal now
            sleeps.append(delay)
            now += delay
            await asyncio.sleep(0)

        async def send(chat_id: int, text: str, formatted: bool, reply_to: int | None) -> str:
            sent.append(text)
            return "m-429"

        async def edit(chat_id: int, message_id: str, text: str, formatted: bool) -> None:
            nonlocal fail_once
            if fail_once:
                fail_once = False
                raise RetryAfter(retry_after=2)
            edits.append(text)

        tracker = TelegramStreamTracker(
            send=send,
            edit=edit,
            throttle_seconds=0.8,
            clock=lambda: now,
            sleep=fake_sleep,
        )

        await tracker.on_text_delta("c1", 7, "hello")
        assert sent == ["hello"]

        now += 1.0
        await tracker.on_text_delta("c1", 7, " world")
        # More deltas arrive during backoff -> must NOT be dropped!
        await tracker.on_text_delta("c1", 7, "!!!")
        # Let scheduled backoff flush task run.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        assert sleeps and sleeps[0] >= 2.0
        assert edits == ["hello world!!!"]
        await tracker.stop()

    asyncio.run(run())


def test_stream_tracker_incomplete_markdown_fallback_not_modified_and_preview_truncation() -> None:
    from telegram.error import BadRequest

    async def run() -> None:
        now = 0.0
        calls: list[tuple[str, str, bool]] = []

        async def send(chat_id: int, text: str, formatted: bool, reply_to: int | None) -> str:
            calls.append(("send", text, formatted))
            if formatted and text.count("```") % 2 == 1:
                raise BadRequest("Can't parse entities: unclosed code block")
            return "m-md"

        async def edit(chat_id: int, message_id: str, text: str, formatted: bool) -> None:
            calls.append(("edit", text, formatted))
            if formatted and text.count("```") % 2 == 1:
                raise BadRequest("Can't parse entities: unclosed code block")
            if text == "SAME":
                raise BadRequest("Message is not modified")

        tracker = TelegramStreamTracker(
            send=send,
            edit=edit,
            throttle_seconds=0.8,
            clock=lambda: now,
        )

        # Initial send has unclosed backticks -> formatted fails -> falls back to plain text!
        await tracker.on_text_delta("c1", 7, "```python\nx = 1")
        assert calls == [
            ("send", "```python\nx = 1", True),
            ("send", "```python\nx = 1", False),
        ]

        # Streaming edit with > 5000 chars -> preview truncated strictly < 4000 chars!
        now += 1.0
        await tracker.on_text_delta("c1", 7, "\n" + ("a" * 5000))
        last_edit_text = calls[-1][1]
        assert len(last_edit_text) <= MAX_STREAM_PREVIEW_CHARS < 4000

        # Finalize with "Message is not modified" -> treated as success without fallback!
        outcome = await tracker.finalize("c1", "SAME")
        assert outcome.handled and outcome.success and not outcome.used_fallback
        assert outcome.message_ids == ("m-md",)
        await tracker.stop()

    asyncio.run(run())


def test_stream_tracker_chunked_finalization_and_deleted_message_fallback() -> None:
    from telegram.error import BadRequest

    async def run() -> None:
        now = 0.0
        sent: list[tuple[str, bool]] = []
        edits: list[tuple[str, str, bool]] = []

        async def send(chat_id: int, text: str, formatted: bool, reply_to: int | None) -> str:
            sent.append((text, formatted))
            return f"m-{len(sent)}"

        async def edit(chat_id: int, message_id: str, text: str, formatted: bool) -> None:
            edits.append((message_id, text, formatted))

        tracker = TelegramStreamTracker(send=send, edit=edit, throttle_seconds=0.8, clock=lambda: now)
        await tracker.on_text_delta("c1", 7, "draft")
        assert len(sent) == 1

        # > 4096 chars: chunk 1 edits m-1 in-place, chunk 2 sent as follow-up!
        long_final = ("A" * 3990) + "\n" + ("B" * 600)
        outcome = await tracker.finalize("c1", long_final)
        assert outcome.handled and outcome.success and not outcome.used_fallback
        assert outcome.message_ids == ("m-1", "m-2")
        assert len(edits) == 1 and edits[0][0] == "m-1" and edits[0][1] == "A" * 3990
        assert len(sent) == 2 and sent[1][0] == "B" * 600

        # Permanent edit failure (deleted message) -> falls back to fresh send so reply is never lost!
        sent.clear()
        edits.clear()
        fallback_calls: list[str] = []

        async def edit_deleted(chat_id: int, message_id: str, text: str, formatted: bool) -> None:
            raise BadRequest("Bad Request: message to edit not found")

        async def fallback_send(text: str) -> tuple[bool, tuple[str, ...], str | None]:
            fallback_calls.append(text)
            return True, ("m-fresh",), None

        tracker2 = TelegramStreamTracker(send=send, edit=edit_deleted, throttle_seconds=0.8, clock=lambda: now)
        await tracker2.on_text_delta("c2", 7, "preview")
        outcome2 = await tracker2.finalize("c2", "full final answer", fallback_send=fallback_send)
        assert outcome2.handled and outcome2.success and outcome2.used_fallback
        assert outcome2.message_ids == ("m-fresh",)
        assert fallback_calls == ["full final answer"]
        await tracker.stop()
        await tracker2.stop()

    asyncio.run(run())


def test_adapter_adopts_phase_bubble_for_streaming_and_finalizes_in_place_without_done_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(chat_settings, "_outbound_enabled", False)

    async def run() -> None:
        bus = MessageBus(runtime_root=tmp_path)
        adapter = TelegramChannelAdapter(
            bot_token="0:synthetic",
            allowlist=SenderAllowlist("channel-telegram", frozenset({"7"})),
        )
        adapter._bus = bus
        calls: list[tuple[str, dict[str, Any]]] = []

        async def send_message(**kwargs: Any) -> Any:
            calls.append(("send", kwargs))
            return SimpleNamespace(message_id=100 + len(calls))

        async def edit_message_text(**kwargs: Any) -> Any:
            calls.append(("edit", kwargs))
            return SimpleNamespace(message_id=kwargs["message_id"])

        adapter._app = SimpleNamespace(bot=SimpleNamespace(
            send_message=send_message,
            edit_message_text=edit_message_text,
        ))
        adapter._stream._throttle_seconds = 0.0
        adapter._correlation_chat["c1"] = 7

        # Manager emits initial system/init phase, then thinking_delta, tool_start, answer delta, AGENT_REPLY.
        await adapter.deliver(_envelope(MessageType.STATUS_UPDATE, {"phase": True, "activity": "thinking", "text": "thinking"}, correlation_id="c1"))
        await adapter.deliver(_envelope(MessageType.STATUS_UPDATE, {"thinking_delta": "analyzing code"}, correlation_id="c1"))
        await adapter.deliver(_envelope(MessageType.STATUS_UPDATE, {"tool_start": {"tool_use_id": "t1", "name": "Grep", "label": "Grep"}}, correlation_id="c1"))
        await adapter.deliver(_envelope(MessageType.STATUS_UPDATE, {"text": "Found it", "delta": True}, correlation_id="c1"))
        receipt = await adapter.deliver(_envelope(MessageType.AGENT_REPLY, {"text": "Final answer"}, correlation_id="c1"))

        assert receipt.success and receipt.external_id == "101"
        sends = [kw for kind, kw in calls if kind == "send"]
        edits = [kw for kind, kw in calls if kind == "edit"]
        # Exactly ONE message sent in the entire turn!
        assert len(sends) == 1
        assert all(kw["message_id"] == 101 for kw in edits)
        assert edits[-1]["text"] == "Final answer"
        assert not any("✅ 完成" in kw["text"] for kw in edits)
        await adapter._stream.stop()
        await adapter._status.stop()
        await bus.shutdown()

    asyncio.run(run())


# --- 2. Instant typing indicator + heartbeat cancellation + group 👀 reaction ---


def test_typing_indicator_fires_immediately_refreshes_and_cancels_on_reply(tmp_path: Path) -> None:
    async def run() -> None:
        typing_chats: list[int] = []
        sleep_event = asyncio.Event()
        sleep_count = 0

        async def send_typing(chat_id: int) -> None:
            typing_chats.append(chat_id)

        async def fake_sleep(delay: float) -> None:
            nonlocal sleep_count
            sleep_count += 1
            if sleep_count == 1:
                await asyncio.sleep(0)
                return
            await sleep_event.wait()

        tracker = TelegramTypingTracker(
            send_typing=send_typing,
            interval_seconds=4.5,
            sleep=fake_sleep,
        )
        tracker.start(42, "corr-1")
        assert tracker.has_active_turn(42)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        # Fired immediately + refreshed after first 4.5s interval.
        assert typing_chats == [42, 42]

        tracker.stop_turn("corr-1")
        assert not tracker.has_active_turn(42)
        await asyncio.sleep(0)
        assert not tracker._tasks
        await tracker.stop()

    asyncio.run(run())


def test_adapter_typing_and_group_eyes_reaction_and_permission_tolerance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from telegram.error import Forbidden

    monkeypatch.setattr(chat_settings, "_outbound_enabled", False)

    async def run() -> None:
        bus = MessageBus(runtime_root=tmp_path)
        adapter = TelegramChannelAdapter(
            bot_token="0:synthetic",
            allowlist=SenderAllowlist("channel-telegram", frozenset({"7"})),
        )
        adapter._bus = bus
        reactions: list[dict[str, Any]] = []
        actions: list[dict[str, Any]] = []
        sent: list[dict[str, Any]] = []
        deny_group_react = False

        async def set_message_reaction(**kwargs: Any) -> bool:
            reactions.append(kwargs)
            if deny_group_react and kwargs["chat_id"] < 0:
                raise Forbidden("Forbidden: not enough rights to set reaction")
            return True

        async def send_chat_action(**kwargs: Any) -> bool:
            actions.append(kwargs)
            return True

        async def send_message(**kwargs: Any) -> Any:
            sent.append(kwargs)
            return SimpleNamespace(message_id=200 + len(sent))

        adapter._app = SimpleNamespace(bot=SimpleNamespace(
            set_message_reaction=set_message_reaction,
            send_chat_action=send_chat_action,
            send_message=send_message,
        ))

        # Group message gets both 👀 reaction and immediate typing action.
        await adapter._on_message(_tg_update(update_id=1, user_id=7, chat_id=-1001, chat_type="supergroup", message_id=55, text="hi group"), None)
        await asyncio.sleep(0.05)
        assert reactions == [{"chat_id": -1001, "message_id": 55, "reaction": "👀"}]
        assert actions and actions[0] == {"chat_id": -1001, "action": "typing"}
        assert adapter._typing.has_active_turn(-1001)

        # Deliver AGENT_REPLY -> typing heartbeat cancels immediately.
        msg = bus.get_queue("manager").get_nowait()
        await adapter.deliver(_envelope(MessageType.AGENT_REPLY, {"text": "done"}, correlation_id=msg.correlation_id))
        assert not adapter._typing.has_active_turn(-1001)

        # Group reaction permission error is ignored gracefully without breaking Reactions._failed.
        deny_group_react = True
        await adapter._on_message(_tg_update(update_id=2, user_id=7, chat_id=-1002, chat_type="group", message_id=56, text="hi again"), None)
        await asyncio.sleep(0.05)
        assert adapter._reactions._failed is False
        assert len(reactions) == 2

        await adapter._typing.stop()
        await adapter._reactions.stop()
        await bus.shutdown()

    asyncio.run(run())


# --- 3. Application.builder().concurrent_updates(16) ---


def test_start_configures_concurrent_updates_16(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        bus = MessageBus(runtime_root=tmp_path)
        adapter = TelegramChannelAdapter(
            bot_token="0:synthetic",
            allowlist=SenderAllowlist("channel-telegram", frozenset({"7"})),
        )
        app = MagicMock(running=False)
        app.initialize = AsyncMock()
        app.start = AsyncMock()
        app.stop = AsyncMock()
        app.shutdown = AsyncMock()
        app.bot.set_my_commands = AsyncMock()
        app.updater.running = False
        app.updater.start_polling = AsyncMock()
        app.updater.stop = AsyncMock()

        builder = MagicMock()
        token_builder = builder.token.return_value
        token_builder.build.return_value = app
        monkeypatch.setattr("telegram.ext.Application.builder", lambda: builder)

        await adapter.start(bus)
        try:
            token_builder.concurrent_updates.assert_called_once_with(DEFAULT_CONCURRENT_UPDATES)
            assert DEFAULT_CONCURRENT_UPDATES == 16
        finally:
            await adapter.stop()
            await bus.shutdown()

    asyncio.run(run())


# --- 4. TelegramInbox deduplicated write ---


def test_telegram_inbox_skips_redundant_sqlite_write_after_polling_received(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from telegram import Bot, Update

    async def run() -> None:
        path = tmp_path / "inbox.sqlite3"
        inbox = await TelegramInbox.open(path)
        bot = Bot("0:synthetic")
        raw = {
            "update_id": 501,
            "message": {
                "message_id": 501,
                "date": int(time.time()),
                "chat": {"id": 7, "type": "private"},
                "text": "from polling",
            },
        }
        put_writes: list[int] = []
        orig_put_update = inbox._put_update

        def spy_put_update(update_id: int, payload: str) -> Any:
            put_writes.append(update_id)
            return orig_put_update(update_id, payload)

        monkeypatch.setattr(inbox, "_put_update", spy_put_update)
        try:
            # 1) PollingRequest persists update 501 in polling_received.
            await inbox.polling_received([raw])
            assert inbox.is_persisted(501)

            # 2) PTB then calls inbox.put(Update) -> MUST skip redundant SQLite write!
            await inbox.put(Update.de_json(raw, bot))
            assert put_writes == []
            queued = inbox.get_nowait()
            assert queued.update_id == 501

            # Durable row IS in SQLite for crash recovery.
            with sqlite3.connect(path) as db:
                row = db.execute("SELECT update_id, processed FROM updates WHERE update_id = 501").fetchone()
                assert row == (501, 0)

            # 3) A direct put() of an unpersisted update_id (e.g. webhook / synthetic test) DOES persist to SQLite.
            raw2 = {
                "update_id": 502,
                "message": {
                    "message_id": 502,
                    "date": int(time.time()),
                    "chat": {"id": 7, "type": "private"},
                    "text": "direct put",
                },
            }
            await inbox.put(Update.de_json(raw2, bot))
            assert put_writes == [502]
            with sqlite3.connect(path) as db:
                row2 = db.execute("SELECT update_id, processed FROM updates WHERE update_id = 502").fetchone()
                assert row2 == (502, 0)
        finally:
            await inbox.close()

    asyncio.run(run())


# --- 5. Per-chat_id concurrent outbound (no cross-chat HoL blocking, strict per-chat FIFO) ---


def test_outbound_loop_concurrent_across_chats_and_fifo_per_chat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(chat_settings, "_outbound_enabled", False)

    async def run() -> None:
        bus = MessageBus(runtime_root=tmp_path)
        await bus.start()
        adapter = TelegramChannelAdapter(
            bot_token="0:synthetic",
            allowlist=SenderAllowlist("channel-telegram", frozenset({"7"})),
        )
        adapter._bus = bus
        adapter._running = True

        slow_chat_started = asyncio.Event()
        release_slow_chat = asyncio.Event()
        fast_chat_done = asyncio.Event()
        all_slow_done = asyncio.Event()
        delivered: list[tuple[int, str]] = []

        async def send_message(*, chat_id: int, text: str, **kwargs: Any) -> Any:
            if chat_id == 100 and text == "A1":
                slow_chat_started.set()
                await release_slow_chat.wait()
            delivered.append((chat_id, text))
            if chat_id == 200 and text == "B1":
                fast_chat_done.set()
            if chat_id == 100 and text == "A2":
                all_slow_done.set()
            return SimpleNamespace(message_id=len(delivered))

        adapter._app = SimpleNamespace(bot=SimpleNamespace(send_message=send_message))
        loop_task = asyncio.create_task(adapter._outbound_loop())
        try:
            await bus.publish(_envelope(MessageType.AGENT_REPLY, {"text": "A1"}, correlation_id="ca1", chat_id="100", message_id="m-a1"))
            await bus.publish(_envelope(MessageType.AGENT_REPLY, {"text": "A2"}, correlation_id="ca2", chat_id="100", message_id="m-a2"))
            await bus.publish(_envelope(MessageType.AGENT_REPLY, {"text": "B1"}, correlation_id="cb1", chat_id="200", message_id="m-b1"))

            async with asyncio.timeout(3):
                await slow_chat_started.wait()
                # Fast chat B completes BEFORE slow chat A is released (zero cross-chat HoL blocking!).
                await fast_chat_done.wait()
            assert delivered == [(200, "B1")]

            release_slow_chat.set()
            async with asyncio.timeout(3):
                await all_slow_done.wait()
            # Chat A preserves strict FIFO ordering: A1 before A2!
            chat_a_order = [text for cid, text in delivered if cid == 100]
            assert chat_a_order == ["A1", "A2"]
        finally:
            adapter._running = False
            loop_task.cancel()
            await asyncio.gather(loop_task, return_exceptions=True)
            await bus.shutdown()

    asyncio.run(run())


# --- 6. Pre-redact skip of ignored STATUS_UPDATE & merged_ack=True ---


def test_ignored_status_and_merged_ack_skip_redact_and_open_no_bubble(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        bus = MessageBus(runtime_root=tmp_path)
        adapter = TelegramChannelAdapter(
            bot_token="0:synthetic",
            allowlist=SenderAllowlist("channel-telegram", frozenset({"7"})),
        )
        adapter._bus = bus
        adapter._correlation_chat["c1"] = 7
        adapter._correlation_chat["c-merged"] = 7

        redact_calls: list[str] = []
        orig_redact = adapter._redact

        def spy_redact(text: str, *, paths: Any = ()) -> str:
            redact_calls.append(text)
            return orig_redact(text, paths=paths)

        monkeypatch.setattr(adapter, "_redact", spy_redact)
        bot_send = AsyncMock()
        adapter._app = SimpleNamespace(bot=SimpleNamespace(send_message=bot_send, edit_message_text=AsyncMock()))

        # Register a merged correlation in typing tracker to verify merged_ack cleans it up cleanly.
        adapter._typing.start(7, "c-primary")
        adapter._typing.start(7, "c-merged")

        for payload, cid in (
            ({"merged_ack": True, "phase": True, "text": "已并入当前回复"}, "c-merged"),
            ({"turn_started": {"can_stop": True, "can_steer": True}}, "c1"),
            ({"tool_record": {"name": "Read", "result": "ok"}}, "c1"),
            ({"task_event": {"kind": "step"}}, "c1"),
            ({"text": "   "}, "c1"),
            ({"text": "", "delta": True}, "c1"),
        ):
            receipt = await adapter.deliver(_envelope(MessageType.STATUS_UPDATE, payload, correlation_id=cid))
            assert receipt.success

        assert redact_calls == []
        bot_send.assert_not_awaited()
        assert not adapter._stream.has_active("c-merged")
        assert not adapter._status.tracked()
        assert "c-merged" not in adapter._typing._turn_chat
        assert adapter._typing.has_active_turn(7)  # primary turn remains active!

        await adapter._typing.stop()
        await bus.shutdown()

    asyncio.run(run())


# --- 7. Active-turn follow-up attaches delivery="steer" & off-critical-path observation ---


def test_active_turn_followup_attaches_steer_unless_queue_and_observation_does_not_block_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        bus = MessageBus(runtime_root=tmp_path)
        obs_entered = asyncio.Event()
        obs_release = asyncio.Event()
        obs_completed = 0

        async def slow_observe(channel_id: str, chat_id: str, *, suppressed: bool = False) -> None:
            nonlocal obs_completed
            obs_entered.set()
            await obs_release.wait()
            obs_completed += 1

        monkeypatch.setattr("looper.agents.channels.telegram.observe_chat", slow_observe)

        adapter = TelegramChannelAdapter(
            bot_token="0:synthetic",
            allowlist=SenderAllowlist("channel-telegram", frozenset({"7"})),
            resolve_chat=lambda c, i: RouteDecision(RouteAction.ADMIT, "manager"),
        )
        adapter._bus = bus
        react_mock = AsyncMock(return_value=True)
        typing_mock = AsyncMock(return_value=True)
        adapter._app = SimpleNamespace(bot=SimpleNamespace(
            set_message_reaction=react_mock,
            send_chat_action=typing_mock,
        ))

        try:
            # First message: slow observe_chat MUST NOT delay typing/reaction or Bus publish,
            # yet _on_message still awaits observe_chat before returning for deterministic counts.
            first_task = asyncio.create_task(
                adapter._on_message(_tg_update(update_id=1, user_id=7, chat_id=7, text="first task"), None)
            )
            async with asyncio.timeout(2):
                await obs_entered.wait()
                first = await bus.get_queue("manager").get()
            assert "delivery" not in first.payload
            assert not first_task.done()  # still awaiting observe_chat before returning

            obs_release.set()
            async with asyncio.timeout(2):
                await first_task
            assert obs_completed == 1

            # Follow-up while first turn is still active -> attaches delivery="steer"!
            await adapter._on_message(_tg_update(update_id=2, user_id=7, chat_id=7, text="actually use Go"), None)
            second = bus.get_queue("manager").get_nowait()
            assert second.payload.get("delivery") == "steer"
            assert obs_completed == 2

            # Explicit /queue prefix -> does NOT attach delivery="steer"!
            await adapter._on_message(_tg_update(update_id=3, user_id=7, chat_id=7, text="/queue do this later"), None)
            third = bus.get_queue("manager").get_nowait()
            assert "delivery" not in third.payload

            # After active turns finish, next message has no delivery="steer".
            adapter._typing.stop_turn(first.correlation_id)
            adapter._typing.stop_turn(second.correlation_id)
            adapter._typing.stop_turn(third.correlation_id)
            await adapter._on_message(_tg_update(update_id=4, user_id=7, chat_id=7, text="fresh turn"), None)
            fourth = bus.get_queue("manager").get_nowait()
            assert "delivery" not in fourth.payload
        finally:
            obs_release.set()
            await adapter._typing.stop()
            await adapter._reactions.stop()
            await adapter._stop_background_tasks()
            await bus.shutdown()

    asyncio.run(run())


def test_per_chat_ingress_lock_serializes_same_chat_and_parallelizes_distinct_chats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        bus = MessageBus(runtime_root=tmp_path)
        adapter = TelegramChannelAdapter(
            bot_token="0:synthetic",
            allowlist=SenderAllowlist("channel-telegram", frozenset({"7", "8"})),
        )
        adapter._bus = bus
        adapter._app = SimpleNamespace(bot=SimpleNamespace(
            set_message_reaction=AsyncMock(return_value=True),
            send_chat_action=AsyncMock(return_value=True),
        ))

        first_publish_entered = asyncio.Event()
        release_first_publish = asyncio.Event()
        published: list[tuple[int, str, str | None]] = []
        orig_publish = bus.publish

        async def gated_publish(env: MessageEnvelope) -> None:
            chat_id = env.payload["channel_context"]["chat_id"]
            text = env.payload["text"]
            if chat_id == 7 and text == "m1":
                first_publish_entered.set()
                await release_first_publish.wait()
            published.append((chat_id, text, env.payload.get("delivery")))
            await orig_publish(env)

        monkeypatch.setattr(bus, "publish", gated_publish)
        try:
            t1 = asyncio.create_task(adapter._on_message(_tg_update(update_id=1, user_id=7, chat_id=7, text="m1"), None))
            await first_publish_entered.wait()
            # Concurrent follow-up in SAME chat 7 must wait behind m1 (strict FIFO + steer).
            t2 = asyncio.create_task(adapter._on_message(_tg_update(update_id=2, user_id=7, chat_id=7, text="m2"), None))
            # Concurrent message in DIFFERENT chat 8 must NOT be blocked by chat 7!
            t3 = asyncio.create_task(adapter._on_message(_tg_update(update_id=3, user_id=8, chat_id=8, text="other"), None))
            async with asyncio.timeout(2):
                await t3
            assert published == [(8, "other", None)]
            assert not t2.done()

            release_first_publish.set()
            async with asyncio.timeout(2):
                await asyncio.gather(t1, t2)
            assert published == [(8, "other", None), (7, "m1", None), (7, "m2", "steer")]
            assert not adapter._chat_locks._entries
        finally:
            release_first_publish.set()
            await adapter._typing.stop()
            await adapter._reactions.stop()
            await bus.shutdown()

    asyncio.run(run())


def test_tool_start_label_is_redacted_before_streaming(tmp_path: Path) -> None:
    from looper.agents import chat_attachments

    async def run() -> None:
        bus = MessageBus(runtime_root=tmp_path)
        adapter = TelegramChannelAdapter(
            bot_token="0:synthetic",
            allowlist=SenderAllowlist("channel-telegram", frozenset({"7"})),
        )
        adapter._bus = bus
        adapter._correlation_chat["c1"] = 7
        sent: list[str] = []

        async def send_message(**kwargs: Any) -> Any:
            sent.append(kwargs["text"])
            return SimpleNamespace(message_id=1)

        adapter._app = SimpleNamespace(bot=SimpleNamespace(send_message=send_message, edit_message_text=AsyncMock()))
        secret_path = str((chat_attachments.root(tmp_path) / "chat1" / "secret.txt").resolve())
        env = _envelope(
            MessageType.STATUS_UPDATE,
            {"tool_start": {"tool_use_id": "t1", "name": "", "label": f"Reading {secret_path}"}},
            correlation_id="c1",
        )
        env.metadata["attachment_paths"] = [secret_path]
        await adapter.deliver(env)
        assert sent and secret_path not in sent[0] and "[attachment]" in sent[0]
        await adapter._stream.stop()
        await bus.shutdown()

    asyncio.run(run())


# --- 8. Direct answer skips redundant final-chunk checkpoint_answer ---


def test_direct_answer_skips_redundant_final_chunk_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(chat_settings, "_outbound_enabled", False)

    async def run() -> None:
        bus = MessageBus(runtime_root=tmp_path)
        checkpoints: list[dict[str, Any]] = []
        orig_checkpoint = bus.checkpoint_answer

        async def spy_checkpoint(env: MessageEnvelope, state: dict[str, Any]) -> None:
            checkpoints.append(dict(state))
            await orig_checkpoint(env, state)

        monkeypatch.setattr(bus, "checkpoint_answer", spy_checkpoint)
        adapter = TelegramChannelAdapter(
            bot_token="0:synthetic",
            allowlist=SenderAllowlist("channel-telegram", frozenset({"7"})),
        )
        adapter._bus = bus
        adapter._app = SimpleNamespace(bot=SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=99)),
        ))

        env = _envelope(MessageType.AGENT_REPLY, {"text": "short answer"}, chat_id="7")
        with journal_answer(bus):
            receipt = await adapter._send_answer(7, "short answer", message_id=env.message_id, envelope=env)
        assert receipt.success
        # Only pre-send in_flight checkpoint; no redundant post-send checkpoint on final chunk.
        assert len(checkpoints) == 1 and checkpoints[0].get("in_flight") is True
        await bus.shutdown()

    asyncio.run(run())
