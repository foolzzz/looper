"""The default Manager with the operator profile on: no group turn runs in main.

The operator's own group turn runs in an operator group session of that chat (full capabilities, holds only that
chat, no profile and nothing of main); any other sender's runs in the routed group session. With the profile off,
turns run where they always did, and what the model receives is pinned to what ``origin/main`` gave for the same
turns (``fixtures/operator_group_default_off.json``).

Runs only when LOOPER_TEST_DATABASE_URL points at a disposable database. The runtime is a stand-in; the senders are
the Lark stand-in's (``OPEN_ID`` is the bot's operator, ``OTHER`` another sender).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from looper.agents import chat_settings, operator_identity, operator_profile, session_routing, session_visibility
from looper.agents.agent_settings import Access
from looper.agents.message import MessageEnvelope
from looper.agents.ops import service as service_module
from looper.agents.ops.service import ManagerOps, Platform
from looper.agents.runtimes import CLAUDE_CODE
from looper.agents.tiers.manager import ManagerAgent
from looper.db import manager_sessions, system_settings
from tests.db_support import DSN, run_db, until
from tests.lark_cli_stand_in import OPEN_ID, OTHER
from tests.test_manager_session_routing_db import GROUP_A, GROUP_B, LARK, _lark, _published, _Resident, _Rig, _web

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

FIXTURE = Path(__file__).parent / "fixtures" / "operator_group_default_off.json"
PROFILE_MARKER = "SYNTHETIC-PROFILE-MARKER-7c1f"
MAIN_MARKER = "SYNTHETIC-MAIN-HISTORY-MARKER-93ab"
HANDOFF_MARKER = "SYNTHETIC-MAIN-HANDOFF-MARKER-5d02"
DM_CHAT = "oc_synthetic_dm_operator"


def _person(message: MessageEnvelope, kind: str | None = "person") -> MessageEnvelope:
    context = {**message.payload["channel_context"]}
    if kind is not None:
        context["sender_kind"] = kind
    return replace(message, payload={**message.payload, "channel_context": context})


class _Captured:
    """What the model receives in each turn, read from ``_prepare_turn``'s result, per session key."""

    def __init__(self) -> None:
        self.turns: list[dict[str, Any]] = []
        self.residents: list[_Resident] = []
        self.on_turn: Any = None  # given to each session's stand-in made after it is set
        self.hold_next = False  # the next session's stand-in holds its turn until released


def _install(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, rig: _Rig, *, profile: bool, operator: str | None = OPEN_ID,
             stub_profile: bool = True) -> tuple[_Captured, ManagerOps]:
    captured = _Captured()

    async def operator_id(channel_id: str) -> str | None:
        return operator  # the Lark stand-in is the only bot channel; a turn may name it by its built-in id

    async def resident_text() -> str:
        return PROFILE_MARKER

    monkeypatch.setattr(operator_identity, "operator_sender_id", operator_id)
    monkeypatch.setattr(service_module, "operator_sender_id", operator_id)  # imported by name: the operator-turn check
    monkeypatch.setattr(session_routing, "_routing_enabled", False)
    monkeypatch.setattr(session_routing, "_profile_isolation", profile, raising=False)  # absent on origin/main
    monkeypatch.setattr(session_routing, "_main_holds_profile", False, raising=False)
    monkeypatch.setattr(session_routing, "_max_resident", 4)
    if stub_profile:
        monkeypatch.setattr(operator_profile, "resident_text", resident_text)
    monkeypatch.delenv("LOOPER_MCP_TRACE", raising=False)
    ops = ManagerOps(Platform(bus=None, task_router=None, manager=rig.manager), url="http://127.0.0.1:9", token="tok",
                     turn_file=tmp_path / ".local" / "manager-turn.json")
    ops._working_at = ops._clock()
    rig.manager.ops = ops

    def resident(label: str) -> _Resident:
        item = _Resident(f"sess-{len(captured.residents)}")
        item.on_turn = captured.on_turn
        item.hold, captured.hold_next = captured.hold_next, False
        captured.residents.append(item)
        return item

    monkeypatch.setattr(CLAUDE_CODE, "resident_session", resident)
    prepare = ManagerAgent._prepare_turn

    async def capture(self: Any, *args: Any, **kwargs: Any) -> Any:
        prepared = await prepare(self, *args, **kwargs)
        if prepared.signature is not None:
            session = self._session_now()
            captured.turns.append({
                "key": session.key, "scope": session.scope, "prepared": prepared,
                "tools": await ops.current_listing(prepared.turn, session_key=session.key)})
        return prepared

    monkeypatch.setattr(ManagerAgent, "_prepare_turn", capture)
    return captured, ops


async def _profile_on(pool: Any) -> None:
    await system_settings.put_settings({operator_profile.ENABLED_KEY: "true"})


def _everything(turn: dict[str, Any], resident: _Resident) -> str:
    """All the text the model gets in a turn: system prompt, the turn's message and the state block."""
    prepared = turn["prepared"]
    return "\n".join([prepared.system_prompt.text, prepared.turn_text, *(prepared.state or ())])


def _group(rig: _Rig, text: str, chat: str, sender: str, kind: str | None = "person") -> MessageEnvelope:
    return _person(_lark(text, chat, sender, group=True), kind)


def _run(test: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, profile: bool = True,
         operator: str | None = OPEN_ID, stub_profile: bool = True) -> None:
    async def body(pool: Any) -> None:
        rig = _Rig(tmp_path)
        captured, ops = _install(monkeypatch, tmp_path, rig, profile=profile, operator=operator,
                                 stub_profile=stub_profile)
        if profile:
            await _profile_on(pool)
        await rig.start()
        try:
            await test(rig, pool, captured, ops)
        finally:
            await rig.close()

    run_db(body, monkeypatch, timeout=120)


def test_member_still_gets_a_reply_in_a_default_chat_only_binding(monkeypatch, tmp_path):
    from looper.agents.channels import chat_routing
    from looper.agents.serve import seed_channel_configs

    async def test(rig, pool, captured, _ops):
        await seed_channel_configs(pool)
        chat = "oc_syntheticgroupa"
        await chat_routing.bind_chat(LARK.agent_id, chat, "manager", sender_policy="chat", pool=pool)
        message = _group(rig, "Hello from the group", chat, OTHER)
        message = replace(message, metadata={**message.metadata, "explicit_chat_binding": True})
        assert await rig.reply(await _published(rig, message)) == "sess-main 回复 1"
        assert len(captured.turns) == 1
        assert captured.turns[0]["tools"] == []

    _run(test, monkeypatch, tmp_path, profile=False)


def test_operator_group_turn_runs_in_its_own_session_without_profile_or_main(monkeypatch: pytest.MonkeyPatch,
                                                                              tmp_path: Path) -> None:
    async def test(rig: _Rig, pool: Any, captured: _Captured, ops: ManagerOps) -> None:
        # Main holds the profile, private history and a handoff, all with markers.
        rig.manager._sessions["main"].pending_handoff = HANDOFF_MARKER
        await rig.reply(await _published(rig, _web(f"私下告诉你：{MAIN_MARKER}")))
        main_turn = captured.turns[-1]
        assert PROFILE_MARKER in _everything(main_turn, rig.main)  # the positive control: main does carry it
        before = len(rig.main.turns)
        for chat in (GROUP_A, GROUP_B):  # a group seen for the first time needs no configuration
            await rig.reply(await _published(rig, _group(rig, "群里问一句", chat, OPEN_ID)))
        assert len(rig.main.turns) == before  # no group turn ran in main
        group_turns = captured.turns[1:]
        assert len(group_turns) == 2
        for turn, chat in zip(group_turns, (GROUP_A, GROUP_B)):
            assert turn["key"].startswith(f"group:{LARK.agent_id}:{chat}~")
            scope = turn["scope"]
            assert scope.resolved.audience.value == "operator" and scope.mode.value == "full"
            prepared = turn["prepared"]
            text = _everything(turn, rig.main)
            for secret in (PROFILE_MARKER, MAIN_MARKER, HANDOFF_MARKER, operator_profile.HEADING):
                assert secret not in text, secret
            assert session_visibility.OPERATOR_GROUP_CONTRACT in prepared.system_prompt.text
            names = {tool["name"] for tool in turn["tools"]}
            assert "looper_task_create" in names  # full capabilities
            assert not names & session_visibility.OPERATOR_GROUP_DENIED_TOOLS
        # What the resident process actually received on its first turn (the resume brief included), per session.
        for chat in (GROUP_A, GROUP_B):
            received = "\n".join(_operator_group(rig, chat).claude.turns)
            assert received.strip() and "群里问一句" in received  # positive control: the group's own turn arrived
            for secret in (PROFILE_MARKER, MAIN_MARKER, HANDOFF_MARKER, operator_profile.HEADING):
                assert secret not in received, (chat, secret)
        main_received = "\n".join(rig.main.turns)
        assert MAIN_MARKER in main_received or PROFILE_MARKER in main_received  # control: the check can see markers
        # Main's profile still reaches main in the operator's own direct chat.
        await rig.reply(await _published(rig, _person(_lark("私聊问一句", DM_CHAT, OPEN_ID, group=False))))
        assert captured.turns[-1]["key"] == "main" and PROFILE_MARKER in _everything(captured.turns[-1], rig.main)
        # The run record names the session, its scope and its input allowlist.
        rows = await manager_sessions.list("manager")
        assert {r["audience"] for r in rows} == {"operator"} and len(rows) == 2
        assert all(r["scope_fingerprint"] and r["context_policy_version"] == session_visibility.OPERATOR_GROUP_INPUTS.version
                   for r in rows)

    _run(test, monkeypatch, tmp_path)


def test_other_senders_group_turn_runs_in_the_routed_group_session(monkeypatch: pytest.MonkeyPatch,
                                                                    tmp_path: Path) -> None:
    async def test(rig: _Rig, pool: Any, captured: _Captured, ops: ManagerOps) -> None:
        await rig.reply(await _published(rig, _group(rig, "你好", GROUP_A, OTHER)))
        turn = captured.turns[-1]
        assert turn["key"] == f"group:{LARK.agent_id}:{GROUP_A}" and turn["scope"] is None
        assert not rig.main.turns
        text = _everything(turn, rig.main)
        assert PROFILE_MARKER not in text and session_visibility.OPERATOR_GROUP_CONTRACT not in text
        assert turn["prepared"].launch.access is Access.PLATFORM_TOOLS  # no shell
        assert turn["tools"] == []  # no tools while manager.session_tools.enabled is off
        assert session_visibility.for_session(session_routing.parse_key_text(turn["key"]), manager_id="manager") is session_visibility.NON_MAIN_ALLOWLIST

    _run(test, monkeypatch, tmp_path)


@pytest.mark.parametrize("sender,kind,operator", [
    ("ou_synthetic_unknown", "person", OPEN_ID),  # not the operator
    (OPEN_ID, None, OPEN_ID),  # the channel did not say a person wrote it
    (OPEN_ID, "bot", OPEN_ID),
    (OPEN_ID, "person", None),  # the bot names no operator
    ("", "person", None),
])
def test_unknown_or_missing_identity_is_not_the_operator(sender: str, kind: str | None, operator: str | None,
                                                         monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(rig: _Rig, pool: Any, captured: _Captured, ops: ManagerOps) -> None:
        await rig.reply(await _published(rig, _group(rig, "群里问一句", GROUP_A, sender, kind)))
        turn = captured.turns[-1]
        assert turn["key"] == f"group:{LARK.agent_id}:{GROUP_A}" and turn["scope"] is None and not rig.main.turns

    _run(test, monkeypatch, tmp_path, operator=operator)


def test_listed_and_callable_tools_return_nothing_of_main_or_the_profile(monkeypatch: pytest.MonkeyPatch,
                                                                         tmp_path: Path) -> None:
    async def test(rig: _Rig, pool: Any, captured: _Captured, ops: ManagerOps) -> None:
        # A stored search setting that would list the session search in main must not list it here.
        await system_settings.put_settings({"manager.session_search.enabled": "true"})
        rig.manager._sessions["main"].pending_handoff = HANDOFF_MARKER
        await rig.reply(await _published(rig, _web(f"私下告诉你：{MAIN_MARKER}")))
        results: list[str] = []

        async def calls(on_event: Any) -> None:
            key = rig.manager._session_now().key
            binding = rig.manager._running_token.binding
            for name in sorted(session_visibility.OPERATOR_GROUP_DENIED_TOOLS):
                answer = await ops.call(name, {}, binding=binding, session_key=key)
                assert answer["status"] == "error" and answer["error"]["code"] == "forbidden", (name, answer)
                results.append(json.dumps(answer))
            for name, arguments in (("looper_projects", {"action": "list"}), ("looper_tasks", {"action": "list"}),
                                    ("looper_overview", {}), ("looper_schedules", {"action": "list"})):
                results.append(json.dumps(await ops.call(name, arguments, binding=binding, session_key=key)))

        captured.on_turn = calls
        await rig.reply(await _published(rig, _group(rig, "群里问一句", GROUP_A, OPEN_ID)))
        turn = captured.turns[-1]
        names = {tool["name"] for tool in turn["tools"]}
        assert "looper_session_search" not in names and "looper_task_create" in names
        assert results
        for secret in (PROFILE_MARKER, MAIN_MARKER, HANDOFF_MARKER):
            assert not any(secret in item for item in results), secret

    _run(test, monkeypatch, tmp_path)


def test_a_group_completion_never_goes_to_main(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(rig: _Rig, pool: Any, captured: _Captured, ops: ManagerOps) -> None:
        origin = {"channel": "lark", "channel_id": LARK.agent_id, "chat": GROUP_A, "group": True, "sender": OPEN_ID}
        key = await rig.manager._router.completion_key(origin)
        assert key.text == f"group:{LARK.agent_id}:{GROUP_A}"  # the routed group session, not main, not the operator's

    _run(test, monkeypatch, tmp_path)


# --- the profile off: what the model receives is what origin/main gave ---

def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _normalized(text: str, root: Path) -> str:
    text = text.replace(str(root), "<root>").replace(sys.executable, "<python>")
    text = re.sub(r"/[0-9a-f]{64}\.(md|json)", r"/<sha>.\1", text)
    return re.sub(r"\d{4}-\d\d-\d\dT[\d:.]+(Z|[+-]\d\d:\d\d)?", "<time>", text)


def _snapshot(turn: dict[str, Any], resident: _Resident, root: Path) -> dict[str, Any]:
    prepared = turn["prepared"]
    command = [_normalized(part, root) for part in prepared.signature[0]]
    command[command.index("--settings") + 1] = "<settings>"
    return {"session": turn["key"], "command": _digest(command), "launch_args": _digest(
        [_normalized(str(arg), root) for arg in prepared.launch.args()]),
        "system_prompt": _digest(_normalized(prepared.system_prompt.text, root)),
        "injected_context": _digest(_normalized(prepared.turn_text, root)),
        "state": _digest([_normalized(line, root) for line in prepared.state or ()]),
        "tools": _digest([tool["name"] for tool in turn["tools"]]),
        "tool_schemas": _digest(turn["tools"])}


def test_profile_off_routing_prompts_context_and_tools_are_what_main_gave(monkeypatch: pytest.MonkeyPatch,
                                                                         tmp_path: Path) -> None:
    async def test(rig: _Rig, pool: Any, captured: _Captured, ops: ManagerOps) -> None:
        cases = {"operator_group": _group(rig, "群里问一句", GROUP_A, OPEN_ID),
                 "other_group": _group(rig, "群里再问一句", GROUP_B, OTHER),
                 "operator_dm": _person(_lark("私聊问一句", DM_CHAT, OPEN_ID, group=False))}
        actual = {}
        for name, message in cases.items():
            await rig.reply(await _published(rig, message))
            actual[name] = _snapshot(captured.turns[-1], rig.main, tmp_path)
        assert len(rig.main.turns) == 3 and list(rig.manager._sessions) == ["main"]
        assert PROFILE_MARKER not in "".join(rig.main.turns)  # the profile switch is off: nothing injected
        if os.environ.get("OPGROUP_WRITE_BASELINE") == "1":
            FIXTURE.write_text(json.dumps(actual, indent=1, sort_keys=True) + "\n")
        assert actual == json.loads(FIXTURE.read_text())

    _run(test, monkeypatch, tmp_path, profile=False)


# --- the profile switch also routes the default Manager by session: what that changes and what it does not ---

def _names(turn: dict[str, Any]) -> list[str]:
    return sorted(tool["name"] for tool in turn["tools"])


GROUP_C = "oc_synthetic_group_c"


async def _running(rig: _Rig, chat: str) -> Any:
    """The group's session once its held turn is running (the operator's carries a scope fingerprint)."""
    def running() -> bool:
        return any(s.key.startswith(f"group:{LARK.agent_id}:{chat}") and s.claude.running.is_set()
                   for s in rig.manager._sessions.values())

    await until(running, timeout=20)
    return next(s for s in rig.manager._sessions.values()
                if s.key.startswith(f"group:{LARK.agent_id}:{chat}") and s.claude.running.is_set())


def _operator_group(rig: _Rig, chat: str) -> Any:
    keys = [key for key in rig.manager._sessions if key.startswith(f"group:{LARK.agent_id}:{chat}~")]
    assert len(keys) == 1, keys
    return rig.manager._sessions[keys[0]]


def test_the_operators_direct_and_dashboard_turns_keep_every_tool_and_the_group_session_misses_only_the_denied(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(rig: _Rig, pool: Any, captured: _Captured, ops: ManagerOps) -> None:
        scope_tools = sorted((await ops.current_scope()).tools)
        assert len(scope_tools) > 10 and "looper_task_create" in scope_tools  # the positive control: a real tool set
        direct = _person(_lark("私聊问一句", DM_CHAT, OPEN_ID, group=False))
        on: dict[str, dict[str, Any]] = {}
        for name, message in (("direct", direct), ("dashboard", _web("面板里问一句"))):
            await rig.reply(await _published(rig, message))
            on[name] = captured.turns[-1]
            assert on[name]["key"] == "main" and on[name]["scope"] is None  # still main, with the profile
            assert PROFILE_MARKER in _everything(on[name], rig.main)
        await rig.reply(await _published(rig, _group(rig, "群里问一句", GROUP_A, OPEN_ID)))
        group = captured.turns[-1]
        denied = sorted(session_visibility.OPERATOR_GROUP_DENIED_TOOLS)
        assert _names(group) == [name for name in _names(on["direct"]) if name not in denied]
        assert _names(group) and "looper_task_create" in _names(group)  # not the empty list a global switch gave
        # The same turns with the profile off (switch and stored setting) list the same tools, schema for schema.
        monkeypatch.setattr(session_routing, "_profile_isolation", False)
        await system_settings.put_settings({operator_profile.ENABLED_KEY: "false"})
        for name, message in (("direct", _person(_lark("再问一句", DM_CHAT, OPEN_ID, group=False))),
                              ("dashboard", _web("面板里再问一句"))):
            await rig.reply(await _published(rig, message))
            off = captured.turns[-1]
            assert off["key"] == "main" and PROFILE_MARKER not in _everything(off, rig.main)
            assert off["tools"] == on[name]["tools"], name
            assert _names(off) == _names(on["direct"])
        # The denial is a real difference once the stored search setting is on (profile on again): main lists it, the
        # group session does not, and nothing else is missing.
        monkeypatch.setattr(session_routing, "_profile_isolation", True)
        await system_settings.put_settings({operator_profile.ENABLED_KEY: "true", "manager.session_search.enabled": "true"})
        await rig.reply(await _published(rig, _person(_lark("私聊三问", DM_CHAT, OPEN_ID, group=False))))
        direct_with_search = _names(captured.turns[-1])
        assert "looper_session_search" in direct_with_search
        await rig.reply(await _published(rig, _group(rig, "群里再问", GROUP_A, OPEN_ID)))
        assert _names(captured.turns[-1]) == [n for n in direct_with_search if n not in denied]

    _run(test, monkeypatch, tmp_path)


def test_other_senders_direct_chat_stays_in_main_while_only_the_profile_is_on(monkeypatch: pytest.MonkeyPatch,
                                                                           tmp_path: Path) -> None:
    """Other senders' direct chats get a session of their own only with the routing switch (as before the profile)."""
    async def test(rig: _Rig, pool: Any, captured: _Captured, ops: ManagerOps) -> None:
        assert not session_routing.routes("manager") and not session_routing.routing_enabled()
        await rig.reply(await _published(rig, _person(_lark("你好", "oc_synthetic_dm_other", OTHER, group=False))))
        turn = captured.turns[-1]
        assert turn["key"] == "main" and rig.main.turns and list(rig.manager._sessions) == ["main"]
        text = _everything(turn, rig.main)
        assert PROFILE_MARKER not in text and operator_profile.HEADING not in text  # main's persona scope omits it
        # Positive control: with the routing switch on the same message does get its own session.
        monkeypatch.setattr(session_routing, "_routing_enabled", True)
        await rig.reply(await _published(rig, _person(_lark("再问", "oc_synthetic_dm_other", OTHER, group=False))))
        assert captured.turns[-1]["key"] == f"dm:{LARK.agent_id}:oc_synthetic_dm_other"

    _run(test, monkeypatch, tmp_path)


def test_the_profile_does_not_turn_on_the_routing_only_behaviours(monkeypatch: pytest.MonkeyPatch,
                                                                  tmp_path: Path) -> None:
    """Call-binding enforcement and the cross-chat merge rule follow the routing switch alone."""
    from looper.agents import mid_turn_input

    async def test(rig: _Rig, pool: Any, captured: _Captured, ops: ManagerOps) -> None:
        assert session_routing.group_isolation("manager") is session_routing.GroupIsolation.ISOLATED
        assert not session_routing.routes("manager")
        assert ops.binding_report()["enforced"] is False
        import inspect

        source = inspect.getsource(mid_turn_input)
        assert "not session_routing.routes(self.agent.agent_id) and self._chat(envelope)" in source
        monkeypatch.setattr(session_routing, "_routing_enabled", True)  # positive control: the real switch moves them
        assert ops.binding_report()["enforced"] is True

    _run(test, monkeypatch, tmp_path)


def test_with_the_profile_on_the_session_search_is_neither_listed_nor_enabled(monkeypatch: pytest.MonkeyPatch,
                                                                              tmp_path: Path) -> None:
    from looper.agents.ops import session_search

    async def test(rig: _Rig, pool: Any, captured: _Captured, ops: ManagerOps) -> None:
        assert await session_search.stored() is False and await session_search.enabled() is False
        assert await system_settings.get_settings([session_search.SESSION_SEARCH_KEY]) == {}  # nothing wrote it
        for message in (_person(_lark("私聊问一句", DM_CHAT, OPEN_ID, group=False)), _web("面板里问一句"),
                        _group(rig, "群里问一句", GROUP_A, OPEN_ID), _group(rig, "群里再问一句", GROUP_B, OTHER)):
            await rig.reply(await _published(rig, message))
            assert session_search.TOOL_NAME not in _names(captured.turns[-1]), captured.turns[-1]["key"]
        # Positive control: the operator turning it on separately lists it in main's turns, and still not in the group's.
        await system_settings.put_settings({session_search.SESSION_SEARCH_KEY: "true"})
        await rig.reply(await _published(rig, _person(_lark("私聊再问", DM_CHAT, OPEN_ID, group=False))))
        assert session_search.TOOL_NAME in _names(captured.turns[-1])
        await rig.reply(await _published(rig, _group(rig, "群里又问", GROUP_A, OPEN_ID)))
        assert session_search.TOOL_NAME not in _names(captured.turns[-1])

    _run(test, monkeypatch, tmp_path)


def test_the_profile_note_reaches_the_operators_direct_turn_and_never_the_group_session(monkeypatch: pytest.MonkeyPatch,
                                                                                         tmp_path: Path) -> None:
    marker = "Zorblax-Synthetic-Note-Marker-4e7a"
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "profile.md").write_text(f"## Name\n{marker}\n", encoding="utf-8")

    async def test(rig: _Rig, pool: Any, captured: _Captured, ops: ManagerOps) -> None:
        await system_settings.put_settings({"knowledge_vault": json.dumps(
            {"path": str(vault.resolve()), "writable": [], "rules_file": None, "profile_source": "profile.md"})})
        assert marker in await operator_profile.resident_text()  # the real compiler reads the real note
        await rig.reply(await _published(rig, _person(_lark("私聊问一句", DM_CHAT, OPEN_ID, group=False))))
        direct = captured.turns[-1]
        assert direct["key"] == "main" and marker in _everything(direct, rig.main)  # the positive control
        for chat, sender in ((GROUP_A, OPEN_ID), (GROUP_B, OTHER)):
            await rig.reply(await _published(rig, _group(rig, "群里问一句", chat, sender)))
            text = _everything(captured.turns[-1], rig.main)
            assert marker not in text and operator_profile.HEADING not in text, (chat, sender)

    _run(test, monkeypatch, tmp_path, stub_profile=False)


# --- the resident limits once the profile routes the default Manager (live defaults: 2 per Manager, 6 machine-wide) ---

def test_the_resident_limit_evicts_an_idle_group_session_never_main_and_the_evicted_one_resumes(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(rig: _Rig, pool: Any, captured: _Captured, ops: ManagerOps) -> None:
        monkeypatch.setattr(session_routing, "_max_resident", session_routing.DEFAULT_MAX_RESIDENT)
        assert session_routing.DEFAULT_MAX_RESIDENT == 2 and session_routing.DEFAULT_MAX_RESIDENT_TOTAL == 6
        await rig.reply(await _published(rig, _person(_lark("私聊问一句", DM_CHAT, OPEN_ID, group=False))))
        await rig.reply(await _published(rig, _group(rig, "一", GROUP_A, OPEN_ID)))
        a = _operator_group(rig, GROUP_A)
        assert rig.main.started and a.claude.started
        saved = a.claude.session_id
        # A third session needs room: the idle operator group session goes; main stays resident.
        await rig.reply(await _published(rig, _group(rig, "二", GROUP_B, OTHER)))
        assert rig.main.started and not a.claude.started
        assert (await manager_sessions.get("manager", a.key))["session_id"] == saved  # the transcript is kept
        # Its next message resumes that same transcript instead of starting a new one.
        starts = len(a.claude.starts)
        await rig.reply(await _published(rig, _group(rig, "三", GROUP_A, OPEN_ID)))
        assert len(a.claude.starts) == starts + 1
        assert a.claude.starts[-1][a.claude.starts[-1].index("--resume") + 1] == saved
        assert a.claude.started and rig.main.started

    _run(test, monkeypatch, tmp_path)


def test_main_is_admitted_while_group_sessions_are_busy_and_a_busy_operator_group_session_is_refused_not_evicted(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(rig: _Rig, pool: Any, captured: _Captured, ops: ManagerOps) -> None:
        from looper.agents.tiers import manager_routing

        monkeypatch.setattr(session_routing, "_max_resident", session_routing.DEFAULT_MAX_RESIDENT)
        monkeypatch.setattr(manager_routing, "RESIDENT_WAIT_SECONDS", 1.0)
        # Two group sessions hold the whole cap and are mid-turn.
        captured.hold_next = True
        first = await _published(rig, _group(rig, "一", GROUP_A, OPEN_ID))
        a = await _running(rig, GROUP_A)
        captured.hold_next = True
        second = await _published(rig, _group(rig, "二", GROUP_B, OTHER))
        b = await _running(rig, GROUP_B)
        # Main is admitted over the cap at once; nothing was evicted or stopped for it.
        assert await rig.reply(await _published(rig, _person(_lark("私聊问一句", DM_CHAT, OPEN_ID, group=False)))) \
            == "sess-main 回复 1"
        assert a.claude.started and b.claude.started and a.claude.running.is_set() and b.claude.running.is_set()
        # A third group turn cannot be given room while both are busy: it is refused as busy, nobody is evicted.
        late = await _published(rig, _group(rig, "三", GROUP_C, OPEN_ID))
        assert await rig.reply(late, timeout=30) == manager_routing.BUSY_REPLY
        assert a.claude.started and b.claude.started and rig.main.started
        for held in (a, b):
            held.claude.release.set()
        await rig.reply(first)
        await rig.reply(second)

    _run(test, monkeypatch, tmp_path)


# --- turning the profile off must not put group turns back into a main session that holds it ---

def test_group_turns_stay_out_of_main_after_the_profile_goes_off_until_main_starts_a_new_session(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(rig: _Rig, pool: Any, captured: _Captured, ops: ManagerOps) -> None:
        await rig.reply(await _published(rig, _web(f"私下告诉你：{MAIN_MARKER}")))
        assert PROFILE_MARKER in _everything(captured.turns[-1], rig.main)  # the profile entered main's input
        assert session_routing.main_holds_profile()
        assert (await system_settings.get_settings([session_routing.PROFILE_HELD_KEY])) \
            == {session_routing.PROFILE_HELD_KEY: "true"}  # stored, so a restart keeps it
        await operator_profile.update_enabled(False)
        monkeypatch.setattr(rig.manager, "_profile_enabled", False)
        assert session_routing.isolation_reason("manager") is session_routing.IsolationReason.MAIN_HOLDS_PROFILE
        before = len(rig.main.turns)
        for chat, sender in ((GROUP_A, OPEN_ID), (GROUP_B, OTHER)):
            await rig.reply(await _published(rig, _group(rig, "群里问一句", chat, sender)))
            assert captured.turns[-1]["key"].startswith(f"group:{LARK.agent_id}:{chat}")
        assert len(rig.main.turns) == before  # profile off, and still no group turn in the session that holds it
        # The service restarts: the stored flag is applied again.
        monkeypatch.setattr(session_routing, "_main_holds_profile", False)
        await chat_settings.load()
        assert session_routing.main_holds_profile()
        # Main starts a new session: group turns rejoin main.
        await rig.reply(await _published(rig, _web("/new")))
        assert not session_routing.main_holds_profile()
        assert (await system_settings.get_settings([session_routing.PROFILE_HELD_KEY])) == {}
        assert session_routing.group_isolation("manager") is session_routing.GroupIsolation.SHARED
        before = len(rig.main.turns)
        await rig.reply(await _published(rig, _group(rig, "群里再问一句", GROUP_A, OPEN_ID)))
        assert len(rig.main.turns) == before + 1 and captured.turns[-1]["key"] == "main"
        assert PROFILE_MARKER not in _everything(captured.turns[-1], rig.main)

    _run(test, monkeypatch, tmp_path)


def test_a_new_main_session_with_the_profile_still_on_is_flagged_again(monkeypatch: pytest.MonkeyPatch,
                                                                       tmp_path: Path) -> None:
    async def test(rig: _Rig, pool: Any, captured: _Captured, ops: ManagerOps) -> None:
        await rig.reply(await _published(rig, _web("你好")))
        assert session_routing.main_holds_profile()
        await rig.reply(await _published(rig, _web("/new")))
        assert not session_routing.main_holds_profile()
        await rig.reply(await _published(rig, _web("新会话里问一句")))
        assert PROFILE_MARKER in _everything(captured.turns[-1], rig.main) and session_routing.main_holds_profile()

    _run(test, monkeypatch, tmp_path)


def test_the_profile_is_not_injected_when_the_flag_cannot_be_stored(monkeypatch: pytest.MonkeyPatch,
                                                                    tmp_path: Path) -> None:
    async def test(rig: _Rig, pool: Any, captured: _Captured, ops: ManagerOps) -> None:
        events: list[str] = []

        async def failing() -> None:
            events.append("flag")
            raise RuntimeError("database unavailable")

        monkeypatch.setattr(operator_profile, "mark_main_holds", failing)
        await rig.reply(await _published(rig, _web("你好")))
        assert events == ["flag"]  # the flag is tried first
        text = _everything(captured.turns[-1], rig.main)
        assert PROFILE_MARKER not in text and operator_profile.HEADING not in text
        assert not session_routing.main_holds_profile()

    _run(test, monkeypatch, tmp_path)


def test_the_flag_is_written_before_the_profile_is_injected(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(rig: _Rig, pool: Any, captured: _Captured, ops: ManagerOps) -> None:
        order: list[str] = []
        real = operator_profile.mark_main_holds

        async def marking() -> None:
            order.append("flag")
            await real()
            order.append("flag stored")

        async def resident_text() -> str:
            order.append("text")
            return PROFILE_MARKER

        monkeypatch.setattr(operator_profile, "mark_main_holds", marking)
        monkeypatch.setattr(operator_profile, "resident_text", resident_text)
        await rig.reply(await _published(rig, _web("你好")))
        assert order[:3] == ["text", "flag", "flag stored"] and PROFILE_MARKER in _everything(captured.turns[-1], rig.main)

    _run(test, monkeypatch, tmp_path)


def test_turning_the_profile_on_and_off_with_no_turn_between_keeps_group_turns_out_of_main(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The rule is "once the profile has been on": main need not have received the profile first."""
    async def test(rig: _Rig, pool: Any, captured: _Captured, ops: ManagerOps) -> None:
        await operator_profile.update_enabled(None)  # start from a clean state: off, no flag, nobody spoke to main
        await system_settings.put_settings({session_routing.PROFILE_HELD_KEY: None})
        session_routing.set_main_holds_profile(False)
        assert session_routing.group_isolation("manager") is session_routing.GroupIsolation.SHARED
        await operator_profile.update_enabled(True)
        await operator_profile.update_enabled(False)
        monkeypatch.setattr(rig.manager, "_profile_enabled", False)
        assert (await system_settings.get_settings([session_routing.PROFILE_HELD_KEY])) \
            == {session_routing.PROFILE_HELD_KEY: "true"}
        before = len(rig.main.turns)
        await rig.reply(await _published(rig, _group(rig, "群里问一句", GROUP_A, OPEN_ID)))
        assert captured.turns[-1]["key"].startswith(f"group:{LARK.agent_id}:{GROUP_A}")
        assert len(rig.main.turns) == before
        await rig.reply(await _published(rig, _web("/new")))  # main starts a new session: group turns rejoin it
        await rig.reply(await _published(rig, _group(rig, "群里再问一句", GROUP_A, OPEN_ID)))
        assert captured.turns[-1]["key"] == "main"

    _run(test, monkeypatch, tmp_path)


@pytest.mark.parametrize("flag_row", [False, True], ids=["upgraded-without-flag-row", "control-with-flag-row"])
def test_an_instance_upgraded_with_the_profile_on_keeps_group_turns_out_of_main_after_it_goes_off(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path, flag_row: bool) -> None:
    async def test(rig: _Rig, pool: Any, captured: _Captured, ops: ManagerOps) -> None:
        # main's saved session holds the profile (injected since before the flag existed); the switch is stored on
        await rig.reply(await _published(rig, _web(f"私下告诉你：{MAIN_MARKER}")))
        assert PROFILE_MARKER in _everything(captured.turns[-1], rig.main)
        await system_settings.put_settings({session_routing.PROFILE_HELD_KEY: "true" if flag_row else None})
        # the upgraded service starts and applies what is stored
        monkeypatch.setattr(session_routing, "_main_holds_profile", False)
        monkeypatch.setattr(session_routing, "_profile_isolation", False)
        await chat_settings.load()
        assert session_routing.profile_isolation() and session_routing.main_holds_profile()
        assert (await system_settings.get_settings([session_routing.PROFILE_HELD_KEY])) \
            == {session_routing.PROFILE_HELD_KEY: "true"}  # stored too, so the next restart keeps it
        await operator_profile.update_enabled(False)  # before main's next operator turn
        monkeypatch.setattr(rig.manager, "_profile_enabled", False)
        before = len(rig.main.turns)
        for chat, sender in ((GROUP_A, OPEN_ID), (GROUP_B, OTHER)):
            await rig.reply(await _published(rig, _group(rig, "群里问一句", chat, sender)))
            assert captured.turns[-1]["key"] != "main"
        assert len(rig.main.turns) == before

    _run(test, monkeypatch, tmp_path)


def test_a_failed_backfill_write_does_not_let_a_reload_send_group_turns_back_to_main(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(rig: _Rig, pool: Any, captured: _Captured, ops: ManagerOps) -> None:
        await rig.reply(await _published(rig, _web(f"私下告诉你：{MAIN_MARKER}")))
        await system_settings.put_settings({session_routing.PROFILE_HELD_KEY: None})  # upgraded: switch on, no row
        monkeypatch.setattr(session_routing, "_main_holds_profile", False)
        monkeypatch.setattr(session_routing, "_profile_isolation", False)
        real_put = system_settings.put_settings

        async def failing(values: Any) -> None:
            raise RuntimeError("database unavailable")

        monkeypatch.setattr(operator_profile.db_settings, "put_settings", failing)
        await chat_settings.load()  # the startup backfill's write fails: the flag exists only in memory
        monkeypatch.setattr(operator_profile.db_settings, "put_settings", real_put)
        assert session_routing.main_holds_profile()
        assert (await system_settings.get_settings([session_routing.PROFILE_HELD_KEY])) == {}
        await operator_profile.update_enabled(False)
        monkeypatch.setattr(rig.manager, "_profile_enabled", False)
        await system_settings.put_settings({session_routing.PROFILE_HELD_KEY: None})  # still no row
        await chat_settings.load()  # a settings save / import / restart-time reload with the switch off
        assert session_routing.main_holds_profile()
        before = len(rig.main.turns)
        await rig.reply(await _published(rig, _group(rig, "群里问一句", GROUP_A, OPEN_ID)))
        assert captured.turns[-1]["key"] != "main" and len(rig.main.turns) == before

    _run(test, monkeypatch, tmp_path)


def test_the_next_main_turn_stores_the_flag_a_failed_backfill_left_in_memory(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(rig: _Rig, pool: Any, captured: _Captured, ops: ManagerOps) -> None:
        await system_settings.put_settings({session_routing.PROFILE_HELD_KEY: None})
        session_routing.set_main_holds_profile(True)
        await rig.reply(await _published(rig, _web("你好")))
        assert (await system_settings.get_settings([session_routing.PROFILE_HELD_KEY])) \
            == {session_routing.PROFILE_HELD_KEY: "true"}
        await operator_profile.update_enabled(False)
        await chat_settings.load()
        assert session_routing.main_holds_profile()  # the row now carries it across a reload
        await rig.reply(await _published(rig, _web("/new")))
        assert not session_routing.main_holds_profile()
        assert (await system_settings.get_settings([session_routing.PROFILE_HELD_KEY])) == {}

    _run(test, monkeypatch, tmp_path)


def _memory_only_flag_after_a_failed_backfill(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Switch stored on, no flag row, and a startup backfill whose write failed: the flag exists only in memory."""
    async def prepare() -> None:
        await system_settings.put_settings({session_routing.PROFILE_HELD_KEY: None})
        monkeypatch.setattr(session_routing, "_main_holds_profile", False)
        monkeypatch.setattr(session_routing, "_profile_isolation", False)
        real_put = system_settings.put_settings

        async def failing(values: Any) -> None:
            raise RuntimeError("database unavailable")

        monkeypatch.setattr(operator_profile.db_settings, "put_settings", failing)
        await chat_settings.load()
        monkeypatch.setattr(operator_profile.db_settings, "put_settings", real_put)
        assert session_routing.main_holds_profile()
        assert (await system_settings.get_settings([session_routing.PROFILE_HELD_KEY])) == {}

    return prepare()


def test_switching_the_profile_off_stores_a_flag_that_only_lived_in_memory(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(rig: _Rig, pool: Any, captured: _Captured, ops: ManagerOps) -> None:
        await rig.reply(await _published(rig, _web(f"私下告诉你：{MAIN_MARKER}")))
        await _memory_only_flag_after_a_failed_backfill(monkeypatch)
        await operator_profile.update_enabled(False)
        monkeypatch.setattr(rig.manager, "_profile_enabled", False)
        assert (await system_settings.get_settings([session_routing.PROFILE_HELD_KEY])) \
            == {session_routing.PROFILE_HELD_KEY: "true"}
        # The service restarts: nothing is left in memory, the stored row is all there is.
        monkeypatch.setattr(session_routing, "_main_holds_profile", False)
        monkeypatch.setattr(session_routing, "_profile_isolation", False)
        await chat_settings.load()
        assert session_routing.main_holds_profile()
        before = len(rig.main.turns)
        await rig.reply(await _published(rig, _group(rig, "群里问一句", GROUP_A, OPEN_ID)))
        assert captured.turns[-1]["key"] != "main" and len(rig.main.turns) == before
        await rig.reply(await _published(rig, _web("/new")))  # /new still clears memory and row
        assert not session_routing.main_holds_profile()
        assert (await system_settings.get_settings([session_routing.PROFILE_HELD_KEY])) == {}
        await rig.reply(await _published(rig, _group(rig, "群里再问一句", GROUP_A, OPEN_ID)))
        assert captured.turns[-1]["key"] == "main"

    _run(test, monkeypatch, tmp_path)


def test_a_failed_write_refuses_the_switch_off_and_leaves_everything_as_it_was(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(rig: _Rig, pool: Any, captured: _Captured, ops: ManagerOps) -> None:
        await rig.reply(await _published(rig, _web(f"私下告诉你：{MAIN_MARKER}")))
        await _memory_only_flag_after_a_failed_backfill(monkeypatch)
        stored_before = await system_settings.get_settings([operator_profile.ENABLED_KEY])
        writes: list[dict[str, Any]] = []
        real_put = system_settings.put_settings

        async def failing(values: Any) -> None:
            writes.append(dict(values))
            raise RuntimeError("database unavailable")

        monkeypatch.setattr(operator_profile.db_settings, "put_settings", failing)
        with pytest.raises(operator_profile.ProfileError, match="could not be turned off"):
            await operator_profile.update_enabled(False)
        # one write carries the switch and the row together, so a failure leaves neither behind
        assert writes == [{operator_profile.ENABLED_KEY: "false", session_routing.PROFILE_HELD_KEY: "true"}]
        monkeypatch.setattr(operator_profile.db_settings, "put_settings", real_put)
        assert await system_settings.get_settings([operator_profile.ENABLED_KEY]) == stored_before
        assert (await system_settings.get_settings([session_routing.PROFILE_HELD_KEY])) == {}
        assert session_routing.main_holds_profile() and session_routing.profile_isolation()

    _run(test, monkeypatch, tmp_path)
