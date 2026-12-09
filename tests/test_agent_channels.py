"""Tests for channel adapters and agent system integration."""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from typing import Any

import pytest

from looper.agents.bus import MessageBus
from looper.agents.channels.registry import ChannelRegistry
from looper.agents.channels.web import WebChannelAdapter
from looper.agents.message import (
    MANAGER_ADDRESS,
    MessageEnvelope,
    MessageType,
    channel_address,
)


OPEN_ID = "ou_7dab8a3d3cdcc9da365777c7ad535d62"
OTHER_OPEN_ID = "ou_0f1e2d3c4b5a69788796a5b4c3d2e1f0"


class TestWebChannelAdapter:
    def test_handle_user_message(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                bus = MessageBus(runtime_root=Path(tmp))
                adapter = WebChannelAdapter()
                await adapter.start(bus)

                result = await adapter.handle_user_message(
                    text="hello",
                    session_id="s1",
                )

                assert "correlation_id" in result
                assert "events_url" not in result
                assert result["correlation_id"]

                # Message should be in the manager's queue
                q = bus.get_queue("manager")
                assert not q.empty()
                env = await q.get()
                assert env.message_type == MessageType.USER_MESSAGE
                assert env.payload["text"] == "hello"

                await adapter.stop()
                await bus.shutdown()

        asyncio.run(_run())

    @pytest.mark.parametrize("stream_open", [True, False])
    def test_a_reply_naming_a_chat_session_joins_its_history_and_no_stream(
        self, monkeypatch: pytest.MonkeyPatch, stream_open: bool,
    ) -> None:
        """A reply that answers no message (what Claude said on its own) never ends a message's stream."""
        from unittest.mock import AsyncMock

        from looper.db import chat

        save = AsyncMock(return_value=None)
        monkeypatch.setattr(chat, "save_message", save)

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                bus = MessageBus(runtime_root=Path(tmp))
                adapter = WebChannelAdapter()
                await adapter.start(bus)
                correlation_id = (await adapter.handle_user_message(text="hi"))["correlation_id"] if stream_open \
                    else "finished-corr"
                reply = MessageEnvelope.create(
                    source=MANAGER_ADDRESS,
                    target=channel_address("web", "channel-web"),
                    message_type=MessageType.AGENT_REPLY,
                    payload={"text": "the background job is done", "autonomous": True, "chat_session_id": "chat-1"},
                    correlation_id=correlation_id,
                )
                receipt = await adapter.deliver(reply)
                assert receipt.success
                save.assert_awaited_once_with(session_id="chat-1", message_id=reply.message_id, role="assistant",
                                              content="the background job is done")
                if stream_open:
                    assert adapter._sse_queues[correlation_id].empty()
                await adapter.stop()
                await bus.shutdown()

        asyncio.run(_run())

    def test_the_message_carries_the_id_the_page_chose_for_the_stop_button(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                bus = MessageBus(runtime_root=Path(tmp))
                adapter = WebChannelAdapter()
                await adapter.start(bus)
                await adapter.handle_user_message(text="hi", session_id="chat-1", message_id="m1")
                queue = bus.get_queue(MANAGER_ADDRESS.agent_id)
                envelope = await asyncio.wait_for(queue.get(), 1)
                assert envelope.payload["channel_context"]["client_message_id"] == "m1"
                await adapter.stop()
                await bus.shutdown()

        asyncio.run(_run())

    @pytest.mark.parametrize("page_left", [False, True])
    def test_a_messages_answer_is_saved_to_its_chat_under_its_reply_id_even_after_the_page_left(
        self, monkeypatch: pytest.MonkeyPatch, page_left: bool,
    ) -> None:
        """The page used to save the answer when its stream ended: leaving the page before that lost it."""
        from unittest.mock import AsyncMock

        from looper.db import chat

        save = AsyncMock(return_value=None)
        monkeypatch.setattr(chat, "save_message", save)

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                bus = MessageBus(runtime_root=Path(tmp))
                adapter = WebChannelAdapter()
                await adapter.start(bus)
                reopened = adapter.iter_chat_events("chat-1")
                correlation_id = (await adapter.handle_user_message(
                    text="what is a project?", session_id="chat-1", message_id="m1"))["correlation_id"]
                if page_left:
                    adapter.close_sse_stream(correlation_id)
                answer = MessageEnvelope.create(
                    source=MANAGER_ADDRESS, target=channel_address("web", "channel-web"),
                    message_type=MessageType.AGENT_REPLY, payload={"text": "a group of tasks"},
                    correlation_id=correlation_id,
                )
                assert (await adapter.deliver(answer)).success
                save.assert_awaited_once_with(session_id="chat-1", message_id="m1:reply", role="assistant",
                                              content="a group of tasks")
                pushed = await asyncio.wait_for(anext(reopened), 1)
                assert (pushed["kind"], pushed["payload"]["message_id"]) == ("chat.message", "m1:reply")
                if not page_left:
                    assert adapter._sse_queues[correlation_id].get_nowait()["kind"] == "answer.final"
                # Saved once: a later answer to the same message is not saved again.
                await adapter.deliver(answer)
                save.assert_awaited_once()
                await reopened.aclose()
                await adapter.stop()
                await bus.shutdown()

        asyncio.run(_run())

    def test_an_answer_to_a_message_outside_any_chat_is_not_saved(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from unittest.mock import AsyncMock

        from looper.db import chat

        save = AsyncMock(return_value=None)
        monkeypatch.setattr(chat, "save_message", save)

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                bus = MessageBus(runtime_root=Path(tmp))
                adapter = WebChannelAdapter()
                await adapter.start(bus)
                correlation_id = (await adapter.handle_user_message(text="hi", session_id="chat-1"))["correlation_id"]
                answer = MessageEnvelope.create(
                    source=MANAGER_ADDRESS, target=channel_address("web", "channel-web"),
                    message_type=MessageType.AGENT_REPLY, payload={"text": "hello"}, correlation_id=correlation_id,
                )
                assert (await adapter.deliver(answer)).success
                save.assert_not_awaited()
                await adapter.stop()
                await bus.shutdown()

        asyncio.run(_run())

    def test_a_reply_naming_a_chat_session_is_pushed_live_to_that_open_chat_only(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from unittest.mock import AsyncMock

        from looper.db import chat

        monkeypatch.setattr(chat, "save_message", AsyncMock(return_value=None))

        async def _run() -> None:
            adapter = WebChannelAdapter()
            watched = adapter.iter_chat_events("chat-1")
            other = adapter.iter_chat_events("chat-2", heartbeat=0.05)
            reply = MessageEnvelope.create(
                source=MANAGER_ADDRESS,
                target=channel_address("web", "channel-web"),
                message_type=MessageType.AGENT_REPLY,
                payload={"text": "the background job is done", "autonomous": True, "chat_session_id": "chat-1"},
                correlation_id="finished-corr",
            )
            assert (await adapter.deliver(reply)).success
            assert await asyncio.wait_for(anext(watched), 1) == {
                "kind": "chat.message",
                "payload": {"message_id": reply.message_id, "role": "assistant",
                            "content": "the background job is done", "created_at": reply.timestamp},
            }
            assert (await asyncio.wait_for(anext(other), 1))["kind"] == "heartbeat"
            await watched.aclose()
            await other.aclose()
            assert not adapter._chats._subs  # a closed chat is no longer pushed to

        asyncio.run(_run())

    @pytest.mark.parametrize(("message_type", "payload", "kind"), [
        (MessageType.AGENT_REPLY, {"text": "hello user"}, "answer.final"),
        (MessageType.STATUS_UPDATE, {"text": "thinking..."}, "agent.phase"),
        (MessageType.STATUS_UPDATE, {"text": "word", "delta": True}, "answer.delta"),
    ])
    def test_envelope_to_sse_event_reply(self, message_type: MessageType, payload: dict[str, Any], kind: str) -> None:
        env = MessageEnvelope.create(
            source=MANAGER_ADDRESS,
            target=channel_address("web"),
            message_type=message_type,
            payload=payload,
        )
        event = WebChannelAdapter._envelope_to_sse_event(env)
        assert event["kind"] == kind
        if kind == "answer.final":
            assert event["payload"]["text"] == "hello user"
            assert event["payload"]["outcome"] == payload.get("outcome", "answered")

    def test_agent_phase_carries_the_activity(self) -> None:
        env = MessageEnvelope.create(
            source=MANAGER_ADDRESS, target=channel_address("web"), message_type=MessageType.STATUS_UPDATE,
            payload={"text": "正在使用工具: Bash", "phase": True, "activity": "tool", "tool": "Bash"})
        assert WebChannelAdapter._envelope_to_sse_event(env)["payload"] == {
            "label": "正在使用工具: Bash", "activity": "tool", "tool": "Bash"}

    def test_answer_final_carries_the_reply_outcome(self) -> None:
        env = MessageEnvelope.create(
            source=MANAGER_ADDRESS, target=channel_address("web"), message_type=MessageType.AGENT_REPLY,
            payload={"text": "x", "outcome": "stopped"},
        )
        assert WebChannelAdapter._envelope_to_sse_event(env)["payload"]["outcome"] == "stopped"

    def test_close_sse_stream_respects_active_consumer_refcount_and_eviction_protection(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from looper.agents.channels import web as web_mod

        async def _run() -> None:
            adapter = WebChannelAdapter()

            # Unattached stream is removed immediately; closing an unknown id is a no-op.
            idle_cid = await adapter.begin_reply(None, None)
            assert idle_cid in adapter._sse_queues
            adapter.close_sse_stream(idle_cid)
            assert idle_cid not in adapter._sse_queues
            adapter.close_sse_stream("nonexistent-correlation-id")

            # Two concurrent/nested consumers on the same correlation_id track refcount = 2.
            cid = await adapter.begin_reply(None, None)
            c1 = adapter.iter_sse_events(cid, timeout=5.0, heartbeat=0.02)
            c2 = adapter.iter_sse_events(cid, timeout=5.0, heartbeat=0.02)
            assert (await asyncio.wait_for(anext(c1), 1))["kind"] == "heartbeat"
            assert (await asyncio.wait_for(anext(c2), 1))["kind"] == "heartbeat"
            assert adapter._active_sse_consumers[cid] == 2

            # close_sse_stream must not evict while both consumers are active.
            adapter.close_sse_stream(cid)
            assert cid in adapter._sse_queues

            # Closing the first consumer decrements refcount to 1 and keeps the queue alive.
            await c1.aclose()
            assert adapter._active_sse_consumers[cid] == 1
            assert cid in adapter._sse_queues
            adapter.close_sse_stream(cid)
            assert cid in adapter._sse_queues

            # Eviction pressure past AWAITING_MAX evicts idle queues but protects the active stream.
            monkeypatch.setattr(web_mod, "AWAITING_MAX", 2)
            idle1 = await adapter.begin_reply(None, None)
            idle2 = await adapter.begin_reply(None, None)
            assert cid in adapter._sse_queues
            assert idle1 not in adapter._sse_queues
            assert idle2 in adapter._sse_queues

            # Closing the last consumer drops refcount to 0 and cleans up both maps.
            await c2.aclose()
            assert cid not in adapter._active_sse_consumers
            assert cid not in adapter._sse_queues
            adapter.close_sse_stream(cid)  # idempotent after cleanup
            adapter.close_sse_stream(idle2)
            assert idle2 not in adapter._sse_queues

        asyncio.run(_run())


class TestTelegramAdapter:
    def test_split_message_long(self) -> None:
        from looper.agents.channels.telegram import TelegramChannelAdapter
        assert TelegramChannelAdapter._split_message("hello", max_len=100) == ["hello"]
        text = "line one\nline two\nline three\nline four"
        chunks = TelegramChannelAdapter._split_message(text, max_len=20)
        assert len(chunks) >= 2
        assert "".join(chunks).replace("\n", "") == text.replace("\n", "")


class TestServeChannelWiring:
    """Telegram and Lark are configured from the Settings page (channel_configs);
    a channel without a usable sender allowlist does not start."""

    @pytest.mark.parametrize("variable", ["MY_TG_TOKEN", "LOOPX_TELEGRAM_BOT_TOKEN"])
    def test_telegram_adapter_reads_settings(self, monkeypatch: pytest.MonkeyPatch, variable: str) -> None:
        from looper.agents.serve import _telegram_adapter_from_config
        monkeypatch.setenv(variable, "token-from-env")
        adapter = _telegram_adapter_from_config(
            {"bot_token_env": variable, "allowed_user_ids": ["7", "8"]}
        )
        assert adapter is not None
        assert adapter._bot_token == "token-from-env"
        assert adapter._allowlist.ids == {"7", "8"}

    def test_telegram_correlation_map_is_bounded(self) -> None:
        # A long-lived bot must not grow the correlation→chat map without bound; oldest evicted first.
        from looper.agents.channels.telegram import _CORRELATION_MAX, TelegramChannelAdapter
        from looper.agents.channels.allowlist import SenderAllowlist
        adapter = TelegramChannelAdapter(allowlist=SenderAllowlist(channel_id="channel-telegram", ids=frozenset({"7"})), bot_token="t")
        for i in range(_CORRELATION_MAX + 5):
            adapter._remember(f"c{i}", i)
        assert len(adapter._correlation_chat) == _CORRELATION_MAX
        assert "c0" not in adapter._correlation_chat  # oldest gone
        assert adapter._correlation_chat[f"c{_CORRELATION_MAX + 4}"] == _CORRELATION_MAX + 4  # newest kept

    def test_telegram_starts_with_the_token_from_an_existing_unit(self, monkeypatch):
        from looper.agents.serve import _telegram_adapter_from_config

        monkeypatch.delenv("LOOPER_TELEGRAM_BOT_TOKEN", raising=False)
        monkeypatch.setenv("LOOPX_TELEGRAM_BOT_TOKEN", "existing-unit-token")
        adapter = _telegram_adapter_from_config({"allowed_user_ids": ["7"]})
        assert adapter is not None
        assert adapter._bot_token == "existing-unit-token"
        assert adapter._allowlist.ids == {"7"}

    def test_telegram_prefers_the_db_token_over_the_env_fallback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The token now comes from channel_secrets (passed in); the env var is only a fallback.
        from looper.agents.serve import _telegram_adapter_from_config
        monkeypatch.setenv("LOOPER_TELEGRAM_BOT_TOKEN", "env-token")
        adapter = _telegram_adapter_from_config({"allowed_user_ids": ["7"]}, "db-token")
        assert adapter is not None and adapter._bot_token == "db-token"

    @pytest.mark.parametrize(("config", "problem"), [
        ({}, "allowlist is empty"),
        ({"allowed_user_ids": None}, "allowlist is empty"),
        ({"allowed_user_ids": []}, "allowlist is empty"),
        # Fail closed: a malformed allowlist must not fall back to "allow all".
        ({"allowed_user_ids": "12,abc"}, "allowlist is invalid"),
    ])
    def test_telegram_without_an_allowlist_does_not_start(
        self, config: dict[str, Any], problem: str, monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from looper.agents.serve import _telegram_adapter_from_config
        # The environment fallback no longer opens the channel either.
        monkeypatch.setenv("LOOPER_TELEGRAM_ALLOWED_USERS", "7")
        with caplog.at_level("ERROR"):
            assert _telegram_adapter_from_config(config) is None
        assert "channel-telegram not started" in caplog.text and problem in caplog.text

    def test_lark_adapter_reads_settings(self, tmp_path: Path) -> None:
        from looper.agents.serve import _lark_adapter_from_config
        adapter = _lark_adapter_from_config({"profile": "work", "allowed_open_ids": [OPEN_ID]}, tmp_path)
        assert adapter is not None
        assert adapter._profile == "work"
        assert adapter._allowlist.ids == {OPEN_ID}

    @pytest.mark.parametrize("config", [{}, {"allowed_open_ids": []}, {"allowed_open_ids": ["on_0123456789abcdef"]}])
    def test_lark_without_a_valid_allowlist_does_not_start(
        self, config: dict[str, Any], tmp_path: Path, caplog: pytest.LogCaptureFixture,
    ) -> None:
        from looper.agents.serve import _lark_adapter_from_config
        with caplog.at_level("ERROR"):
            assert _lark_adapter_from_config(config, tmp_path) is None
        assert "channel-lark not started" in caplog.text

    def test_failed_optional_channel_does_not_stop_server(self) -> None:
        from looper.agents.channels.base import ChannelAdapter, DeliveryReceipt
        from looper.agents.serve import _register_optional_channel

        deliveries = []

        class _FailingAdapter(ChannelAdapter):
            stopped = False

            @property
            def channel_type(self) -> str:
                return "failing"

            @property
            def channel_id(self) -> str:
                return "channel-failing"

            async def start(self, bus: MessageBus) -> None:
                raise RuntimeError("invalid token")

            async def stop(self) -> None:
                type(self).stopped = True

            async def deliver(self, envelope: MessageEnvelope) -> DeliveryReceipt:
                deliveries.append(envelope)
                return DeliveryReceipt("failing", False, error="not started")

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                bus = MessageBus(runtime_root=Path(tmp))
                registry = ChannelRegistry(bus=bus)
                await _register_optional_channel(registry, _FailingAdapter())
                assert registry.list_channels() == []
                assert _FailingAdapter.stopped
                assert deliveries == []
                await bus.shutdown()

        asyncio.run(_run())


class TestLarkAdapter:
    @pytest.mark.parametrize(("message_type", "payload", "sent"), [
        (MessageType.AGENT_REPLY, {"text": "回复内容"}, "回复内容"),
        (MessageType.STATUS_UPDATE, {"text": "chunk", "delta": True}, ""),
    ])
    def test_format_reply_delta_skipped(self, message_type: MessageType, payload: dict[str, Any], sent: str) -> None:
        from looper.agents.channels.lark import LarkChannelAdapter
        env = MessageEnvelope.create(
            source=MANAGER_ADDRESS,
            target=channel_address("lark"),
            message_type=message_type,
            payload=payload,
        )
        assert LarkChannelAdapter._format_reply(env) == sent


class TestDeliverOnce:
    """Channel-bound messages travel one path: the channel's own queue."""

    def test_reply_reaches_the_sse_stream_once(self) -> None:
        async def _run() -> int:
            with tempfile.TemporaryDirectory() as tmp:
                bus = MessageBus(runtime_root=Path(tmp))
                registry = ChannelRegistry(bus=bus)
                adapter = WebChannelAdapter()
                await registry.register(adapter)
                sent = await adapter.handle_user_message(text="hi", session_id="s1")
                corr = sent["correlation_id"]
                for message_type, payload in (
                    (MessageType.STATUS_UPDATE, {"text": "A", "delta": True}),
                    (MessageType.AGENT_REPLY, {"text": "done"}),
                ):
                    await bus.publish(MessageEnvelope.create(
                        source=MANAGER_ADDRESS,
                        target=channel_address("web"),
                        message_type=message_type,
                        payload=payload,
                        correlation_id=corr,
                        metadata={"origin_channel_id": "channel-web"},
                    ))
                queue = adapter._sse_queues[corr]
                for _ in range(200):  # until both arrive, then once more to see a duplicate
                    if queue.qsize() >= 2:
                        break
                    await asyncio.sleep(0.01)
                await asyncio.sleep(0)
                count = queue.qsize()
                await registry.stop_all()
                await bus.shutdown()
                return count

        assert asyncio.run(_run()) == 2  # one delta + one final, not four

    def test_manager_progress_is_addressed_to_the_channel(self, agent_db: Any) -> None:
        from looper.agents.message import TASK_ROUTER_ADDRESS
        from looper.agents.tiers.manager import ManagerAgent, ManagerConfig

        async def _run() -> tuple[int, int]:
            with tempfile.TemporaryDirectory() as tmp:
                bus = MessageBus(runtime_root=Path(tmp))
                manager = ManagerAgent(config=ManagerConfig(work_dir=Path(tmp)), runtime_root=Path(tmp))
                manager._bus = bus
                await manager._handle(MessageEnvelope.create(
                    source=TASK_ROUTER_ADDRESS,
                    target=MANAGER_ADDRESS,
                    message_type=MessageType.GOAL_STATUS,
                    payload={"task_id": "t1", "status": "executing", "summary": "进度更新: 0/1 完成"},
                    metadata={"origin_channel_id": "channel-web"},
                ))
                counts = (bus.pending_count("channel-web"), bus.pending_count("task-router"))
                await bus.shutdown()
                return counts

        assert asyncio.run(_run()) == (1, 0)


# --- Sender allowlists: only listed senders reach the Manager ---


class TestSenderIds:
    @pytest.mark.parametrize(("raw", "expected"), [
        (None, ()),
        ([], ()),
        (" 7, 8,,7 ", ("7", "8")),
        (["123456789"], ("123456789",)),
        ([7, 8], ("7", "8")),
        ([7, " 8 ", "7"], ("7", "8")),
        ([" 42 ", "", "7", "42"], ("42", "7")),  # trimmed, blanks and repeats dropped, order kept
    ])
    def test_telegram_user_ids(self, raw: Any, expected: tuple[str, ...]) -> None:
        from looper.agents.channels.allowlist import sender_ids
        assert sender_ids("telegram", raw) == expected

    @pytest.mark.parametrize("bad", ["abc", "-1001234567890", "0", "007", "1.5", "@someone", "12 34"])
    def test_telegram_refuses_what_is_not_a_user_id(self, bad: str) -> None:
        from looper.agents.channels.allowlist import AllowlistError, sender_ids
        with pytest.raises(AllowlistError, match="is not a Telegram user ID"):
            sender_ids("telegram", ["7", bad])

    @pytest.mark.parametrize("bad", [
        "on_7dab8a3d3cdcc9da365777c7ad535d62",  # a union_id
        "5d9bdxxx",  # a user_id
        "ou_",
        "ou_7dab 8a3d3cdcc9da",
        "ou_7dab8a3d3cdcc9da365777c7ad535d62\nforged log line",
        "123456789",
    ])
    def test_lark_refuses_what_is_not_an_open_id(self, bad: str) -> None:
        from looper.agents.channels.allowlist import AllowlistError, sender_ids
        with pytest.raises(AllowlistError, match="is not a Lark open_id; .*starts with ou_"):
            sender_ids("lark", [bad])

    @pytest.mark.parametrize("channel_type,raw", [
        ("telegram", {"id": "7"}), ("telegram", 7), ("telegram", [True]),
        ("telegram", [7.5]), ("telegram", [["7"]]), ("lark", [True]),
        ("lark", [123456789]), ("lark_bot", [123456789]),
    ])
    def test_malformed_allowlist_types_are_rejected(self, channel_type: str, raw: Any) -> None:
        from looper.agents.channels.allowlist import AllowlistError, sender_ids
        with pytest.raises(AllowlistError):
            sender_ids(channel_type, raw)

    @pytest.mark.parametrize("channel_type", ["lark", "lark_bot"])
    def test_comma_separated_open_ids(self, channel_type: str) -> None:
        from looper.agents.channels.allowlist import normalized_config
        assert normalized_config(channel_type, {"allowed_open_ids": "ou_first123, ou_second456,ou_first123"}) == {
            "allowed_open_ids": ["ou_first123", "ou_second456"]}

    def test_a_list_is_bounded(self) -> None:
        from looper.agents.channels.allowlist import MAX_SENDERS, AllowlistError, sender_ids
        assert len(sender_ids("telegram", [str(n) for n in range(1, MAX_SENDERS + 1)])) == MAX_SENDERS
        with pytest.raises(AllowlistError, match=f"at most {MAX_SENDERS}"):
            sender_ids("telegram", [str(n) for n in range(1, MAX_SENDERS + 2)])

    @pytest.mark.parametrize(("channel_type", "config", "problem"), [
        ("telegram", {}, "allowlist is empty"),
        ("telegram", {"allowed_user_ids": None}, "allowlist is empty"),
        ("telegram", {"allowed_user_ids": "7,abc"}, "allowlist is invalid"),
        ("telegram", {"allowed_user_ids": ["7"]}, None),
        ("lark", {"profile": ""}, "allowlist is empty"),
        ("lark", {"allowed_open_ids": [OPEN_ID]}, None),
        ("web", {}, None),  # the web channel has no allowlist: it is local-only
    ])
    def test_why_a_channel_does_not_start(self, channel_type: str, config: dict[str, Any], problem: str | None) -> None:
        from looper.agents.channels.allowlist import start_problem
        found = start_problem(channel_type, config)
        assert found is None if problem is None else problem in (found or "")

    def test_a_stored_config_holds_the_validated_list(self) -> None:
        from looper.agents.channels.allowlist import AllowlistError, normalized_config
        assert normalized_config("telegram", {"bot_token_env": "T", "allowed_user_ids": [" 7", "8 "]}) == {
            "bot_token_env": "T", "allowed_user_ids": ["7", "8"]}
        assert normalized_config("telegram", {"allowed_user_ids": None}) == {"allowed_user_ids": None}
        assert normalized_config("lark", {"profile": "A"}) == {"profile": "A"}
        with pytest.raises(AllowlistError, match="must be a JSON object"):
            normalized_config("lark", ["ou_x"])


def _allowlist(channel_id: str, *ids: str) -> Any:
    from looper.agents.channels.allowlist import SenderAllowlist
    return SenderAllowlist(channel_id, frozenset(ids))


def _manager_messages(bus: MessageBus) -> list[MessageEnvelope]:
    queue = bus.get_queue("manager")
    messages = []
    while not queue.empty():
        messages.append(queue.get_nowait())
    return messages


def _tg_update(user_id: int | None, text: str = "hello", chat_id: int = 99, *, message_id: int = 41,
               replies_to: int | None = None) -> Any:
    """A Telegram update as python-telegram-bot gives it: the message ``message_id``, replying to the message
    ``replies_to`` when given."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    replied = None if replies_to is None else SimpleNamespace(message_id=replies_to)
    return SimpleNamespace(
        update_id=1,
        effective_user=None if user_id is None else SimpleNamespace(id=user_id, username="someone"),
        effective_chat=SimpleNamespace(id=chat_id),
        message=SimpleNamespace(text=text, reply_text=AsyncMock(), message_id=message_id, reply_to_message=replied),
    )


class TestTelegramAllowlist:
    """At the adapter's message handlers: only a listed sender reaches the Manager."""

    def _run(self, tmp_path: Path, handler: str, update: Any, *ids: str) -> list[MessageEnvelope]:
        from looper.agents.channels.telegram import TelegramChannelAdapter

        async def _main() -> list[MessageEnvelope]:
            bus = MessageBus(runtime_root=tmp_path)
            adapter = TelegramChannelAdapter(bot_token="0:not-a-token", allowlist=_allowlist("channel-telegram", *ids))
            adapter._bus = bus  # what start() sets, without polling Telegram
            await getattr(adapter, handler)(update, None)
            messages = _manager_messages(bus)
            await bus.shutdown()
            return messages

        return asyncio.run(_main())

    def test_a_listed_sender_reaches_the_manager(self, tmp_path: Path) -> None:
        (message,) = self._run(tmp_path, "_on_message", _tg_update(7, "build it"), "7")
        assert message.message_type == MessageType.USER_MESSAGE
        assert message.payload["text"] == "build it"
        assert message.payload["channel_context"]["user_id"] == 7

    @pytest.mark.parametrize("handler", ["_on_message", "_cmd_start", "_cmd_status", "_cmd_help"])
    def test_an_unlisted_sender_is_dropped_without_a_reply(
        self, tmp_path: Path, handler: str, caplog: pytest.LogCaptureFixture,
    ) -> None:
        update = _tg_update(8, "rm -rf the secret plan")
        with caplog.at_level("WARNING"):
            assert self._run(tmp_path, handler, update, "7") == []
        update.message.reply_text.assert_not_awaited()
        (line,) = [r.getMessage() for r in caplog.records if "allowlist" in r.getMessage()]
        assert "channel-telegram" in line and "'8'" in line and "secret plan" not in line

    @pytest.mark.parametrize("handler", ["_on_message", "_cmd_new"])
    @pytest.mark.parametrize(("replies_to", "refs"), [(None, {}), (17, {"reply_to_message_id": "17"})])
    def test_a_messages_id_and_the_one_it_replies_to_reach_the_manager(
        self, tmp_path: Path, handler: str, replies_to: int | None, refs: dict[str, str],
    ) -> None:
        (message,) = self._run(tmp_path, handler, _tg_update(7, "选 A", message_id=41, replies_to=replies_to), "7")
        assert message.payload["channel_context"] == {"chat_id": 99, "user_id": 7, "username": "someone",
                                                      "message_id": "41", "sender_kind": "person", **refs}

    def test_an_edited_new_has_no_message_to_name(self, tmp_path: Path) -> None:
        update = _tg_update(7, "/new")
        update.message = None  # how python-telegram-bot gives an edited message: as edited_message
        (message,) = self._run(tmp_path, "_cmd_new", update, "7")
        assert message.payload["channel_context"] == {"chat_id": 99, "user_id": 7, "username": "someone",
                                                      "sender_kind": "person"}

    @pytest.mark.parametrize("on", [True, False])
    def test_todo_forwards_only_while_the_needs_you_summary_is_on(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, on: bool,
    ) -> None:
        from unittest.mock import AsyncMock

        from looper.agents import attention

        monkeypatch.setattr(attention, "enabled", AsyncMock(return_value=on))
        messages = self._run(tmp_path, "_cmd_todo", _tg_update(7, "/todo"), "7")
        assert [message.payload["text"] for message in messages] == (["/todo"] if on else [])

    def test_stop_forwards_for_a_listed_sender_only(self, tmp_path: Path) -> None:
        (message,) = self._run(tmp_path, "_cmd_stop", _tg_update(7, "/stop"), "7")
        assert message.payload["text"] == "/stop"
        update = _tg_update(8, "/stop")
        assert self._run(tmp_path, "_cmd_stop", update, "7") == []
        update.message.reply_text.assert_not_awaited()

    def test_stop_is_a_registered_command(self) -> None:
        from looper.agents.channels.telegram import _BOT_COMMANDS

        assert "stop" in dict(_BOT_COMMANDS)

    def test_the_menu_lists_stop_only_while_the_setting_is_on(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from looper.agents import chat_settings
        from looper.agents.channels.telegram import _BOT_COMMANDS, bot_commands

        assert "stop" not in dict(bot_commands())  # off in the pre-default-on baseline
        monkeypatch.setattr(chat_settings, "_stop_enabled", True)
        assert "stop" in dict(bot_commands())
        assert [n for n, _ in bot_commands()] == [n for n, _ in _BOT_COMMANDS]

    def test_the_menu_lists_stop_by_default_under_shipped_defaults(
        self, monkeypatch: pytest.MonkeyPatch, shipped_defaults: None,
    ) -> None:
        from looper.agents import chat_settings
        from looper.agents.channels.telegram import _BOT_COMMANDS, bot_commands

        assert "stop" in dict(bot_commands())
        assert [n for n, _ in bot_commands()] == [n for n, _ in _BOT_COMMANDS]
        monkeypatch.setattr(chat_settings, "_stop_enabled", False)
        assert "stop" not in dict(bot_commands())

    def test_the_menu_and_help_share_one_list(self) -> None:
        from looper.agents import chat_commands
        from looper.agents.channels.telegram import bot_commands

        assert bot_commands() == chat_commands.available()
        assert all(f"/{n} — {d}" in chat_commands.help_text() for n, d in bot_commands())

    def test_status_names_only_its_chat(self, tmp_path: Path) -> None:
        (message,) = self._run(tmp_path, "_cmd_status", _tg_update(7, "/status", replies_to=17), "7")
        assert message.payload["channel_context"] == {"chat_id": 99}

    def test_a_message_without_a_sender_is_dropped(self, tmp_path: Path) -> None:
        assert self._run(tmp_path, "_on_message", _tg_update(None), "7") == []

    def test_a_listed_sender_still_gets_the_commands(self, tmp_path: Path) -> None:
        update = _tg_update(7)
        assert self._run(tmp_path, "_cmd_help", update, "7") == []
        update.message.reply_text.assert_awaited_once()
        (status,) = self._run(tmp_path, "_cmd_status", _tg_update(7), "7")
        assert status.message_type == MessageType.USER_MESSAGE

    def test_an_empty_allowlist_keeps_the_channel_from_starting(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    ) -> None:
        from looper.agents.channels.telegram import TelegramChannelAdapter

        async def _main() -> tuple[Any, dict[str, Any]]:
            bus = MessageBus(runtime_root=tmp_path)
            adapter = TelegramChannelAdapter(bot_token="0:not-a-token", allowlist=_allowlist("channel-telegram"))
            await adapter.start(bus)  # would poll Telegram if it started
            await bus.shutdown()
            return adapter._app, adapter.healthcheck()

        with caplog.at_level("ERROR"):
            app, health = asyncio.run(_main())
        assert app is None and not health["healthy"]
        assert "channel-telegram not started" in caplog.text and "allowlist is empty" in caplog.text


BOT_OPEN_ID = "ou_b0b0b0b0b0b0"
# How lark-cli shows a message that @-mentions the bot: the mention in ``mentions``, by open_id, and as ``@name``
# in the text.
BOT_MENTION = {"id": BOT_OPEN_ID, "key": "@_user_1", "name": "HelperBot"}


def _lark_event(open_id: str | None, text: str = "hello", **fields: Any) -> dict[str, Any]:
    """A message event as ``lark-cli event consume im.message.receive_v1`` prints it: flat, the sender's open_id
    in ``sender_id`` and a text message's text in ``content``."""
    event = {"type": "im.message.receive_v1", "chat_id": "oc_1", "chat_type": "p2p", "message_id": "om_1",
             "message_type": "text", "sender_type": "user", "content": text, **fields}
    if open_id is not None:
        event["sender_id"] = open_id
    return event


class TestLarkAllowlist:
    """At the adapter's event handler: only a listed open_id reaches the Manager."""

    def _run(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, event: dict[str, Any], *ids: str,
             bot_open_id: str = BOT_OPEN_ID) -> Any:
        from types import SimpleNamespace

        from looper.agents.channels import lark_cli
        from looper.agents.channels.lark import LarkChannelAdapter

        sent: list[tuple[str, str]] = []
        rejected: list[tuple[str, str | None]] = []
        reacted: list[str] = []

        async def _send(self: Any, chat_id: str, text: str) -> None:
            sent.append((chat_id, text))

        async def _react(self: Any, chat_id: str, message_id: str) -> None:
            reacted.append(message_id)

        async def _rejected(sender_id: str, chat_id: str | None) -> None:
            rejected.append((sender_id, chat_id))

        async def _names(open_ids: Any, profile: str | None = None) -> dict[str, str]:
            return {OPEN_ID: "Ada Lovelace"}

        monkeypatch.setattr(LarkChannelAdapter, "_send_lark_message", _send)
        monkeypatch.setattr(LarkChannelAdapter, "_react", _react)
        monkeypatch.setattr(lark_cli, "names", _names)

        async def _main() -> Any:
            bus = MessageBus(runtime_root=tmp_path)
            adapter = LarkChannelAdapter(runtime_root=tmp_path, allowlist=_allowlist("channel-lark", *ids),
                                         on_rejected=_rejected, bot_open_id=bot_open_id)
            adapter._bus = bus  # what start() sets, without running lark-cli
            await adapter._handle_lark_event(event)
            messages = _manager_messages(bus)
            await asyncio.gather(*adapter._reactions._pending)
            await adapter.stop()
            await bus.shutdown()
            return SimpleNamespace(messages=messages, sent=sent, conversations=dict(adapter._correlation_chat),
                                   rejected=rejected, reacted=reacted, replies_to=dict(adapter._group_message))

        return asyncio.run(_main())

    @pytest.mark.parametrize("sender_type", ["user", "bot", "app"])
    @pytest.mark.parametrize(("text", "mentions", "seen"), [
        ("@HelperBot build it", [BOT_MENTION], "build it"),
        ("@_user_1 build it", [BOT_MENTION], "build it"),  # the placeholder, where lark-cli left it
        # Without the bot's mention, a word starting with @ is the sender's.
        ("@Alan build it", [], "@Alan build it"),
        ("mail me at ada@example.test", [], "mail me at ada@example.test"),
    ])
    def test_a_listed_sender_reaches_the_manager(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str,
                                                 mentions: list[dict[str, str]], seen: str, sender_type: str) -> None:
        got = self._run(tmp_path, monkeypatch,
                        _lark_event(OPEN_ID, text, mentions=mentions, sender_type=sender_type), OPEN_ID)
        (message,) = got.messages
        assert message.payload["text"] == seen
        assert message.payload["channel_context"]["sender_id"] == OPEN_ID
        assert got.reacted == ["om_1"] and got.replies_to == {}

    def test_an_unlisted_sender_is_dropped_without_a_reply(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        with caplog.at_level("WARNING"):
            seen = self._run(tmp_path, monkeypatch, _lark_event(OTHER_OPEN_ID, "the secret plan"), OPEN_ID)
        assert seen.messages == [] and seen.sent == [] and seen.conversations == {} and seen.reacted == []
        # Recorded, never what they wrote, so Settings → Channels can name the sender and let them in.
        assert seen.rejected == [(OTHER_OPEN_ID, None)]
        (line,) = [r.getMessage() for r in caplog.records if "allowlist" in r.getMessage()]
        assert "channel-lark" in line and OTHER_OPEN_ID in line and "secret plan" not in line

    def test_only_the_open_id_counts(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # The list holds open_ids; an event without one, or another sender, does not reach the Manager.
        assert self._run(tmp_path, monkeypatch, _lark_event(None), OPEN_ID).messages == []
        assert self._run(tmp_path, monkeypatch, _lark_event(OTHER_OPEN_ID), "5d9bdxxx").messages == []

    @pytest.mark.parametrize(("sender", "fields"), [
        (OTHER_OPEN_ID, {"sender_type": "bot"}),
        (OPEN_ID, {"type": "im.message.reaction.created_v1"}), (OPEN_ID, {"content": "  "}),
    ], ids=["fields0", "fields1", "fields2"])
    def test_bots_other_events_and_empty_messages_do_not_reach_the_manager(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sender: str, fields: dict[str, Any],
    ) -> None:
        got = self._run(tmp_path, monkeypatch, _lark_event(sender, **fields), OPEN_ID)
        assert got.messages == [] and got.sent == [] and got.conversations == {} and got.reacted == []

    @pytest.mark.parametrize("sender", [OPEN_ID, OTHER_OPEN_ID])
    @pytest.mark.parametrize(("text", "mentions", "bot_open_id"), [
        ("hi all", [], BOT_OPEN_ID),
        ("@Alan look", [{"id": OTHER_OPEN_ID, "key": "@_user_1", "name": "Alan"}], BOT_OPEN_ID),
        # Only the bot's open_id counts, never its name in the text.
        ("@HelperBot hi", [{"id": OTHER_OPEN_ID, "key": "@_user_1", "name": "HelperBot"}], BOT_OPEN_ID),
        ("@HelperBot hi", [], BOT_OPEN_ID),
        # An adapter that does not know its bot's open_id takes no group message.
        ("@HelperBot hi", [BOT_MENTION], ""),
    ])
    def test_a_group_message_that_does_not_mention_the_bot_is_ignored_entirely(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sender: str, text: str, mentions: list[Any],
        bot_open_id: str,
    ) -> None:
        event = _lark_event(sender, text, chat_type="group", chat_id="oc_team", mentions=mentions)
        seen = self._run(tmp_path, monkeypatch, event, OPEN_ID, bot_open_id=bot_open_id)
        # No reaction, nothing for the Manager (so nothing stored), no record of who wrote, no reply.
        assert (seen.messages, seen.conversations, seen.rejected, seen.reacted, seen.sent) == ([], {}, [], [], [])

    def test_a_listed_senders_mention_in_a_group_reaches_the_manager(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        event = _lark_event(OPEN_ID, "@HelperBot what runs now?", chat_type="group", chat_id="oc_team",
                            mentions=[BOT_MENTION], message_id="om_7")
        seen = self._run(tmp_path, monkeypatch, event, OPEN_ID)
        (message,) = seen.messages
        assert message.payload["text"] == "what runs now?"
        assert message.payload["channel_context"] == {"chat_id": "oc_team", "chat_type": "group",
                                                      "sender_id": OPEN_ID, "message_id": "om_7",
                                                      "sender_name": "Ada Lovelace", "sender_kind": "person"}
        # Seen at once; its answer replies to it in the group.
        assert seen.reacted == ["om_7"] and seen.replies_to == {message.correlation_id: "om_7"}

    def test_a_group_mention_of_stop_reaches_the_manager_as_stop(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        event = _lark_event(OPEN_ID, "@HelperBot /stop", chat_type="group", chat_id="oc_team",
                            mentions=[BOT_MENTION], message_id="om_8")
        (message,) = self._run(tmp_path, monkeypatch, event, OPEN_ID).messages
        assert message.payload["text"] == "/stop"

    @pytest.mark.parametrize(("text", "seen"), [
        ("@HelperBot /gates", "/gates"),
        ("@_user_1 /gate 1 用 Redis", "/gate 1 用 Redis"),
        ("@HelperBot /gate 2 end", "/gate 2 end"),
    ])
    @pytest.mark.parametrize("chat_type", ["group", "p2p"])
    def test_the_gate_commands_reach_the_handler_with_the_mention_stripped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str, seen: str, chat_type: str,
    ) -> None:
        if chat_type == "p2p":
            text = text.split(" ", 1)[1]
            seen = text
        event = _lark_event(OPEN_ID, text, chat_type=chat_type, chat_id="oc_team", mentions=[BOT_MENTION],
                            message_id="om_8")
        (message,) = self._run(tmp_path, monkeypatch, event, OPEN_ID).messages
        assert message.payload["text"] == seen
        assert message.payload["channel_context"]["chat_id"] == "oc_team"
        assert message.payload["channel_context"]["chat_type"] == chat_type

    @pytest.mark.parametrize(("refs", "seen"), [
        ({"reply_to": "om_card", "root_id": "om_card"}, {"reply_to": "om_card", "root_id": "om_card"}),
        # A reply further down a thread: the message it answers, and the thread's first.
        ({"reply_to": "om_answer", "root_id": "om_card"}, {"reply_to": "om_answer", "root_id": "om_card"}),
        ({}, {}),
        # Empty, or not a message id: no reference.
        ({"reply_to": "", "root_id": None}, {}),
        ({"reply_to": 7, "root_id": ["om_card"]}, {}),
    ])
    @pytest.mark.parametrize("group", [False, True])
    def test_a_replys_references_reach_the_manager(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                  refs: dict[str, Any], seen: dict[str, str], group: bool) -> None:
        where = {"chat_type": "group", "mentions": [BOT_MENTION]} if group else {}
        event = _lark_event(OPEN_ID, "@HelperBot 选 A" if group else "选 A", message_id="om_7", **where, **refs)
        (message,) = self._run(tmp_path, monkeypatch, event, OPEN_ID).messages
        assert message.payload["text"] == "选 A"
        assert message.payload["channel_context"] == {
            "chat_id": "oc_1", "chat_type": "group" if group else "p2p", "sender_id": OPEN_ID, "message_id": "om_7",
            "sender_kind": "person", **({"sender_name": "Ada Lovelace"} if group else {}), **seen}

    @pytest.mark.parametrize("reference", ["reply_to", "root_id"])
    def test_a_mention_only_reply_in_a_group_reaches_the_manager(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reference: str,
    ) -> None:
        event = _lark_event(OPEN_ID, "@HelperBot", chat_type="group", mentions=[BOT_MENTION],
                            **{reference: "om_card"})
        (message,) = self._run(tmp_path, monkeypatch, event, OPEN_ID).messages
        assert message.payload["text"] == ""
        assert message.payload["channel_context"][reference] == "om_card"

    def test_a_mention_only_message_to_nothing_is_ignored(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        event = _lark_event(OPEN_ID, "@HelperBot", chat_type="group", mentions=[BOT_MENTION])
        seen = self._run(tmp_path, monkeypatch, event, OPEN_ID)
        assert (seen.messages, seen.conversations, seen.reacted, seen.sent) == ([], {}, [], [])

    def test_an_unlisted_senders_mention_in_a_group_is_recorded_with_its_chat(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        event = _lark_event(OTHER_OPEN_ID, "@HelperBot the secret plan", chat_type="group", chat_id="oc_team",
                            mentions=[BOT_MENTION])
        seen = self._run(tmp_path, monkeypatch, event, OPEN_ID)
        assert (seen.messages, seen.conversations, seen.reacted, seen.sent) == ([], {}, [], [])
        assert seen.rejected == [(OTHER_OPEN_ID, "oc_team")]

    def test_the_reply_goes_back_to_the_chat_the_message_came_from(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        seen = self._run(tmp_path, monkeypatch, _lark_event(OPEN_ID, "hello", chat_id="oc_team"), OPEN_ID)
        (message,) = seen.messages
        assert seen.conversations == {message.correlation_id: "oc_team"}
        assert message.payload["channel_context"] == {"chat_id": "oc_team", "chat_type": "p2p",
                                                      "sender_id": OPEN_ID, "message_id": "om_1",
                                                      "sender_kind": "person"}

    def test_an_empty_allowlist_keeps_the_channel_from_starting(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        from looper.agents.channels import lark
        # lark-cli is there: only the empty list stops it.
        monkeypatch.setattr(lark, "_check_lark_cli_available", lambda: True)

        async def _main() -> tuple[Any, dict[str, Any]]:
            bus = MessageBus(runtime_root=tmp_path)
            adapter = lark.LarkChannelAdapter(runtime_root=tmp_path, allowlist=_allowlist("channel-lark"))
            await adapter.start(bus)
            tasks = adapter._collector_task
            await adapter.stop()
            await bus.shutdown()
            return tasks, adapter.healthcheck()

        with caplog.at_level("ERROR"):
            collector, health = asyncio.run(_main())
        assert collector is None and not health["healthy"]
        assert "channel-lark not started" in caplog.text and "allowlist is empty" in caplog.text
