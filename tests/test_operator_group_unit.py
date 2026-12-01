"""Pure checks behind the operator group session: the one in-group operator check, the profile switch's effect on
routing, and the tools the operator group session never lists."""

from __future__ import annotations

import pytest

from looper.agents import chat_scopes, operator_profile, session_routing, session_visibility
from looper.agents.chat_scopes import PrincipalKind, ScopeAudience
from looper.agents.managers_api import DEFAULT_MANAGER_ID
from looper.agents.operator_identity import GroupSender, group_sender, is_operator_sender
from looper.agents.ops import leads, manager_vault, memory_propose, reminders, session_search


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
        resolved = chat_scopes.resolve(sender=sender, sender_kind=PrincipalKind.PERSON, operator_id=operator, config=config)
        assert (resolved.audience is ScopeAudience.OPERATOR) is is_operator_sender(sender, operator)


def test_the_profile_switch_makes_the_default_manager_route_and_nothing_else(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_routing, "_routing_enabled", False)
    monkeypatch.setattr(session_routing, "_profile_isolation", False)
    assert not session_routing.routes(DEFAULT_MANAGER_ID) and not session_routing.operator_group_sessions(DEFAULT_MANAGER_ID)
    session_routing.set_profile_isolation(True)
    assert session_routing.routes(DEFAULT_MANAGER_ID) and session_routing.operator_group_sessions(DEFAULT_MANAGER_ID)
    assert not session_routing.routing_enabled()  # the routing switch itself is unchanged
    assert not session_routing.routes("some-scenario") and not session_routing.operator_group_sessions("some-scenario")


def test_the_stored_profile_switch_is_applied_at_load(monkeypatch: pytest.MonkeyPatch) -> None:
    assert session_routing.PROFILE_KEY == operator_profile.ENABLED_KEY
    monkeypatch.setattr(session_routing, "_profile_isolation", False)
    session_routing.apply_stored({session_routing.PROFILE_KEY: "true"})
    assert session_routing.profile_isolation()
    session_routing.apply_stored({})
    assert not session_routing.profile_isolation()
    session_routing.apply_stored({session_routing.PROFILE_KEY: "false"})
    assert not session_routing.profile_isolation()


def test_denied_tools_are_the_stored_content_readers() -> None:
    assert session_visibility.OPERATOR_GROUP_DENIED_TOOLS == frozenset({
        session_search.TOOL_NAME, leads.LEADS_TOOL, *manager_vault.TOOL_NAMES, memory_propose.TOOL_NAME,
        reminders.LIST})
    key = f"group:channel-lark:oc_x~{'a' * 16}"
    assert session_visibility.denied_tools(key, manager_id=DEFAULT_MANAGER_ID) == session_visibility.OPERATOR_GROUP_DENIED_TOOLS
    for other in ("main", "group:channel-lark:oc_x", "client:api:c1", "dm:channel-lark:oc_x"):
        assert session_visibility.denied_tools(other, manager_id=DEFAULT_MANAGER_ID) == frozenset()
    assert session_visibility.denied_tools(key, manager_id="scenario") == frozenset()
    assert session_visibility.for_session(key, manager_id=DEFAULT_MANAGER_ID) is None
    assert session_visibility.for_session("group:channel-lark:oc_x", manager_id=DEFAULT_MANAGER_ID) is not None


def test_the_operator_group_inputs_exclude_main_context() -> None:
    inputs = session_visibility.OPERATOR_GROUP_INPUTS.inputs
    for item in (session_visibility.Input.CHAT_HANDOFF, session_visibility.Input.PERSONA_NAME,
                 session_visibility.Input.READY_TASKS, session_visibility.Input.OPEN_GATES, session_visibility.Input.GOALS):
        assert item not in inputs
    assert session_visibility.Input.PROVENANCE in inputs and session_visibility.Input.QUOTES in inputs
