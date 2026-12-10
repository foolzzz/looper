"""Inherited (unpinned) ``manager.background`` and ``gate`` list entries and launch paths match #2176 (597fb9955).

With no per-use pin, both uses follow their parent role (Manager / Planner) live and run on the existing main
resident session. Enforced read-only applies only to standalone override candidates and saved pins, never to
an inherited CHECK-mode profile such as ``cursor-agent``.

Expected values below were captured from runs on PR #2176 (``597fb9955eb874a39e7c20b1fc892c4ad1ff1907``).
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import agent_settings as agent_settings_mod, proc_tree
from looper.agents.agent_settings import AgentSettings, AgentType, Layer
from looper.agents.message import MANAGER_ADDRESS, MessageEnvelope, MessageType, channel_address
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
from looper.agents.runtimes import ADAPTERS, ApiProtocol, AuthKind, VendorType, cursor_agent
from looper.agents.tiers import background_turn
from looper.agents.tiers.manager import ManagerAgent, ManagerConfig
from looper.agents.tiers.planner import PlannerAgent, PlanStep, TaskPlan
from looper.agents.user_gates import AgendaItem, AgendaStatus, Gate, GateState
from looper.db import model_use_profiles, profile_registry as db_profile_registry
from tests.test_planner_agent import FINAL

_BY_ID = {use.id: use for use in REGISTRY}

# Captured on PR #2176 (597fb9955eb874a39e7c20b1fc892c4ad1ff1907).
_EXPECTED_2176_LIST: dict[str, dict[str, dict[str, Any]]] = {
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

# Captured at the proc_tree.spawn process boundary (updated for cursor-agent's ACP-first resident transport).
_EXPECTED_2176_LAUNCH: dict[str, dict[str, dict[str, Any]]] = {
    "cursor-agent": {
        "manager.background": {
            "adapter_type": "cursor-agent",
            "launch_profile_id": "prof-ca",
            "launch_profile_name": "cursor-agent/default",
            "launch_model": "cursor-model",
            "resident_class": "FallbackAcpResidentSession",
            "resident_label": "manager",
            "side_run_in_state": False,
            "argv": {
                "env_prefix": True,
                "env_vars": ["CURSOR_CONFIG_DIR", "CURSOR_DATA_DIR", "TMPDIR"],
                "executable": "cursor-agent",
                "model": "cursor-model",
                "flags": [
                    "acp",
                    "--workspace",
                    "<cwd>",
                    "--trust",
                    "--sandbox",
                    "disabled",
                    "--disable-auto-update",
                    "--model",
                    "--plugin-dir",
                ],
            },
        },
        "gate": {
            "adapter_type": "cursor-agent",
            "launch_profile_id": "prof-ca",
            "launch_profile_name": "cursor-agent/default",
            "launch_model": "cursor-model",
            "resident_class": "FallbackAcpResidentSession",
            "resident_label": "planner-t-gate-cursor-agent",
            "gate_state": "passed",
            "argv": {
                "env_prefix": True,
                "env_vars": ["CURSOR_CONFIG_DIR", "CURSOR_DATA_DIR", "TMPDIR"],
                "executable": "cursor-agent",
                "model": "cursor-model",
                "flags": [
                    "acp",
                    "--workspace",
                    "<cwd>",
                    "--trust",
                    "--sandbox",
                    "disabled",
                    "--disable-auto-update",
                    "--model",
                    "--plugin-dir",
                ],
            },
        },
    },
    "claude-code": {
        "manager.background": {
            "adapter_type": "claude-code",
            "launch_profile_id": "prof-cc",
            "launch_profile_name": "claude-code/sonnet",
            "launch_model": "claude-sonnet-5-5",
            "resident_class": "ResidentClaude",
            "resident_label": "manager",
            "side_run_in_state": False,
            "argv": {
                "env_prefix": False,
                "env_vars": [],
                "executable": "claude",
                "model": "claude-sonnet-5-5",
                "flags": [
                    "--print",
                    "--verbose",
                    "--output-format",
                    "stream-json",
                    "--input-format",
                    "stream-json",
                    "--include-partial-messages",
                    "--replay-user-messages",
                    "--setting-sources",
                    "project",
                    "--strict-mcp-config",
                    "--settings",
                    "--system-prompt-file",
                    "--system-prompt-snapshot",
                    "off",
                    "--dangerously-skip-permissions",
                    "--disallowedTools",
                    "ListAgents,SendMessage",
                    "--model",
                ],
            },
        },
        "gate": {
            "adapter_type": "claude-code",
            "launch_profile_id": "prof-cc",
            "launch_profile_name": "claude-code/sonnet",
            "launch_model": "claude-sonnet-5-5",
            "resident_class": "ResidentClaude",
            "resident_label": "planner-t-gate-claude-code",
            "gate_state": "passed",
            "argv": {
                "env_prefix": False,
                "env_vars": [],
                "executable": "claude",
                "model": "claude-sonnet-5-5",
                "flags": [
                    "--print",
                    "--verbose",
                    "--output-format",
                    "stream-json",
                    "--input-format",
                    "stream-json",
                    "--include-partial-messages",
                    "--replay-user-messages",
                    "--setting-sources",
                    "project",
                    "--strict-mcp-config",
                    "--settings",
                    "--system-prompt-file",
                    "--system-prompt-snapshot",
                    "off",
                    "--permission-mode",
                    "manual",
                    "--permission-prompts",
                    "none",
                    "--disallowedTools",
                    "Bash,Edit,Write,NotebookEdit,EnterWorktree",
                    "--allowedTools",
                    "Read(/<cwd>/**),Glob(/<cwd>/**),Grep(/<cwd>/**),Skill,WebFetch,WebSearch",
                    "--disallowedTools",
                    "ListAgents,SendMessage",
                    "--model",
                ],
            },
        },
    },
}

_GATE_REPLY_JSON = "```json\n" + json.dumps({
    "reply": "PostgreSQL chosen.",
    "gate": "close",
    "agenda": [{"id": "q1", "question": "Which database?", "status": "resolved", "answer": "PostgreSQL"}],
    "summary": {"decisions": ["PostgreSQL"], "assumptions": [], "open": []},
    "action": "none",
    "final": FINAL,
}) + "\n```"


class _BoundaryStdin:
    def __init__(self, on_write: Any, on_close: Any) -> None:
        self._on_write = on_write
        self._on_close = on_close
        self._closed = False
        self._buf = bytearray()

    def is_closing(self) -> bool:
        return self._closed

    def write(self, data: bytes) -> None:
        self._buf.extend(data)
        self._on_write(bytes(self._buf))

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self._closed = True
        self._on_close(bytes(self._buf))


class _BoundaryProcess:
    """Process-boundary stub speaking Claude Code stream-json or Cursor Agent ACP/stream-json by spawned argv."""

    def __init__(self, argv: tuple[str, ...], reply_text: str, pid: int) -> None:
        self.argv = list(argv)
        self.pid = pid
        self.returncode: int | None = None
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self._reply_text = reply_text
        self._replied = False
        self._offset = 0
        self._is_cursor = bool(argv and argv[0] == "env" and any(a.startswith("CURSOR_CONFIG_DIR=") for a in argv))
        self._is_cursor_acp = self._is_cursor and "acp" in argv
        self.stdin = _BoundaryStdin(self._handle_write, self._handle_close)

    def _emit(self, event: dict[str, Any]) -> None:
        self.stdout.feed_data((json.dumps(event) + "\n").encode("utf-8"))

    def _handle_acp(self, data: bytes) -> None:
        chunk = data[self._offset:]
        if b"\n" not in chunk:
            return
        head, _, _ = chunk.rpartition(b"\n")
        self._offset += len(head) + 1
        for raw in head.splitlines():
            if not raw.strip():
                continue
            msg = json.loads(raw.decode("utf-8"))
            method = msg.get("method")
            mid = msg.get("id")
            if method == "initialize":
                self._emit({
                    "jsonrpc": "2.0",
                    "id": mid,
                    "result": {
                        "protocolVersion": 1,
                        "agentCapabilities": {"loadSession": True, "sessionCapabilities": {"load": {}}},
                    },
                })
            elif method == "session/new":
                self._emit({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "sess-ca-1"}})
            elif method == "session/load":
                sid = (msg.get("params") or {}).get("sessionId") or "sess-ca-1"
                self._emit({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": sid}})
            elif method == "session/prompt":
                sid = (msg.get("params") or {}).get("sessionId") or "sess-ca-1"
                self._emit({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": self._reply_text},
                        },
                    },
                })
                self._emit({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})

    def _handle_write(self, data: bytes) -> None:
        if self._is_cursor_acp:
            self._handle_acp(data)
            return
        if self._is_cursor or b"\n" not in data or self._replied:
            return
        self._replied = True
        msg = json.loads(data.splitlines()[0].decode("utf-8"))
        mid = msg.get("uuid") or "mid-1"
        content = (msg.get("message") or {}).get("content", "")
        self._emit({"type": "command_lifecycle", "command_uuid": mid, "state": "queued", "session_id": "sess-cc-1"})
        self._emit({"type": "command_lifecycle", "command_uuid": mid, "state": "started", "session_id": "sess-cc-1"})
        self._emit({"type": "system", "subtype": "init", "session_id": "sess-cc-1", "model": "claude-sonnet-5-5"})
        self._emit({
            "type": "user", "message": {"role": "user", "content": content},
            "session_id": "sess-cc-1", "parent_tool_use_id": None, "uuid": mid, "isReplay": True,
        })
        self._emit({
            "type": "assistant", "message": {"content": [{"type": "text", "text": self._reply_text}]},
            "parent_tool_use_id": None,
        })
        self._emit({
            "type": "result", "subtype": "success", "is_error": False, "result": self._reply_text,
            "total_cost_usd": 0.01, "session_id": "sess-cc-1",
            "user_message_uuid": mid, "user_message_uuids": [mid],
        })
        self._emit({"type": "command_lifecycle", "command_uuid": mid, "state": "completed", "session_id": "sess-cc-1"})

    def _handle_close(self, _data: bytes) -> None:
        if self._is_cursor and not self._replied:
            self._replied = True
            self._emit({"type": "system", "subtype": "init", "session_id": "sess-ca-1", "model": "cursor-model"})
            self._emit({"type": "assistant", "message": {"content": [{"type": "text", "text": self._reply_text}]}})
            self._emit({
                "type": "result", "subtype": "success", "is_error": False,
                "session_id": "sess-ca-1", "result": self._reply_text,
            })
        self.stdout.feed_eof()
        self.stderr.feed_eof()
        self.returncode = 0

    def send_signal(self, _sig: int) -> None:
        self.kill()

    def terminate(self) -> None:
        self.kill()

    def kill(self) -> None:
        if self.returncode is None:
            self.returncode = 0
            self.stdout.feed_eof()
            self.stderr.feed_eof()

    async def wait(self) -> int:
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


class _BoundaryTurnTree:
    def __init__(self, process: _BoundaryProcess) -> None:
        self._process = process

    def start_ticker(self) -> None:
        return None

    def wake(self) -> None:
        return None

    async def stop_ticker(self) -> None:
        return None

    async def refresh(self) -> None:
        return None

    async def checkpoint(self) -> set[int]:
        return set()

    async def end(self) -> None:
        self._process.kill()

    async def end_since(self, _boundary: Any) -> bool:
        return True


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
            RuntimeSpec("rt-ca", "cursor-agent", "cursor-agent", "cursor-agent", capabilities=adapter.capabilities),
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
        RuntimeSpec("rt-cc", "claude-code", "claude-code", "claude", capabilities=adapter.capabilities),
        model.id, resolved_model=resolved,
    )


def _profile_row(profile: ResolvedAgentProfile) -> dict[str, Any]:
    model = profile.resolved_model.model
    provider = profile.resolved_model.provider
    endpoint = profile.resolved_model.endpoint
    return {
        "id": profile.id,
        "name": profile.name,
        "runtime_id": profile.runtime.id,
        "runtime_name": profile.runtime.name,
        "runtime_type": profile.runtime.type,
        "runtime_executable": profile.runtime.executable,
        "runtime_capabilities": sorted(c.value for c in profile.runtime.capabilities),
        "runtime_launcher": profile.runtime.launcher.value,
        "runtime_version": profile.runtime.version,
        "model_id": profile.model_id,
        "effort": profile.effort,
        "agent_teams": profile.agent_teams,
        "custom_prompt": profile.custom_prompt,
        "fallback_profile_id": profile.fallback_profile_id,
        "web_search": profile.web_search,
        "model": {
            **{name: getattr(model, name) for name in ModelSpec.__dataclass_fields__},
            "protocol": model.protocol.value,
        },
        "provider": {
            "id": provider.id, "name": provider.name, "vendor_type": provider.vendor_type.value,
            "auth": provider.auth.value, "oauth_runtime_type": provider.oauth_runtime_type,
            "env": [], "builtin": False, "enabled": True,
        },
        "endpoint": {
            "provider_id": endpoint.provider_id, "protocol": endpoint.protocol.value,
            "base_url": endpoint.base_url, "use_runtime_default": endpoint.use_runtime_default,
        },
    }


def _normalize_argv(argv: list[str], work_dir: Path) -> dict[str, Any]:
    """Normalize temporary paths from a spawned argv while preserving runtime identity, model and flags."""
    env_vars: list[str] = []
    idx = 0
    if argv and argv[0] == "env":
        idx = 1
        while idx < len(argv) and "=" in argv[idx] and not argv[idx].startswith("-"):
            env_vars.append(argv[idx].partition("=")[0])
            idx += 1
    exe = os.path.basename(argv[idx]) if idx < len(argv) else ""
    rest = argv[idx + 1:]
    cwd_variants = sorted({str(work_dir), str(work_dir.resolve())}, key=len, reverse=True)

    def scrub(token: str) -> str:
        for variant in cwd_variants:
            token = token.replace(variant, "<cwd>")
        return token

    flags: list[str] = []
    model_value: str | None = None
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok == "--model" and i + 1 < len(rest):
            flags.append(tok)
            model_value = rest[i + 1]
            i += 2
            continue
        if tok in (
            "--append-system-prompt-file", "--system-prompt-file", "--plugin-dir",
            "--settings", "--mcp-config", "--add-dir",
        ) and i + 1 < len(rest):
            flags.append(tok)
            i += 2
            continue
        flags.append(scrub(tok))
        i += 1
    return {
        "env_prefix": argv[0] == "env" if argv else False,
        "env_vars": env_vars,
        "executable": exe,
        "model": model_value,
        "flags": flags,
    }


@pytest.fixture
def _boundary_cleanup(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Clean up temporary Cursor TMPDIR directories created during real resident_command / _turn_argv runs."""
    created: set[Path] = set()
    real_prepare = cursor_agent.prepare_tmpdir

    def tracked(directory: Path) -> Path:
        path = real_prepare(directory)
        created.add(path)
        return path

    monkeypatch.setattr(cursor_agent, "prepare_tmpdir", tracked)
    yield
    for path in created:
        shutil.rmtree(path, ignore_errors=True)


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
        expected = _EXPECTED_2176_LIST[runtime_type][use_id]
        assert {key: row[key] for key in expected} == expected
        assert incompatibilities(use, chosen) == ()


@pytest.mark.parametrize("runtime_type", ["cursor-agent", "claude-code"])
def test_inherited_background_launch_takes_resident_path_as_on_2176(
    agent_db: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _boundary_cleanup: Any, runtime_type: str,
) -> None:
    """With no pin, manager.background runs the real prepare/launch pipeline on the inherited Profile,
    stubbed only at proc_tree.spawn, matching #2176's adapter, resident class/label and boundary argv."""
    chosen = _profile(runtime_type)
    monkeypatch.setattr(model_use_profiles, "selected", AsyncMock(return_value=None))
    monkeypatch.setattr(agent_settings_mod, "_login_problem", AsyncMock(return_value=None))
    monkeypatch.setattr(db_profile_registry, "list_models", AsyncMock(return_value=[]))
    agent_db.list_layers.return_value = [
        {"scope": "role", "role": "manager", "project_id": None, "profile": _profile_row(chosen)},
    ]

    spawned: list[list[str]] = []
    pid_counter = [92000]

    async def fake_spawn(*argv: str, **kwargs: Any) -> _BoundaryProcess:
        spawned.append(list(argv))
        pid_counter[0] += 1
        return _BoundaryProcess(argv, "resident-bg-ok", pid_counter[0])

    monkeypatch.setattr(proc_tree, "spawn", fake_spawn)
    monkeypatch.setattr(proc_tree, "track", lambda proc, **kw: _BoundaryTurnTree(proc))
    monkeypatch.setattr(proc_tree, "end", AsyncMock(side_effect=lambda proc, **kw: proc.kill()))

    work_dir = tmp_path / f"bg-{runtime_type}"
    work_dir.mkdir()
    agent = ManagerAgent(config=ManagerConfig(work_dir=work_dir), runtime_root=work_dir)
    target = MessageEnvelope.create(
        source=channel_address("web"), target=MANAGER_ADDRESS,
        message_type=MessageType.COMPLETION_DUE,
        payload={"text": "", "channel_context": {"session_id": "chat-inherited"}},
        metadata={"origin_channel_id": "channel-web"},
    )
    state: dict[str, Any] = {}

    async def run() -> tuple[str, dict[str, Any]]:
        try:
            reply = await background_turn.turn(
                agent, origin_kind=TurnOrigin.IDLE_CHECK, message="idle prompt",
                metadata={}, target=target, state=state,
            )
            assert len(spawned) == 1
            observed = {
                "adapter_type": agent._claude_runtime.type,
                "launch_profile_id": agent._process.launch.profile.id if agent._process else None,
                "launch_profile_name": agent._process.launch.profile.name if agent._process else None,
                "launch_model": agent._process.launch.model if agent._process else None,
                "resident_class": type(agent._claude).__name__,
                "resident_label": agent._claude.label,
                "side_run_in_state": "side_run" in state,
                "argv": _normalize_argv(spawned[0], work_dir),
            }
            return reply, observed
        finally:
            await agent._claude.stop(kill=True)

    reply, observed = asyncio.run(run())
    assert reply == "resident-bg-ok"
    assert observed == _EXPECTED_2176_LAUNCH[runtime_type]["manager.background"]


@pytest.mark.parametrize("runtime_type", ["cursor-agent", "claude-code"])
def test_inherited_gate_launch_takes_resident_path_as_on_2176(
    agent_db: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _boundary_cleanup: Any, runtime_type: str,
) -> None:
    """With no pin, gate runs the real Planner launch pipeline on the inherited Profile,
    stubbed only at proc_tree.spawn, matching #2176's adapter, resident class/label and boundary argv."""
    chosen = _profile(runtime_type)
    monkeypatch.setattr(model_use_profiles, "selected", AsyncMock(return_value=None))
    monkeypatch.setattr(agent_settings_mod, "_login_problem", AsyncMock(return_value=None))
    monkeypatch.setattr(db_profile_registry, "list_models", AsyncMock(return_value=[]))
    agent_db.list_layers.return_value = [
        {"scope": "role", "role": "planner", "project_id": None, "profile": _profile_row(chosen)},
    ]

    spawned: list[list[str]] = []
    pid_counter = [93000]

    async def fake_spawn(*argv: str, **kwargs: Any) -> _BoundaryProcess:
        spawned.append(list(argv))
        pid_counter[0] += 1
        return _BoundaryProcess(argv, _GATE_REPLY_JSON, pid_counter[0])

    monkeypatch.setattr(proc_tree, "spawn", fake_spawn)
    monkeypatch.setattr(proc_tree, "track", lambda proc, **kw: _BoundaryTurnTree(proc))
    monkeypatch.setattr(proc_tree, "end", AsyncMock(side_effect=lambda proc, **kw: proc.kill()))

    work_dir = tmp_path / f"gate-{runtime_type}"
    work_dir.mkdir()
    task_id = f"t-gate-{runtime_type}"
    gate = Gate(
        topic="storage",
        agenda=(AgendaItem("q1", "Which database?", ("PostgreSQL", "SQLite"), AgendaStatus.OPEN, ""),),
        state=GateState.OPEN,
        opened_at=datetime.now(timezone.utc),
    )
    step = PlanStep(
        step_id=f"{task_id}-g1", index=0, key="g1",
        instruction="Discuss storage", status="waiting_user", gate=gate,
    )
    plan = TaskPlan(
        plan_id=f"plan-{runtime_type}", goal_id=f"goal-{runtime_type}",
        requirement="choose storage", work_dir=str(work_dir),
        project_id="", status="executing", steps=[step],
    )
    planner = PlannerAgent(task_id=task_id, runtime_root=work_dir)
    planner._bus = SimpleNamespace(publish=AsyncMock())  # type: ignore[assignment]
    planner._plan = plan
    user_msg = {
        "id": 1, "step_id": step.step_id, "role": "user", "kind": "message",
        "text": "Use PostgreSQL", "via": "dashboard",
    }

    async def run() -> dict[str, Any]:
        try:
            await planner._gate_turn(plan, step, [user_msg])
            assert len(spawned) == 1
            assert step.gate is not None
            return {
                "adapter_type": planner._process.launch.runtime.type if planner._process else None,
                "launch_profile_id": planner._process.launch.profile.id if planner._process else None,
                "launch_profile_name": planner._process.launch.profile.name if planner._process else None,
                "launch_model": planner._process.launch.model if planner._process else None,
                "resident_class": type(planner._claude).__name__,
                "resident_label": planner._claude.label,
                "gate_state": step.gate.state.value,
                "argv": _normalize_argv(spawned[0], work_dir),
            }
        finally:
            await planner._claude.stop(kill=True)

    observed = asyncio.run(run())
    assert observed == _EXPECTED_2176_LAUNCH[runtime_type]["gate"]
