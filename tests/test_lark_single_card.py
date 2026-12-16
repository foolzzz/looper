"""Tests for Lark single-card in-place updates, >4,000-char folding, and operator DM direct gate approval."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from looper.agents.bus import MessageBus
from looper.agents.channels.allowlist import SenderAllowlist
from looper.agents.channels.lark import LarkChannelAdapter
from looper.agents.channels.lark_cli import LarkCliError, RECEIVE_EVENT
from looper.agents.channels.lark_single_card import (
    DEFAULT_THROTTLE_INTERVAL_SEC,
    MAX_CARD_MARKDOWN_CHARS,
    GateDecision,
    SingleCardReply,
    SingleCardTracker,
    build_reply_card,
    fold_card_markdown,
    parse_dm_gate_decision,
)
from looper.agents.channels.lark_transport import LarkTransportKind
from looper.agents.message import MessageEnvelope, MessageType, channel_address, manager_address


# --- >4,000-char markdown folding ---


def test_fold_card_markdown_preserves_short_and_exact_limit_text() -> None:
    short = "Hello **Lark**!"
    assert fold_card_markdown(short) == short

    exact = "a" * MAX_CARD_MARKDOWN_CHARS
    assert fold_card_markdown(exact) == exact


def test_fold_card_markdown_folds_over_limit_with_summary_footer() -> None:
    lines = [f"Line {i}: " + ("x" * 60) for i in range(120)]
    report = "\n".join(lines)
    assert len(report) > MAX_CARD_MARKDOWN_CHARS

    folded = fold_card_markdown(report)
    assert len(folded) <= MAX_CARD_MARKDOWN_CHARS
    assert "内容较长" in folded
    assert f"共 {len(report):,} 字" in folded
    assert "已折叠省略" in folded
    assert folded.startswith("Line 0:")


def test_fold_card_markdown_closes_unbalanced_backtick_code_fence() -> None:
    header = "# Report\n\n```python\n"
    pad = "z" * 50
    body = "\n".join(f"print('row {i} {pad}')" for i in range(120))
    report = header + body + "\n```\n\nDone."
    assert len(report) > MAX_CARD_MARKDOWN_CHARS

    folded = fold_card_markdown(report)
    assert len(folded) <= MAX_CARD_MARKDOWN_CHARS
    # Opening ```python and closing ``` must be balanced before the footer.
    fence_lines = [line.strip() for line in folded.splitlines() if line.strip().startswith("```")]
    assert len(fence_lines) == 2
    assert fence_lines[0] == "```python"
    assert fence_lines[1] == "```"
    assert "内容较长" in folded


def test_fold_card_markdown_closes_tilde_and_four_backtick_fences() -> None:
    tilde_report = "Intro\n\n~~~bash\n" + ("echo hi\n" * 600) + "~~~\n"
    folded_tilde = fold_card_markdown(tilde_report)
    assert len(folded_tilde) <= MAX_CARD_MARKDOWN_CHARS
    tilde_fences = [line.strip() for line in folded_tilde.splitlines() if line.strip().startswith("~~~")]
    assert len(tilde_fences) == 2
    assert tilde_fences[-1] == "~~~"

    quad_report = "Outer\n\n````markdown\n```python\n" + ("x = 1\n" * 800) + "```\n````\n"
    folded_quad = fold_card_markdown(quad_report)
    assert len(folded_quad) <= MAX_CARD_MARKDOWN_CHARS
    assert "\n````\n" in folded_quad


def test_fold_card_markdown_drops_dangling_opening_fence_at_cut_point() -> None:
    # Construct text where a ```python opening line falls right before the cut budget.
    prefix = ("a" * 50 + "\n") * 5
    text = prefix + "```python\n" + ("b" * 500)
    folded = fold_card_markdown(text, max_chars=len(prefix) + 95)
    assert len(folded) <= len(prefix) + 95
    assert "```" not in folded


def test_build_reply_card_folds_and_neutralizes_remote_images() -> None:
    text = "![img](https://remote.example.invalid/x.png)\n" + ("word " * 1200)
    card = build_reply_card(text)
    assert card["schema"] == "2.0"
    md = card["body"]["elements"][0]["content"]
    assert len(md) <= MAX_CARD_MARKDOWN_CHARS
    assert "![img](" not in md
    assert "内容较长" in md


# --- SingleCardReply throttling, coalescing, final flush, fallback ---


def test_single_card_throttles_coalesces_and_always_flushes_final() -> None:
    async def main() -> None:
        now = 100.0
        sent_cards: list[dict[str, Any]] = []
        updated_cards: list[tuple[str, dict[str, Any]]] = []
        fallback_texts: list[str] = []
        sleep_gate = asyncio.Event()
        sleep_delays: list[float] = []

        async def fake_sleep(delay: float) -> None:
            nonlocal now
            sleep_delays.append(delay)
            await sleep_gate.wait()
            now += delay

        async def send_card(card: dict[str, Any]) -> str | None:
            sent_cards.append(card)
            return "om_card_1"

        async def update_card(mid: str, card: dict[str, Any]) -> None:
            updated_cards.append((mid, card))

        async def send_fallback(text: str) -> str | None:
            fallback_texts.append(text)
            return "om_fb_1"

        reply = SingleCardReply(
            send_card=send_card,
            update_card=update_card,
            send_fallback=send_fallback,
            min_interval=DEFAULT_THROTTLE_INTERVAL_SEC,
            clock=lambda: now,
            sleep=fake_sleep,
        )

        # First progress sends initial card immediately.
        await reply.push_progress("step 1")
        assert len(sent_cards) == 1
        assert updated_cards == []
        assert reply.message_id == "om_card_1"

        # Multiple intermediate updates within 1.5s are coalesced into a single trailing PATCH.
        now = 100.3
        await reply.push_progress("step 2")
        now = 100.7
        await reply.push_progress("step 3")
        now = 101.0
        await reply.push_progress("step 4")
        await asyncio.sleep(0)
        assert updated_cards == []
        assert len(sleep_delays) == 1
        assert pytest.approx(sleep_delays[0], abs=0.01) == 1.2

        # Release trailing flush -> only "step 4" is patched.
        sleep_gate.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert len(updated_cards) == 1
        assert updated_cards[0][0] == "om_card_1"
        assert updated_cards[0][1]["body"]["elements"][0]["content"] == "step 4"

        # Final reply arrives only 0.1s later -> MUST flush immediately regardless of throttle interval.
        now += 0.1
        outcome = await reply.finish("final completed answer")
        assert outcome.success is True
        assert outcome.used_fallback is False
        assert outcome.message_id == "om_card_1"
        assert len(updated_cards) == 2
        assert updated_cards[1][1]["body"]["elements"][0]["content"] == "final completed answer"
        assert fallback_texts == []

    asyncio.run(main())


def test_single_card_finish_cancels_pending_trailing_edit() -> None:
    async def main() -> None:
        now = 10.0
        updated: list[str] = []
        never = asyncio.Event()

        async def send_card(_card: dict[str, Any]) -> str | None:
            return "om_card_2"

        async def update_card(_mid: str, card: dict[str, Any]) -> None:
            updated.append(card["body"]["elements"][0]["content"])

        async def send_fallback(_text: str) -> str | None:
            return "om_fb"

        async def blocking_sleep(_delay: float) -> None:
            await never.wait()

        reply = SingleCardReply(
            send_card=send_card,
            update_card=update_card,
            send_fallback=send_fallback,
            min_interval=1.5,
            clock=lambda: now,
            sleep=blocking_sleep,
        )

        await reply.push_progress("phase 1")
        now = 10.2
        await reply.push_progress("phase 2 (pending)")
        await asyncio.sleep(0)
        assert updated == []

        outcome = await reply.finish("final answer")
        assert outcome.success and not outcome.used_fallback
        assert updated == ["final answer"]

    asyncio.run(main())


def test_single_card_falls_back_on_patch_failure_and_missing_message_id() -> None:
    async def main() -> None:
        fallbacks: list[str] = []

        async def send_card(_card: dict[str, Any]) -> str | None:
            return "om_card_3"

        async def broken_update(_mid: str, _card: dict[str, Any]) -> None:
            raise LarkCliError("card patch rejected", code=230099)

        async def send_fallback(text: str) -> str | None:
            fallbacks.append(text)
            return "om_fallback_3"

        reply = SingleCardReply(
            send_card=send_card,
            update_card=broken_update,
            send_fallback=send_fallback,
        )
        await reply.push_progress("working")
        outcome = await reply.finish("must not be lost")
        assert outcome.success is True
        assert outcome.used_fallback is True
        assert outcome.message_id == "om_fallback_3"
        assert fallbacks == ["must not be lost"]

        # Case 2: initial send_card returns None -> finish falls back cleanly without raising.
        fallbacks_none: list[str] = []

        async def send_none(_card: dict[str, Any]) -> str | None:
            return None

        async def send_fb_none(text: str) -> str | None:
            fallbacks_none.append(text)
            return "om_fallback_none"

        reply2 = SingleCardReply(
            send_card=send_none,
            update_card=broken_update,
            send_fallback=send_fb_none,
        )
        await reply2.push_progress("starting")
        assert reply2.broken is True
        outcome2 = await reply2.finish("final reply 2")
        assert outcome2.success is True
        assert outcome2.used_fallback is True
        assert outcome2.message_id == "om_fallback_none"
        assert fallbacks_none == ["final reply 2"]

    asyncio.run(main())


# --- Operator DM direct gate approval/rejection ---


@pytest.mark.parametrize(
    ("phrase", "expected"),
    [
        ("通过", GateDecision.APPROVE),
        ("批准", GateDecision.APPROVE),
        ("继续", GateDecision.APPROVE),
        ("同意", GateDecision.APPROVE),
        ("approve", GateDecision.APPROVE),
        ("Approve!", GateDecision.APPROVE),
        ("  通过。 ", GateDecision.APPROVE),
        ("驳回", GateDecision.REJECT),
        ("拒绝", GateDecision.REJECT),
        ("取消", GateDecision.REJECT),
        ("reject", GateDecision.REJECT),
        ("REJECT!", GateDecision.REJECT),
        ("  拒绝！ ", GateDecision.REJECT),
        ("请帮我看看为什么不能通过", None),
        ("approve this PR after fixing tests", None),
        ("不要通过", None),
        ("", None),
        ("   ", None),
    ],
)
def test_parse_dm_gate_decision(phrase: str, expected: GateDecision | None) -> None:
    assert parse_dm_gate_decision(phrase) is expected


class _FakeTransport:
    kind = LarkTransportKind.BOT

    def __init__(self, *, fail_update_card: bool = False) -> None:
        self.sent_texts: list[tuple[str | None, str | None, str | None]] = []
        self.sent_cards: list[tuple[str | None, dict[str, Any]]] = []
        self.replied_cards: list[tuple[str, dict[str, Any]]] = []
        self.updated_cards: list[tuple[str, dict[str, Any]]] = []
        self.deleted: list[str] = []
        self.fail_update_card = fail_update_card
        self._card_seq = 0

    def available(self) -> bool:
        return True

    async def send(
        self,
        *,
        chat_id: str | None = None,
        user_id: str | None = None,
        text: str | None = None,
        markdown: str | None = None,
        **kwargs: Any,
    ) -> str | None:
        self.sent_texts.append((chat_id or user_id, text, markdown))
        return "om_text_1"

    async def reply(
        self,
        message_id: str,
        *,
        text: str | None = None,
        markdown: str | None = None,
        **kwargs: Any,
    ) -> str | None:
        self.sent_texts.append((message_id, text, markdown))
        return "om_reply_1"

    async def edit(self, message_id: str, *, text: str | None = None, markdown: str | None = None) -> None:
        return None

    async def delete(self, message_id: str) -> None:
        self.deleted.append(message_id)

    async def react(self, message_id: str) -> None:
        return None

    async def send_card(
        self,
        card: dict[str, Any],
        *,
        chat_id: str | None = None,
        user_id: str | None = None,
        **kwargs: Any,
    ) -> tuple[str | None, str | None]:
        self._card_seq += 1
        self.sent_cards.append((chat_id or user_id, card))
        return f"om_card_{self._card_seq}", chat_id

    async def reply_card(
        self,
        message_id: str,
        card: dict[str, Any],
        **kwargs: Any,
    ) -> tuple[str | None, str | None]:
        self._card_seq += 1
        self.replied_cards.append((message_id, card))
        return f"om_card_{self._card_seq}", "oc_group"

    async def update_card(self, message_id: str, card: dict[str, Any]) -> None:
        if self.fail_update_card:
            raise LarkCliError("patch failed", code=230099)
        self.updated_cards.append((message_id, card))

    async def names(self, open_ids: Any) -> dict[str, str]:
        return {oid: f"User-{oid}" for oid in open_ids}

    async def aclose(self) -> None:
        return None


def _make_adapter(
    tmp_path: Path,
    transport: _FakeTransport,
    *,
    single_card_streaming: bool = False,
    operator_id: str = "ou_operator",
    gates: list[dict[str, Any]] | None = None,
    posted_calls: list[dict[str, Any]] | None = None,
) -> tuple[LarkChannelAdapter, MessageBus]:
    bus = MessageBus(runtime_root=tmp_path)
    adapter = LarkChannelAdapter(
        allowlist=SenderAllowlist("channel-lark_bot", frozenset({"ou_operator", "ou_other"})),
        runtime_root=tmp_path,
        bot_open_id="ou_bot",
        transport=transport,  # type: ignore[arg-type]
        channel_type="lark_bot",
        single_card_streaming=single_card_streaming,
    )
    adapter._bus = bus

    async def _load_op(_channel_id: str) -> str | None:
        return operator_id

    async def _load_gates(_limit: int) -> list[dict[str, Any]]:
        return list(gates or [])

    async def _post_gate(task_id: str, label: str, data: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        if posted_calls is not None:
            posted_calls.append({"task_id": task_id, "label": label, "data": data, **kwargs})
        return {"delivered": "queued"}

    adapter._operator_id_loader = _load_op
    adapter._open_gates_loader = _load_gates
    adapter._post_gate_message = _post_gate
    return adapter, bus


def _dm_event(text: str, *, sender_id: str = "ou_operator", chat_type: str = "p2p", message_id: str = "om_in_1") -> dict[str, Any]:
    event: dict[str, Any] = {
        "type": RECEIVE_EVENT,
        "chat_id": "oc_dm" if chat_type == "p2p" else "oc_group",
        "chat_type": chat_type,
        "message_id": message_id,
        "message_type": "text",
        "sender_id": sender_id,
        "sender_type": "user",
        "content": text,
    }
    if chat_type == "group":
        event["mentions"] = [{"id": "ou_bot", "key": "@_user_1", "name": "Bot"}]
        event["content"] = f"@Bot {text}"
    return event


def _sample_gate(task_id: str = "task-1", step_key: str = "g1", topic: str = "发布审批") -> dict[str, Any]:
    return {
        "task_id": task_id,
        "step_key": step_key,
        "step_id": f"step-{step_key}",
        "topic": topic,
        "task_title": "订单服务改造",
        "state": "open",
    }


def test_operator_dm_direct_approve_and_reject_with_single_pending_gate(tmp_path: Path) -> None:
    async def main() -> None:
        for phrase, expected_word, expected_emoji in (
            ("通过", "通过", "✅"),
            ("approve", "通过", "✅"),
            ("驳回", "驳回", "❌"),
            ("reject", "驳回", "❌"),
        ):
            transport = _FakeTransport()
            posted: list[dict[str, Any]] = []
            published: list[MessageEnvelope] = []
            adapter, bus = _make_adapter(tmp_path, transport, gates=[_sample_gate()], posted_calls=posted)

            orig_publish = bus.publish

            async def _capture(env: MessageEnvelope) -> None:
                published.append(env)
                await orig_publish(env)

            bus.publish = _capture  # type: ignore[method-assign]

            handled = await adapter._process_lark_event(_dm_event(phrase))
            assert handled is True
            assert len(posted) == 1
            assert posted[0]["task_id"] == "task-1"
            assert posted[0]["label"] == "g1"
            assert posted[0]["end"] is True
            assert posted[0]["from_operator"] is True
            assert expected_word in posted[0]["data"]["text"]
            # Must NOT publish to Manager bus.
            assert published == []
            # Concise confirmation reply sent to DM.
            assert len(transport.sent_texts) == 1
            assert transport.sent_texts[0][0] == "oc_dm"
            assert expected_emoji in (transport.sent_texts[0][1] or "")
            assert "订单服务改造" in (transport.sent_texts[0][1] or "")
            await bus.shutdown()

    asyncio.run(main())


@pytest.mark.parametrize(
    ("gates", "chat_type", "sender_id"),
    [
        ([], "p2p", "ou_operator"),
        ([_sample_gate("t1", "g1"), _sample_gate("t2", "g2")], "p2p", "ou_operator"),
        ([_sample_gate("t1", "g1")], "group", "ou_operator"),
        ([_sample_gate("t1", "g1")], "p2p", "ou_other"),
    ],
    ids=["zero_gates", "two_gates", "group_chat_ignored", "non_operator_ignored"],
)
def test_dm_gate_shortcut_falls_through_when_ambiguous_or_not_operator_dm(
    tmp_path: Path,
    gates: list[dict[str, Any]],
    chat_type: str,
    sender_id: str,
) -> None:
    async def main() -> None:
        transport = _FakeTransport()
        posted: list[dict[str, Any]] = []
        published: list[MessageEnvelope] = []
        adapter, bus = _make_adapter(tmp_path, transport, gates=gates, posted_calls=posted)

        orig_publish = bus.publish

        async def _capture(env: MessageEnvelope) -> None:
            published.append(env)
            await orig_publish(env)

        bus.publish = _capture  # type: ignore[method-assign]

        handled = await adapter._process_lark_event(_dm_event("通过", sender_id=sender_id, chat_type=chat_type))
        assert handled is True
        assert posted == []
        assert len(published) == 1
        assert published[0].message_type is MessageType.USER_MESSAGE
        assert published[0].payload["text"] == "通过"
        await bus.shutdown()

    asyncio.run(main())


def test_lark_adapter_single_card_streaming_and_fallback_integration(tmp_path: Path) -> None:
    async def main() -> None:
        # 1) Normal single-card flow with >4,000-char final answer folded cleanly.
        transport = _FakeTransport()
        adapter, bus = _make_adapter(tmp_path, transport, single_card_streaming=True)
        adapter._correlation_chat["c1"] = "oc_dm"

        phase = MessageEnvelope.create(
            source=manager_address("manager"),
            target=channel_address("lark_bot", adapter.channel_id),
            message_type=MessageType.STATUS_UPDATE,
            payload={"phase": True, "activity": "thinking", "text": "thinking"},
            correlation_id="c1",
        )
        long_final = "# 完整报告\n\n```python\n" + ("print('hello world')\n" * 300) + "```"
        reply = MessageEnvelope.create(
            source=manager_address("manager"),
            target=channel_address("lark_bot", adapter.channel_id),
            message_type=MessageType.AGENT_REPLY,
            payload={"text": long_final},
            correlation_id="c1",
        )

        r1 = await adapter.deliver(phase)
        r2 = await adapter.deliver(reply)
        assert r1.success and r2.success
        assert len(transport.sent_cards) == 1
        assert len(transport.updated_cards) == 1
        final_md = transport.updated_cards[0][1]["body"]["elements"][0]["content"]
        assert len(final_md) <= MAX_CARD_MARKDOWN_CHARS
        assert "内容较长" in final_md
        assert transport.sent_texts == []

        # 2) Patch failure falls back cleanly to normal message delivery without losing the final reply.
        failing_transport = _FakeTransport(fail_update_card=True)
        adapter2, bus2 = _make_adapter(tmp_path, failing_transport, single_card_streaming=True)
        adapter2._correlation_chat["c2"] = "oc_dm"

        phase2 = MessageEnvelope.create(
            source=manager_address("manager"),
            target=channel_address("lark_bot", adapter2.channel_id),
            message_type=MessageType.STATUS_UPDATE,
            payload={"phase": True, "activity": "thinking", "text": "thinking"},
            correlation_id="c2",
        )
        reply2 = MessageEnvelope.create(
            source=manager_address("manager"),
            target=channel_address("lark_bot", adapter2.channel_id),
            message_type=MessageType.AGENT_REPLY,
            payload={"text": "Final fallback body"},
            correlation_id="c2",
        )
        assert (await adapter2.deliver(phase2)).success
        assert (await adapter2.deliver(reply2)).success
        assert len(failing_transport.sent_cards) == 1
        assert len(failing_transport.sent_texts) == 1
        assert failing_transport.sent_texts[0][2] == "Final fallback body"

        await adapter.stop()
        await adapter2.stop()
        await bus.shutdown()
        await bus2.shutdown()

    asyncio.run(main())
