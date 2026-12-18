"""The typed full-capability decision of a Manager session: one predicate on the session key's kind, for every kind.

The session boundary (``session_visibility.for_session``), the denied tools, the shell sandbox, the persona scope and the
restriction reason all follow it. An operator session (``SessionKind.OPERATOR``) is the operator's own conversation, so
it must be exactly as capable and as confined as ``main``; a text that merely looks like a key never is.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from looper.agents import chat_settings, manager_persona_context, manager_shell_sandbox, persona, session_routing
from looper.agents import session_visibility
from looper.agents.managers_api import DEFAULT_MANAGER_ID
from looper.agents.ops.service import ManagerOps, Platform
from looper.agents.session_routing import (
    CLIENT_CHANNEL,
    MAIN_KEY,
    OPERATOR_CHANNEL,
    OPERATOR_THREAD,
    SessionKey,
    SessionKind,
    client_key,
    full_capability,
    new_operator_thread_id,
    operator_group,
    operator_key,
    parse_key_text,
    task_key,
)

THREAD = "op-0b0c2f0e5d0a4c4e9a531c9b0c1d2e3f"
TASK_ID = "task-synthetic-01"
FINGERPRINT = "a" * 16
OPERATOR_KEY = operator_key(THREAD)
TASK_KEY = task_key(TASK_ID)
OPERATOR_GROUP_KEY = SessionKey(SessionKind.GROUP, "channel-lark", "oc_synthetic", scope_fingerprint=FINGERPRINT)
GROUP_KEY = SessionKey(SessionKind.GROUP, "channel-lark", "oc_synthetic")
DM_KEY = SessionKey(SessionKind.DM, "channel-lark", "oc_synthetic_dm")
CLIENT_KEY = client_key("synthetic-client")

# kind -> (key, full_capability, operator_group, for_session is None, denied tools are the operator group's,
#          sandbox applies, persona scope is FULL when a persona is set)
ROWS = {
    "main": (MAIN_KEY, True, False, True, False, True, True),
    "operator": (OPERATOR_KEY, True, False, True, False, True, True),
    "task": (TASK_KEY, True, False, True, False, True, True),
    "operator_group": (OPERATOR_GROUP_KEY, False, True, True, True, False, False),
    "group": (GROUP_KEY, False, False, False, False, False, False),
    "dm": (DM_KEY, False, False, False, False, False, False),
    "client": (CLIENT_KEY, False, False, False, False, False, False),
}


@pytest.mark.parametrize("name", ROWS)
def test_each_kind_has_its_capability(name: str) -> None:
    key, full, group, unrestricted, denies, *_ = ROWS[name]
    assert full_capability(key) is full
    assert operator_group(key) is group
    policy = session_visibility.for_session(key, manager_id=DEFAULT_MANAGER_ID)
    assert (policy is None) is unrestricted
    assert (session_visibility.denied_tools(key, manager_id=DEFAULT_MANAGER_ID)
            == session_visibility.OPERATOR_GROUP_DENIED_TOOLS) is denies
    if key.kind is SessionKind.CLIENT:
        assert policy is session_visibility.CLIENT_ALLOWLIST
    elif not unrestricted:
        assert policy is session_visibility.NON_MAIN_ALLOWLIST
    # The tool server's text entry point agrees with the typed one (an operator key is bound, never parsed).
    ops = ManagerOps(Platform(bus=None, task_router=None), url="http://127.0.0.1:1")
    ops.bind_route(key)
    assert ops.route_of(key.text) == key
    # A scenario Manager's boundary is unchanged: its own sessions are never narrowed by the default Manager's rule,
    # except an API client's session, which has the client allowlist with every Manager.
    scenario = session_visibility.for_session(key, manager_id="scenario")
    assert scenario is (session_visibility.CLIENT_ALLOWLIST if key.kind is SessionKind.CLIENT else None)


@pytest.mark.parametrize("name", ROWS)
def test_the_shell_sandbox_covers_exactly_the_operators_own_sessions(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    key, *_rest = ROWS[name]
    sandboxed = _rest[-2]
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
    key, *_rest, full_persona = ROWS[name]
    monkeypatch.setattr(persona, "_current", persona.Persona(name="Synthetic", tone="tone", notes="notes"))
    scope = asyncio.run(manager_persona_context.scope(DEFAULT_MANAGER_ID, key, None))
    assert scope is (manager_persona_context.Scope.FULL if full_persona else manager_persona_context.Scope.NAME)


def test_the_restriction_reason_is_none_only_for_full_capability_sessions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_routing, "_routing_enabled", True)
    for name, (key, full, *_rest) in ROWS.items():
        reason = session_routing.restricted_session_reason(DEFAULT_MANAGER_ID, key)
        assert (reason is None) is full or name == "operator_group", name


@pytest.mark.parametrize("name", [n for n in ROWS if n not in ("operator", "task")])
def test_a_key_round_trips_through_its_text(name: str) -> None:
    key = ROWS[name][0]
    assert parse_key_text(key.text) == key


@pytest.mark.parametrize("text", [
    "", "Main", "main ", "main:x", "operator", "operator:web", f"operator:web:{THREAD}", f"operator:api:{THREAD}",
    "task", "task:web", f"task:web:{TASK_ID}", f"task:api:{TASK_ID}",
    "client:web:x", "group:channel-lark", f"dm:channel-lark:oc~{FINGERPRINT}", "other:channel-lark:oc",
])
def test_text_that_is_not_exactly_a_key_is_refused_and_never_unrestricted(text: str) -> None:
    with pytest.raises(ValueError):
        parse_key_text(text)
    # The tool server's lookup of unbound text fails closed: the non-main allowlist, never full capability.
    ops = ManagerOps(Platform(bus=None, task_router=None), url="http://127.0.0.1:1")
    policy = session_visibility.for_session(ops.route_of(text), manager_id=DEFAULT_MANAGER_ID)
    assert policy is session_visibility.NON_MAIN_ALLOWLIST


def test_an_unbound_operator_text_is_never_full_capability_and_a_bound_one_is() -> None:
    ops = ManagerOps(Platform(bus=None, task_router=None), url="http://127.0.0.1:1")
    assert not full_capability(ops.route_of(OPERATOR_KEY.text))
    ops.bind_route(OPERATOR_KEY)
    assert full_capability(ops.route_of(OPERATOR_KEY.text))
    ops.retire_session(OPERATOR_KEY.text)
    assert not full_capability(ops.route_of(OPERATOR_KEY.text))


@pytest.mark.parametrize("args", [
    (SessionKind.OPERATOR, "api", THREAD), (SessionKind.OPERATOR, OPERATOR_CHANNEL, "synthetic-thread"),
    (SessionKind.OPERATOR, OPERATOR_CHANNEL, "session-0b0c2f0e5d0a4c4e9a531c9b0c1d2e3f"),
    (SessionKind.OPERATOR, OPERATOR_CHANNEL, "cli-0b0c2f0e5d0a4c4e9a531c9b0c1d2e3f"),
    (SessionKind.OPERATOR, OPERATOR_CHANNEL, THREAD.upper()), (SessionKind.OPERATOR, OPERATOR_CHANNEL, THREAD + "0"),
    (SessionKind.OPERATOR, None, None), (SessionKind.OPERATOR, OPERATOR_CHANNEL, None), (SessionKind.OPERATOR, None, THREAD),
])
def test_an_operator_key_needs_the_web_channel_and_an_op_thread(args: tuple) -> None:
    with pytest.raises(ValueError):
        SessionKey(*args)


def test_an_operator_key_carries_no_scope_fingerprint() -> None:
    with pytest.raises(ValueError):
        SessionKey(SessionKind.OPERATOR, OPERATOR_CHANNEL, THREAD, scope_fingerprint=FINGERPRINT)


def test_a_new_thread_id_makes_a_valid_operator_key() -> None:
    thread = new_operator_thread_id()
    assert OPERATOR_THREAD.fullmatch(thread) and thread != new_operator_thread_id()
    assert operator_key(thread).text == f"operator:web:{thread}"


def test_an_operator_key_runs_apart_from_main_but_is_never_made_from_a_message() -> None:
    assert session_routing.always_routed(OPERATOR_KEY)
    assert CLIENT_CHANNEL != OPERATOR_CHANNEL
    # ``session_key_for`` never produces one: the router reads the registry for it.
    origin = {"channel": "web", "channel_id": None, "chat": THREAD}
    assert session_routing.session_key_for(origin, client_id=None, operator_id=None) == MAIN_KEY


def _before_the_typed_key(key: str, manager_id: str) -> object:
    """The decision of ``session_visibility.for_session`` / ``denied_tools`` before the typed key, rebuilt from the
    text rules it used then (main by text, operator group by regex, client by prefix); since, an API client's session
    has the client allowlist with a scenario Manager too."""
    import re

    group = key.startswith("group:") and re.search(r"~[0-9a-f]{16}$", key) is not None
    if key.startswith("client:"):
        policy = session_visibility.CLIENT_ALLOWLIST
    elif manager_id != DEFAULT_MANAGER_ID or key == "main" or group:
        policy = None
    else:
        policy = session_visibility.NON_MAIN_ALLOWLIST
    denied = session_visibility.OPERATOR_GROUP_DENIED_TOOLS if manager_id == DEFAULT_MANAGER_ID and group else frozenset()
    return policy, denied


@pytest.mark.parametrize("manager_id", [DEFAULT_MANAGER_ID, "scenario"])
@pytest.mark.parametrize("name", [n for n in ROWS if n not in ("operator", "task")])
def test_the_decision_for_every_existing_kind_is_what_it_was_before_the_typed_key(name: str, manager_id: str) -> None:
    key = ROWS[name][0]
    ops = ManagerOps(Platform(bus=None, task_router=None), url="http://127.0.0.1:1")
    ops.bind_route(key)
    for route in (key, ops.route_of(key.text)):
        assert (session_visibility.for_session(route, manager_id=manager_id),
                session_visibility.denied_tools(route, manager_id=manager_id)) == _before_the_typed_key(key.text, manager_id)


def _session(**fields: object):
    from looper.agents.runtimes import CLAUDE_CODE
    from looper.agents.tiers.manager_session import ManagerSession

    return ManagerSession(claude=CLAUDE_CODE.resident_session("synthetic"), claude_runtime=CLAUDE_CODE,
                          last_activity=0.0, **fields)


def test_a_session_has_no_default_route_and_its_key_must_be_its_routes_text() -> None:
    # Fails closed: a session built without a route, or with a key that is not its route's text, is refused at
    # construction instead of silently taking main's capability.
    with pytest.raises(TypeError):
        _session(key=GROUP_KEY.text)
    for key, route in ((GROUP_KEY.text, MAIN_KEY), ("main", GROUP_KEY), ("chat:abc", MAIN_KEY), ("main", "main")):
        with pytest.raises(ValueError, match="text of its route"):
            _session(key=key, route=route)
    for route in (MAIN_KEY, GROUP_KEY, DM_KEY, CLIENT_KEY, OPERATOR_KEY, OPERATOR_GROUP_KEY):
        assert _session(key=route.text, route=route).route is route


def test_changing_only_the_key_of_a_session_is_refused() -> None:
    import dataclasses

    with pytest.raises(ValueError, match="text of its route"):
        dataclasses.replace(_session(key="main", route=MAIN_KEY), key=GROUP_KEY.text)
