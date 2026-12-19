"""Comprehensive tests for Lark CardKit v1 streaming, automatic fallback,
rich live streaming cards, non-blocking ingress, pre-redact filtering, steer follow-ups,
and per-chat concurrent outbound delivery.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from looper.agents.bus import MessageBus
from looper.agents.channels import lark, lark_bot
from looper.agents.channels.allowlist import SenderAllowlist
from looper.agents.channels.chat_routing import RouteAction, RouteDecision
from looper.agents.channels.lark import LarkChannelAdapter
from looper.agents.channels.lark_api import LarkApi, LarkApiError
from looper.agents.channels.lark_cli import RECEIVE_EVENT
from looper.agents.channels.lark_single_card import (
    CARDKIT_THROTTLE_INTERVAL_SEC,
    MAX_CARD_PAYLOAD_BYTES,
    MAX_PATCH_PROGRESS_EDITS,
    PATCH_THROTTLE_INTERVAL_SEC,
    STREAM_ELEMENT_ID,
    SingleCardReply,
    build_streaming_card_json,
    split_card_overflow,
)
from looper.agents.channels.lark_transport import CliTransport, LarkTransportKind
from looper.agents.message import MessageEnvelope, MessageType, channel_address, manager_address


def _mock_cardkit_api(
    *,
    create_error: tuple[int, int, str] | None = None,
    stream_error_on_call: int | None = None,
    stream_error_always: bool = False,
    stream_error: tuple[int, int, str] = (403, 99991672, "missing cardkit scope"),
) -> tuple[LarkApi, list[dict[str, Any]]]:
    """Create a LarkApi backed by httpx.MockTransport recording every HTTP call."""
    calls: list[dict[str, Any]] = []
    card_seq = 0
    msg_seq = 0
    stream_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal card_seq, msg_seq, stream_calls
        path = request.url.path
        if path == "/open-apis/auth/v3/tenant_access_token/internal":
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "tok_test", "expire": 7200})

        body = json.loads(request.content.decode("utf-8")) if request.content else None
        calls.append({"method": request.method, "path": path, "body": body})

        if request.method == "POST" and path == "/open-apis/cardkit/v1/cards":
            if create_error is not None:
                status, code, msg = create_error
                return httpx.Response(status, json={"code": code, "msg": msg})
            card_seq += 1
            return httpx.Response(200, json={"code": 0, "data": {"card_id": f"card_{card_seq}"}})

        if request.method == "PUT" and path.startswith("/open-apis/cardkit/v1/cards/") and path.endswith("/content"):
            stream_calls += 1
            if stream_error_always or (stream_error_on_call is not None and stream_calls == stream_error_on_call):
                status, code, msg = stream_error
                return httpx.Response(status, json={"code": code, "msg": msg})
            return httpx.Response(200, json={"code": 0, "data": {}})

        if request.method == "PATCH" and path.startswith("/open-apis/cardkit/v1/cards/") and path.endswith("/settings"):
            return httpx.Response(200, json={"code": 0, "data": {}})

        if request.method == "POST" and path.startswith("/open-apis/im/v1/messages"):
            msg_seq += 1
            return httpx.Response(200, json={"code": 0, "data": {"message_id": f"om_msg_{msg_seq}", "chat_id": "oc_dm"}})

        if request.method == "PATCH" and path.startswith("/open-apis/im/v1/messages/"):
            return httpx.Response(200, json={"code": 0, "data": {}})

        return httpx.Response(404, json={"code": 404, "msg": f"unhandled {request.method} {path}"})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    api = LarkApi("cli_cardkit_test", "secret_test", http=http)
    return api, calls


def _bot_adapter_with_api(tmp_path: Path, api: LarkApi) -> tuple[LarkChannelAdapter, MessageBus]:
    bus = MessageBus(runtime_root=tmp_path)
    adapter = lark_bot.make_adapter(
        {"app_id": api.app_id, "domain": "feishu"},
        "secret_test",
        runtime_root=tmp_path,
        allowlist=SenderAllowlist("channel-lark_bot", frozenset({"ou_user_1"})),
        on_rejected=None,
        bot_open_id="ou_bot_1",
    )
    # Replace internal HTTP client with mock API client.
    adapter._transport.inner._api = api
    adapter._bus = bus
    return adapter, bus


# --- 1. CardKit v1 streaming create -> incremental content (monotonic sequence) -> close ---


def test_cardkit_v1_streaming_lifecycle_monotonic_sequence_and_inplace_finalize(tmp_path: Path) -> None:
    async def main() -> None:
        now = 100.0
        api, calls = _mock_cardkit_api()
        adapter, bus = _bot_adapter_with_api(tmp_path, api)
        adapter._single_cards._clock = lambda: now
        adapter._correlation_chat["c_ck"] = "oc_dm"

        try:
            # 1) Opening thinking_delta creates CardKit streaming card & sends entity message.
            r1 = await adapter.deliver(MessageEnvelope.create(
                source=manager_address("manager"),
                target=channel_address("lark_bot", adapter.channel_id),
                message_type=MessageType.STATUS_UPDATE,
                payload={"kind": "thinking_delta", "text": "analyzing request"},
                correlation_id="c_ck",
            ))
            assert r1.success
            assert api.cardkit_supported is True

            # 2) After 250ms cadence, answer.delta pushes element content with sequence=1.
            now += CARDKIT_THROTTLE_INTERVAL_SEC + 0.01
            r2 = await adapter.deliver(MessageEnvelope.create(
                source=manager_address("manager"),
                target=channel_address("lark_bot", adapter.channel_id),
                message_type=MessageType.STATUS_UPDATE,
                payload={"kind": "delta", "text": "Hello "},
                correlation_id="c_ck",
            ))
            assert r2.success

            # 3) Another delta 300ms later pushes accumulated text with sequence=2.
            now += 0.3
            r3 = await adapter.deliver(MessageEnvelope.create(
                source=manager_address("manager"),
                target=channel_address("lark_bot", adapter.channel_id),
                message_type=MessageType.STATUS_UPDATE,
                payload={"kind": "delta", "text": "world!"},
                correlation_id="c_ck",
            ))
            assert r3.success

            # 4) Final AGENT_REPLY flushes final content (seq=3) and closes streaming_mode=False (seq=4).
            now += 0.05
            r4 = await adapter.deliver(MessageEnvelope.create(
                source=manager_address("manager"),
                target=channel_address("lark_bot", adapter.channel_id),
                message_type=MessageType.AGENT_REPLY,
                payload={"text": "Hello world! Done."},
                correlation_id="c_ck",
            ))
            assert r4.success
            assert r4.external_id == "om_msg_1"

            # Verify exact CardKit v1 HTTP call sequence and zero duplicate messages.
            create_calls = [c for c in calls if c["path"] == "/open-apis/cardkit/v1/cards"]
            send_calls = [c for c in calls if c["method"] == "POST" and c["path"] == "/open-apis/im/v1/messages"]
            put_calls = [c for c in calls if c["method"] == "PUT" and c["path"].endswith("/content")]
            close_calls = [c for c in calls if c["method"] == "PATCH" and c["path"].endswith("/settings")]
            patch_msg_calls = [c for c in calls if c["method"] == "PATCH" and c["path"].startswith("/open-apis/im/v1/messages/")]

            assert len(create_calls) == 1
            card_json = json.loads(create_calls[0]["body"]["data"])
            assert card_json["schema"] == "2.0"
            assert card_json["config"]["streaming_mode"] is True
            assert card_json["body"]["elements"][0]["element_id"] == STREAM_ELEMENT_ID

            assert len(send_calls) == 1
            assert send_calls[0]["body"]["msg_type"] == "interactive"
            assert json.loads(send_calls[0]["body"]["content"]) == {"type": "card", "data": {"card_id": "card_1"}}

            assert len(put_calls) == 3
            assert [c["body"]["sequence"] for c in put_calls] == [1, 2, 3]
            assert put_calls[0]["body"]["content"] == "Hello "
            assert put_calls[1]["body"]["content"] == "Hello world!"
            assert put_calls[2]["body"]["content"] == "Hello world! Done."

            assert len(close_calls) == 1
            assert close_calls[0]["body"]["sequence"] == 4
            close_settings = json.loads(close_calls[0]["body"]["settings"])
            assert close_settings["config"]["streaming_mode"] is False
            assert patch_msg_calls == []
        finally:
            await adapter.stop()
            await bus.shutdown()
            await api._http.aclose()

    asyncio.run(main())


# --- 2. One-time automatic fallback on 403 / 99991672 without repeated CardKit calls ---


@pytest.mark.parametrize(
    ("status", "code", "msg"),
    [
        (403, 99991672, "Access denied: missing cardkit:card:write"),
        (400, 200300, "cardkit not enabled"),
    ],
    ids=["403_99991672", "400_200300"],
)
def test_cardkit_one_time_automatic_fallback_skips_cardkit_on_subsequent_turns(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, status: int, code: int, msg: str,
) -> None:
    caplog.set_level(logging.WARNING, logger="looper.agents.channels.lark_api")

    async def main() -> None:
        api, calls = _mock_cardkit_api(create_error=(status, code, msg))
        adapter, bus = _bot_adapter_with_api(tmp_path, api)
        adapter._correlation_chat["turn_1"] = "oc_dm"
        adapter._correlation_chat["turn_2"] = "oc_dm"

        try:
            # Turn 1: tries CardKit once, gets 403/99991672, marks unsupported, falls back seamlessly to PATCH.
            assert api.cardkit_supported is True
            assert (await adapter.deliver(MessageEnvelope.create(
                source=manager_address("manager"),
                target=channel_address("lark_bot", adapter.channel_id),
                message_type=MessageType.STATUS_UPDATE,
                payload={"kind": "delta", "text": "Streaming turn 1"},
                correlation_id="turn_1",
            ))).success
            assert api.cardkit_supported is False
            assert (await adapter.deliver(MessageEnvelope.create(
                source=manager_address("manager"),
                target=channel_address("lark_bot", adapter.channel_id),
                message_type=MessageType.AGENT_REPLY,
                payload={"text": "Final turn 1"},
                correlation_id="turn_1",
            ))).success

            # Turn 2: skips CardKit completely (zero additional CardKit POSTs).
            assert (await adapter.deliver(MessageEnvelope.create(
                source=manager_address("manager"),
                target=channel_address("lark_bot", adapter.channel_id),
                message_type=MessageType.STATUS_UPDATE,
                payload={"kind": "delta", "text": "Streaming turn 2"},
                correlation_id="turn_2",
            ))).success
            assert (await adapter.deliver(MessageEnvelope.create(
                source=manager_address("manager"),
                target=channel_address("lark_bot", adapter.channel_id),
                message_type=MessageType.AGENT_REPLY,
                payload={"text": "Final turn 2"},
                correlation_id="turn_2",
            ))).success

            cardkit_creates = [c for c in calls if c["path"] == "/open-apis/cardkit/v1/cards"]
            msg_sends = [c for c in calls if c["method"] == "POST" and c["path"] == "/open-apis/im/v1/messages"]
            msg_patches = [c for c in calls if c["method"] == "PATCH" and c["path"].startswith("/open-apis/im/v1/messages/")]

            assert len(cardkit_creates) == 1  # only tried once across both turns
            assert len(msg_sends) == 2
            assert len(msg_patches) == 2
            assert json.loads(msg_patches[0]["body"]["content"])["body"]["elements"][0]["content"] == "Final turn 1"
            assert json.loads(msg_patches[1]["body"]["content"])["body"]["elements"][0]["content"] == "Final turn 2"
            # Logged a single clear warning from lark_api.
            fallback_logs = [r for r in caplog.records if "CardKit v1 streaming unavailable" in r.message]
            assert len(fallback_logs) == 1
        finally:
            await adapter.stop()
            await bus.shutdown()
            await api._http.aclose()

    asyncio.run(main())


def test_cardkit_mid_stream_error_marks_unsupported_and_preserves_final_answer(tmp_path: Path) -> None:
    async def main() -> None:
        now = 10.0
        api, calls = _mock_cardkit_api(stream_error_on_call=1)
        adapter, bus = _bot_adapter_with_api(tmp_path, api)
        adapter._single_cards._clock = lambda: now
        adapter._correlation_chat["c_mid"] = "oc_dm"

        try:
            await adapter.deliver(MessageEnvelope.create(
                source=manager_address("manager"),
                target=channel_address("lark_bot", adapter.channel_id),
                message_type=MessageType.STATUS_UPDATE,
                payload={"kind": "delta", "text": "Part 1"},
                correlation_id="c_mid",
            ))
            now += 1.0
            await adapter.deliver(MessageEnvelope.create(
                source=manager_address("manager"),
                target=channel_address("lark_bot", adapter.channel_id),
                message_type=MessageType.STATUS_UPDATE,
                payload={"kind": "delta", "text": " Part 2"},
                correlation_id="c_mid",
            ))
            assert api.cardkit_supported is False

            res = await adapter.deliver(MessageEnvelope.create(
                source=manager_address("manager"),
                target=channel_address("lark_bot", adapter.channel_id),
                message_type=MessageType.AGENT_REPLY,
                payload={"text": "Complete final answer"},
                correlation_id="c_mid",
            ))
            assert res.success
            patches = [c for c in calls if c["method"] == "PATCH" and c["path"].startswith("/open-apis/im/v1/messages/")]
            assert patches
            assert json.loads(patches[-1]["body"]["content"])["body"]["elements"][0]["content"] == "Complete final answer"
        finally:
            await adapter.stop()
            await bus.shutdown()
            await api._http.aclose()

    asyncio.run(main())


def test_patch_fallback_respects_18_edit_cap_and_1_2s_cadence() -> None:
    async def main() -> None:
        now = 0.0
        patches: list[str] = []

        async def send_card(_card: dict[str, Any]) -> str:
            return "om_cap_1"

        async def update_card(_mid: str, card: dict[str, Any]) -> None:
            patches.append(card["body"]["elements"][0]["content"])

        async def send_fallback(_text: str) -> str:
            return "om_fb"

        reply = SingleCardReply(
            send_card=send_card,
            update_card=update_card,
            send_fallback=send_fallback,
            clock=lambda: now,
        )
        assert reply._active_min_interval() == PATCH_THROTTLE_INTERVAL_SEC

        await reply.push_progress("open")
        for idx in range(25):
            now += PATCH_THROTTLE_INTERVAL_SEC + 0.1
            await reply.push_progress(f"step {idx}")

        assert reply.patch_edits == MAX_PATCH_PROGRESS_EDITS
        assert len(patches) == MAX_PATCH_PROGRESS_EDITS

        # Finalize still gets its reserved edit under Lark's 20-edit cap.
        outcome = await reply.finish("final complete")
        assert outcome.success and not outcome.used_fallback
        assert len(patches) == MAX_PATCH_PROGRESS_EDITS + 1
        assert patches[-1] == "final complete"

    asyncio.run(main())


# --- 3. thinking_delta, tool_start, answer.delta live rendering + >28KB overflow chunking ---


def test_live_stream_thinking_tool_delta_collapse_and_clean_finalize(tmp_path: Path) -> None:
    async def main() -> None:
        now = 50.0
        api, calls = _mock_cardkit_api()
        adapter, bus = _bot_adapter_with_api(tmp_path, api)
        adapter._single_cards._clock = lambda: now
        adapter._correlation_chat["c_live"] = "oc_dm"

        try:
            long_thought = "First I inspect the repository structure and check all handlers. " * 5
            await adapter.deliver(MessageEnvelope.create(
                source=manager_address("manager"),
                target=channel_address("lark_bot", adapter.channel_id),
                message_type=MessageType.STATUS_UPDATE,
                payload={"kind": "thinking_delta", "text": long_thought},
                correlation_id="c_live",
            ))
            create_card = json.loads(
                next(c for c in calls if c["path"] == "/open-apis/cardkit/v1/cards")["body"]["data"]
            )
            initial_md = create_card["body"]["elements"][0]["content"]
            assert "💭 思考中…" in initial_md
            assert len(initial_md) < 160  # concise tail preview

            # tool_start renders 🔧 indicator immediately once throttle window passes.
            now += 0.3
            await adapter.deliver(MessageEnvelope.create(
                source=manager_address("manager"),
                target=channel_address("lark_bot", adapter.channel_id),
                message_type=MessageType.STATUS_UPDATE,
                payload={"kind": "tool_start", "tool": "Grep"},
                correlation_id="c_live",
            ))
            puts = [c for c in calls if c["method"] == "PUT" and c["path"].endswith("/content")]
            assert "🔧 Grep" in puts[-1]["body"]["content"]

            # Once answer.delta arrives, thinking preview collapses/hides and tool indicator clears.
            now += 0.3
            await adapter.deliver(MessageEnvelope.create(
                source=manager_address("manager"),
                target=channel_address("lark_bot", adapter.channel_id),
                message_type=MessageType.STATUS_UPDATE,
                payload={"kind": "delta", "text": "Here is the answer"},
                correlation_id="c_live",
            ))
            puts = [c for c in calls if c["method"] == "PUT" and c["path"].endswith("/content")]
            assert puts[-1]["body"]["content"] == "Here is the answer"
            assert "💭" not in puts[-1]["body"]["content"]
            assert "🔧" not in puts[-1]["body"]["content"]

            # Late thinking_delta after answer started does NOT re-show thinking.
            now += 0.3
            await adapter.deliver(MessageEnvelope.create(
                source=manager_address("manager"),
                target=channel_address("lark_bot", adapter.channel_id),
                message_type=MessageType.STATUS_UPDATE,
                payload={"kind": "thinking_delta", "text": "more internal thoughts"},
                correlation_id="c_live",
            ))
            puts_after_late_think = [c for c in calls if c["method"] == "PUT" and c["path"].endswith("/content")]
            assert len(puts_after_late_think) == len(puts)  # unchanged, no redundant write

            # Finalize replaces in-place with clean answer.
            now += 0.1
            final_res = await adapter.deliver(MessageEnvelope.create(
                source=manager_address("manager"),
                target=channel_address("lark_bot", adapter.channel_id),
                message_type=MessageType.AGENT_REPLY,
                payload={"text": "Here is the answer, finalized cleanly."},
                correlation_id="c_live",
            ))
            assert final_res.success
            puts_final = [c for c in calls if c["method"] == "PUT" and c["path"].endswith("/content")]
            assert puts_final[-1]["body"]["content"] == "Here is the answer, finalized cleanly."
            assert "💭" not in puts_final[-1]["body"]["content"]
            assert "🔧" not in puts_final[-1]["body"]["content"]
        finally:
            await adapter.stop()
            await bus.shutdown()
            await api._http.aclose()

    asyncio.run(main())


def test_overflow_reply_over_28kb_finalizes_card_and_sends_followup_chunks(tmp_path: Path) -> None:
    async def main() -> None:
        api, calls = _mock_cardkit_api()
        adapter, bus = _bot_adapter_with_api(tmp_path, api)
        adapter._correlation_chat["c_big"] = "oc_dm"

        # Construct a ~38KB reply with a fenced code block crossing the 28KB boundary.
        huge_body = "# Large Output\n\n```python\n" + ("print('line of output 0123456789')\n" * 1200) + "```\n\nEnd."
        assert len(huge_body.encode("utf-8")) > MAX_CARD_PAYLOAD_BYTES

        first_chunk, extra_chunks = split_card_overflow(huge_body)
        assert extra_chunks
        assert len(json.dumps(first_chunk, ensure_ascii=False).encode("utf-8")) <= MAX_CARD_PAYLOAD_BYTES
        for chunk in extra_chunks:
            assert len(json.dumps(chunk, ensure_ascii=False).encode("utf-8")) <= MAX_CARD_PAYLOAD_BYTES

        try:
            await adapter.deliver(MessageEnvelope.create(
                source=manager_address("manager"),
                target=channel_address("lark_bot", adapter.channel_id),
                message_type=MessageType.STATUS_UPDATE,
                payload={"kind": "thinking_delta", "text": "preparing large output"},
                correlation_id="c_big",
            ))
            res = await adapter.deliver(MessageEnvelope.create(
                source=manager_address("manager"),
                target=channel_address("lark_bot", adapter.channel_id),
                message_type=MessageType.AGENT_REPLY,
                payload={"text": huge_body},
                correlation_id="c_big",
            ))
            assert res.success

            put_calls = [c for c in calls if c["method"] == "PUT" and c["path"].endswith("/content")]
            close_calls = [c for c in calls if c["method"] == "PATCH" and c["path"].endswith("/settings")]
            msg_sends = [c for c in calls if c["method"] == "POST" and c["path"] == "/open-apis/im/v1/messages"]

            assert len(close_calls) == 1
            assert len(json.dumps(put_calls[-1]["body"]["content"], ensure_ascii=False).encode("utf-8")) <= MAX_CARD_PAYLOAD_BYTES
            # 1 interactive CardKit entity message + N follow-up post messages for overflow chunks.
            assert msg_sends[0]["body"]["msg_type"] == "interactive"
            followups = [c for c in msg_sends[1:] if c["body"]["msg_type"] == "post"]
            assert len(followups) == len(extra_chunks)
            combined_followup_text = "\n".join(
                json.loads(c["body"]["content"])["zh_cn"]["content"][0][0]["text"] for c in followups
            )
            assert "End." in combined_followup_text
        finally:
            await adapter.stop()
            await bus.shutdown()
            await api._http.aclose()

    asyncio.run(main())


# --- 4. BotTransport default single_card_streaming=True vs CliTransport False ---


def test_single_card_streaming_defaults_by_transport(tmp_path: Path) -> None:
    bot_adapter = lark_bot.make_adapter(
        {"app_id": "cli_default_test", "domain": "feishu"},
        "secret",
        runtime_root=tmp_path,
        allowlist=SenderAllowlist("channel-lark_bot", frozenset({"ou_1"})),
        on_rejected=None,
        bot_open_id="ou_bot",
    )
    assert bot_adapter._single_card_streaming is True

    bot_disabled_kw = lark_bot.make_adapter(
        {"app_id": "cli_default_test", "domain": "feishu"},
        "secret",
        runtime_root=tmp_path,
        allowlist=SenderAllowlist("channel-lark_bot", frozenset({"ou_1"})),
        on_rejected=None,
        bot_open_id="ou_bot",
        single_card_streaming=False,
    )
    assert bot_disabled_kw._single_card_streaming is False

    bot_disabled_cfg = lark_bot.make_adapter(
        {"app_id": "cli_default_test", "domain": "feishu", "single_card_streaming": False},
        "secret",
        runtime_root=tmp_path,
        allowlist=SenderAllowlist("channel-lark_bot", frozenset({"ou_1"})),
        on_rejected=None,
        bot_open_id="ou_bot",
    )
    assert bot_disabled_cfg._single_card_streaming is False

    cli_adapter = LarkChannelAdapter(
        allowlist=SenderAllowlist("channel-lark", frozenset({"ou_1"})),
        runtime_root=tmp_path,
        transport=CliTransport(),
    )
    assert cli_adapter._single_card_streaming is False


# --- 5. Cold _sender_name() does NOT hold _ingress_lock + immediate ack before slow PG ---


class _ConcurrentIngressTransport:
    kind = LarkTransportKind.BOT

    def __init__(self) -> None:
        self.slow_sender_started = asyncio.Event()
        self.slow_sender_release = asyncio.Event()
        self.reactions: list[str] = []

    def available(self) -> bool:
        return True

    async def names(self, open_ids: Any) -> dict[str, str]:
        ids = list(open_ids)
        if "ou_slow" in ids:
            self.slow_sender_started.set()
            await self.slow_sender_release.wait()
            return {"ou_slow": "Slow User"}
        return {oid: f"Fast-{oid}" for oid in ids}

    async def react(self, message_id: str) -> None:
        self.reactions.append(message_id)

    async def send(self, **kwargs: Any) -> str | None:
        return "om_s"

    async def reply(self, message_id: str, **kwargs: Any) -> str | None:
        return "om_r"

    async def edit(self, message_id: str, **kwargs: Any) -> None:
        return None

    async def delete(self, message_id: str) -> None:
        return None

    async def aclose(self) -> None:
        return None


def test_cold_sender_name_lookup_runs_outside_ingress_lock_and_does_not_block_other_chats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pg_observe_gate = asyncio.Event()
    pg_observe_started = asyncio.Event()

    async def slow_observe(channel: str, chat: str, **kwargs: Any) -> None:
        pg_observe_started.set()
        await pg_observe_gate.wait()

    monkeypatch.setattr(lark, "observe_chat", slow_observe)

    async def main() -> None:
        transport = _ConcurrentIngressTransport()
        bus = MessageBus(runtime_root=tmp_path)
        adapter = LarkChannelAdapter(
            allowlist=SenderAllowlist("channel-lark_bot", frozenset({"ou_slow", "ou_fast"})),
            runtime_root=tmp_path,
            bot_open_id="ou_bot",
            transport=transport,  # type: ignore[arg-type]
            channel_type="lark_bot",
            manager_running=lambda _: True,
            resolve_chat=lambda *_: RouteDecision(RouteAction.ADMIT, "manager", True),
        )
        adapter._bus = bus

        group_slow_event = {
            "type": RECEIVE_EVENT,
            "chat_id": "oc_group_slow",
            "chat_type": "group",
            "message_id": "om_slow_1",
            "message_type": "text",
            "sender_id": "ou_slow",
            "sender_type": "user",
            "mentions": [{"id": "ou_bot", "key": "@_user_1", "name": "Bot"}],
            "content": "@Bot slow group message",
        }
        other_chat_event = {
            "type": RECEIVE_EVENT,
            "chat_id": "oc_dm_fast",
            "chat_type": "p2p",
            "message_id": "om_fast_1",
            "message_type": "text",
            "sender_id": "ou_fast",
            "sender_type": "user",
            "content": "fast dm message",
        }

        try:
            task_slow = asyncio.create_task(adapter._handle_lark_event(group_slow_event))
            async with asyncio.timeout(2.0):
                await transport.slow_sender_started.wait()

            # While slow _sender_name is in flight, _ingress_lock MUST be free!
            assert adapter._ingress_lock.locked() is False

            # Reaction for om_slow_1 was already fired immediately even though PG observe_chat is blocked!
            await asyncio.sleep(0)
            assert "om_slow_1" in transport.reactions

            # Another chat's message publishes to Bus IMMEDIATELY while slow_sender AND slow PG observe_chat are blocked!
            task_fast = asyncio.create_task(adapter._handle_lark_event(other_chat_event))
            q = bus.get_queue("manager")
            async with asyncio.timeout(2.0):
                fast_env = await q.get()
            assert fast_env.payload["text"] == "fast dm message"
            assert not task_slow.done()

            # Unblock PG observe_chat and slow sender; both ingress calls await observe_chat before returning.
            pg_observe_gate.set()
            transport.slow_sender_release.set()
            async with asyncio.timeout(2.0):
                outcome_fast, outcome_slow = await asyncio.gather(task_fast, task_slow)
            assert outcome_fast == "handled"
            assert outcome_slow == "handled"
            slow_env = q.get_nowait()
            assert slow_env.payload["text"] == "slow group message"
            assert slow_env.payload["channel_context"]["sender_name"] == "Slow User"
        finally:
            pg_observe_gate.set()
            transport.slow_sender_release.set()
            await adapter.stop()
            await bus.shutdown()

    asyncio.run(main())


# --- 6. Per-chat concurrent outbound: slow chat A never blocks fast chat B; chat A stays FIFO ---


def test_per_chat_concurrent_outbound_prevents_cross_chat_hol_blocking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(lark, "record_reply", AsyncMock())

    async def main() -> None:
        bus = MessageBus(runtime_root=tmp_path)
        await bus.start()
        adapter = LarkChannelAdapter(
            allowlist=SenderAllowlist("channel-lark_bot", frozenset({"ou_1"})),
            runtime_root=tmp_path,
            transport=CliTransport(),
            channel_type="lark_bot",
        )
        adapter._bus = bus
        adapter._running = True

        a1_started = asyncio.Event()
        a1_release = asyncio.Event()
        all_done = asyncio.Event()
        delivered_order: list[str] = []

        async def fake_deliver(envelope: MessageEnvelope) -> Any:
            from looper.agents.channels.base import DeliveryReceipt

            tag = envelope.payload["text"]
            if tag == "A1":
                a1_started.set()
                await a1_release.wait()
            delivered_order.append(tag)
            if len(delivered_order) == 4:
                all_done.set()
            return DeliveryReceipt(channel=adapter.channel_type, success=True, external_id=f"om_{tag}")

        adapter.deliver = fake_deliver  # type: ignore[method-assign]

        for chat_id, text in [("oc_A", "A1"), ("oc_A", "A2"), ("oc_B", "B1"), ("oc_B", "B2")]:
            await bus.publish(MessageEnvelope.create(
                source=manager_address("manager"),
                target=channel_address("lark_bot", adapter.channel_id),
                message_type=MessageType.AGENT_REPLY,
                payload={"text": text},
                metadata={"reply_route": {"chat_id": chat_id}},
            ))

        loop_task = asyncio.create_task(adapter._outbound_loop())
        try:
            async with asyncio.timeout(3.0):
                await a1_started.wait()
                # Wait until both B1 and B2 finish while A1 is still blocked.
                while "B2" not in delivered_order:
                    await asyncio.sleep(0.01)
                assert delivered_order == ["B1", "B2"]  # B finished cleanly; A2 did NOT bypass A1!
                a1_release.set()
                await all_done.wait()
            assert delivered_order == ["B1", "B2", "A1", "A2"]
        finally:
            a1_release.set()
            adapter._running = False
            loop_task.cancel()
            await asyncio.gather(loop_task, return_exceptions=True)
            await bus.shutdown()

    asyncio.run(main())


# --- 7. Pre-redact skip for ignored STATUS_UPDATE & merged_ack=True (zero orphan cards) ---


def test_pre_redact_skips_ignored_status_updates_and_merged_ack_opens_no_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    redact_calls: list[str] = []
    real_redact = lark.files.redact

    def spy_redact(value: str, *args: Any, **kwargs: Any) -> str:
        redact_calls.append(value)
        return real_redact(value, *args, **kwargs)

    monkeypatch.setattr(lark.files, "redact", spy_redact)

    async def main() -> None:
        # 1) BotTransport with single_card_streaming=True: merged_ack=True skips redact and opens NO card.
        api, calls = _mock_cardkit_api()
        bot_adapter, bus = _bot_adapter_with_api(tmp_path, api)
        bot_adapter._correlation_chat["c_merged"] = "oc_dm"
        bot_adapter._mark_turn_active("oc_dm", "c_merged")

        try:
            res = await bot_adapter.deliver(MessageEnvelope.create(
                source=manager_address("manager"),
                target=channel_address("lark_bot", bot_adapter.channel_id),
                message_type=MessageType.STATUS_UPDATE,
                payload={"merged_ack": True, "phase": True, "text": "merged into active turn"},
                correlation_id="c_merged",
            ))
            assert res.success
            assert redact_calls == []
            assert calls == []
            assert bot_adapter._single_cards.has_active("c_merged") is False
            assert bot_adapter._status.opened_at("c_merged") is None
            assert bot_adapter._has_active_turn("oc_dm") is False

            # 2) CliTransport (single_card_streaming=False): delta / thinking_delta / tool_start skip redact.
            cli_adapter = LarkChannelAdapter(
                allowlist=SenderAllowlist("channel-lark", frozenset({"ou_1"})),
                runtime_root=tmp_path,
                transport=CliTransport(),
            )
            cli_adapter._correlation_chat["c_cli"] = "oc_dm"
            for payload in (
                {"delta": True, "text": "chunk 1"},
                {"kind": "delta", "text": "chunk 2"},
                {"kind": "thinking_delta", "text": "reasoning"},
                {"kind": "tool_start", "tool": "Read", "text": "Read"},
                {"text": "   "},
            ):
                r = await cli_adapter.deliver(MessageEnvelope.create(
                    source=manager_address("manager"),
                    target=channel_address("lark", cli_adapter.channel_id),
                    message_type=MessageType.STATUS_UPDATE,
                    payload=payload,
                    correlation_id="c_cli",
                ))
                assert r.success
            assert redact_calls == []
            await cli_adapter.stop()
        finally:
            await bot_adapter.stop()
            await bus.shutdown()
            await api._http.aclose()

    asyncio.run(main())


# --- 8. Active-turn follow-up attaches delivery="steer" (unless /queue) ---


def test_active_turn_followup_attaches_delivery_steer_unless_queue_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(lark, "observe_chat", AsyncMock())

    async def main() -> None:
        api, _calls = _mock_cardkit_api()
        adapter, bus = _bot_adapter_with_api(tmp_path, api)
        q = bus.get_queue("manager")

        def dm_event(msg_id: str, text: str, *, chat_id: str = "oc_dm_1") -> dict[str, Any]:
            return {
                "type": RECEIVE_EVENT,
                "chat_id": chat_id,
                "chat_type": "p2p",
                "message_id": msg_id,
                "message_type": "text",
                "sender_id": "ou_user_1",
                "sender_type": "user",
                "content": text,
            }

        try:
            # First message in oc_dm_1: no active turn yet -> no "delivery" key.
            assert await adapter._handle_lark_event(dm_event("om_1", "start task")) == "handled"
            env1 = q.get_nowait()
            assert "delivery" not in env1.payload

            # Follow-up while turn 1 is active -> delivery="steer".
            assert await adapter._handle_lark_event(dm_event("om_2", "also check staging")) == "handled"
            env2 = q.get_nowait()
            assert env2.payload.get("delivery") == "steer"

            # Explicit /queue follow-up -> NOT steer.
            assert await adapter._handle_lark_event(dm_event("om_3", "/queue run later")) == "handled"
            env3 = q.get_nowait()
            assert "delivery" not in env3.payload

            # Message in another chat while oc_dm_1 is active -> NOT steer.
            assert await adapter._handle_lark_event(dm_event("om_4", "hello other", chat_id="oc_dm_2")) == "handled"
            env4 = q.get_nowait()
            assert "delivery" not in env4.payload

            # Steered turn 2 receives merged_ack, turn 3 and turn 1 complete -> oc_dm_1 is idle again.
            await adapter.deliver(MessageEnvelope.create(
                source=manager_address("manager"),
                target=channel_address("lark_bot", adapter.channel_id),
                message_type=MessageType.STATUS_UPDATE,
                payload={"merged_ack": True},
                correlation_id=env2.correlation_id,
            ))
            await adapter.deliver(MessageEnvelope.create(
                source=manager_address("manager"),
                target=channel_address("lark_bot", adapter.channel_id),
                message_type=MessageType.AGENT_REPLY,
                payload={"text": "done 1"},
                correlation_id=env1.correlation_id,
            ))
            await adapter.deliver(MessageEnvelope.create(
                source=manager_address("manager"),
                target=channel_address("lark_bot", adapter.channel_id),
                message_type=MessageType.AGENT_REPLY,
                payload={"text": "done 3"},
                correlation_id=env3.correlation_id,
            ))

            # Next fresh message in oc_dm_1 after active turns finished -> NO "delivery" key.
            assert await adapter._handle_lark_event(dm_event("om_5", "brand new question")) == "handled"
            env5 = q.get_nowait()
            assert "delivery" not in env5.payload
        finally:
            await adapter.stop()
            await bus.shutdown()
            await api._http.aclose()

    asyncio.run(main())


# --- 9. Real ManagerAgent wire payloads: {"thinking_delta": ...}, {"tool_start": {...}}, {"steer": "merged"} ---


def test_real_manager_wire_payloads_stream_thinking_tool_delta_and_merged_ack(tmp_path: Path) -> None:
    async def main() -> None:
        now = 200.0
        api, calls = _mock_cardkit_api()
        adapter, bus = _bot_adapter_with_api(tmp_path, api)
        adapter._single_cards._clock = lambda: now
        adapter._correlation_chat["c_mgr"] = "oc_dm"
        adapter._correlation_chat["c_steered"] = "oc_dm"
        adapter._mark_turn_active("oc_dm", "c_steered")

        try:
            # 1) Real ManagerAgent thinking_delta payload: {"thinking_delta": str} (no kind, no text).
            r1 = await adapter.deliver(MessageEnvelope.create(
                source=manager_address("manager"),
                target=channel_address("lark_bot", adapter.channel_id),
                message_type=MessageType.STATUS_UPDATE,
                payload={"thinking_delta": "inspecting lark channel handlers"},
                correlation_id="c_mgr",
            ))
            assert r1.success
            create_calls = [c for c in calls if c["path"] == "/open-apis/cardkit/v1/cards"]
            assert len(create_calls) == 1
            initial_md = json.loads(create_calls[0]["body"]["data"])["body"]["elements"][0]["content"]
            assert "💭 思考中…" in initial_md
            assert "inspecting lark channel handlers" in initial_md

            # 2) Real ManagerAgent tool_start payload: {"tool_start": {"tool_use_id", "name", "label"}}.
            now += 0.3
            r2 = await adapter.deliver(MessageEnvelope.create(
                source=manager_address("manager"),
                target=channel_address("lark_bot", adapter.channel_id),
                message_type=MessageType.STATUS_UPDATE,
                payload={"tool_start": {"tool_use_id": "t1", "name": "Read", "label": "Read foo.py"}},
                correlation_id="c_mgr",
            ))
            assert r2.success
            puts = [c for c in calls if c["method"] == "PUT" and c["path"].endswith("/content")]
            assert "🔧 Read foo.py" in puts[-1]["body"]["content"]

            # 3) Real ManagerAgent answer delta: {"text": chunk, "delta": True, "phase": False}.
            now += 0.3
            r3 = await adapter.deliver(MessageEnvelope.create(
                source=manager_address("manager"),
                target=channel_address("lark_bot", adapter.channel_id),
                message_type=MessageType.STATUS_UPDATE,
                payload={"text": "Answer text", "delta": True, "phase": False},
                correlation_id="c_mgr",
            ))
            assert r3.success
            puts = [c for c in calls if c["method"] == "PUT" and c["path"].endswith("/content")]
            assert puts[-1]["body"]["content"] == "Answer text"
            assert "💭" not in puts[-1]["body"]["content"]
            assert "🔧" not in puts[-1]["body"]["content"]

            # 4) Real ManagerAgent merged_ack payload with steer="merged" opens NO card and clears active turn.
            calls_before = len(calls)
            r4 = await adapter.deliver(MessageEnvelope.create(
                source=manager_address("manager"),
                target=channel_address("lark_bot", adapter.channel_id),
                message_type=MessageType.STATUS_UPDATE,
                payload={"text": "merged", "phase": False, "merged_ack": True, "steer": "merged"},
                correlation_id="c_steered",
            ))
            assert r4.success
            assert len(calls) == calls_before
            assert adapter._single_cards.has_active("c_steered") is False
            assert "c_steered" not in adapter._active_turn_chat
        finally:
            await adapter.stop()
            await bus.shutdown()
            await api._http.aclose()

    asyncio.run(main())


# --- 10. Per-chat outbound worker recovers cleanly after unexpected exception ---


def test_per_chat_outbound_worker_continues_after_envelope_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(lark, "record_reply", AsyncMock())

    async def main() -> None:
        bus = MessageBus(runtime_root=tmp_path)
        await bus.start()
        adapter = LarkChannelAdapter(
            allowlist=SenderAllowlist("channel-lark_bot", frozenset({"ou_1"})),
            runtime_root=tmp_path,
            transport=CliTransport(),
            channel_type="lark_bot",
        )
        adapter._bus = bus
        adapter._running = True

        delivered: list[str] = []
        second_done = asyncio.Event()

        async def flaky_deliver(envelope: MessageEnvelope) -> Any:
            from looper.agents.channels.base import DeliveryReceipt

            tag = envelope.payload["text"]
            if tag == "boom":
                raise RuntimeError("unexpected delivery crash")
            delivered.append(tag)
            if tag == "after_boom":
                second_done.set()
            return DeliveryReceipt(channel=adapter.channel_type, success=True, external_id="om_ok")

        adapter.deliver = flaky_deliver  # type: ignore[method-assign]

        for text in ("boom", "after_boom"):
            await bus.publish(MessageEnvelope.create(
                source=manager_address("manager"),
                target=channel_address("lark_bot", adapter.channel_id),
                message_type=MessageType.AGENT_REPLY,
                payload={"text": text},
                metadata={"reply_route": {"chat_id": "oc_same"}},
            ))

        loop_task = asyncio.create_task(adapter._outbound_loop())
        try:
            async with asyncio.timeout(3.0):
                await second_done.wait()
            assert delivered == ["after_boom"]
        finally:
            adapter._running = False
            loop_task.cancel()
            await asyncio.gather(loop_task, return_exceptions=True)
            await bus.shutdown()

    asyncio.run(main())


# --- 11. Mid-stream HTTP 400 and token error 99991663 do NOT permanently disable CardKit ---


@pytest.mark.parametrize(
    ("status", "code", "msg"),
    [
        (400, 230001, "sequence mismatch"),
        (400, 99991663, "invalid access token"),
    ],
    ids=["midstream_400_sequence", "token_invalid_99991663"],
)
def test_midstream_400_and_token_invalid_do_not_permanently_disable_cardkit(
    status: int, code: int, msg: str,
) -> None:
    async def main() -> None:
        api, _calls = _mock_cardkit_api(stream_error_always=True, stream_error=(status, code, msg))
        try:
            card_id = await api.create_streaming_card(build_streaming_card_json("hi"))
            assert card_id == "card_1"
            with pytest.raises(LarkApiError):
                await api.stream_card_element_content(card_id, STREAM_ELEMENT_ID, "updated", 1)
            assert api.cardkit_supported is True
        finally:
            await api._http.aclose()

    asyncio.run(main())


# --- 12. Active streaming card is retracted when final reply delivers interactive button cards ---


def test_active_streaming_card_is_retracted_when_final_reply_has_interactive_cards(tmp_path: Path) -> None:
    async def main() -> None:
        api, calls = _mock_cardkit_api()
        adapter, bus = _bot_adapter_with_api(tmp_path, api)
        deleted: list[str] = []

        async def fake_delete(mid: str) -> None:
            deleted.append(mid)

        adapter._transport.inner.delete = fake_delete  # type: ignore[method-assign]
        adapter._correlation_chat["c_btn"] = "oc_dm"

        try:
            await adapter.deliver(MessageEnvelope.create(
                source=manager_address("manager"),
                target=channel_address("lark_bot", adapter.channel_id),
                message_type=MessageType.STATUS_UPDATE,
                payload={"thinking_delta": "preparing approval card"},
                correlation_id="c_btn",
            ))
            assert adapter._single_cards.has_active("c_btn") is True

            res = await adapter.deliver(MessageEnvelope.create(
                source=manager_address("manager"),
                target=channel_address("lark_bot", adapter.channel_id),
                message_type=MessageType.AGENT_REPLY,
                payload={"text": "Confirm?\n\nApprove action?"},
                correlation_id="c_btn",
                metadata={"cards": [{"text": "Approve action?", "buttons": [{"label": "OK", "value": "tok:confirm"}]}]},
            ))
            assert res.success
            assert adapter._single_cards.has_active("c_btn") is False
            assert deleted == ["om_msg_1"]
        finally:
            await adapter.stop()
            await bus.shutdown()
            await api._http.aclose()

    asyncio.run(main())


# --- 13. DM CHAT_NOTICE (TargetKind.USER) shares FIFO queue with DM STATUS_UPDATE (oc_dm) ---


def test_dm_chat_notice_shares_fifo_bucket_with_dm_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from looper.agents.task_notice import Notice, NotifyChannel, NotifyTarget, TargetKind

    monkeypatch.setattr(lark, "record_reply", AsyncMock())

    async def main() -> None:
        bus = MessageBus(runtime_root=tmp_path)
        await bus.start()
        adapter = LarkChannelAdapter(
            allowlist=SenderAllowlist("channel-lark_bot", frozenset({"ou_alice"})),
            runtime_root=tmp_path,
            transport=CliTransport(),
            channel_type="lark_bot",
        )
        adapter._bus = bus
        adapter._running = True
        adapter._remember_user_chat("ou_alice", "oc_dm_alice")
        adapter._correlation_chat["c_task"] = "oc_dm_alice"

        order: list[str] = []
        progress_started = asyncio.Event()
        progress_release = asyncio.Event()
        notice_done = asyncio.Event()

        async def fake_deliver(envelope: MessageEnvelope) -> Any:
            from looper.agents.channels.base import DeliveryReceipt

            if envelope.message_type is MessageType.STATUS_UPDATE:
                progress_started.set()
                await progress_release.wait()
                order.append("progress")
            elif envelope.message_type is MessageType.CHAT_NOTICE:
                order.append("notice")
                notice_done.set()
            return DeliveryReceipt(channel=adapter.channel_type, success=True, external_id="om_1")

        adapter.deliver = fake_deliver  # type: ignore[method-assign]

        progress_env = MessageEnvelope.create(
            source=manager_address("manager"),
            target=channel_address("lark_bot", adapter.channel_id),
            message_type=MessageType.STATUS_UPDATE,
            payload={"text": "进度更新: 1/1"},
            correlation_id="c_task",
            metadata={"reply_route": {"chat_id": "oc_dm_alice"}},
        )
        notice_env = MessageEnvelope.create(
            source=manager_address("manager"),
            target=channel_address("lark_bot", adapter.channel_id),
            message_type=MessageType.CHAT_NOTICE,
            payload=Notice(
                channel=NotifyChannel.LARK_BOT,
                channel_id=adapter.channel_id,
                target=NotifyTarget(kind=TargetKind.USER, id="ou_alice"),
                text="✅ 任务完成",
            ).payload(),
            correlation_id="c_task",
        )
        await bus.publish(progress_env)
        await bus.publish(notice_env)

        loop_task = asyncio.create_task(adapter._outbound_loop())
        try:
            async with asyncio.timeout(3.0):
                await progress_started.wait()
                await asyncio.sleep(0.05)
                # Notice MUST wait behind in-flight DM progress!
                assert order == []
                progress_release.set()
                await notice_done.wait()
            assert order == ["progress", "notice"]
        finally:
            progress_release.set()
            adapter._running = False
            loop_task.cancel()
            await asyncio.gather(loop_task, return_exceptions=True)
            await bus.shutdown()

    asyncio.run(main())
