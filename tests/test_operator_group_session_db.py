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

from looper.agents import operator_identity, operator_profile, session_routing, session_visibility
from looper.agents.agent_settings import Access
from looper.agents.message import MessageEnvelope
from looper.agents.ops.service import ManagerOps, Platform
from looper.agents.runtimes import CLAUDE_CODE
from looper.agents.tiers.manager import ManagerAgent
from looper.db import manager_sessions, system_settings
from tests.db_support import DSN, run_db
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


def _install(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, rig: _Rig, *, profile: bool, operator: str | None = OPEN_ID
             ) -> tuple[_Captured, ManagerOps]:
    captured = _Captured()

    async def operator_id(channel_id: str) -> str | None:
        return operator if channel_id == LARK.agent_id else None

    async def resident_text() -> str:
        return PROFILE_MARKER

    monkeypatch.setattr(operator_identity, "operator_sender_id", operator_id)
    monkeypatch.setattr(session_routing, "_routing_enabled", False)
    monkeypatch.setattr(session_routing, "_profile_isolation", profile, raising=False)  # absent on origin/main
    monkeypatch.setattr(session_routing, "_max_resident", 4)
    monkeypatch.setattr(operator_profile, "resident_text", resident_text)
    monkeypatch.delenv("LOOPER_MCP_TRACE", raising=False)
    ops = ManagerOps(Platform(bus=None, task_router=None, manager=rig.manager), url="http://127.0.0.1:9", token="tok",
                     turn_file=tmp_path / ".local" / "manager-turn.json")
    ops._working_at = ops._clock()
    rig.manager.ops = ops

    def resident(label: str) -> _Resident:
        item = _Resident(f"sess-{len(captured.residents)}")
        item.on_turn = captured.on_turn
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
         operator: str | None = OPEN_ID) -> None:
    async def body(pool: Any) -> None:
        rig = _Rig(tmp_path)
        captured, ops = _install(monkeypatch, tmp_path, rig, profile=profile, operator=operator)
        if profile:
            await _profile_on(pool)
        await rig.start()
        try:
            await test(rig, pool, captured, ops)
        finally:
            await rig.close()

    run_db(body, monkeypatch, timeout=120)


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
        assert session_visibility.for_session(turn["key"], manager_id="manager") is session_visibility.NON_MAIN_ALLOWLIST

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
