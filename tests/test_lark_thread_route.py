"""Lark reply routes preserve thread membership across restarts and win over in-memory caches."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import card_actions, chat_settings
from looper.agents.bus import MessageBus
from looper.agents.channels import lark, lark_cli
from looper.agents.channels.allowlist import SenderAllowlist
from looper.agents.channels.lark import LarkChannelAdapter
from looper.agents.channels.lark_transport import CliTransport
from looper.agents.message import MANAGER_ADDRESS, MessageEnvelope, MessageType, channel_address
from looper.agents.tiers.manager import _reply_route, reply_envelope
from looper.agents.tiers.task import Task, TaskRouter

OPEN_ID = "ou_sender0001"
BOT_ID = "ou_bot0000001"
BOT_MENTION = {"id": BOT_ID, "name": "HelperBot"}


class _RecordingTransport:
    """Stub Lark transport with card write methods that records every outbound call verbatim."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._seq = 0

    def available(self) -> bool:
        return True

    async def aclose(self) -> None:
        return None

    async def names(self, ids: list[str]) -> dict[str, str]:
        return {oid: "Ada" for oid in ids}

    async def react(self, message_id: str) -> None:
        return None

    async def send(self, *, chat_id: str | None = None, user_id: str | None = None, text: str | None = None,
                   markdown: str | None = None, idempotency_key: str | None = None,
                   return_id: bool = False) -> str | None:
        self._seq += 1
        call = {k: v for k, v in (
            ("chat_id", chat_id), ("user_id", user_id), ("text", text), ("markdown", markdown),
            ("idempotency_key", idempotency_key), ("return_id", return_id if return_id else None),
        ) if v is not None}
        self.calls.append(("send", call))
        return f"om_sent_{self._seq}" if return_id else None

    async def reply(self, message_id: str, *, text: str | None = None, markdown: str | None = None,
                    idempotency_key: str | None = None, return_id: bool = False,
                    reply_in_thread: bool = False) -> str | None:
        self._seq += 1
        call: dict[str, Any] = {"message_id": message_id}
        if text is not None:
            call["text"] = text
        if markdown is not None:
            call["markdown"] = markdown
        if idempotency_key is not None:
            call["idempotency_key"] = idempotency_key
        if return_id:
            call["return_id"] = True
        if reply_in_thread:
            call["reply_in_thread"] = True
        self.calls.append(("reply", call))
        return f"om_reply_{self._seq}" if return_id else None

    async def edit(self, message_id: str, *, text: str | None = None, markdown: str | None = None) -> None:
        call: dict[str, Any] = {"message_id": message_id}
        if text is not None:
            call["text"] = text
        if markdown is not None:
            call["markdown"] = markdown
        self.calls.append(("edit", call))

    async def send_card(self, card: dict[str, Any], *, chat_id: str | None = None, user_id: str | None = None,
                        idempotency_key: str | None = None) -> tuple[str | None, str | None]:
        self._seq += 1
        self.calls.append(("send_card", {"chat_id": chat_id, "user_id": user_id, "idempotency_key": idempotency_key}))
        return f"om_card_{self._seq}", chat_id

    async def reply_card(self, message_id: str, card: dict[str, Any], *, idempotency_key: str | None = None,
                         reply_in_thread: bool = False) -> tuple[str | None, str | None]:
        self._seq += 1
        self.calls.append(("reply_card", {"message_id": message_id, "reply_in_thread": reply_in_thread}))
        return f"om_card_{self._seq}", "oc_group"

    async def update_card(self, message_id: str, card: dict[str, Any]) -> None:
        self.calls.append(("update_card", {"message_id": message_id}))


def _adapter(tmp_path: Path, transport: _RecordingTransport, *, channel_type: str = "lark_bot") -> LarkChannelAdapter:
    return LarkChannelAdapter(
        allowlist=SenderAllowlist(f"channel-{channel_type}", frozenset({OPEN_ID})),
        channel_type=channel_type,
        bot_open_id=BOT_ID,
        transport=transport,
        runtime_root=tmp_path,
    )


def _group_event(message_id: str, *, chat_id: str = "oc_group", thread_id: str | None = None,
                 text: str = "@HelperBot status?") -> dict[str, Any]:
    event: dict[str, Any] = {
        "type": "im.message.receive_v1",
        "chat_id": chat_id,
        "chat_type": "group",
        "sender_id": OPEN_ID,
        "sender_type": "user",
        "message_id": message_id,
        "message_type": "text",
        "content": text,
        "mentions": [BOT_MENTION],
    }
    if thread_id is not None:
        event["thread_id"] = thread_id
    return event


def _card_meta(body: str = "Confirm this action?") -> list[dict[str, Any]]:
    card = card_actions.Card(body, (card_actions.Button("Confirm", "tok:confirm", "primary"),))
    return [card.to_dict()]


def test_thread_question_replayed_after_restart_keeps_thread_for_answer_card_status_and_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """(a) Group thread question answered after simulated restart (empty caches, replayed envelopes):
    status line, answer, card and task progress all reply in the thread and log INFO."""
    monkeypatch.setattr(card_actions, "bind", AsyncMock())

    async def main() -> None:
        first_transport = _RecordingTransport()
        first_adapter = _adapter(tmp_path, first_transport)
        bus = MessageBus(runtime_root=tmp_path)
        first_adapter._bus = bus
        try:
            await first_adapter._handle_lark_event(_group_event("om_thread_q", thread_id="omt_1"))
            inbound = bus.get_queue("manager").get_nowait()
        finally:
            await first_adapter.stop()

        # Simulate restart: fresh bus journal replay and fresh adapter with empty in-memory caches.
        await bus.shutdown()
        replayed_bus = MessageBus(runtime_root=tmp_path)
        await replayed_bus.start()
        try:
            replayed_inbound = replayed_bus.get_queue("manager").get_nowait()
            assert replayed_inbound.message_id == inbound.message_id
            # Raw inbound envelope from the journal must itself carry reply_in_thread (not reconstructed).
            assert replayed_inbound.metadata["reply_route"] == {
                "chat_id": "oc_group",
                "reply_to": "om_thread_q",
                "reply_in_thread": True,
            }
            assert type(replayed_inbound.metadata["reply_route"]["reply_in_thread"]) is bool
            route_meta = _reply_route(replayed_inbound)
            assert route_meta["reply_route"] == {
                "chat_id": "oc_group",
                "reply_to": "om_thread_q",
                "reply_in_thread": True,
            }

            status_env = MessageEnvelope.create(
                source=MANAGER_ADDRESS,
                target=replayed_inbound.source,
                message_type=MessageType.STATUS_UPDATE,
                payload={"text": "", "delta": False, "phase": True, "activity": "thinking"},
                correlation_id=replayed_inbound.correlation_id,
                reply_to=replayed_inbound.message_id,
                metadata={"origin_channel_id": replayed_inbound.metadata.get("origin_channel_id"), **route_meta},
            )
            answer_env = reply_envelope(
                replayed_inbound,
                "All clear.\n\nConfirm this action?",
                MANAGER_ADDRESS,
                record={},
                cards=_card_meta(),
            )
            task = Task.from_row("task-1", {
                "requirement": "check",
                "project_id": "proj-1",
                "correlation_id": replayed_inbound.correlation_id,
                "origin_channel_id": replayed_inbound.metadata["origin_channel_id"],
                "origin_reply_route": route_meta["reply_route"], "run_no": 1,
            })
            progress_meta = TaskRouter._report_metadata(replayed_inbound, task)
            progress_env = MessageEnvelope.create(
                source=MANAGER_ADDRESS,
                target=replayed_inbound.source,
                message_type=MessageType.STATUS_UPDATE,
                payload={"text": "进度更新: 1/2 完成"},
                correlation_id=replayed_inbound.correlation_id,
                metadata={"origin_channel_id": replayed_inbound.metadata["origin_channel_id"],
                          "reply_route": progress_meta["reply_route"]},
            )
            # Round-trip the outbound answer through the bus journal as a second restart before delivery.
            await replayed_bus.publish(answer_env)
        finally:
            await replayed_bus.shutdown()

        delivery_bus = MessageBus(runtime_root=tmp_path)
        await delivery_bus.start()
        restarted_transport = _RecordingTransport()
        restarted_adapter = _adapter(tmp_path, restarted_transport)
        assert not restarted_adapter._correlation_chat
        assert not restarted_adapter._group_message
        assert not restarted_adapter._thread_messages
        try:
            replayed_answer = delivery_bus.get_queue(restarted_adapter.channel_id).get_nowait()
            assert (await restarted_adapter.deliver(status_env)).success
            assert (await restarted_adapter.deliver(replayed_answer)).success
            assert (await restarted_adapter.deliver(progress_env)).success
        finally:
            await restarted_adapter.stop()
            await delivery_bus.shutdown()

        replies = [payload for method, payload in restarted_transport.calls if method == "reply"]
        card_replies = [payload for method, payload in restarted_transport.calls if method == "reply_card"]
        edits = [payload for method, payload in restarted_transport.calls if method == "edit"]
        assert not [call for call in restarted_transport.calls if call[0] in ("send", "send_card")]
        # Status line, answer text, and task progress all reply to om_thread_q in thread.
        assert len(replies) == 3
        assert all(r["message_id"] == "om_thread_q" and r.get("reply_in_thread") is True for r in replies)
        assert replies[0]["text"].startswith("⏳ 处理中：思考中")
        assert replies[1]["markdown"] == "All clear."
        assert replies[2]["markdown"] == "进度更新: 1/2 完成"
        # Card replies to om_thread_q in thread, and the status line is finished by edit.
        assert card_replies == [{"message_id": "om_thread_q", "reply_in_thread": True}]
        assert len(edits) == 1 and edits[0]["text"].startswith("✅ 完成")

    with caplog.at_level(logging.INFO, logger="looper.agents.channels.lark"):
        asyncio.run(main())

    info_lines = [
        rec.getMessage() for rec in caplog.records
        if rec.levelno == logging.INFO and "reply_in_thread from reply_route" in rec.getMessage()
    ]
    assert len(info_lines) == 3
    assert all(
        "channel-lark_bot" in line and "chat=oc_group" in line and "parent=om_thread_q" in line
        for line in info_lines
    )
    assert not [
        rec for rec in caplog.records
        if rec.levelno == logging.WARNING and "reply_route differs from cache" in rec.getMessage()
    ]


def test_thread_reply_survives_thread_set_eviction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """(b) Evicting the parent from the bounded _thread_messages set still replies in the thread."""
    assert lark._THREAD_MESSAGES_KEPT == 1_000
    monkeypatch.setattr(lark, "_THREAD_MESSAGES_KEPT", 2)
    monkeypatch.setattr(card_actions, "bind", AsyncMock())

    async def main() -> None:
        transport = _RecordingTransport()
        adapter = _adapter(tmp_path, transport)
        bus = MessageBus(runtime_root=tmp_path)
        adapter._bus = bus
        try:
            await adapter._handle_lark_event(_group_event("om_first", thread_id="omt_1"))
            first_inbound = bus.get_queue("manager").get_nowait()
            # Push two newer thread messages so om_first is evicted from _thread_messages.
            await adapter._handle_lark_event(_group_event("om_evict_1", thread_id="omt_2"))
            await adapter._handle_lark_event(_group_event("om_evict_2", thread_id="omt_3"))
            assert "om_first" not in adapter._thread_messages

            answer = reply_envelope(first_inbound, "Still in thread.\n\nConfirm this action?",
                                    MANAGER_ADDRESS, record={}, cards=_card_meta())
            assert (await adapter.deliver(answer)).success
        finally:
            await adapter.stop()
            await bus.shutdown()

        assert transport.calls == [
            ("reply", {"message_id": "om_first", "markdown": "Still in thread.", "reply_in_thread": True}),
            ("reply_card", {"message_id": "om_first", "reply_in_thread": True}),
        ]

    with caplog.at_level(logging.INFO, logger="looper.agents.channels.lark"):
        asyncio.run(main())

    assert any(
        rec.levelno == logging.INFO
        and "reply_in_thread from reply_route" in rec.getMessage()
        and "chat=oc_group" in rec.getMessage()
        and "parent=om_first" in rec.getMessage()
        for rec in caplog.records
    )


@pytest.mark.parametrize("chat_type", ["group", "p2p"])
def test_answers_outside_threads_are_byte_identical_and_log_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, chat_type: str,
) -> None:
    """(c) Non-thread group answers and DM answers produce unchanged transport calls with no route logs."""
    monkeypatch.setattr(card_actions, "bind", AsyncMock())

    async def main() -> None:
        transport = _RecordingTransport()
        adapter = _adapter(tmp_path, transport)
        bus = MessageBus(runtime_root=tmp_path)
        adapter._bus = bus
        try:
            event = _group_event("om_plain", chat_id="oc_group") if chat_type == "group" else {
                "type": "im.message.receive_v1", "chat_id": "oc_dm", "chat_type": "p2p",
                "sender_id": OPEN_ID, "sender_type": "user", "message_id": "om_dm",
                "message_type": "text", "content": "hi", "mentions": [],
            }
            await adapter._handle_lark_event(event)
            inbound = bus.get_queue("manager").get_nowait()
            route_meta = _reply_route(inbound)
            status_env = MessageEnvelope.create(
                source=MANAGER_ADDRESS, target=inbound.source, message_type=MessageType.STATUS_UPDATE,
                payload={"text": "", "delta": False, "phase": True, "activity": "thinking"},
                correlation_id=inbound.correlation_id, reply_to=inbound.message_id,
                metadata={"origin_channel_id": inbound.metadata["origin_channel_id"], **route_meta},
            )
            answer_env = reply_envelope(inbound, "Plain answer.\n\nConfirm this action?",
                                        MANAGER_ADDRESS, record={}, cards=_card_meta())
            assert (await adapter.deliver(status_env)).success
            assert (await adapter.deliver(answer_env)).success
        finally:
            await adapter.stop()
            await bus.shutdown()

        if chat_type == "group":
            assert transport.calls[0][0] == "reply"
            assert transport.calls[0][1]["message_id"] == "om_plain"
            assert "reply_in_thread" not in transport.calls[0][1]
            assert transport.calls[1] == ("reply", {"message_id": "om_plain", "markdown": "Plain answer."})
            assert transport.calls[2] == ("reply_card", {"message_id": "om_plain", "reply_in_thread": False})
        else:
            assert transport.calls[0][0] == "send" and transport.calls[0][1]["chat_id"] == "oc_dm"
            assert transport.calls[1] == ("send", {"chat_id": "oc_dm", "markdown": "Plain answer."})
            assert transport.calls[2] == ("send_card", {"chat_id": "oc_dm", "user_id": None, "idempotency_key": None})

    with caplog.at_level(logging.INFO, logger="looper.agents.channels.lark"):
        asyncio.run(main())

    assert not [
        rec for rec in caplog.records
        if "reply_in_thread from reply_route" in rec.getMessage()
        or "reply_route differs from cache" in rec.getMessage()
    ]


@pytest.mark.parametrize("case", [
    "answer_and_card_diff_chat_parent",
    "answer_dm_route_over_group_cache",
    "answer_group_route_over_dm_cache",
    "status_phase_diff_cache",
    "task_progress_diff_cache",
    "task_progress_non_thread_diff_cache",
    "thread_false_route_over_thread_cache",
])
def test_envelope_route_wins_over_conflicting_cache_and_logs_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, case: str,
) -> None:
    """(d) Across every send entry point, when cached chat/parent/thread differs from reply_route, route wins and warns."""
    monkeypatch.setattr(card_actions, "bind", AsyncMock())

    async def main() -> None:
        transport = _RecordingTransport()
        adapter = _adapter(tmp_path, transport)
        corr = "corr-conflict"
        try:
            if case == "answer_and_card_diff_chat_parent":
                adapter._correlation_chat[corr] = "oc_stale"
                adapter._group_message[corr] = "om_stale"
                env = MessageEnvelope.create(
                    source=MANAGER_ADDRESS, target=channel_address("lark_bot"), message_type=MessageType.AGENT_REPLY,
                    correlation_id=corr, payload={"text": "Routed.\n\nConfirm this action?"},
                    metadata={"reply_route": {"chat_id": "oc_route", "reply_to": "om_route", "reply_in_thread": True},
                              "cards": _card_meta()},
                )
                assert (await adapter.deliver(env)).success
                assert transport.calls == [
                    ("reply", {"message_id": "om_route", "markdown": "Routed.", "reply_in_thread": True}),
                    ("reply_card", {"message_id": "om_route", "reply_in_thread": True}),
                ]
            elif case == "answer_dm_route_over_group_cache":
                adapter._correlation_chat[corr] = "oc_stale_group"
                adapter._group_message[corr] = "om_stale_parent"
                env = MessageEnvelope.create(
                    source=MANAGER_ADDRESS, target=channel_address("lark_bot"), message_type=MessageType.AGENT_REPLY,
                    correlation_id=corr, payload={"text": "DM answer."},
                    metadata={"reply_route": {"chat_id": "oc_dm_route"}},
                )
                assert (await adapter.deliver(env)).success
                assert transport.calls == [("send", {"chat_id": "oc_dm_route", "markdown": "DM answer."})]
            elif case == "answer_group_route_over_dm_cache":
                adapter._correlation_chat[corr] = "oc_same"
                env = MessageEnvelope.create(
                    source=MANAGER_ADDRESS, target=channel_address("lark_bot"), message_type=MessageType.AGENT_REPLY,
                    correlation_id=corr, payload={"text": "Group answer."},
                    metadata={"reply_route": {"chat_id": "oc_same", "reply_to": "om_route", "reply_in_thread": False}},
                )
                assert (await adapter.deliver(env)).success
                assert transport.calls == [("reply", {"message_id": "om_route", "markdown": "Group answer."})]
            elif case == "status_phase_diff_cache":
                adapter._correlation_chat[corr] = "oc_stale"
                adapter._group_message[corr] = "om_stale"
                env = MessageEnvelope.create(
                    source=MANAGER_ADDRESS, target=channel_address("lark_bot"), message_type=MessageType.STATUS_UPDATE,
                    correlation_id=corr, payload={"text": "", "delta": False, "phase": True, "activity": "thinking"},
                    metadata={"reply_route": {"chat_id": "oc_route", "reply_to": "om_route", "reply_in_thread": True}},
                )
                assert (await adapter.deliver(env)).success
                assert len(transport.calls) == 1
                method, payload = transport.calls[0]
                assert method == "reply" and payload["message_id"] == "om_route" and payload["reply_in_thread"] is True
            elif case == "task_progress_diff_cache":
                adapter._correlation_chat[corr] = "oc_stale"
                adapter._group_message[corr] = "om_stale"
                env = MessageEnvelope.create(
                    source=MANAGER_ADDRESS, target=channel_address("lark_bot"), message_type=MessageType.STATUS_UPDATE,
                    correlation_id=corr, payload={"text": "Step 1 done"},
                    metadata={"reply_route": {"chat_id": "oc_route", "reply_to": "om_route", "reply_in_thread": True}},
                )
                assert (await adapter.deliver(env)).success
                assert transport.calls == [
                    ("reply", {"message_id": "om_route", "markdown": "Step 1 done", "reply_in_thread": True}),
                ]
            elif case == "task_progress_non_thread_diff_cache":
                adapter._correlation_chat[corr] = "oc_stale"
                adapter._group_message[corr] = "om_stale"
                env = MessageEnvelope.create(
                    source=MANAGER_ADDRESS, target=channel_address("lark_bot"), message_type=MessageType.STATUS_UPDATE,
                    correlation_id=corr, payload={"text": "Step 1 done"},
                    metadata={"reply_route": {"chat_id": "oc_route", "reply_to": "om_route", "reply_in_thread": False}},
                )
                assert (await adapter.deliver(env)).success
                assert transport.calls == [
                    ("send", {"chat_id": "oc_route", "markdown": "Step 1 done"}),
                ]
            elif case == "thread_false_route_over_thread_cache":
                adapter._correlation_chat[corr] = "oc_same"
                adapter._group_message[corr] = "om_same"
                adapter._thread_messages["om_same"] = None
                env = MessageEnvelope.create(
                    source=MANAGER_ADDRESS, target=channel_address("lark_bot"), message_type=MessageType.AGENT_REPLY,
                    correlation_id=corr, payload={"text": "Main timeline.\n\nConfirm this action?"},
                    metadata={"reply_route": {"chat_id": "oc_same", "reply_to": "om_same", "reply_in_thread": False},
                              "cards": _card_meta()},
                )
                assert (await adapter.deliver(env)).success
                assert transport.calls == [
                    ("reply", {"message_id": "om_same", "markdown": "Main timeline."}),
                    ("reply_card", {"message_id": "om_same", "reply_in_thread": False}),
                ]
        finally:
            await adapter.stop()

    with caplog.at_level(logging.WARNING, logger="looper.agents.channels.lark"):
        asyncio.run(main())

    warnings = [
        rec.getMessage() for rec in caplog.records
        if rec.levelno == logging.WARNING and "reply_route differs from cache" in rec.getMessage()
    ]
    assert len(warnings) == 1
    assert "channel-lark_bot" in warnings[0] and "correlation=corr-conflict" in warnings[0]


@pytest.mark.parametrize("in_cache", [False, True])
def test_old_envelope_without_thread_flag_falls_back_to_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, in_cache: bool,
) -> None:
    """(e) Pre-change envelopes whose reply_route omits reply_in_thread keep today's _thread_messages fallback."""
    monkeypatch.setattr(card_actions, "bind", AsyncMock())

    async def main() -> None:
        transport = _RecordingTransport()
        adapter = _adapter(tmp_path, transport)
        if in_cache:
            adapter._thread_messages["om_legacy"] = None
        env = MessageEnvelope.create(
            source=MANAGER_ADDRESS, target=channel_address("lark_bot"), message_type=MessageType.AGENT_REPLY,
            correlation_id="corr-legacy",
            payload={"text": "Legacy answer.\n\nConfirm this action?"},
            metadata={"reply_route": {"chat_id": "oc_group", "reply_to": "om_legacy"}, "cards": _card_meta()},
        )
        progress_env = MessageEnvelope.create(
            source=MANAGER_ADDRESS, target=channel_address("lark_bot"), message_type=MessageType.STATUS_UPDATE,
            correlation_id="corr-legacy-restarted-progress",
            payload={"text": "Legacy progress."},
            metadata={"reply_route": {"chat_id": "oc_group", "reply_to": "om_legacy"}},
        )
        try:
            assert (await adapter.deliver(env)).success
            assert (await adapter.deliver(progress_env)).success
        finally:
            await adapter.stop()

        expected_reply: dict[str, Any] = {"message_id": "om_legacy", "markdown": "Legacy answer."}
        expected_progress: dict[str, Any] = {"message_id": "om_legacy", "markdown": "Legacy progress."}
        if in_cache:
            expected_reply["reply_in_thread"] = True
            expected_progress["reply_in_thread"] = True
        assert transport.calls == [
            ("reply", expected_reply),
            ("reply_card", {"message_id": "om_legacy", "reply_in_thread": in_cache}),
            ("reply", expected_progress),
        ]

    with caplog.at_level(logging.INFO, logger="looper.agents.channels.lark"):
        asyncio.run(main())

    assert not [rec for rec in caplog.records if "reply_in_thread from reply_route" in rec.getMessage()]


@pytest.mark.parametrize("rejected", [True, False], ids=["rejected", "unknown"])
def test_card_failure_text_fallback_keeps_route_thread_and_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rejected: bool,
) -> None:
    """A refused card's fallback follows the recovered route. An unknown delivery stops there."""
    from looper.agents.channels.base import PostOutcome
    from looper.agents.channels.lark_cli import LarkCliError

    async def main() -> None:
        transport = _RecordingTransport()

        async def fail_card(*args: Any, **kwargs: Any) -> tuple[str | None, str | None]:
            raise LarkCliError("card send failed", code=999 if rejected else None)

        monkeypatch.setattr(transport, "reply_card", fail_card)
        adapter = _adapter(tmp_path, transport)
        adapter._correlation_chat["corr-card"] = "oc_stale"
        adapter._group_message["corr-card"] = "om_stale"
        env = MessageEnvelope.create(
            source=MANAGER_ADDRESS, target=channel_address("lark_bot"), message_type=MessageType.AGENT_REPLY,
            correlation_id="corr-card",
            payload={"text": "Confirm this action?"},
            metadata={"reply_route": {"chat_id": "oc_group", "reply_to": "om_thread_q", "reply_in_thread": True},
                      "cards": _card_meta()},
        )
        try:
            receipt = await adapter.deliver(env)
        finally:
            await adapter.stop()

        if rejected:
            assert receipt.success
            assert transport.calls == [
                ("reply", {"message_id": "om_thread_q", "markdown": "Confirm this action?", "reply_in_thread": True}),
            ]
        else:
            assert receipt.result is PostOutcome.UNKNOWN
            assert transport.calls == []

    asyncio.run(main())


def _intercept_lark_cli(monkeypatch: pytest.MonkeyPatch, *, chat_id: str) -> list[list[str]]:
    """Intercept ``CliTransport`` at the ``subprocess.Popen`` boundary and record every real lark-cli argv."""
    recorded: list[list[str]] = []
    seq = 0

    class _FakePopen:
        def __init__(self, argv: tuple[str, ...] | list[str], **kwargs: Any) -> None:
            nonlocal seq
            seq += 1
            recorded.append(list(argv))
            self._seq = seq
            self.returncode = 0

        def communicate(self, timeout: float | None = None) -> tuple[bytes, bytes]:
            payload = {"ok": True, "data": {"message_id": f"om_cli_{self._seq}", "chat_id": chat_id}}
            return json.dumps(payload).encode("utf-8"), b""

        def poll(self) -> int:
            return 0

        def terminate(self) -> None:
            return None

        def kill(self) -> None:
            return None

        def wait(self, timeout: float | None = None) -> int:
            return 0

    monkeypatch.setattr(lark_cli.subprocess, "Popen", _FakePopen)
    return recorded


@pytest.mark.parametrize("chat_type", ["group", "p2p"])
@pytest.mark.parametrize("route_mode", ["flag_false", "flag_absent", "old_task_row"])
def test_non_thread_cli_argv_matches_main_for_phase_answer_card_and_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    chat_type: str, route_mode: str,
) -> None:
    """Real CliTransport subprocess argvs for non-thread group and DM sends match origin/main byte-for-byte
    across first status phase, answer, card answer, and online task progress (flag False, absent, and old task row)."""
    monkeypatch.setattr(card_actions, "bind", AsyncMock())
    chat_id = "oc_group" if chat_type == "group" else "oc_dm"
    parent_id = "om_plain" if chat_type == "group" else "om_dm"
    recorded = _intercept_lark_cli(monkeypatch, chat_id=chat_id)

    async def main() -> None:
        adapter = LarkChannelAdapter(
            allowlist=SenderAllowlist("channel-lark", frozenset({OPEN_ID})),
            channel_type="lark",
            bot_open_id=BOT_ID,
            transport=CliTransport(),
            runtime_root=tmp_path,
        )
        adapter._status._clock = lambda: 100.0
        corr = f"corr-{chat_type}-{route_mode}"
        adapter._correlation_chat[corr] = chat_id
        if chat_type == "group":
            adapter._group_message[corr] = parent_id

        if chat_type == "group":
            base_route: dict[str, Any] = {"chat_id": chat_id, "reply_to": parent_id}
            if route_mode == "flag_false":
                base_route["reply_in_thread"] = False
        else:
            base_route = {"chat_id": chat_id}
            if route_mode == "flag_false":
                base_route["reply_in_thread"] = False

        if route_mode == "old_task_row":
            origin_env = MessageEnvelope.create(
                source=channel_address("lark"), target=MANAGER_ADDRESS,
                message_type=MessageType.USER_MESSAGE, correlation_id=corr,
                payload={"text": "run task", "channel_context": {"chat_id": chat_id, "chat_type": chat_type,
                                                                 "message_id": parent_id}},
                metadata={"origin_channel_id": "channel-lark"},
            )
            old_task = Task.from_row("task-legacy", {
                "requirement": "check",
                "project_id": "proj-1",
                "correlation_id": corr,
                "origin_channel_id": "channel-lark",
                "origin_reply_route": {"chat_id": chat_id, "reply_to": parent_id}, "run_no": 1,
            })
            progress_route = TaskRouter._report_metadata(origin_env, old_task)["reply_route"]
        else:
            progress_route = {"chat_id": chat_id, "reply_to": parent_id}
            if route_mode == "flag_false":
                progress_route["reply_in_thread"] = False

        status_env = MessageEnvelope.create(
            source=MANAGER_ADDRESS, target=channel_address("lark"), message_type=MessageType.STATUS_UPDATE,
            payload={"text": "", "delta": False, "phase": True, "activity": "thinking"},
            correlation_id=corr,
            metadata={"origin_channel_id": "channel-lark", "reply_route": base_route},
        )
        answer_env = MessageEnvelope.create(
            source=MANAGER_ADDRESS, target=channel_address("lark"), message_type=MessageType.AGENT_REPLY,
            payload={"text": "Plain answer.\n\nConfirm this action?"},
            correlation_id=corr,
            metadata={"origin_channel_id": "channel-lark", "reply_route": base_route, "cards": _card_meta()},
        )
        progress_env = MessageEnvelope.create(
            source=MANAGER_ADDRESS, target=channel_address("lark"), message_type=MessageType.STATUS_UPDATE,
            payload={"text": "进度更新: 1/2 完成"},
            correlation_id=corr,
            metadata={"origin_channel_id": "channel-lark", "reply_route": progress_route},
        )
        try:
            assert (await adapter.deliver(status_env)).success
            assert (await adapter.deliver(answer_env)).success
            assert (await adapter.deliver(progress_env)).success
        finally:
            await adapter.stop()

    with caplog.at_level(logging.INFO, logger="looper.agents.channels.lark"):
        asyncio.run(main())

    expected_card = card_actions.lark_card(
        card_actions.Card("Confirm this action?", (card_actions.Button("Confirm", "tok:confirm", "primary"),)),
    )
    expected_card_json = json.dumps(expected_card, ensure_ascii=False, separators=(",", ":"))
    if chat_type == "group":
        expected_argvs = [
            ["lark-cli", "im", "+messages-reply", "--as", "bot", "--message-id", "om_plain",
             "--text", "⏳ 处理中：思考中 · 0s"],
            ["lark-cli", "im", "+messages-reply", "--as", "bot", "--message-id", "om_plain",
             "--markdown", "Plain answer."],
            ["lark-cli", "im", "+messages-reply", "--as", "bot", "--message-id", "om_plain",
             "--msg-type", "interactive", "--content", expected_card_json],
            ["lark-cli", "im", "+messages-edit", "--as", "bot", "--message-id", "om_cli_1",
             "--text", "✅ 完成 · 用时 0s · 工具 0 次"],
            ["lark-cli", "im", "+messages-send", "--as", "bot", "--chat-id", "oc_group",
             "--markdown", "进度更新: 1/2 完成"],
        ]
    else:
        expected_argvs = [
            ["lark-cli", "im", "+messages-send", "--as", "bot", "--chat-id", "oc_dm",
             "--text", "⏳ 处理中：思考中 · 0s"],
            ["lark-cli", "im", "+messages-send", "--as", "bot", "--chat-id", "oc_dm",
             "--markdown", "Plain answer."],
            ["lark-cli", "im", "+messages-send", "--as", "bot", "--chat-id", "oc_dm",
             "--msg-type", "interactive", "--content", expected_card_json],
            ["lark-cli", "im", "+messages-edit", "--as", "bot", "--message-id", "om_cli_1",
             "--text", "✅ 完成 · 用时 0s · 工具 0 次"],
            ["lark-cli", "im", "+messages-send", "--as", "bot", "--chat-id", "oc_dm",
             "--markdown", "进度更新: 1/2 完成"],
        ]

    assert recorded == expected_argvs
    assert all("--reply-in-thread" not in argv for argv in recorded)
    assert not [
        rec for rec in caplog.records
        if "reply_in_thread from reply_route" in rec.getMessage()
        or "reply_route differs from cache" in rec.getMessage()
    ]


@pytest.mark.parametrize("case,event,expected_route", [
    ("group_thread", _group_event("om_raw_thread", thread_id="omt_9"),
     {"chat_id": "oc_group", "reply_to": "om_raw_thread", "reply_in_thread": True}),
    ("group_plain", _group_event("om_raw_plain"),
     {"chat_id": "oc_group", "reply_to": "om_raw_plain", "reply_in_thread": False}),
    ("dm", {
        "type": "im.message.receive_v1", "chat_id": "oc_dm", "chat_type": "p2p",
        "sender_id": OPEN_ID, "sender_type": "user", "message_id": "om_raw_dm",
        "message_type": "text", "content": "hi", "mentions": [],
    }, {"chat_id": "oc_dm"}),
])
def test_raw_inbound_envelope_and_journal_persist_thread_flag(
    tmp_path: Path, case: str, event: dict[str, Any], expected_route: dict[str, Any],
) -> None:
    """Raw inbound Lark envelopes and their persisted bus journal rows carry reply_in_thread directly,
    without relying on Manager's channel_context fallback."""
    async def main() -> None:
        adapter = _adapter(tmp_path, _RecordingTransport())
        bus = MessageBus(runtime_root=tmp_path)
        adapter._bus = bus
        try:
            await adapter._handle_lark_event(event)
            (stored_row,) = bus.journal.undelivered()
            assert stored_row.metadata["reply_route"] == expected_route
            if "reply_in_thread" in expected_route:
                assert type(stored_row.metadata["reply_route"]["reply_in_thread"]) is bool
        finally:
            await adapter.stop()
            await bus.shutdown()

        replayed_bus = MessageBus(runtime_root=tmp_path)
        await replayed_bus.start()
        try:
            (replayed_row,) = replayed_bus.journal.undelivered()
            replayed_env = replayed_bus.get_queue("manager").get_nowait()
            assert replayed_row.metadata["reply_route"] == expected_route
            assert replayed_env.metadata["reply_route"] == expected_route
            if "reply_in_thread" in expected_route:
                assert type(replayed_env.metadata["reply_route"]["reply_in_thread"]) is bool
        finally:
            await replayed_bus.shutdown()

    asyncio.run(main())


def test_outbound_loop_proactive_record_matches_route_over_conflicting_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Proactive delivery recording in _outbound_loop records the envelope's reply_route destination,
    matching the actual delivery when in-memory caches disagree."""
    recorded_deliveries: list[tuple[str, str, bool]] = []

    def capture_record(channel_id: str, envelope: MessageEnvelope, receipt: Any,
                       *, chat: str, group: bool) -> None:
        recorded_deliveries.append((channel_id, chat, group))

    monkeypatch.setattr(lark, "record_delivery", capture_record)

    async def main() -> None:
        transport = _RecordingTransport()
        adapter = _adapter(tmp_path, transport)
        bus = MessageBus(runtime_root=tmp_path)
        await bus.start()
        adapter._bus = bus
        adapter._running = True
        adapter._correlation_chat["corr-proactive"] = "oc_stale_group"
        adapter._group_message["corr-proactive"] = "om_stale_parent"
        env = MessageEnvelope.create(
            source=MANAGER_ADDRESS,
            target=channel_address("lark_bot"),
            message_type=MessageType.AGENT_REPLY,
            correlation_id="corr-proactive",
            payload={"text": "Autonomous DM update.", "autonomous": True},
            metadata={
                "reply_route": {"chat_id": "oc_dm_route"},
                "proactive": {"source": "completion", "source_ref": "task-1", "manager_id": "manager"},
            },
        )
        await bus.publish(env)
        task = asyncio.create_task(adapter._outbound_loop())
        try:
            async with asyncio.timeout(5):
                while not recorded_deliveries:
                    await asyncio.sleep(0.01)
        finally:
            adapter._running = False
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await adapter.stop()
            await bus.shutdown()

        assert transport.calls == [("send", {"chat_id": "oc_dm_route", "markdown": "Autonomous DM update."})]
        assert recorded_deliveries == [("channel-lark_bot", "oc_dm_route", False)]

    asyncio.run(main())


@pytest.mark.parametrize("reply_in_thread", [None, False])
def test_recovered_non_thread_progress_receipt_matches_main_with_proactive_metrics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reply_in_thread: bool | None,
) -> None:
    """Restart-recovery progress (empty live cache) for a non-thread message keeps origin/main's
    plain-reply receipt semantics (external_id=None, return_id not requested) with proactive metrics on."""
    monkeypatch.setattr(chat_settings, "_metrics_enabled", True)
    stored: list[tuple[Any, ...]] = []

    async def fake_store_body(*args: Any, **kwargs: Any) -> None:
        stored.append((args, kwargs))

    monkeypatch.setattr(lark, "store_envelope_body", fake_store_body)

    async def main() -> None:
        transport = _RecordingTransport()
        adapter = _adapter(tmp_path, transport)
        assert not adapter._correlation_chat
        route: dict[str, Any] = {"chat_id": "oc_group", "reply_to": "om_parent"}
        if reply_in_thread is not None:
            route["reply_in_thread"] = reply_in_thread
        env = MessageEnvelope.create(
            source=MANAGER_ADDRESS,
            target=channel_address("lark_bot"),
            message_type=MessageType.STATUS_UPDATE,
            correlation_id="corr-recovered-progress",
            payload={"text": "进度更新: 1/2 完成"},
            metadata={
                "origin_channel_id": "channel-lark_bot",
                "reply_route": route,
                "proactive": {"source": "progress", "source_ref": "task-1", "manager_id": "manager"},
            },
        )
        try:
            receipt = await adapter.deliver(env)
        finally:
            await adapter.stop()

        assert receipt.success is True
        assert receipt.external_id is None
        assert transport.calls == [
            ("reply", {"message_id": "om_parent", "markdown": "进度更新: 1/2 完成"}),
        ]
        assert len(stored) == 1

    asyncio.run(main())


@pytest.mark.parametrize("online", [True, False])
def test_explicit_thread_progress_proactive_receipt_requests_id_only_when_online(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, online: bool,
) -> None:
    """Explicit thread progress requests a proactive message id only when online (matching main's
    online progress send), while post-restart recovery keeps main's plain reply (external_id=None)."""
    monkeypatch.setattr(chat_settings, "_metrics_enabled", True)
    stored: list[tuple[Any, ...]] = []

    async def fake_store_body(*args: Any, **kwargs: Any) -> None:
        stored.append((args, kwargs))

    monkeypatch.setattr(lark, "store_envelope_body", fake_store_body)

    async def main() -> None:
        transport = _RecordingTransport()
        adapter = _adapter(tmp_path, transport)
        corr = "corr-thread-progress"
        if online:
            adapter._correlation_chat[corr] = "oc_group"
            adapter._group_message[corr] = "om_parent"
        env = MessageEnvelope.create(
            source=MANAGER_ADDRESS,
            target=channel_address("lark_bot"),
            message_type=MessageType.STATUS_UPDATE,
            correlation_id=corr,
            payload={"text": "进度更新: 1/2 完成"},
            metadata={
                "origin_channel_id": "channel-lark_bot",
                "reply_route": {"chat_id": "oc_group", "reply_to": "om_parent", "reply_in_thread": True},
                "proactive": {"source": "progress", "source_ref": "task-1", "manager_id": "manager"},
            },
        )
        try:
            receipt = await adapter.deliver(env)
        finally:
            await adapter.stop()

        assert receipt.success is True
        if online:
            assert receipt.external_id == "om_reply_1"
            assert transport.calls == [
                ("reply", {
                    "message_id": "om_parent",
                    "markdown": "进度更新: 1/2 完成",
                    "return_id": True,
                    "reply_in_thread": True,
                }),
            ]
        else:
            assert receipt.external_id is None
            assert transport.calls == [
                ("reply", {
                    "message_id": "om_parent",
                    "markdown": "进度更新: 1/2 完成",
                    "reply_in_thread": True,
                }),
            ]
        assert len(stored) == 1

    asyncio.run(main())
