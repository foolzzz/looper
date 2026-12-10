"""Per-session rapid inbound message coalescing: settings, v1 operator boundary and runtime behavior."""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import api_v1, chat_settings
from looper.agents.action_levels import ActionLevel
from looper.agents.bus import MessageBus
from looper.agents.message import AgentAddress, MessageEnvelope, MessageType
from looper.agents.ops.clients import ClientOps
from looper.agents.tiers import manager as manager_mod, manager_routing as routing_mod
from looper.agents.tiers.manager import ManagerAgent, ManagerConfig, ReplyOutcome
from looper.agents.tiers.manager_routing import MAX_COALESCE_MESSAGES, _is_coalesceable
from looper.agents.tiers.manager_session import MAIN_SESSION, Retirement
from tests.test_api_v1_auth import CLIENT_TOKEN, _bearer, _send, _serving, clients  # noqa: F401
from tests.test_operator_auth import TOKEN
from tests.time_scale_support import time_scale

MANAGER_ADDRESS = AgentAddress(agent_type="manager", agent_id="manager")
LARK_BOT = AgentAddress(agent_type="channel", agent_id="channel-lark-1", channel="lark")
WEB = AgentAddress(agent_type="channel", agent_id="web", channel="web")


@pytest.fixture
def coalesce_settings(monkeypatch):
    stored: dict[str, str] = {}
    writes: list[dict[str, str | None]] = []

    async def read(keys):
        return {key: stored[key] for key in keys if key in stored}

    async def write(values):
        writes.append(values)
        for key, value in values.items():
            if value is None:
                stored.pop(key, None)
            else:
                stored[key] = value

    monkeypatch.setattr(chat_settings.db_settings, "get_settings", read)
    monkeypatch.setattr(chat_settings.db_settings, "put_settings", write)
    monkeypatch.setattr(chat_settings.db_ledger, "enabled", AsyncMock(return_value=False))
    monkeypatch.setattr(chat_settings, "_inbound_coalesce_enabled", False, raising=False)
    monkeypatch.setattr(chat_settings, "_inbound_coalesce_window_ms", 1500, raising=False)
    return stored, writes


def _lark_msg(
    text: str,
    *,
    chat_id: str = "oc_group_1",
    sender_id: str | None = "ou_alice",
    chat_type: str = "group",
    attachments: list[dict] | None = None,
    quotes: list[dict] | None = None,
    quote: dict | None = None,
    quote_ref: dict | None = None,
    reply_to: str | None = None,
    delivery: str | None = None,
    corr: str = "corr",
) -> MessageEnvelope:
    ctx: dict = {"chat_id": chat_id, "chat_type": chat_type}
    if sender_id is not None:
        ctx["sender_id"] = sender_id
    if reply_to is not None:
        ctx["reply_to"] = reply_to
    payload: dict = {"text": text, "channel_context": ctx}
    if attachments is not None:
        payload["attachments"] = attachments
    if quotes is not None:
        payload["quotes"] = quotes
    if quote is not None:
        payload["quote"] = quote
    if quote_ref is not None:
        payload["quote_ref"] = quote_ref
    if delivery is not None:
        payload["delivery"] = delivery
    return MessageEnvelope.create(
        source=LARK_BOT,
        target=MANAGER_ADDRESS,
        message_type=MessageType.USER_MESSAGE,
        payload=payload,
        correlation_id=corr,
    )


def _web_msg(text: str, *, session_id: str = "s1", client_id: str | None = None, corr: str = "corr") -> MessageEnvelope:
    ctx: dict = {"session_id": session_id}
    if client_id is not None:
        ctx["client"] = {"id": client_id, "name": f"client-{client_id}"}
    return MessageEnvelope.create(
        source=WEB,
        target=MANAGER_ADDRESS,
        message_type=MessageType.USER_MESSAGE,
        payload={"text": text, "channel_context": ctx},
        correlation_id=corr,
    )


class _TrackingBus(MessageBus):
    def __init__(self, runtime_root) -> None:
        super().__init__(runtime_root)
        self.settled: list[str] = []
        self.settled_at: dict[str, float] = {}

    async def settle_handled(self, envelope: MessageEnvelope) -> None:
        self.settled.append(envelope.message_id)
        self.settled_at[envelope.message_id] = time.monotonic()
        await super().settle_handled(envelope)


async def _start_manager(monkeypatch, tmp_path) -> tuple[ManagerAgent, _TrackingBus]:
    bus = _TrackingBus(tmp_path)
    agent = ManagerAgent(config=ManagerConfig(work_dir=str(tmp_path)), runtime_root=tmp_path)
    monkeypatch.setattr(agent, "_load_db_config", AsyncMock())
    monkeypatch.setattr(agent, "_load_session_state", AsyncMock())
    monkeypatch.setattr(manager_mod.completion_events, "recover", AsyncMock())
    await agent.start(bus)
    return agent, bus


async def _wait_until(predicate, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout * time_scale()
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError("timed out waiting for condition")
        await asyncio.sleep(0.01)


# --- 1. Rapid same-sender merging + durability + chat history persistence ---


def test_rapid_same_sender_messages_merge_into_one_turn_and_settle_after_turn(tmp_path, monkeypatch, coalesce_settings):
    chat_settings.set_inbound_coalesce(True, 180)
    seen: list[MessageEnvelope] = []
    persisted: list[tuple[str, str]] = []
    settled_during_turn: list[list[str]] = []
    turn_gate = asyncio.Event()
    turn_started = asyncio.Event()

    async def check():
        agent, bus = await _start_manager(monkeypatch, tmp_path)

        async def fake_save_channel_message(**kwargs):
            persisted.append((kwargs["message_id"], kwargs["content"]))

        monkeypatch.setattr(manager_mod.db_chat, "save_channel_message", fake_save_channel_message)
        monkeypatch.setattr(manager_mod.ops_sessions, "note_direct_thread", AsyncMock())

        async def fake_answer(envelope: MessageEnvelope, token):
            seen.append(envelope)
            await agent._persist_user(envelope, envelope.payload.get("text", ""))
            settled_during_turn.append(list(bus.settled))
            turn_started.set()
            await turn_gate.wait()

        monkeypatch.setattr(agent, "_answer_user_message", fake_answer)
        try:
            m1 = _lark_msg(
                "first part",
                attachments=[{"path": "a.png"}],
                quotes=[{"id": "q1"}],
                corr="c1",
            )
            m2 = _lark_msg(
                "second part",
                attachments=[{"path": "b.png"}],
                quote={"id": "q2"},
                corr="c2",
            )
            m3 = _lark_msg(
                "third part",
                attachments=[{"path": "c.png"}],
                quotes=[{"id": "q3"}],
                corr="c3",
            )
            await bus.publish(m1)
            await asyncio.sleep(0.04)
            await bus.publish(m2)
            await asyncio.sleep(0.04)
            await bus.publish(m3)

            await asyncio.wait_for(turn_started.wait(), timeout=2.0 * time_scale())
            # None of the messages in the batch may be settled before the combined turn finishes.
            assert settled_during_turn == [[]]
            assert bus.settled == []
            assert len(seen) == 1
            assert seen[0].message_id == m1.message_id
            assert seen[0].payload["text"] == "first part\n\nsecond part\n\nthird part"
            assert seen[0].payload["attachments"] == [{"path": "a.png"}, {"path": "b.png"}, {"path": "c.png"}]
            assert seen[0].payload["quotes"] == [{"id": "q1"}, {"id": "q2"}, {"id": "q3"}]
            # Each individual user message is persisted with its own message_id and original text.
            assert persisted == [
                (m1.message_id, "first part"),
                (m2.message_id, "second part"),
                (m3.message_id, "third part"),
            ]

            turn_gate.set()
            await _wait_until(lambda: len(bus.settled) == 3)
            assert set(bus.settled) == {m1.message_id, m2.message_id, m3.message_id}
            # No orphaned live tokens remain.
            assert agent._turns.live() == []
            assert agent._coalesced_children == {}
            assert agent._coalesced_parents == {}
        finally:
            turn_gate.set()
            await agent.stop()
            await bus.shutdown()

    asyncio.run(check())


def test_shutdown_mid_turn_leaves_primary_and_absorbed_unsettled(tmp_path, monkeypatch, coalesce_settings):
    chat_settings.set_inbound_coalesce(True, 150)
    turn_started = asyncio.Event()
    turn_hold = asyncio.Event()

    async def check():
        agent, bus = await _start_manager(monkeypatch, tmp_path)

        async def fake_answer(envelope: MessageEnvelope, token):
            turn_started.set()
            await turn_hold.wait()

        monkeypatch.setattr(agent, "_answer_user_message", fake_answer)
        try:
            m1 = _lark_msg("crash 1", corr="cr1")
            m2 = _lark_msg("crash 2", corr="cr2")
            await bus.publish(m1)
            await asyncio.sleep(0.03)
            await bus.publish(m2)
            await asyncio.wait_for(turn_started.wait(), timeout=2.0 * time_scale())
            await agent.stop()
            # Neither primary nor absorbed envelope may be settled on shutdown before completion.
            assert bus.settled == []
        finally:
            turn_hold.set()
            await bus.shutdown()

    asyncio.run(check())


# --- 2. Different senders in a group chat are NEVER merged (FIFO + immediate wake-up) ---


def test_different_senders_in_group_never_merge_and_wake_immediately(tmp_path, monkeypatch, coalesce_settings):
    chat_settings.set_inbound_coalesce(True, 1500)
    seen: list[tuple[str, str, float]] = []

    async def check():
        agent, bus = await _start_manager(monkeypatch, tmp_path)

        async def fake_answer(envelope: MessageEnvelope, token):
            origin = manager_mod._message_origin(envelope)
            seen.append((origin["sender"], envelope.payload["text"], time.monotonic()))

        monkeypatch.setattr(agent, "_answer_user_message", fake_answer)
        try:
            started = time.monotonic()
            m_alice = _lark_msg("from alice", sender_id="ou_alice", corr="ca")
            m_bob = _lark_msg("from bob", sender_id="ou_bob", corr="cb")
            await bus.publish(m_alice)
            await asyncio.sleep(0.05)
            await bus.publish(m_bob)

            # Alice's turn must start immediately upon Bob's arrival (well before 1500ms!).
            await _wait_until(lambda: len(seen) >= 1, timeout=1.0)
            assert seen[0][0] == "ou_alice"
            assert seen[0][1] == "from alice"
            assert seen[0][2] - started < 0.6 * time_scale()

            # Bob's turn runs after its own window (or immediately if another non-matching item arrives).
            m_charlie = _lark_msg("from charlie", sender_id="ou_charlie", corr="cc")
            await bus.publish(m_charlie)
            await _wait_until(lambda: len(seen) >= 2, timeout=1.0)
            assert seen[1][0] == "ou_bob"
            assert seen[1][1] == "from bob"
            assert seen[1][2] - started < 0.8 * time_scale()
        finally:
            await agent.stop()
            await bus.shutdown()

    asyncio.run(check())


def test_different_web_clients_and_missing_group_sender_never_merge(tmp_path, monkeypatch, coalesce_settings):
    chat_settings.set_inbound_coalesce(True, 1500)
    seen: list[str] = []

    async def check():
        agent, bus = await _start_manager(monkeypatch, tmp_path)

        async def fake_answer(envelope: MessageEnvelope, token):
            seen.append(envelope.payload["text"])

        monkeypatch.setattr(agent, "_answer_user_message", fake_answer)
        try:
            # Missing sender in a group chat: neither waits nor merges.
            t0 = time.monotonic()
            g1 = _lark_msg("anon 1", sender_id=None)
            g2 = _lark_msg("anon 2", sender_id=None)
            await bus.publish(g1)
            await bus.publish(g2)
            await _wait_until(lambda: len(seen) == 2, timeout=1.0)
            assert seen == ["anon 1", "anon 2"]
            assert time.monotonic() - t0 < 0.6 * time_scale()

            # Distinct web API clients never merge (separate sessions and distinct client_id).
            w1 = _web_msg("client one", session_id="shared-thread", client_id="cli-1")
            w2 = _web_msg("client two", session_id="shared-thread", client_id="cli-2")
            await bus.publish(w1)
            await bus.publish(w2)
            await _wait_until(lambda: len(seen) == 4, timeout=3.0)
            assert set(seen[2:]) == {"client one", "client two"}
        finally:
            await agent.stop()
            await bus.shutdown()

    asyncio.run(check())


# --- 3. /stop mid-window wakes immediately and stops cleanly ---


def test_stop_mid_window_wakes_immediately_and_stops_cleanly(tmp_path, monkeypatch, coalesce_settings):
    chat_settings.set_inbound_coalesce(True, 2000)
    monkeypatch.setattr(chat_settings, "_stop_enabled", True)
    model_called = False
    stopped_replies: list[MessageEnvelope] = []

    async def check():
        nonlocal model_called
        agent, bus = await _start_manager(monkeypatch, tmp_path)
        monkeypatch.setattr(agent, "_persist_chat", AsyncMock())

        async def fake_answer(envelope: MessageEnvelope, token):
            nonlocal model_called
            model_called = True

        monkeypatch.setattr(agent, "_answer_user_message", fake_answer)
        orig_send_reply = agent._send_reply

        async def capture_reply(original, text, **kwargs):
            stopped_replies.append(original)
            await orig_send_reply(original, text, **kwargs)

        monkeypatch.setattr(agent, "_send_reply", capture_reply)
        try:
            started = time.monotonic()
            m1 = _lark_msg("first rapid line", corr="cs1")
            m2 = _lark_msg("second rapid line", corr="cs2")
            stop_cmd = _lark_msg("/stop", corr="cs-stop")
            await bus.publish(m1)
            await asyncio.sleep(0.03)
            await bus.publish(m2)
            await asyncio.sleep(0.03)
            await bus.publish(stop_cmd)

            # Must settle both messages quickly (well before the 2000ms coalesce window!).
            await _wait_until(lambda: {m1.message_id, m2.message_id} <= set(bus.settled), timeout=1.0)
            elapsed = time.monotonic() - started
            assert elapsed < 0.7 * time_scale()
            assert model_called is False
            assert agent._turns.live() == []
        finally:
            await agent.stop()
            await bus.shutdown()

    asyncio.run(check())


def test_non_coalesceable_steer_and_status_wake_immediately(tmp_path, monkeypatch, coalesce_settings):
    chat_settings.set_inbound_coalesce(True, 2000)
    seen: list[str] = []

    async def check():
        agent, bus = await _start_manager(monkeypatch, tmp_path)

        async def fake_answer(envelope: MessageEnvelope, token):
            seen.append(envelope.payload["text"])

        monkeypatch.setattr(agent, "_answer_user_message", fake_answer)
        try:
            started = time.monotonic()
            m1 = _lark_msg("normal msg", corr="st1")
            m_steer = _lark_msg("urgent steer", delivery="steer", corr="st2")
            m_status = _lark_msg("/status", corr="st3")
            await bus.publish(m1)
            await asyncio.sleep(0.03)
            await bus.publish(m_steer)
            await bus.publish(m_status)

            await _wait_until(lambda: len(seen) == 3, timeout=1.0)
            assert seen == ["normal msg", "urgent steer", "/status"]
            assert time.monotonic() - started < 0.7 * time_scale()
        finally:
            await agent.stop()
            await bus.shutdown()

    asyncio.run(check())


@pytest.mark.parametrize(
    "label,envelope",
    [
        ("new", _lark_msg("/new")),
        ("help", _lark_msg("/help")),
        ("profile", _lark_msg("/profile")),
        ("todo", _lark_msg("/todo")),
        ("gates", _lark_msg("/gates")),
        ("gate_reply", _lark_msg("/gate 1 approve")),
        ("gate_short_id", _lark_msg("G-42 approve")),
        ("gate_reference", _lark_msg("looks good", reply_to="om_gate_1")),
        ("intent_reply", _lark_msg("建 I-12")),
        ("quote_ref", _lark_msg("see quoted", quote_ref={"kind": "reply", "channel_id": "channel-lark-1",
                                                         "message_id": "om_2", "quoted_id": "om_1"})),
    ],
)
def test_commands_structured_replies_and_quote_ref_are_not_coalesceable(
    tmp_path, monkeypatch, coalesce_settings, label, envelope
):
    assert _is_coalesceable(envelope) is False
    chat_settings.set_inbound_coalesce(True, 2000)
    seen: list[str] = []

    async def check():
        agent, bus = await _start_manager(monkeypatch, tmp_path)

        async def fake_answer(env: MessageEnvelope, token):
            seen.append(env.payload["text"])

        monkeypatch.setattr(agent, "_answer_user_message", fake_answer)
        try:
            started = time.monotonic()
            first = _lark_msg("plain question", corr=f"cmd-first-{label}")
            await bus.publish(first)
            await asyncio.sleep(0.03)
            await bus.publish(envelope)

            await _wait_until(lambda: len(seen) == 2, timeout=1.0)
            assert seen == ["plain question", envelope.payload["text"]]
            assert time.monotonic() - started < 0.7 * time_scale()
        finally:
            await agent.stop()
            await bus.shutdown()

    asyncio.run(check())


def test_pre_stopped_followup_is_not_absorbed_and_does_not_cancel_primary(tmp_path, monkeypatch, coalesce_settings):
    chat_settings.set_inbound_coalesce(True, 2000)
    monkeypatch.setattr(chat_settings, "_stop_enabled", True)
    answered: list[str] = []
    stopped_early: list[str] = []

    async def check():
        agent, bus = await _start_manager(monkeypatch, tmp_path)
        monkeypatch.setattr(agent, "_persist_chat", AsyncMock())

        async def fake_answer(envelope: MessageEnvelope, token):
            answered.append(envelope.payload["text"])

        async def fake_stopped_early(envelope: MessageEnvelope, token, stopped):
            stopped_early.append(envelope.message_id)

        monkeypatch.setattr(agent, "_answer_user_message", fake_answer)
        monkeypatch.setattr(agent, "_answer_stopped_early", fake_stopped_early)
        try:
            started = time.monotonic()
            m1 = _lark_msg("keep running", corr="ps1")
            m2 = _lark_msg("already cancelled", corr="ps2")
            # Pre-register and stop m2 BEFORE dispatching it to the session queue.
            tok2 = agent._register_turn(m2)
            assert tok2.request_stop("web") is True

            await bus.publish(m1)
            await asyncio.sleep(0.03)
            # Enqueue m2 directly onto main's queue so its pre-stopped token arrives mid-window.
            agent._router.dispatch(agent._sessions[MAIN_SESSION], m2)

            await _wait_until(lambda: len(answered) == 1 and len(stopped_early) == 1, timeout=1.0)
            assert time.monotonic() - started < 0.7 * time_scale()
            assert answered == ["keep running"]
            assert stopped_early == [m2.message_id]
        finally:
            await agent.stop()
            await bus.shutdown()

    asyncio.run(check())


def test_session_retirement_mid_window_restores_absorbed_entries_in_fifo_order(tmp_path, monkeypatch, coalesce_settings):
    chat_settings.set_inbound_coalesce(True, 2000)

    async def check():
        agent, bus = await _start_manager(monkeypatch, tmp_path)
        session = agent._sessions[MAIN_SESSION]
        m1 = _lark_msg("first", corr="ret1")
        m2 = _lark_msg("second", corr="ret2")
        m3 = _lark_msg("third", corr="ret3")
        queue = agent._router._queues.setdefault(session.key, routing_mod._Queues())
        queue.put_nowait(m2)
        queue.put_nowait(m3)

        async def retire_soon():
            await asyncio.sleep(0.05)
            session.retired = Retirement.SCOPE_CHANGED
            queue.ready.set()

        retirer = asyncio.create_task(retire_soon())
        try:
            started = time.monotonic()
            result = await agent._router._collect_coalesced(session, m1)
            await retirer
            assert result is None
            assert time.monotonic() - started < 0.7 * time_scale()
            # Absorbed follow-ups must be restored at the front of the queue in exact FIFO order and unbound.
            assert agent._coalesced_children == {}
            assert agent._coalesced_parents == {}
            restored = [await queue.get(), await queue.get()]
            assert [e.message_id for e in restored] == [m2.message_id, m3.message_id]
            assert bus.settled == []
        finally:
            if not retirer.done():
                retirer.cancel()
            await agent.stop()
            await bus.shutdown()

    asyncio.run(check())


def test_web_reply_coalesced_confirm_sends_ephemeral_merged_notice(tmp_path, monkeypatch, coalesce_settings):
    async def check():
        agent, bus = await _start_manager(monkeypatch, tmp_path)
        sent: list[tuple[str, str, bool, bool, ReplyOutcome | None]] = []
        orig_send = agent._send_reply

        async def spy_send(original, text, *, error=None, persist=True, ephemeral=False, outcome=None, **kwargs):
            sent.append((original.message_id, text, persist, ephemeral, outcome))
            await orig_send(original, text, error=error, persist=persist, ephemeral=ephemeral, outcome=outcome, **kwargs)

        monkeypatch.setattr(agent, "_send_reply", spy_send)
        try:
            w1 = _web_msg("please run this", session_id="s-web", corr="wc1")
            w2 = _web_msg("with extra note", session_id="s-web", corr="wc2")
            agent._bind_coalesced(w1, [w2])
            await agent._send_reply(w1, "Confirm action?", outcome=ReplyOutcome.CONFIRM)
            assert len(sent) == 2
            assert sent[0] == (w1.message_id, "Confirm action?", True, False, ReplyOutcome.CONFIRM)
            assert sent[1][0] == w2.message_id
            assert sent[1][2] is False  # persist=False
            assert sent[1][3] is True   # ephemeral=True
            assert sent[1][4] is ReplyOutcome.CONFIRM
            assert sent[1][1] != "Confirm action?"
        finally:
            agent._unbind_coalesced(w1.message_id)
            await agent.stop()
            await bus.shutdown()

    asyncio.run(check())


# --- 4. Max batch cap (5 messages) & max total wait cap (3 * window_ms) ---


def test_max_batch_cap_flushes_immediately_without_waiting(tmp_path, monkeypatch, coalesce_settings):
    chat_settings.set_inbound_coalesce(True, 2000)
    seen: list[str] = []

    async def check():
        agent, bus = await _start_manager(monkeypatch, tmp_path)

        async def fake_answer(envelope: MessageEnvelope, token):
            seen.append(envelope.payload["text"])

        monkeypatch.setattr(agent, "_answer_user_message", fake_answer)
        try:
            started = time.monotonic()
            msgs = [_lark_msg(f"msg-{i}", corr=f"cap-{i}") for i in range(MAX_COALESCE_MESSAGES + 1)]
            for msg in msgs:
                await bus.publish(msg)

            # First 5 messages flush immediately upon hitting cap (well before 2000ms!).
            await _wait_until(lambda: len(seen) >= 1, timeout=1.0)
            assert time.monotonic() - started < 0.7 * time_scale()
            assert seen[0] == "\n\n".join(f"msg-{i}" for i in range(MAX_COALESCE_MESSAGES))
            await _wait_until(
                lambda: {m.message_id for m in msgs[:MAX_COALESCE_MESSAGES]} <= set(bus.settled),
                timeout=1.0,
            )

            # 6th message runs as a separate turn (wake it with a non-matching message so test stays fast).
            await bus.publish(_lark_msg("other", sender_id="ou_bob", corr="cap-other"))
            await _wait_until(lambda: len(seen) >= 2, timeout=1.0)
            assert seen[1] == f"msg-{MAX_COALESCE_MESSAGES}"
        finally:
            await agent.stop()
            await bus.shutdown()

    asyncio.run(check())


def test_max_total_wait_caps_continuous_typing(tmp_path, monkeypatch, coalesce_settings):
    # window_ms = 150ms -> max total wait = 450ms. Raise the message count cap above the stream length
    # so only the 3 * window_ms total-wait ceiling bounds continuous typing every 70ms.
    chat_settings.set_inbound_coalesce(True, 150)
    monkeypatch.setattr(routing_mod, "MAX_COALESCE_MESSAGES", 20)
    seen: list[tuple[str, float]] = []

    async def check():
        agent, bus = await _start_manager(monkeypatch, tmp_path)

        async def fake_answer(envelope: MessageEnvelope, token):
            seen.append((envelope.payload["text"], time.monotonic()))

        monkeypatch.setattr(agent, "_answer_user_message", fake_answer)
        try:
            started = time.monotonic()
            for i in range(9):
                await bus.publish(_lark_msg(f"part-{i}", corr=f"cont-{i}"))
                if len(seen) >= 1:
                    break
                await asyncio.sleep(0.07)
            await _wait_until(lambda: len(seen) >= 1, timeout=1.5)
            elapsed = seen[0][1] - started
            # Must flush around 3 * 150ms = 450ms rather than starving through all 9 messages (> 700ms).
            assert elapsed < 0.62 * time_scale()
            parts = seen[0][0].split("\n\n")
            assert len(parts) >= 3
            assert len(parts) < 9
        finally:
            await agent.stop()
            await bus.shutdown()

    asyncio.run(check())


# --- 5. default_off incurs 0ms delay and preserves exact single-message behavior ---


def test_default_off_incurs_no_delay_and_preserves_single_message_behavior(tmp_path, monkeypatch, coalesce_settings):
    assert chat_settings.inbound_coalesce_enabled() is False
    assert chat_settings.inbound_coalesce_window_ms() == 1500
    seen: list[str] = []

    async def check():
        agent, bus = await _start_manager(monkeypatch, tmp_path)

        async def fake_answer(envelope: MessageEnvelope, token):
            seen.append(envelope.payload["text"])

        monkeypatch.setattr(agent, "_answer_user_message", fake_answer)
        try:
            m1 = _lark_msg("one", corr="off-1")
            m2 = _lark_msg("two", corr="off-2")
            # With coalescing off and routing off, target() keeps the direct loop path (returns None).
            assert await agent._router.target(m1) is None

            started = time.monotonic()
            await bus.publish(m1)
            await bus.publish(m2)
            await _wait_until(lambda: len(seen) == 2, timeout=1.0)
            assert seen == ["one", "two"]
            assert time.monotonic() - started < 0.4 * time_scale()
            await _wait_until(lambda: {m1.message_id, m2.message_id} <= set(bus.settled), timeout=1.0)
        finally:
            await agent.stop()
            await bus.shutdown()

    asyncio.run(check())


# --- 6. Settings, validation, and operator-only v1 domain ---


def test_settings_load_persist_and_reset(coalesce_settings):
    stored, writes = coalesce_settings

    async def check():
        await chat_settings.load()
        assert chat_settings.inbound_coalesce_snapshot() == {"enabled": False, "window_ms": 1500}
        assert await chat_settings.update_inbound_coalesce({"enabled": True, "window_ms": 800}) == {
            "enabled": True,
            "window_ms": 800,
        }
        assert stored[chat_settings.INBOUND_COALESCE_ENABLED_KEY] == "true"
        assert stored[chat_settings.INBOUND_COALESCE_WINDOW_MS_KEY] == "800"

        chat_settings.set_inbound_coalesce(False, 1500)
        await chat_settings.load()
        assert chat_settings.inbound_coalesce_snapshot() == {"enabled": True, "window_ms": 800}

        # Null restores defaults.
        assert await chat_settings.update_inbound_coalesce({"enabled": None, "window_ms": None}) == {
            "enabled": False,
            "window_ms": 1500,
        }
        assert chat_settings.INBOUND_COALESCE_ENABLED_KEY not in stored
        assert chat_settings.INBOUND_COALESCE_WINDOW_MS_KEY not in stored

        # Corrupted stored values fall back safely to defaults.
        stored[chat_settings.INBOUND_COALESCE_ENABLED_KEY] = "garbage"
        stored[chat_settings.INBOUND_COALESCE_WINDOW_MS_KEY] = "99999"
        await chat_settings.load()
        assert chat_settings.inbound_coalesce_snapshot() == {"enabled": False, "window_ms": 1500}
        assert len(writes) == 2

    asyncio.run(check())


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"unknown": True},
        {"enabled": "true"},
        {"enabled": 1},
        {"window_ms": 99},
        {"window_ms": 5001},
        {"window_ms": True},
        {"window_ms": 1500.5},
        {"window_ms": "1500"},
    ],
)
def test_settings_validation_rejects_invalid_inputs(coalesce_settings, body):
    async def check():
        with pytest.raises(ValueError):
            await chat_settings.update_inbound_coalesce(body)
        assert coalesce_settings == ({}, [])
        assert chat_settings.inbound_coalesce_snapshot() == {"enabled": False, "window_ms": 1500}

    asyncio.run(check())


@pytest.mark.parametrize("action", ["get", "update"])
@pytest.mark.usefixtures("clients")
def test_client_token_cannot_read_or_update_inbound_coalesce(tmp_path, monkeypatch, coalesce_settings, action):
    operation = api_v1.find("POST", f"/api/v1/inbound_coalesce/{action}")
    assert operation is not None and operation.operator_only and operation.tool is None
    assert operation.level is ActionLevel.INSIDE
    run = AsyncMock(side_effect=AssertionError("client reached operator setting"))
    monkeypatch.setattr(api_v1.domain_for(operation), "run", run)

    async def check():
        async with _serving(tmp_path) as server:
            server._client_ops = ClientOps(SimpleNamespace())
            status, _, answer = await _send(
                server,
                f"POST {operation.path}",
                _bearer(CLIENT_TOKEN),
                json.dumps({"enabled": True} if action == "update" else {}),
            )
            assert status == 403 and answer["error"]["code"] == "forbidden"
            run.assert_not_awaited()
            assert coalesce_settings[1] == []

    asyncio.run(check())


def test_operator_v1_get_update_bounds_and_impact(tmp_path, monkeypatch, coalesce_settings):
    from looper.db import manager_actions

    monkeypatch.setattr(manager_actions, "record", AsyncMock(return_value=1))

    async def check():
        await chat_settings.load()
        async with _serving(tmp_path) as server:
            server._client_ops = ClientOps(SimpleNamespace())
            status, _, answer = await _send(server, "POST /api/v1/inbound_coalesce/get", _bearer(TOKEN), "{}")
            assert status == 200 and answer["result"] == {"enabled": False, "window_ms": 1500}

            status, _, answer = await _send(
                server,
                "POST /api/v1/inbound_coalesce/update",
                _bearer(TOKEN),
                json.dumps({"enabled": True, "window_ms": 100}),
            )
            assert status == 200 and answer["result"] == {"enabled": True, "window_ms": 100}

            status, _, answer = await _send(
                server,
                "POST /api/v1/inbound_coalesce/update",
                _bearer(TOKEN),
                json.dumps({"window_ms": 5000}),
            )
            assert status == 200 and answer["result"] == {"enabled": True, "window_ms": 5000}

            for bad_window in (99, 5001, True):
                status, _, answer = await _send(
                    server,
                    "POST /api/v1/inbound_coalesce/update",
                    _bearer(TOKEN),
                    json.dumps({"window_ms": bad_window}),
                )
                assert status == 400 and answer["error"]["code"] == "invalid"

            status, _, answer = await _send(
                server,
                "POST /api/v1/inbound_coalesce/update",
                _bearer(TOKEN),
                json.dumps({"enabled": None, "window_ms": None}),
            )
            assert status == 200 and answer["result"] == {"enabled": False, "window_ms": 1500}

        operation = api_v1.find("POST", "/api/v1/inbound_coalesce/update")
        assert operation is not None and operation.risk == "high" and operation.confirms
        impact = await api_v1.domain_for(operation).impact(
            None, operation, {"enabled": True, "window_ms": 1500}, api_v1.OPERATOR, {}
        )
        assert chat_settings.INBOUND_COALESCE_ENABLED_KEY in impact
        assert chat_settings.INBOUND_COALESCE_WINDOW_MS_KEY in impact

    asyncio.run(check())
