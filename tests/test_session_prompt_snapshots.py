"""Byte snapshots of what a routed Manager session is told and may call, captured before the typed session key.

``tests/test_session_full_capability.py`` pins the decision layer; this pins its outputs: the composed system prompt and
the tool listing of a group and a direct-chat session, with chat tools off and on (main and API client sessions need the
database for a prompt or a listing; their bytes are pinned by the baseline, golden and listing tests). The digests
were taken from the code before capability was read from the session's typed route, so any change in them is a change in
what a session is told or can call.
"""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path

import pytest

from looper.agents import session_routing, session_tools_settings
from looper.agents.agent_settings import AgentSettings
from looper.agents.ops.service import ManagerOps, Platform
from looper.agents.profile_registry import builtin_resolved_profile
from looper.agents.session_routing import SessionKey, SessionKind
from looper.agents.tiers.manager import ManagerAgent, ManagerConfig

KEYS = {
    "group": SessionKey(SessionKind.GROUP, "channel-lark", "oc_synthetic_snapshot"),
    "dm": SessionKey(SessionKind.DM, "channel-lark", "oc_synthetic_snapshot_dm"),
}

# (kind, chat tools on) -> (sha256 of the composed prompt text, the sorted tool names offered to the session)
_CHAT_TOOLS = ("looper_chat_task_control", "looper_chat_task_create", "looper_chat_task_instruct", "looper_chat_tasks")
_OFF = ("327a307ad4ed4bdcce51ba6804e315c6ad927a891e82e7e70f936b93c7e1eb8b", ())
_ON = ("a916ad4a829637d5c8b8b3f9e0485fd44c156f65d015e99e749d57e7a9bf97de", _CHAT_TOOLS)
EXPECTED: dict[tuple[str, bool], tuple[str, tuple[str, ...]]] = {
    ("group", False): _OFF, ("dm", False): _OFF, ("group", True): _ON, ("dm", True): _ON,
}


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _observe(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str, tools_on: bool) -> tuple[str, tuple[str, ...]]:
    monkeypatch.setattr(session_routing, "_routing_enabled", True)
    monkeypatch.setattr(session_tools_settings, "_enabled", tools_on)
    manager = ManagerAgent(config=ManagerConfig(work_dir=tmp_path), runtime_root=tmp_path)
    key = KEYS[name]
    session = manager._router.session(key)
    manager._current.set(session)
    manager._stable_context = False
    ops = ManagerOps(Platform(bus=None, task_router=None), url="http://127.0.0.1:9", token="synthetic-token")
    text = manager._composed_prompt(AgentSettings(profile=builtin_resolved_profile())).text.replace(str(tmp_path), "<tmp>")
    names = tuple(sorted(tool["name"] for tool in asyncio.run(ops.current_listing(session_key=session.key))))
    return _digest(text), names


@pytest.mark.parametrize("tools_on", [False, True])
@pytest.mark.parametrize("name", sorted(KEYS))
def test_a_sessions_prompt_and_tool_listing_are_byte_identical_to_before(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str, tools_on: bool) -> None:
    actual = _observe(monkeypatch, tmp_path, name, tools_on)
    assert actual == EXPECTED.get((name, tools_on), ("<unrecorded>", ())), f"SNAPSHOT {name} {tools_on}: {actual!r}"
