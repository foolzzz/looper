"""Inherited (unpinned) ``manager.background`` and ``gate`` list entries and launch paths match #2176 (597fb9955).

With no per-use pin, both uses follow their parent role (Manager / Planner) live and run on the existing main
resident session. Enforced read-only applies only to standalone override candidates and saved pins, never to
an inherited CHECK-mode profile such as ``cursor-agent``.

Expected values below were captured from a run on PR #2176 (``597fb9955eb874a39e7c20b1fc892c4ad1ff1907``).
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents.agent_settings import AgentSettings, AgentType, Layer
from looper.agents.message import MANAGER_ADDRESS, MessageEnvelope, MessageType, channel_address, planner_address
from looper.agents.model_uses import REGISTRY, assemble_use, incompatibilities
from looper.agents.ops import TurnOrigin
from looper.agents.profile_registry import (
    Endpoint,
    ModelSpec,
    ProviderSpec,
    ResolvedAgentProfile,
    ResolvedModel,
    RuntimeSpec,
)
from looper.agents.runtimes import ADAPTERS, ApiProtocol, AuthKind, VendorType
from looper.agents.tiers import background_turn
from looper.agents.tiers.manager import ManagerAgent, ManagerConfig, Prepared
from looper.db import model_use_profiles
from tests.test_planner_agent import FINAL, WEB, WORK_OK, _project, always, drive, plan, reply

_BY_ID = {use.id: use for use in REGISTRY}

# Captured on PR #2176 (597fb9955eb874a39e7c20b1fc892c4ad1ff1907).
_EXPECTED_2176: dict[str, dict[str, dict[str, Any]]] = {
    "cursor-agent": {
        "manager.background": {
            "follows": "manager",
            "layer": "role",
            "override_profile_id": None,
            "problem": None,
            "profile": {
                "effort": None,
                "model": "cursor-model",
                "name": "cursor-agent/default",
                "profile_id": "prof-ca",
                "runtime": "cursor-agent",
            },
            "requires": ["RESIDENT_SESSION"],
        },
        "gate": {
            "follows": "planner",
            "layer": "role",
            "override_profile_id": None,
            "problem": None,
            "profile": {
                "effort": None,
                "model": "cursor-model",
                "name": "cursor-agent/default",
                "profile_id": "prof-ca",
                "runtime": "cursor-agent",
            },
            "requires": ["RESIDENT_SESSION"],
        },
    },
    "claude-code": {
        "manager.background": {
            "follows": "manager",
            "layer": "role",
            "override_profile_id": None,
            "problem": None,
            "profile": {
                "effort": None,
                "model": "claude-sonnet-5-5",
                "name": "claude-code/sonnet",
                "profile_id": "prof-cc",
                "runtime": "claude-code",
            },
            "requires": ["RESIDENT_SESSION"],
        },
        "gate": {
            "follows": "planner",
            "layer": "role",
            "override_profile_id": None,
            "problem": None,
            "profile": {
                "effort": None,
                "model": "claude-sonnet-5-5",
                "name": "claude-code/sonnet",
                "profile_id": "prof-cc",
                "runtime": "claude-code",
            },
            "requires": ["RESIDENT_SESSION"],
        },
    },
}

_GATE = {
    "id": "g1",
    "kind": "gate",
    "topic": "storage",
    "depends_on": [],
    "agenda": [{"question": "Which database?", "options": ["PostgreSQL", "SQLite"]}],
}
_SETTLED = [{"id": "q1", "question": "Which database?", "status": "resolved", "answer": "PostgreSQL"}]
_SUMMARY = {"decisions": ["PostgreSQL"], "assumptions": [], "open": []}


def _profile(runtime_type: str) -> ResolvedAgentProfile:
    adapter = ADAPTERS[runtime_type]
    if runtime_type == "cursor-agent":
        provider = ProviderSpec(
            "prov-ca", "Cursor Login", VendorType.CURSOR_LOGIN, AuthKind.OAUTH, oauth_runtime_type="cursor-agent",
        )
        model = ModelSpec("model-ca", provider.id, "cursor-model", ApiProtocol.OPENAI_RESPONSES)
        resolved = ResolvedModel(model, provider, Endpoint(provider.id, ApiProtocol.OPENAI_RESPONSES, ""))
        return ResolvedAgentProfile(
            "prof-ca", "cursor-agent/default",
            RuntimeSpec("rt-ca", "cursor-agent", "cursor-agent", capabilities=adapter.capabilities),
            model.id, resolved_model=resolved,
        )
    provider = ProviderSpec(
        "prov-cc", "Claude Subscription", VendorType.CLAUDE_SUBSCRIPTION, AuthKind.OAUTH,
        oauth_runtime_type="claude-code",
    )
    model = ModelSpec("model-cc", provider.id, "claude-sonnet-5-5", ApiProtocol.ANTHROPIC_MESSAGES)
    resolved = ResolvedModel(model, provider, Endpoint(provider.id, ApiProtocol.ANTHROPIC_MESSAGES, ""))
    return ResolvedAgentProfile(
        "prof-cc", "claude-code/sonnet",
        RuntimeSpec("rt-cc", "claude-code", "claude-code", capabilities=adapter.capabilities),
        model.id, resolved_model=resolved,
    )


@pytest.mark.parametrize("runtime_type", ["cursor-agent", "claude-code"])
def test_inherited_background_and_gate_list_entries_match_2176(runtime_type: str) -> None:
    """With no pin, inherited cursor-agent and claude-code list entries and reasons match #2176."""
    ca = _profile("cursor-agent")
    cc = _profile("claude-code")
    chosen = ca if runtime_type == "cursor-agent" else cc
    catalog = ((ca.id, ca.name, ca), (cc.id, cc.name, cc))
    settings = {
        AgentType.MANAGER: AgentSettings(profile=chosen, profile_source=Layer.ROLE),
        AgentType.PLANNER: AgentSettings(profile=chosen, profile_source=Layer.ROLE),
    }

    for use_id in ("manager.background", "gate"):
        use = _BY_ID[use_id]
        row = assemble_use(use, settings, catalog, ())
        expected = _EXPECTED_2176[runtime_type][use_id]
        assert {key: row[key] for key in expected} == expected
        assert incompatibilities(use, chosen) == ()


@pytest.mark.parametrize("runtime_type", ["cursor-agent", "claude-code"])
def test_inherited_background_launch_takes_resident_path_as_on_2176(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, runtime_type: str,
) -> None:
    """With no pin, manager.background runs on the main resident path for both cursor-agent and claude-code."""
    monkeypatch.setattr(model_use_profiles, "selected", AsyncMock(return_value=None))
    chosen = _profile(runtime_type)
    agent = ManagerAgent(config=ManagerConfig(work_dir=tmp_path), runtime_root=tmp_path)
    resident_calls: list[str] = []

    async def fake_settle(_token: Any) -> None:
        return None

    async def fake_prepare(_token: Any, _context: Any, *, ask: Any) -> Prepared:
        resident_calls.append(f"prepare:{chosen.runtime.type}:{ask.message}")
        return Prepared(action=None, run=SimpleNamespace(recorder=None))  # type: ignore[arg-type]

    async def fake_run_prepared(_token: Any, _prepared: Prepared) -> str:
        resident_calls.append(f"run:{chosen.runtime.type}")
        return "resident-ok"

    monkeypatch.setattr(agent, "_settle_native_inputs", fake_settle)
    monkeypatch.setattr(agent, "_prepare_turn", fake_prepare)
    monkeypatch.setattr(agent, "_run_prepared", fake_run_prepared)

    target = MessageEnvelope.create(
        source=channel_address("web"), target=MANAGER_ADDRESS,
        message_type=MessageType.COMPLETION_DUE,
        payload={"text": "", "channel_context": {"session_id": "chat-inherited"}},
        metadata={"origin_channel_id": "channel-web"},
    )
    state: dict[str, Any] = {}

    async def run() -> str:
        return await background_turn.turn(
            agent, origin_kind=TurnOrigin.IDLE_CHECK, message="idle prompt",
            metadata={}, target=target, state=state,
        )

    assert asyncio.run(run()) == "resident-ok"
    assert resident_calls == [f"prepare:{runtime_type}:idle prompt", f"run:{runtime_type}"]
    assert "side_run" not in state


@pytest.mark.parametrize("runtime_type", ["cursor-agent", "claude-code"])
def test_inherited_gate_launch_takes_resident_path_as_on_2176(
    planner_claude: Any, agent_db: Any, monkeypatch: pytest.MonkeyPatch, runtime_type: str,
) -> None:
    """With no pin, gate runs on the main resident Planner session for both cursor-agent and claude-code."""
    monkeypatch.setattr(model_use_profiles, "selected", AsyncMock(return_value=None))
    agent_db.get_task_project.return_value = {**_project(), "user_gates": "on"}
    claude = planner_claude(
        plan(_GATE),
        reply({"reply": "PostgreSQL chosen.", "gate": "close", "agenda": _SETTLED,
               "summary": _SUMMARY, "action": "none", "final": FINAL}),
    )

    def current_gate() -> dict[str, Any] | None:
        return next(iter(agent_db.store.gates.get("t1", {}).values()), None)

    async def scenario(h: Any) -> None:
        await h.start()
        await h.until(lambda: (current_gate() or {}).get("state") == "open")
        _gate, added = await agent_db.store.add_gate_message(
            "t1", "g1", {"kind": "message", "text": f"Use PostgreSQL ({runtime_type})", "via": "dashboard"},
        )
        assert added is not None
        await h.bus.publish(MessageEnvelope.create(
            source=WEB, target=planner_address("t1"),
            message_type=MessageType.GATE_MESSAGE, payload={"task_id": "t1", "gate": "g1"},
        ))
        await h.finished()

    h = drive(claude, always(WORK_OK), scenario)
    assert h.final().payload["status"] == "completed"  # type: ignore[union-attr]
    turns = [t["text"] for t in claude.turns()]
    assert len(turns) == 2
    assert turns[1].startswith("[GATE]")
    assert (current_gate() or {}).get("state") == "passed"
