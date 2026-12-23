"""Pure checks behind the operator group session: the one in-group operator check, the profile switch's effect on
routing, and the tools the operator group session never lists."""

from __future__ import annotations

import pytest

from looper.agents import chat_scopes, operator_profile, session_routing, session_visibility
from looper.agents.chat_scopes import PrincipalKind, ScopeAudience
from looper.agents.managers_api import DEFAULT_MANAGER_ID
from looper.agents.operator_identity import GroupSender, group_sender, is_operator_sender
from looper.agents.ops import attention_ack, leads, manager_vault, memory_propose, reminders, session_search, skill_proposals


@pytest.mark.parametrize("channel,sender,operator,person,expected", [
    ("lark", "ou_a", "ou_a", True, GroupSender.OPERATOR),
    ("telegram", "42", "42", True, GroupSender.OPERATOR),
    ("lark", "ou_b", "ou_a", True, GroupSender.OTHER),
    ("lark", "ou_a", None, True, GroupSender.OTHER),
    ("lark", None, "ou_a", True, GroupSender.OTHER),
    ("lark", "", "", True, GroupSender.OTHER),
    ("lark", "ou_a", "ou_a", False, GroupSender.OTHER),
    ("web", "ou_a", "ou_a", True, GroupSender.OTHER),
    (None, "ou_a", "ou_a", True, GroupSender.OTHER),
])
def test_group_sender(channel: str | None, sender: str | None, operator: str | None, person: bool,
                      expected: GroupSender) -> None:
    assert group_sender(channel=channel, sender=sender, operator_id=operator, person=person) is expected


def test_scoped_resolution_uses_the_same_comparison() -> None:
    config = chat_scopes.ScopeConfig(False, None, False, {})
    for sender, operator in (("ou_a", "ou_a"), ("ou_a", None), (None, "ou_a"), ("", ""), ("ou_b", "ou_a")):
        resolved = chat_scopes.resolve_scope(sender=sender, sender_kind=PrincipalKind.PERSON, operator_id=operator, config=config)
        assert (resolved.audience is ScopeAudience.OPERATOR) is is_operator_sender(sender, operator)


@pytest.fixture
def clean_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("_routing_enabled", "_profile_isolation", "_main_holds_profile"):
        monkeypatch.setattr(session_routing, name, False)


def test_the_profile_isolates_group_turns_and_leaves_routing_alone(clean_isolation: None) -> None:
    Reason = session_routing.IsolationReason
    assert session_routing.isolation_reason(DEFAULT_MANAGER_ID) is None
    assert session_routing.group_isolation(DEFAULT_MANAGER_ID) is session_routing.GroupIsolation.SHARED
    session_routing.set_profile_isolation(True)
    assert session_routing.isolation_reason(DEFAULT_MANAGER_ID) is Reason.PROFILE_ON
    assert session_routing.group_isolation(DEFAULT_MANAGER_ID) is session_routing.GroupIsolation.ISOLATED
    assert session_routing.operator_group_sessions(DEFAULT_MANAGER_ID)
    assert not session_routing.routes(DEFAULT_MANAGER_ID)  # the real routing decision does not move
    assert not session_routing.routing_enabled()
    assert session_routing.isolation_reason("some-scenario") is None
    assert not session_routing.operator_group_sessions("some-scenario")


def test_the_isolation_outlives_the_switch_while_main_holds_the_profile(clean_isolation: None) -> None:
    Reason = session_routing.IsolationReason
    session_routing.set_profile_isolation(True)
    session_routing.set_main_holds_profile(True)
    session_routing.set_profile_isolation(False)
    assert session_routing.isolation_reason(DEFAULT_MANAGER_ID) is Reason.MAIN_HOLDS_PROFILE
    assert session_routing.operator_group_sessions(DEFAULT_MANAGER_ID) and not session_routing.routes(DEFAULT_MANAGER_ID)
    session_routing.set_main_holds_profile(False)
    assert session_routing.isolation_reason(DEFAULT_MANAGER_ID) is None
    session_routing.set_routing_enabled(True)  # the routing switch outranks both reasons in the report
    session_routing.set_profile_isolation(True)
    assert session_routing.isolation_reason(DEFAULT_MANAGER_ID) is Reason.ROUTING


def test_the_held_flag_is_read_at_load(clean_isolation: None) -> None:
    assert session_routing.PROFILE_HELD_KEY not in (session_routing.PROFILE_KEY, session_routing.ROUTING_KEY)
    session_routing.apply_stored({session_routing.PROFILE_HELD_KEY: "true"})
    assert session_routing.main_holds_profile()
    session_routing.apply_stored({})  # a reload never lowers it: the flag may exist only in memory
    assert session_routing.main_holds_profile()
    session_routing.set_main_holds_profile(False)  # only /new lowers it
    session_routing.apply_stored({})
    assert not session_routing.main_holds_profile()


def test_the_stored_profile_switch_is_applied_at_load(monkeypatch: pytest.MonkeyPatch) -> None:
    assert session_routing.PROFILE_KEY == operator_profile.ENABLED_KEY
    monkeypatch.setattr(session_routing, "_profile_isolation", False)
    session_routing.apply_stored({session_routing.PROFILE_KEY: "true"})
    assert session_routing.profile_isolation()
    session_routing.apply_stored({})
    assert not session_routing.profile_isolation()
    session_routing.apply_stored({session_routing.PROFILE_KEY: "false"})
    assert not session_routing.profile_isolation()


def test_group_denies_tools_that_can_return_private_content() -> None:
    from looper.agents.ops import bot_memory_ops, intents_recognize, task_hold

    assert session_visibility.OPERATOR_GROUP_DENIED_TOOLS == frozenset({
        session_search.TOOL_NAME, leads.LEADS_TOOL, *manager_vault.TOOL_NAMES, memory_propose.TOOL_NAME,
        *bot_memory_ops.TOOL_NAMES,
        reminders.LIST, reminders.CANCEL, intents_recognize.TOOL_NAME, task_hold.TOOL.name,
        "looper_config_export", *attention_ack.TOOL_NAMES, skill_proposals.TOOL_NAME})
    key = f"group:channel-lark:oc_x~{'a' * 16}"
    assert session_visibility.denied_tools(session_routing.parse_key_text(key), manager_id=DEFAULT_MANAGER_ID) == session_visibility.OPERATOR_GROUP_DENIED_TOOLS
    for other in ("main", "group:channel-lark:oc_x", "client:api:c1", "dm:channel-lark:oc_x"):
        assert session_visibility.denied_tools(session_routing.parse_key_text(other), manager_id=DEFAULT_MANAGER_ID) == frozenset()
    assert session_visibility.denied_tools(session_routing.parse_key_text(key), manager_id="scenario") == frozenset()
    assert session_visibility.for_session(session_routing.parse_key_text(key), manager_id=DEFAULT_MANAGER_ID) is None
    assert session_visibility.for_session(session_routing.parse_key_text("group:channel-lark:oc_x"), manager_id=DEFAULT_MANAGER_ID) is not None


def test_the_operator_group_inputs_exclude_main_context() -> None:
    inputs = session_visibility.OPERATOR_GROUP_INPUTS.inputs
    for item in (session_visibility.Input.CHAT_HANDOFF, session_visibility.Input.PERSONA_NAME,
                 session_visibility.Input.READY_TASKS, session_visibility.Input.OPEN_GATES, session_visibility.Input.GOALS):
        assert item not in inputs
    assert session_visibility.Input.PROVENANCE in inputs and session_visibility.Input.QUOTES in inputs
