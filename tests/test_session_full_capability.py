"""The typed full-capability decision of a Manager session: one predicate on the session key's kind, for every kind.

The session boundary (``session_visibility.for_session``), the denied tools, the shell sandbox, the persona scope and the
restriction reason all follow it. An operator session (``SessionKind.OPERATOR``) is the operator's own conversation, so
it must be exactly as capable and as confined as ``main``; a text that merely looks like a key never is.
"""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace

import pytest

from looper.agents import chat_settings, manager_persona_context, manager_shell_sandbox, persona, session_routing
from looper.agents import session_visibility
from looper.agents.managers_api import DEFAULT_MANAGER_ID
from looper.agents.session_routing import (
    CLIENT_CHANNEL,
    MAIN_KEY,
    OPERATOR_CHANNEL,
    SessionKey,
    SessionKind,
    client_key,
    full_capability,
    own_session,
    parse_key_text,
)

THREAD = str(uuid.UUID("0b0c2f0e-5d0a-4c4e-9a53-1c9b0c1d2e3f"))
FINGERPRINT = "a" * 16
OPERATOR_KEY = SessionKey(SessionKind.OPERATOR, OPERATOR_CHANNEL, THREAD)
OPERATOR_GROUP_KEY = SessionKey(SessionKind.GROUP, "channel-lark", "oc_synthetic", scope_fingerprint=FINGERPRINT)
GROUP_KEY = SessionKey(SessionKind.GROUP, "channel-lark", "oc_synthetic")
DM_KEY = SessionKey(SessionKind.DM, "channel-lark", "oc_synthetic_dm")
CLIENT_KEY = client_key("synthetic-client")

# kind -> (key, full_capability, own_session, for_session is None, denied tools are the operator group's, sandbox applies)
ROWS = {
    "main": (MAIN_KEY, True, True, True, False, True),
    "operator": (OPERATOR_KEY, True, True, True, False, True),
    "operator_group": (OPERATOR_GROUP_KEY, True, False, True, True, False),
    "group": (GROUP_KEY, False, False, False, False, False),
    "dm": (DM_KEY, False, False, False, False, False),
    "client": (CLIENT_KEY, False, False, False, False, False),
}


@pytest.mark.parametrize("name", ROWS)
def test_each_kind_has_its_capability(name: str) -> None:
    key, full, own, unrestricted, denies, _ = ROWS[name]
    assert full_capability(key) is full
    assert own_session(key) is own
    policy = session_visibility.for_session(key, manager_id=DEFAULT_MANAGER_ID)
    assert (policy is None) is unrestricted
    assert (session_visibility.denied_tools(key, manager_id=DEFAULT_MANAGER_ID)
            == session_visibility.OPERATOR_GROUP_DENIED_TOOLS) is denies
    if key.kind is SessionKind.CLIENT:
        assert policy is session_visibility.CLIENT_ALLOWLIST
    elif not unrestricted:
        assert policy is session_visibility.NON_MAIN_ALLOWLIST
    # The text entry point (the tool server's) agrees with the typed one.
    assert session_visibility.for_session_text(key.text, manager_id=DEFAULT_MANAGER_ID) is policy
    # A scenario Manager's boundary is unchanged: its own sessions are never narrowed by the default Manager's rule.
    assert session_visibility.for_session(key, manager_id="scenario") is None


@pytest.mark.parametrize("name", ROWS)
def test_the_shell_sandbox_covers_exactly_the_operators_own_sessions(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    key, *_rest, sandboxed = ROWS[name]
    monkeypatch.setattr(chat_settings, "manager_shell_sandbox_enabled", lambda: True)
    assert manager_shell_sandbox.applies(DEFAULT_MANAGER_ID, key=key) is sandboxed
    assert not manager_shell_sandbox.applies("scenario", key=key)
    # A process started without a sandbox may not serve another turn of a session the switch covers (the OPERATOR row
    # is the one that must not escape it).
    launch = SimpleNamespace(shell_sandbox=None)
    manager = SimpleNamespace(agent_id=DEFAULT_MANAGER_ID)
    assert manager_shell_sandbox.stale_process(manager, launch, SimpleNamespace(route=key)) is sandboxed
    monkeypatch.setattr(chat_settings, "manager_shell_sandbox_enabled", lambda: False)
    assert not manager_shell_sandbox.applies(DEFAULT_MANAGER_ID, key=key)


def test_an_operator_session_is_inside_the_sandbox_exactly_like_main(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(chat_settings, "manager_shell_sandbox_enabled", lambda: True)
    assert manager_shell_sandbox.applies(DEFAULT_MANAGER_ID, key=OPERATOR_KEY)
    assert manager_shell_sandbox.applies(DEFAULT_MANAGER_ID, key=OPERATOR_KEY) \
        == manager_shell_sandbox.applies(DEFAULT_MANAGER_ID, key=MAIN_KEY)


@pytest.mark.parametrize("name", ROWS)
def test_the_persona_scope_follows_the_session(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    key, _full, own, *_ = ROWS[name]
    monkeypatch.setattr(persona, "_current", persona.Persona(name="Synthetic", tone="tone", notes="notes"))
    scope = asyncio.run(manager_persona_context.scope(DEFAULT_MANAGER_ID, key, None))
    assert scope is (manager_persona_context.Scope.FULL if own else manager_persona_context.Scope.NAME)


def test_the_restriction_reason_is_none_only_for_the_operators_own_sessions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_routing, "_routing_enabled", True)
    for name, (key, _full, own, *_rest) in ROWS.items():
        reason = session_routing.restricted_session_reason(DEFAULT_MANAGER_ID, key)
        assert (reason is None) is own, name


@pytest.mark.parametrize("name", ROWS)
def test_a_key_round_trips_through_its_text(name: str) -> None:
    key = ROWS[name][0]
    assert parse_key_text(key.text) == key


@pytest.mark.parametrize("text", [
    "", "Main", "main ", "main:x", "operator", "operator:web", f"operator:api:{THREAD}", "operator:web:not-a-uuid",
    f"operator:web:{THREAD.upper()}", f"operator:web:{THREAD}~{FINGERPRINT}", "client:web:x", "group:channel-lark",
    f"dm:channel-lark:oc~{FINGERPRINT}", "other:channel-lark:oc",
])
def test_text_that_is_not_exactly_a_key_is_refused_and_never_unrestricted(text: str) -> None:
    with pytest.raises(ValueError):
        parse_key_text(text)
    policy = session_visibility.for_session_text(text, manager_id=DEFAULT_MANAGER_ID)
    assert policy is session_visibility.NON_MAIN_ALLOWLIST  # fails closed, never full capability


@pytest.mark.parametrize("args", [
    (SessionKind.OPERATOR, "api", THREAD), (SessionKind.OPERATOR, OPERATOR_CHANNEL, "synthetic-thread"),
    (SessionKind.OPERATOR, OPERATOR_CHANNEL, THREAD.upper()), (SessionKind.OPERATOR, None, None),
    (SessionKind.OPERATOR, OPERATOR_CHANNEL, None), (SessionKind.OPERATOR, None, THREAD),
])
def test_an_operator_key_needs_the_web_channel_and_a_canonical_uuid(args: tuple) -> None:
    with pytest.raises(ValueError):
        SessionKey(*args)


def test_an_operator_key_carries_no_scope_fingerprint() -> None:
    with pytest.raises(ValueError):
        SessionKey(SessionKind.OPERATOR, OPERATOR_CHANNEL, THREAD, scope_fingerprint=FINGERPRINT)


def test_an_operator_key_is_never_a_client_or_routed_session() -> None:
    assert not session_routing.always_routed(OPERATOR_KEY)
    assert CLIENT_CHANNEL != OPERATOR_CHANNEL
    # Nothing in the routing of a message produces one yet.
    origin = {"channel": "web", "channel_id": None, "chat": THREAD}
    assert session_routing.session_key_for(origin, client_id=None, operator_id=None) == MAIN_KEY
