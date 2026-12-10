"""Tests for ACP-first resident transport with automatic per-turn fallback on OMP, Cursor Agent, and Coco."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import stat
import sys
from pathlib import Path
from typing import Any

import pytest

from looper.agents.agent_settings import AgentSettings, AgentType, Launch
from looper.agents.library import AgentLibrary
from looper.agents.profile_registry import (
    Endpoint,
    ModelSpec,
    ProviderSpec,
    ResolvedAgentProfile,
    ResolvedModel,
    RuntimeSpec,
)
from looper.agents.runtimes import (
    ApiProtocol,
    AuthKind,
    ResidentTransport,
    StopMethod,
    VendorType,
    adapter,
    coco_login,
    cursor_login,
)
from looper.agents.runtimes.acp_resident import FallbackAcpResidentSession
from looper.agents.runtimes.coco import CocoRuntime, parse_coco_resident
from looper.agents.runtimes.cursor_agent import CursorAgentRuntime, parse_cursor_resident
from looper.agents.runtimes.omp import OmpRuntime, parse_omp_resident
from looper.agents.system_prompt import SystemPrompt

OMP = OmpRuntime()
CURSOR = CursorAgentRuntime()
COCO = CocoRuntime()

_HYBRID_STANDIN = r'''
import json, os, sys, time
from pathlib import Path

args = sys.argv[1:]
runtime = os.environ["FAKE_RUNTIME"]
scenario = os.environ.get("FAKE_ACP_SCENARIO", "multi_turn")
trace_path = Path(os.environ["FAKE_TRACE"])
state_dir = Path(os.environ["FAKE_STATE_DIR"])
state_dir.mkdir(parents=True, exist_ok=True)


def trace(entry):
    with trace_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry) + "\n")


is_acp = (
    (runtime == "omp" and args[:1] == ["acp"])
    or (runtime == "cursor-agent" and args[:1] == ["acp"])
    or (runtime == "coco" and args[:2] == ["acp", "serve"])
)

if is_acp:
    trace({"mode": "acp", "argv": args, "pid": os.getpid(), "cwd": os.getcwd()})
    if scenario == "early_exit":
        print(f"{runtime}: unknown command 'acp'", file=sys.stderr, flush=True)
        sys.exit(1)

    sessions_dir = state_dir / "acp-sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    current_session = f"{runtime}-acp-1"
    turn_no = 0
    prompt_id = None
    pending_perm_id = None

    def send(**payload):
        print(json.dumps({"jsonrpc": "2.0", **payload}), flush=True)

    def update(kind, **fields):
        send(method="session/update", params={"sessionId": current_session, "update": {"sessionUpdate": kind, **fields}})

    def save_session(sid, turns):
        (sessions_dir / f"{sid}.json").write_text(json.dumps({"turns": turns}), encoding="utf-8")

    def load_session(sid):
        path = sessions_dir / f"{sid}.json"
        if not path.is_file():
            return None
        return int(json.loads(path.read_text(encoding="utf-8"))["turns"])

    def finish(reply):
        update("agent_message_chunk", content={"type": "text", "text": reply})
        send(
            id=prompt_id,
            result={
                "stopReason": "end_turn",
                "usage": {
                    "inputTokens": 100,
                    "outputTokens": 25,
                    "cachedReadTokens": 40,
                    "cachedWriteTokens": 0,
                },
            },
        )

    for raw_line in sys.stdin:
        msg = json.loads(raw_line)
        trace({"mode": "acp_msg", **msg})
        method = msg.get("method")
        if method == "initialize":
            if scenario == "init_error":
                send(id=msg["id"], error={"code": -32601, "message": "ACP initialize unsupported"})
                continue
            can_load = scenario != "no_load_session"
            caps = {"loadSession": can_load, "sessionCapabilities": {"list": {}}}
            if can_load:
                caps["sessionCapabilities"]["load"] = {}
            if runtime == "coco":
                caps["sessionCapabilities"]["additionalDirectories"] = {}
            send(id=msg["id"], result={"protocolVersion": 2 if scenario == "v2" else 1, "agentCapabilities": caps})
        elif method == "session/new":
            current_session = f"{runtime}-acp-1"
            turn_no = 0
            save_session(current_session, turn_no)
            send(id=msg["id"], result={"sessionId": current_session})
        elif method == "session/load":
            sid = (msg.get("params") or {}).get("sessionId", "")
            saved = load_session(sid)
            if saved is None:
                send(id=msg["id"], error={"code": -32002, "message": f"Session not found: {sid}"})
            else:
                current_session = sid
                turn_no = saved
                send(id=msg["id"], result={"sessionId": sid})
        elif method == "session/prompt":
            prompt_id = msg["id"]
            turn_no += 1
            save_session(current_session, turn_no)
            parts = [p.get("text", "") for p in (msg.get("params") or {}).get("prompt") or [] if isinstance(p, dict)]
            last_text = parts[-1] if parts else ""
            if scenario == "cancel_resident" and "slow" in last_text:
                update("agent_message_chunk", content={"type": "text", "text": "working"})
            elif scenario.startswith("perm:"):
                kind = scenario.split(":", 1)[1]
                pending_perm_id = "perm-1"
                send(
                    id=pending_perm_id,
                    method="session/request_permission",
                    params={
                        "sessionId": current_session,
                        "toolCall": {"toolCallId": "t1", "kind": kind, "title": f"{kind}_tool", "rawInput": {"arg": "v"}},
                        "options": [
                            {"kind": "allow_once", "optionId": "yes"},
                            {"kind": "reject_once", "optionId": "no"},
                        ],
                    },
                )
            elif scenario == "client_fs":
                pending_perm_id = "fs-1"
                send(
                    id=pending_perm_id,
                    method="fs/write_text_file",
                    params={"sessionId": current_session, "path": "out.txt", "content": "nope"},
                )
            else:
                finish(f"acp:{runtime}:turn-{turn_no}:parts={len(parts)}:{last_text}")
        elif method == "session/cancel":
            send(id=prompt_id, result={"stopReason": "cancelled"})
        elif msg.get("id") == pending_perm_id:
            pending_perm_id = None
            finish(f"acp:{runtime}:after-perm:{turn_no}")
    sys.exit(0)

# --- Per-turn fallback path ---
text = sys.stdin.read().strip()
trace({"mode": "per_turn", "argv": args, "pid": os.getpid(), "cwd": os.getcwd(), "stdin": text})
if runtime == "omp":
    sid = args[args.index("--resume") + 1] if "--resume" in args else "omp-pt-1"
    usage = {"input": 50, "output": 10, "cacheRead": 0, "cacheWrite": 0}
    print(json.dumps({"type": "session", "version": 3, "id": sid, "cwd": os.getcwd()}), flush=True)
    print(json.dumps({"type": "message_end", "message": {
        "role": "assistant", "stopReason": "stop", "model": "gpt-5.5", "usage": usage,
        "content": [{"type": "text", "text": f"per-turn:omp:{text}"}],
    }}), flush=True)
    print(json.dumps({"type": "agent_end", "messages": [], "isTerminal": True, "yielded": True}), flush=True)
elif runtime == "cursor-agent":
    sid = args[args.index("--resume") + 1] if "--resume" in args else "cur-pt-1"
    print(json.dumps({"type": "system", "subtype": "init", "session_id": sid}), flush=True)
    print(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": f"per-turn:cursor:{text}"}]}}), flush=True)
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "session_id": sid,
                      "usage": {"inputTokens": 50, "outputTokens": 10, "cacheReadTokens": 0, "cacheWriteTokens": 0}}), flush=True)
elif runtime == "coco":
    sid = args[args.index("resume") + 1] if "resume" in args else "coco-pt-1"
    print(json.dumps({"type": "thread.started", "thread_id": sid}), flush=True)
    print(json.dumps({"type": "turn.started"}), flush=True)
    print(json.dumps({"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": f"per-turn:coco:{text}"}}), flush=True)
    print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 50, "output_tokens": 10}}), flush=True)
'''


class _Events:
    def __init__(self) -> None:
        self.seen: list[dict[str, Any]] = []

    async def __call__(self, event: dict[str, Any]) -> None:
        self.seen.append(event)


def _go(coro: Any) -> Any:
    async def _bounded() -> Any:
        return await asyncio.wait_for(coro, 30)

    return asyncio.run(_bounded())


def _standin(tmp_path: Path, runtime_type: str) -> str:
    script = tmp_path / f"fake-{runtime_type}"
    script.write_text(f"#!{sys.executable}\n{_HYBRID_STANDIN}", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return str(script)


def _traced(trace: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()] if trace.exists() else []


def _make_launch(
    runtime_type: str,
    executable: str,
    *,
    role: AgentType = AgentType.TASK_MANAGER,
) -> Launch:
    if runtime_type == "omp":
        provider = ProviderSpec("prov-omp", "omp-api", VendorType.CUSTOM, AuthKind.API_KEY, api_key="test-key")
        model = ModelSpec("model-omp", provider.id, "gpt-5.5", ApiProtocol.OPENAI_RESPONSES)
        resolved = ResolvedModel(model, provider, Endpoint(provider.id, model.protocol, "https://api.example.invalid/v1"))
        runtime = RuntimeSpec("rt-omp", "omp", "omp", executable, OMP.capabilities)
    elif runtime_type == "cursor-agent":
        provider = ProviderSpec("prov-cursor", "cursor-login", VendorType.CURSOR_LOGIN, AuthKind.OAUTH, "cursor-agent")
        model = ModelSpec("model-cursor", provider.id, "gpt-5", ApiProtocol.OPENAI_RESPONSES)
        resolved = ResolvedModel(model, provider, Endpoint(provider.id, model.protocol, ""))
        runtime = RuntimeSpec("rt-cursor", "cursor-agent", "cursor-agent", executable, CURSOR.capabilities)
    else:
        provider = ProviderSpec("prov-coco", "coco-login", VendorType.COCO_LOGIN, AuthKind.OAUTH, "coco")
        model = ModelSpec("model-coco", provider.id, "GPT-5.5", ApiProtocol.OPENAI_RESPONSES)
        resolved = ResolvedModel(model, provider, Endpoint(provider.id, model.protocol, ""))
        runtime = RuntimeSpec("rt-coco", "coco", "coco", executable, COCO.capabilities)
    profile = ResolvedAgentProfile(f"profile-{runtime_type}", runtime_type, runtime, model.id, resolved_model=resolved)
    use_id = "planner" if role is AgentType.PLANNER else "task_manager"
    return Launch(AgentSettings(profile=profile), AgentLibrary(), role=role, use_id=use_id)


@pytest.fixture(autouse=True)
def _isolate_logins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cursor_login, "isolates_home", lambda: False)
    monkeypatch.setattr(cursor_login, "user_mcp_refusal", lambda *a, **kw: None)
    monkeypatch.setattr(coco_login, "login_file", lambda: tmp_path / "coco-login.json")


def _prepare_runtime_fixture(
    tmp_path: Path,
    runtime_type: str,
    *,
    scenario: str = "multi_turn",
    role: AgentType = AgentType.TASK_MANAGER,
    prompt_text: str = "Looper instructions",
) -> tuple[Any, list[str], dict[str, str], Path]:
    rt = adapter(runtime_type)
    executable = _standin(tmp_path, runtime_type)
    launch = _make_launch(runtime_type, executable, role=role)
    root = tmp_path / "runtime"
    prompt_file = SystemPrompt(prompt_text).write_file(root)
    command = rt.resident_command(executable, cwd=tmp_path, prompt_file=prompt_file, launch=launch)
    trace = tmp_path / f"{runtime_type}.trace.jsonl"
    state_dir = tmp_path / f"{runtime_type}-state"
    env = {
        **launch.environment(),
        "FAKE_RUNTIME": runtime_type,
        "FAKE_ACP_SCENARIO": scenario,
        "FAKE_TRACE": str(trace),
        "FAKE_STATE_DIR": str(state_dir),
    }
    return rt, command, env, trace


# --- Tier metadata ---


def test_runtime_transport_tiers_and_session_wrappers() -> None:
    for name in ("omp", "cursor-agent", "coco"):
        rt = adapter(name)
        assert rt.resident_transport is ResidentTransport.ACP
        assert rt.can_interrupt is True
        session = rt.resident_session("manager")
        assert isinstance(session, FallbackAcpResidentSession)
        assert session.transport == "acp"
        assert session.can_interrupt is True
        assert session.shares_bridge is True

    # Native ACP and non-ACP runtimes remain unchanged.
    assert adapter("agy").resident_transport is ResidentTransport.ACP
    assert adapter("grok").resident_transport is ResidentTransport.ACP
    assert adapter("codex").resident_transport is ResidentTransport.PER_TURN
    assert adapter("dsh").resident_transport is ResidentTransport.PER_TURN


# --- ACP primary path: multi-turn reuse, session/load resume, usage, CLI argv ---


@pytest.mark.parametrize("runtime_type", ["omp", "cursor-agent", "coco"])
def test_acp_primary_multi_turn_reuse_resume_and_usage(tmp_path: Path, runtime_type: str) -> None:
    rt, command, env, trace = _prepare_runtime_fixture(tmp_path, runtime_type, scenario="multi_turn")

    async def run() -> dict[str, Any]:
        events = _Events()
        session = rt.resident_session("manager")
        await session.start(command, cwd=str(tmp_path), signature="sig-1", env=env)
        try:
            t1 = await session.run_turn("hello", events)
            pid1 = session.pid
            t2 = await session.run_turn("again", events)
            pid2 = session.pid
            sid = t1.result_event["session_id"]
            saved_totals = session.totals
        finally:
            await session.stop()

        # Restart with resume_args -> session/load on a fresh ACP process.
        await session.start(
            command + rt.resume_args(sid),
            cwd=str(tmp_path),
            signature="sig-2",
            env=env,
            totals=saved_totals,
        )
        try:
            t3 = await session.run_turn("resumed", events)
            pid3 = session.pid
            final_totals = session.totals
            transport = session.transport
            can_interrupt = session.can_interrupt
        finally:
            await session.stop()
        return {
            "turns": [t1, t2, t3],
            "pids": [pid1, pid2, pid3],
            "events": events.seen,
            "totals": final_totals,
            "transport": transport,
            "can_interrupt": can_interrupt,
            "sid": sid,
        }

    out = _go(run())
    assert out["transport"] == "acp" and out["can_interrupt"] is True
    assert out["pids"][0] == out["pids"][1] and out["pids"][0] is not None
    assert out["pids"][2] != out["pids"][0] and out["pids"][2] is not None

    # Cursor injects its instructions file as prompt part 1 on a new session; OMP/Coco carry instructions via CLI/home.
    t1_parts = 2 if runtime_type == "cursor-agent" else 1
    assert [t.result_event["result"] for t in out["turns"]] == [
        f"acp:{runtime_type}:turn-1:parts={t1_parts}:hello",
        f"acp:{runtime_type}:turn-2:parts=1:again",
        f"acp:{runtime_type}:turn-3:parts=1:resumed",
    ]
    assert out["totals"].input_tokens == 300
    assert out["totals"].output_tokens == 75
    assert out["totals"].cache_read_tokens == 120

    entries = _traced(trace)
    acp_launches = [e for e in entries if e.get("mode") == "acp"]
    assert len(acp_launches) == 2
    assert not any(e.get("mode") == "per_turn" for e in entries)
    if runtime_type == "omp":
        assert acp_launches[0]["argv"][:2] == ["acp", "--session-dir"]
    elif runtime_type == "cursor-agent":
        assert acp_launches[0]["argv"][:3] == ["acp", "--workspace", str(tmp_path)]
    else:
        assert acp_launches[0]["argv"][:2] == ["acp", "serve"]

    methods = [e.get("method") for e in entries if e.get("mode") == "acp_msg" and e.get("method")]
    assert [m for m in methods if m in ("session/new", "session/load")] == ["session/new", "session/load"]

    if runtime_type == "cursor-agent":
        assert CURSOR.instructions_changed(command, label="manager", session_id=out["sid"]) is False
        changed_prompt = SystemPrompt("Changed instructions").write_file(tmp_path / "runtime")
        changed_cmd = CURSOR.resident_command(
            _standin(tmp_path, "cursor-agent"),
            cwd=tmp_path,
            prompt_file=changed_prompt,
            launch=_make_launch("cursor-agent", _standin(tmp_path, "cursor-agent")),
        )
        assert CURSOR.instructions_changed(changed_cmd, label="manager", session_id=out["sid"]) is True


# --- ACP primary path: interrupt (session/cancel) & permission gating ---


@pytest.mark.parametrize("runtime_type", ["omp", "cursor-agent", "coco"])
def test_acp_primary_interrupt_cancels_and_keeps_process_alive(tmp_path: Path, runtime_type: str) -> None:
    rt, command, env, trace = _prepare_runtime_fixture(tmp_path, runtime_type, scenario="cancel_resident")

    async def run() -> tuple[Any, Any, Any, int | None, int | None]:
        session = rt.resident_session("manager")
        await session.start(command, cwd=str(tmp_path), signature="sig", env=env)
        saw_init = asyncio.Event()
        events = _Events()

        async def on_event(event: dict[str, Any]) -> None:
            await events(event)
            if event.get("type") == "system" and event.get("subtype") == "init":
                saw_init.set()

        try:
            task = asyncio.create_task(session.run_turn("slow task", on_event))
            await asyncio.wait_for(saw_init.wait(), 5)
            await asyncio.sleep(0.05)
            pid1 = session.pid
            method = await session.interrupt()
            t1 = await task
            t2 = await session.run_turn("fast next", events)
            pid2 = session.pid
            return method, t1, t2, pid1, pid2
        finally:
            await session.stop()

    method, t1, t2, pid1, pid2 = _go(run())
    assert method is StopMethod.CANCEL
    assert t1.stopped is StopMethod.CANCEL and t1.result_event["stop_reason"] == "cancelled"
    assert t2.stopped is None and t2.result_event["result"].endswith(":fast next")
    assert pid1 == pid2 and pid1 is not None
    assert any(e.get("method") == "session/cancel" for e in _traced(trace))


@pytest.mark.parametrize("runtime_type", ["omp", "cursor-agent", "coco"])
def test_acp_permission_gating_read_only_and_client_fs_refusal(tmp_path: Path, runtime_type: str) -> None:
    # Read-only session denies execute and allows read.
    rt, command, env, trace = _prepare_runtime_fixture(
        tmp_path, runtime_type, scenario="perm:execute", role=AgentType.PLANNER
    )
    if runtime_type == "cursor-agent":
        command = [*command, "--mode", "plan"]

    async def run_perm(cmd: list[str], run_env: dict[str, str]) -> Any:
        session = rt.resident_session("planner-1")
        await session.start(cmd, cwd=str(tmp_path), signature="sig", env=run_env)
        try:
            return await session.run_turn("inspect", _Events())
        finally:
            await session.stop()

    denied = _go(run_perm(command, env))
    assert denied.result_event["permission_denials"][0]["tool"] == "execute"
    reply = next(e for e in _traced(trace) if e.get("id") == "perm-1")
    assert reply["result"]["outcome"] == {"outcome": "selected", "optionId": "no"}

    # Read kind is allowed for read-only session.
    trace.unlink()
    allowed = _go(run_perm(command, {**env, "FAKE_ACP_SCENARIO": "perm:read"}))
    assert "permission_denials" not in allowed.result_event
    reply_ok = next(e for e in _traced(trace) if e.get("id") == "perm-1")
    assert reply_ok["result"]["outcome"] == {"outcome": "selected", "optionId": "yes"}

    # Unsupported client fs/write_text_file request is always refused.
    trace.unlink()
    fs_turn = _go(run_perm(command, {**env, "FAKE_ACP_SCENARIO": "client_fs"}))
    assert fs_turn.result_event["permission_denials"] == [
        {"tool": "fs/write_text_file", "input": "unsupported client request"}
    ]


# --- Startup AcpUnavailable fallback ---


@pytest.mark.parametrize("runtime_type", ["omp", "cursor-agent", "coco"])
def test_startup_acp_unavailable_falls_back_cleanly_before_first_turn(tmp_path: Path, runtime_type: str) -> None:
    rt, command, env, trace = _prepare_runtime_fixture(tmp_path, runtime_type, scenario="multi_turn")
    # Inject a flag with no ACP form so parse_resident raises AcpUnavailable during start().
    bad_flag_cmd = [*command, "--legacy-only-flag"]

    async def run() -> tuple[tuple[str, bool, bool], Any, list[dict[str, Any]]]:
        events = _Events()
        session = rt.resident_session("manager")
        await session.start(bad_flag_cmd, cwd=str(tmp_path), signature="sig", env=env)
        state = (session.transport, session.can_interrupt, session.shares_bridge)
        try:
            turn = await session.run_turn("hello-startup-fallback", events)
            return state, turn, events.seen
        finally:
            await session.stop()

    state, turn, seen = _go(run())
    assert state == ("per-turn", False, False)
    assert turn.result_event["is_error"] is False
    assert "hello-startup-fallback" in turn.result_event["result"]
    assert not any(e.get("mode") == "acp" for e in _traced(trace))
    assert len([e for e in _traced(trace) if e.get("mode") == "per_turn"]) == 1
    assert not any(e.get("subtype") == "transport" for e in seen)


def test_ttadk_wrappers_fall_back_at_parse_time() -> None:
    from looper.agents.runtimes.acp_resident import AcpUnavailable

    with pytest.raises(AcpUnavailable, match="TTADK"):
        parse_cursor_resident(
            [
                "env",
                "CURSOR_CONFIG_DIR=/tmp/run/config",
                "CURSOR_DATA_DIR=/tmp/run/data",
                "PATH=/tmp/shim:/usr/bin",
                "ttadk",
                "code",
                "-t",
                "cursor-cli",
                "--skip-check",
                "--",
                "-p",
            ],
            label="manager",
        )
    with pytest.raises(AcpUnavailable, match="TTADK"):
        parse_coco_resident(
            [
                "env",
                "TRAE_HOME=/tmp/run",
                "ttadk",
                "code",
                "-t",
                "trae-cli",
                "--skip-check",
                "--",
                "exec",
                "--json",
            ],
            label="manager",
        )
    with pytest.raises(ValueError, match="env HOME="):
        parse_omp_resident(["omp", "-p"], label="manager")


# --- Mid-turn pre-output AcpUnavailable fallback ---


@pytest.mark.parametrize("runtime_type", ["omp", "cursor-agent", "coco"])
@pytest.mark.parametrize("scenario", ["early_exit", "v2", "init_error", "no_load_session"])
def test_mid_turn_pre_output_acp_unavailable_falls_back_and_emits_transport_event(
    tmp_path: Path, runtime_type: str, scenario: str
) -> None:
    rt, command, env, trace = _prepare_runtime_fixture(tmp_path, runtime_type, scenario=scenario)
    start_cmd = command + rt.resume_args("saved-1") if scenario == "no_load_session" else command

    async def run() -> dict[str, Any]:
        events = _Events()
        session = rt.resident_session("manager")
        await session.start(start_cmd, cwd=str(tmp_path), signature="sig", env=env)
        before = (session.transport, session.can_interrupt, session.shares_bridge)
        try:
            t1 = await session.run_turn("first-msg", events)
            after = (session.transport, session.can_interrupt, session.shares_bridge)
            t2 = await session.run_turn("second-msg", events)
        finally:
            await session.stop()
        return {"before": before, "after": after, "t1": t1, "t2": t2, "events": events.seen}

    out = _go(run())
    assert out["before"] == ("acp", True, True)
    assert out["after"] == ("per-turn", False, False)
    assert out["t1"].result_event["is_error"] is False
    assert "first-msg" in out["t1"].result_event["result"]
    assert out["t2"].result_event["is_error"] is False
    assert "second-msg" in out["t2"].result_event["result"]

    transport_events = [e for e in out["events"] if e.get("type") == "system" and e.get("subtype") == "transport"]
    assert transport_events == [{"type": "system", "subtype": "transport", "transport": "per-turn"}]
    # Transport event must arrive before the per-turn init event so owners can rebind their bridge.
    transport_idx = out["events"].index(transport_events[0])
    init_idx = next(i for i, e in enumerate(out["events"]) if e.get("type") == "system" and e.get("subtype") == "init")
    assert transport_idx < init_idx

    # Only the first turn probed ACP; the second turn ran directly on per-turn without re-spawning ACP.
    entries = _traced(trace)
    assert len([e for e in entries if e.get("mode") == "acp"]) == 1
    assert len([e for e in entries if e.get("mode") == "per_turn"]) == 2


# --- Cursor ACP-specific regressions: saved_cwd, init-time session.json & pruning, isolated HOME ---


def test_cursor_acp_resume_from_new_cwd_preserves_saved_cwd(tmp_path: Path) -> None:
    old_cwd = tmp_path / "workspace-a"
    new_cwd = tmp_path / "workspace-b"
    old_cwd.mkdir()
    new_cwd.mkdir()
    root = tmp_path / "runtime"
    executable = _standin(tmp_path, "cursor-agent")
    launch = _make_launch("cursor-agent", executable)
    trace = tmp_path / "cursor-cwd.trace.jsonl"
    state_dir = tmp_path / "cursor-cwd-state"
    env = {
        **launch.environment(),
        "FAKE_RUNTIME": "cursor-agent",
        "FAKE_ACP_SCENARIO": "multi_turn",
        "FAKE_TRACE": str(trace),
        "FAKE_STATE_DIR": str(state_dir),
    }

    async def run() -> tuple[str, list[dict[str, Any]]]:
        events = _Events()
        prompt_file = SystemPrompt("Looper instructions").write_file(root)
        cmd_old = CURSOR.resident_command(executable, cwd=old_cwd, prompt_file=prompt_file, launch=launch)
        session = CURSOR.resident_session("manager")
        await session.start(cmd_old, cwd=str(old_cwd), signature="sig-1", env=env)
        try:
            t1 = await session.run_turn("first", events)
            sid = t1.result_event["session_id"]
        finally:
            await session.stop()

        # Resume the saved Cursor ACP session from a different working directory.
        cmd_new = CURSOR.resident_command(executable, cwd=new_cwd, prompt_file=prompt_file, launch=launch)
        session = CURSOR.resident_session("manager")
        await session.start(cmd_new + CURSOR.resume_args(sid), cwd=str(new_cwd), signature="sig-2", env=env)
        try:
            t2 = await session.run_turn("second", events)
            assert t2.result_event["result"] == "acp:cursor-agent:turn-2:parts=1:second"
        finally:
            await session.stop()
        return sid, events.seen

    sid, seen = _go(run())
    entries = _traced(trace)
    acp_launches = [e for e in entries if e.get("mode") == "acp"]
    assert len(acp_launches) == 2
    assert Path(acp_launches[1]["cwd"]) == old_cwd.resolve()
    assert acp_launches[1]["argv"][:3] == ["acp", "--workspace", str(old_cwd)]

    load_reqs = [e for e in entries if e.get("mode") == "acp_msg" and e.get("method") == "session/load"]
    assert len(load_reqs) == 1
    assert load_reqs[0]["params"]["sessionId"] == sid
    assert load_reqs[0]["params"]["cwd"] == str(old_cwd)

    init_events = [e for e in seen if e.get("type") == "system" and e.get("subtype") == "init"]
    assert [e["cwd"] for e in init_events] == [str(old_cwd), str(old_cwd)]


def test_cursor_acp_persists_session_json_on_init_even_when_cancelled_and_prunes_stale_dirs(tmp_path: Path) -> None:
    rt, command, env, _ = _prepare_runtime_fixture(tmp_path, "cursor-agent", scenario="cancel_resident")
    owner = tmp_path / "runtime" / ".local" / "cursor-agent" / "sessions" / "manager"
    stale_chat = (
        owner / "config" / "chats" / hashlib.md5(os.path.realpath(tmp_path).encode("utf-8")).hexdigest() / "old-chat"
    )
    stale_acp = owner / "config" / "acp-sessions" / "old-acp-session"
    stale_chat.mkdir(parents=True)
    stale_acp.mkdir(parents=True)

    saved_at_init: dict[str, Any] = {}

    async def run() -> Any:
        session = rt.resident_session("manager")
        await session.start(command, cwd=str(tmp_path), signature="sig", env=env)
        saw_init = asyncio.Event()

        async def on_event(event: dict[str, Any]) -> None:
            if event.get("type") == "system" and event.get("subtype") == "init":
                saved_at_init.update(json.loads((owner / "session.json").read_text(encoding="utf-8")))
                saw_init.set()

        try:
            task = asyncio.create_task(session.run_turn("slow turn", on_event))
            await asyncio.wait_for(saw_init.wait(), 5)
            await asyncio.sleep(0.05)
            method = await session.interrupt()
            turn = await task
            return method, turn
        finally:
            await session.stop()

    method, turn = _go(run())
    assert method is StopMethod.CANCEL
    assert turn.stopped is StopMethod.CANCEL
    assert saved_at_init["session_id"] == "cursor-agent-acp-1"
    assert saved_at_init["cwd"] == str(tmp_path)
    assert saved_at_init["instructions_sha256"] == hashlib.sha256(
        (owner / "looper-instructions.md").read_bytes()
    ).hexdigest()
    assert not stale_chat.exists()
    assert not stale_acp.exists()
    assert CURSOR.instructions_changed(command, label="manager", session_id="cursor-agent-acp-1") is False


def test_parse_cursor_resident_rewrites_isolated_home_and_syncs_private_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    operator_home = tmp_path / "operator-home"
    (operator_home / "Library" / "Keychains").mkdir(parents=True)
    (operator_home / "Library" / "Keychains" / "login.keychain-db").write_text("stub", encoding="utf-8")
    monkeypatch.setattr(cursor_login, "isolates_home", lambda: True)
    monkeypatch.setattr(cursor_login, "operator_home", lambda: operator_home)

    root = tmp_path / "runtime"
    executable = _standin(tmp_path, "cursor-agent")
    launch = _make_launch("cursor-agent", executable)
    prompt_file = SystemPrompt("Private home instructions").write_file(root)
    command = CURSOR.resident_command(executable, cwd=tmp_path, prompt_file=prompt_file, launch=launch)

    spec = parse_cursor_resident(command, label="manager", cwd=str(tmp_path))
    owner = root / ".local" / "cursor-agent" / "sessions" / "manager"
    expected_home = owner / cursor_login.home_dir(False)
    assert f"HOME={expected_home}" in spec.argv
    assert [arg for arg in spec.argv if arg.startswith("HOME=")] == [f"HOME={expected_home}"]
    assert spec.cwd == str(tmp_path)

    assert spec.prepare is not None
    spec.prepare()
    keychains = expected_home / "Library" / "Keychains"
    assert keychains.is_symlink()
    assert keychains.resolve() == (operator_home / "Library" / "Keychains").resolve()
    assert (owner / "looper-instructions.md").is_file()
