"""A platform-tools-only session whose runtime lacks that mode is refused with the real, typed cause.

The old answer always called the session a "routing session", even when routing was off (the operator profile, or an
API client, isolates it). Each reachable cause now gets a message named from typed state and a ``details.reason`` on
the reply envelope; a routing-off answer never contains the word "routing". Runs the end-to-end cases only when
LOOPER_TEST_DATABASE_URL points at a disposable database; the classifier and wording cases need no database.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from looper.agents import operator_identity, session_routing
from looper.agents.chat_scopes import LaunchMode
from looper.agents.message import MANAGER_ADDRESS, MessageEnvelope, MessageType
from looper.agents.runtimes import CLAUDE_CODE
from looper.agents.session_routing import (
    MAIN_KEY,
    IsolationReason,
    RestrictionReason,
    SessionKey,
    SessionKind,
    client_key,
)
from looper.agents.tiers.manager import _restricted_platform_tools_text
from tests.db_support import DSN, run_db
from tests.lark_cli_stand_in import OPEN_ID, OTHER
from tests.test_manager_session_routing_db import (
    GROUP_A,
    LARK,
    WEB,
    _lark,
    _published,
    _Resident,
    _Rig,
    _web,
)

RUNTIME_LABEL = "Codex"  # a stand-in label; the text only embeds it
# A cause whose session exists while routing is off must never be described as a routing session.
ROUTING_OFF_REASONS = (RestrictionReason.OPERATOR_PROFILE, RestrictionReason.API_CLIENT)


def _group_key() -> SessionKey:
    return SessionKey(SessionKind.GROUP, LARK.agent_id, GROUP_A)


def _dm_key() -> SessionKey:
    return SessionKey(SessionKind.DM, LARK.agent_id, "oc_synthetic_dm_other")


# --- the typed classifier (no database) ---


def test_restricted_session_reason_classifies_each_session_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    manager_id = "manager"
    monkeypatch.setattr(session_routing, "_routing_enabled", True)
    monkeypatch.setattr(session_routing, "_profile_isolation", False)
    monkeypatch.setattr(session_routing, "_main_holds_profile", False)
    assert session_routing.restricted_session_reason(manager_id, _group_key()) is RestrictionReason.SESSION_ROUTING
    assert session_routing.restricted_session_reason(manager_id, _dm_key()) is RestrictionReason.SESSION_ROUTING
    assert session_routing.restricted_session_reason(manager_id, client_key("synthetic-client")) \
        is RestrictionReason.API_CLIENT
    assert session_routing.restricted_session_reason(manager_id, MAIN_KEY) is None

    monkeypatch.setattr(session_routing, "_routing_enabled", False)
    monkeypatch.setattr(session_routing, "_profile_isolation", True)
    # Routing is off: a group isolated by the operator profile is named for the profile, never for routing.
    assert session_routing.isolation_reason(manager_id) is IsolationReason.PROFILE_ON
    assert session_routing.restricted_session_reason(manager_id, _group_key()) is RestrictionReason.OPERATOR_PROFILE

    monkeypatch.setattr(session_routing, "_profile_isolation", False)
    monkeypatch.setattr(session_routing, "_main_holds_profile", True)
    assert session_routing.restricted_session_reason(manager_id, _group_key()) is RestrictionReason.OPERATOR_PROFILE

    # Nothing isolates a non-client, non-main session any longer: there is no typed cause to name.
    monkeypatch.setattr(session_routing, "_main_holds_profile", False)
    assert session_routing.restricted_session_reason(manager_id, _group_key()) is None


def test_routing_off_wording_never_names_routing() -> None:
    for reason in ROUTING_OFF_REASONS:
        text = _restricted_platform_tools_text(
            runtime_label=RUNTIME_LABEL, reason=reason, kind=SessionKind.GROUP, operator_configured=False)
        assert "路由" not in text
        assert "routing" not in text.lower()
    # The routing cause is the only one allowed to name routing, and only for a routed chat.
    routed = _restricted_platform_tools_text(
        runtime_label=RUNTIME_LABEL, reason=RestrictionReason.SESSION_ROUTING, kind=SessionKind.GROUP,
        operator_configured=False)
    assert "会话路由" in routed
    routed_dm = _restricted_platform_tools_text(
        runtime_label=RUNTIME_LABEL, reason=RestrictionReason.SESSION_ROUTING, kind=SessionKind.DM,
        operator_configured=False)
    assert "另一位成员的私聊" in routed_dm and "会话路由" in routed_dm


def test_operator_profile_wording_distinguishes_a_configured_and_missing_operator_id() -> None:
    missing = _restricted_platform_tools_text(
        runtime_label=RUNTIME_LABEL, reason=RestrictionReason.OPERATOR_PROFILE, kind=SessionKind.GROUP,
        operator_configured=False)
    assert "My ID" in missing and "设置 → 渠道" in missing and "路由" not in missing
    configured = _restricted_platform_tools_text(
        runtime_label=RUNTIME_LABEL, reason=RestrictionReason.OPERATOR_PROFILE, kind=SessionKind.GROUP,
        operator_configured=True)
    assert "另一位成员" in configured and "My ID" not in configured and "路由" not in configured
    # Every answer carries the concrete fixes and the main-chat reassurance.
    for text in (missing, configured):
        assert "/profile" in text and "面板的主聊天不受影响" in text


# --- end-to-end refusals through the Manager turn (a disposable database) ---


def _full_only_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(CLAUDE_CODE, "launch_modes", frozenset({LaunchMode.FULL}))


def _operator(monkeypatch: pytest.MonkeyPatch, value: str | None) -> None:
    async def operator_sender_id(channel_id: str) -> str | None:
        return value if channel_id == LARK.agent_id else None

    monkeypatch.setattr(operator_identity, "operator_sender_id", operator_sender_id)


def _refusal_envelope(rig: _Rig, message: MessageEnvelope) -> dict[str, Any]:
    envelope = rig.replies[message.message_id][-1]
    assert envelope.message_type == MessageType.AGENT_REPLY
    return envelope


@pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
def test_routing_on_group_refusal_names_routing_and_the_typed_reason(monkeypatch: pytest.MonkeyPatch,
                                                                     tmp_path: Path) -> None:
    monkeypatch.setattr(session_routing, "_routing_enabled", True)
    monkeypatch.setattr(session_routing, "_profile_isolation", False)
    _full_only_runtime(monkeypatch)
    _operator(monkeypatch, OPEN_ID)

    async def body(pool: Any) -> None:
        rig = _Rig(tmp_path)
        group = rig.group(GROUP_A, _Resident("synthetic-never-started"))
        await rig.start()
        try:
            message = await _published(rig, _lark("hello", GROUP_A, OTHER, group=True))
            reply = await rig.reply(message)
            envelope = _refusal_envelope(rig, message)
            assert "会话路由" in reply and "这个群聊" in reply
            assert "尚不支持" not in reply and "路由会话" not in reply
            assert envelope.payload["details"] == {"reason": RestrictionReason.SESSION_ROUTING.value}
            assert group.starts == rig.main.starts == []  # nothing launched on the unsupported runtime
            # Positive control: the dashboard's main chat still runs at full capability.
            await rig.reply(await _published(rig, _web("hello")))
            assert len(rig.main.starts) == 1
        finally:
            await rig.close()

    run_db(body, monkeypatch, timeout=90)


@pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
def test_routing_on_other_sender_dm_refusal_names_the_direct_chat(monkeypatch: pytest.MonkeyPatch,
                                                                  tmp_path: Path) -> None:
    monkeypatch.setattr(session_routing, "_routing_enabled", True)
    monkeypatch.setattr(session_routing, "_profile_isolation", False)
    _full_only_runtime(monkeypatch)
    _operator(monkeypatch, OPEN_ID)

    async def body(pool: Any) -> None:
        rig = _Rig(tmp_path)
        await rig.start()
        try:
            dm_chat = "oc_synthetic_dm_other"
            message = await _published(rig, _lark("hello", dm_chat, OTHER, group=False))
            reply = await rig.reply(message)
            envelope = _refusal_envelope(rig, message)
            assert "另一位成员的私聊" in reply and "会话路由" in reply
            assert envelope.payload["details"] == {"reason": RestrictionReason.SESSION_ROUTING.value}
        finally:
            await rig.close()

    run_db(body, monkeypatch, timeout=90)


@pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
def test_profile_on_without_operator_id_refusal_names_the_profile_and_the_my_id_fix(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(session_routing, "_routing_enabled", False)  # routing is off: the answer must not name it
    monkeypatch.setattr(session_routing, "_profile_isolation", True)
    _full_only_runtime(monkeypatch)
    _operator(monkeypatch, None)  # the bot names no operator

    async def body(pool: Any) -> None:
        rig = _Rig(tmp_path)
        await rig.start()
        try:
            message = await _published(rig, _lark("hello", GROUP_A, OTHER, group=True))
            reply = await rig.reply(message)
            envelope = _refusal_envelope(rig, message)
            assert "路由" not in reply and "routing" not in reply.lower()
            assert "操作者档案" in reply and "My ID" in reply and "设置 → 渠道" in reply
            assert envelope.payload["details"] == {"reason": RestrictionReason.OPERATOR_PROFILE.value}
        finally:
            await rig.close()

    run_db(body, monkeypatch, timeout=90)


@pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
def test_profile_on_with_operator_id_other_sender_refusal_names_another_sender(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(session_routing, "_routing_enabled", False)
    monkeypatch.setattr(session_routing, "_profile_isolation", True)
    _full_only_runtime(monkeypatch)
    _operator(monkeypatch, OPEN_ID)  # the operator is configured; OTHER is a different sender

    async def body(pool: Any) -> None:
        rig = _Rig(tmp_path)
        await rig.start()
        try:
            message = await _published(rig, _lark("hello", GROUP_A, OTHER, group=True))
            reply = await rig.reply(message)
            envelope = _refusal_envelope(rig, message)
            assert "路由" not in reply
            assert "另一位成员" in reply and "My ID" not in reply
            assert envelope.payload["details"] == {"reason": RestrictionReason.OPERATOR_PROFILE.value}
        finally:
            await rig.close()

    run_db(body, monkeypatch, timeout=90)


def _client_message(text: str, client_id: str, thread: str) -> MessageEnvelope:
    return MessageEnvelope.create(
        source=WEB, target=MANAGER_ADDRESS, message_type=MessageType.USER_MESSAGE,
        payload={"text": text, "channel_context": {"session_id": thread,
                                                   "client": {"id": client_id, "name": f"name-{client_id}"}}})


@pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
def test_act_failure_typing_keeps_the_real_cause_text(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # With failure typing in ACT mode, a typed restriction refusal must not be replaced by the generic
    # "environment problem (profile)" reply: the real cause and the fix stay visible, details.reason with them.
    from unittest.mock import AsyncMock

    from looper.agents import failures

    monkeypatch.setattr(failures, "typing_mode", AsyncMock(return_value=failures.FailureTyping.ACT))
    monkeypatch.setattr(session_routing, "_routing_enabled", False)
    monkeypatch.setattr(session_routing, "_profile_isolation", True)
    _full_only_runtime(monkeypatch)
    _operator(monkeypatch, None)

    async def body(pool: Any) -> None:
        rig = _Rig(tmp_path)
        await rig.start()
        try:
            message = await _published(rig, _lark("hello", GROUP_A, OTHER, group=True))
            reply = await rig.reply(message)
            envelope = _refusal_envelope(rig, message)
            assert "操作者档案" in reply and "My ID" in reply and "设置 → 渠道" in reply
            assert "遇到环境问题" not in reply
            assert envelope.payload["details"] == {"reason": RestrictionReason.OPERATOR_PROFILE.value}
        finally:
            await rig.close()

    run_db(body, monkeypatch, timeout=90)


@pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
def test_api_client_refusal_names_the_client_session_and_never_routing(monkeypatch: pytest.MonkeyPatch,
                                                                       tmp_path: Path) -> None:
    from looper.db import chat as db_chat

    monkeypatch.setattr(session_routing, "_routing_enabled", False)
    monkeypatch.setattr(session_routing, "_profile_isolation", False)
    _full_only_runtime(monkeypatch)

    async def body(pool: Any) -> None:
        rig = _Rig(tmp_path)
        await rig.start()
        try:
            thread, client_id = "synthetic-client-thread", "synthetic-client"
            await db_chat.claim_thread(thread, "manager", client_id=client_id, pool=pool)
            message = _client_message("hello", client_id, thread)
            await db_chat.save_message(session_id=thread, message_id=message.message_id, role="user",
                                       content=message.payload["text"], pool=pool)
            await rig.bus.publish(message)
            reply = await rig.reply(message)
            envelope = _refusal_envelope(rig, message)
            assert "路由" not in reply and "API 客户端" in reply
            assert envelope.payload["details"] == {"reason": RestrictionReason.API_CLIENT.value}
        finally:
            await rig.close()

    run_db(body, monkeypatch, timeout=90)
