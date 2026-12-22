"""Tests for the vendor-neutral ACP v1 stdio resident session engine (``acp_resident.py``)."""

from __future__ import annotations

import asyncio
import json
import stat
import sys
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from looper.agents.claude_cli import USER_STOP, CapStop, soft_cap_result
from looper.agents.run_usage import Usage
from looper.agents.runtimes import StopMethod, acp_resident
from looper.agents.runtimes.acp_resident import (
    FULL_KINDS,
    READ_ONLY_KINDS,
    AcpResidentSession,
    AcpResidentSpec,
    AcpResidentTurn,
    AcpUnavailable,
    FallbackAcpResidentSession,
)
from looper.agents.runtimes.cancel import TurnCancel
from looper.agents.runtimes.per_turn import PerTurnSession

FAKE = Path(__file__).with_name("fake_agy_acp.py")


def _executable(tmp_path: Path, scenario: str = "multi_turn", name: str = "fake-acp") -> tuple[str, Path]:
    trace = tmp_path / f"{name}.trace.jsonl"
    script = tmp_path / name
    script.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" --trace "{trace}" --scenario "{scenario}" "$@"\n')
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return str(script), trace


def _traced(trace: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()] if trace.exists() else []


def _requests(trace: Path) -> list[dict[str, Any]]:
    return [entry for entry in _traced(trace) if "method" in entry or "result" in entry or "error" in entry]


class Events:
    def __init__(self) -> None:
        self.seen: list[dict[str, Any]] = []

    async def __call__(self, event: dict[str, Any]) -> None:
        self.seen.append(event)

    def kinds(self) -> list[str]:
        return [e["type"] + (":" + e["subtype"] if e.get("subtype") else "") for e in self.seen]


class _FakePerTurnStream:
    def __init__(self) -> None:
        self.session_id: str | None = "per-turn-sess"

    async def events(self, stdout: asyncio.StreamReader) -> AsyncIterator[dict[str, Any]]:
        raw = await stdout.read()
        text = raw.decode("utf-8", errors="replace").strip()
        yield {"type": "system", "subtype": "init", "session_id": self.session_id, "runtime": "stub"}
        yield {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": f"per-turn:{text}",
            "session_id": self.session_id,
            "usage_complete": True,
            "modelUsage": {"stub-model": {"inputTokens": 10, "outputTokens": 5}},
        }


class _FakePerTurnSession(PerTurnSession):
    runtime_label = "Stub"

    def _split(self, command: list[str]) -> tuple[list[str], str | None, str]:
        return list(command), None, sys.executable

    def _turn_argv(self) -> list[str]:
        return [sys.executable, "-c", "import sys; print(sys.stdin.read().strip())"]

    def _stream(self) -> _FakePerTurnStream:
        return _FakePerTurnStream()

    def turn_usage(self, result_event: dict[str, Any] | None) -> Usage:
        if not result_event:
            return Usage()
        own = Usage(input_tokens=10, output_tokens=5)
        self._totals = self._totals.plus(own)
        return own


def _spec_parser(
    executable: str,
    gemini_dir: Path,
    *,
    prompt_file: Path | None = None,
    model: str | None = "test-model",
    set_model: bool = True,
    read_only: bool = False,
    platform_tools_only: bool = False,
    allowed_mcp_servers: frozenset[str] = frozenset(),
    mcp_schema_root: Path | None = None,
    auto_approve_all: bool = False,
    max_turns: int = 0,
    directories: tuple[str, ...] = (),
    require_additional_dirs: bool = False,
    mcp_servers: tuple[Mapping[str, Any], ...] = (),
    on_error_hook: Any = None,
    on_success_hook: Any = None,
):
    def parse(command: list[str]) -> AcpResidentSpec:
        if "--unsupported-acp-flag" in command:
            raise AcpUnavailable("flag --unsupported-acp-flag has no ACP form")
        session_id = None
        if "--resume" in command:
            session_id = command[command.index("--resume") + 1]

        def prepare() -> None:
            (gemini_dir / "config").mkdir(parents=True, exist_ok=True)
            (gemini_dir / "config" / "mcp_config.json").write_text('{"mcpServers":{}}\n', encoding="utf-8")

        return AcpResidentSpec(
            argv=[executable, "acp", "--gemini-dir", str(gemini_dir), "--disable-telemetry"],
            runtime_name="stub",
            executable=executable,
            session_id=session_id,
            model=model,
            set_model=set_model,
            prompt_file=prompt_file,
            mcp_servers=mcp_servers,
            directories=directories,
            require_additional_dirs=require_additional_dirs,
            read_only=read_only,
            platform_tools_only=platform_tools_only,
            allowed_mcp_servers=allowed_mcp_servers,
            mcp_schema_root=mcp_schema_root,
            auto_approve_all=auto_approve_all,
            max_turns=max_turns,
            prepare=prepare,
            on_error_hook=on_error_hook,
            on_success_hook=on_success_hook,
        )

    return parse


def _go(coro: Any) -> Any:
    async def bounded() -> Any:
        return await asyncio.wait_for(coro, 30)

    return asyncio.run(bounded())


# --- Pure turn event translation ---


def test_turn_translates_thought_tools_text_and_usage() -> None:
    turn = AcpResidentTurn(runtime_name="agy", model="gemini-4-neon-low", session_id="s1")
    updates = [
        {"method": "session/update", "params": {"sessionId": "s1", "update": {
            "sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "thinking"}}}},
        {"method": "session/update", "params": {"sessionId": "s1", "update": {
            "sessionUpdate": "tool_call", "toolCallId": "c1", "title": "view_file", "kind": "read",
            "rawInput": {"path": "README.md"}}}},
        {"method": "session/update", "params": {"sessionId": "s1", "update": {
            "sessionUpdate": "tool_call_update", "toolCallId": "c1", "status": "completed",
            "content": [{"type": "content", "content": {"type": "text", "text": "hello"}}]}},},
        {"method": "session/update", "params": {"sessionId": "s1", "update": {
            "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "final answer"}}}},
    ]
    events = [event for note in updates for event in turn.feed(note)]
    events += turn.finish(
        {"result": {"stopReason": "end_turn", "usage": {
            "inputTokens": 100, "outputTokens": 20, "thoughtTokens": 5, "cachedReadTokens": 40, "cachedWriteTokens": 7}}},
        duration_ms=250,
    )
    assert [e["type"] for e in events] == ["assistant", "user", "assistant", "result"]
    assert [b["type"] for b in events[0]["message"]["content"]] == ["thinking", "tool_use"]
    assert events[1]["message"]["content"][0]["content"] == "hello"
    assert events[2]["message"]["content"] == [{"type": "text", "text": "final answer"}]
    result = events[-1]
    assert not result["is_error"] and result["result"] == "final answer" and result["usage_complete"] is True
    assert result["usage"] == {
        "input_tokens": 100, "output_tokens": 25, "cache_read_input_tokens": 40, "cache_creation_input_tokens": 7,
    }
    assert result["modelUsage"] == {
        "gemini-4-neon-low": {
            "inputTokens": 100, "outputTokens": 25, "cacheReadInputTokens": 40, "cacheCreationInputTokens": 7,
        }
    }


# --- Multi-turn reuse & session/load resume ---


def test_multi_turn_reuses_one_process_and_resumes_across_restart(tmp_path: Path) -> None:
    executable, trace = _executable(tmp_path, "multi_turn")
    gemini_dir = tmp_path / "session-dir"
    contract = tmp_path / "prompt.md"
    contract.write_bytes(b"system contract\r\nverbatim\n")
    success_calls: list[bool] = []

    session = AcpResidentSession(
        label="manager",
        runtime_label="Stub",
        parse_resident=_spec_parser(
            executable, gemini_dir, prompt_file=contract, on_success_hook=lambda: success_calls.append(True)
        ),
    )

    async def run() -> dict[str, Any]:
        events = Events()
        await session.start([executable, "acp"], cwd=str(tmp_path), signature="sig-1")
        assert session.started and session.pid is None and session.can_interrupt and session.shares_bridge
        t1 = await session.run_turn("hello", events)
        pid1 = session.pid
        t2 = await session.run_turn("again", events)
        pid2 = session.pid
        sid = session.session_id
        saved_totals = session.totals
        await session.stop()
        assert not session.started and session.pid is None

        # Restart process and resume saved session via session/load.
        await session.start([executable, "acp", "--resume", sid], cwd=str(tmp_path), signature="sig-2", totals=saved_totals)
        t3 = await session.run_turn("third", events)
        pid3 = session.pid
        final_totals = session.totals
        await session.stop()
        return {"turns": [t1, t2, t3], "pids": [pid1, pid2, pid3], "events": events, "totals": final_totals}

    out = _go(run())
    # Turn 1 sends [contract, "hello"] (2 parts); turn 2 sends ["again"] (1 part); resumed turn 3 sends ["third"] (1 part).
    assert [t.result_event["result"] for t in out["turns"]] == [
        "turn 1 | parts=2 | hello",
        "turn 2 | parts=1 | again",
        "turn 3 | parts=1 | third",
    ]
    assert out["pids"][0] == out["pids"][1] and out["pids"][0] is not None
    assert out["pids"][2] != out["pids"][0]
    assert out["events"].kinds().count("system:init") == 3
    assert out["totals"].input_tokens == 300 and out["totals"].output_tokens == 75
    assert len(success_calls) == 3

    # Verify verbatim CRLF contract on turn 1 only.
    prompts = [r["params"]["prompt"] for r in _requests(trace) if r.get("method") == "session/prompt"]
    assert prompts[0] == [{"type": "text", "text": "system contract\r\nverbatim\n"}, {"type": "text", "text": "hello"}]
    assert prompts[1] == [{"type": "text", "text": "again"}]
    assert prompts[2] == [{"type": "text", "text": "third"}]
    assert [r["method"] for r in _requests(trace) if r.get("method") in ("session/new", "session/load")] == [
        "session/new", "session/load",
    ]


@pytest.mark.parametrize("scenario", ["multi_turn", "load_missing_grok"])
def test_missing_session_on_load_returns_unstarted_and_marks_stale(tmp_path: Path, scenario: str) -> None:
    executable, _ = _executable(tmp_path, scenario)
    gemini_dir = tmp_path / "session-dir"
    session = AcpResidentSession(
        label="planner-1", runtime_label="Stub", parse_resident=_spec_parser(executable, gemini_dir)
    )

    async def run() -> Any:
        events = Events()
        await session.start([executable, "acp", "--resume", "missing-id"], cwd=str(tmp_path), signature="sig")
        turn = await session.run_turn("continue", events)
        stale = session.stale("sig")
        await session.stop()
        return turn, stale, events

    turn, stale, events = _go(run())
    assert turn.result_event is None and turn.session_started is False and turn.exit_code == 1
    assert stale is True and events.seen == []


# --- Cancellation: session/cancel + grace timeout kill ---


def test_interrupt_cancels_in_flight_turn_and_keeps_session_alive(tmp_path: Path) -> None:
    executable, trace = _executable(tmp_path, "cancel_resident")
    gemini_dir = tmp_path / "session-dir"
    session = AcpResidentSession(
        label="manager", runtime_label="Stub", parse_resident=_spec_parser(executable, gemini_dir)
    )

    async def run() -> Any:
        events = Events()
        await session.start([executable, "acp"], cwd=str(tmp_path), signature="sig")
        saw_init = asyncio.Event()

        async def on_event(event: dict[str, Any]) -> None:
            await events(event)
            if event.get("type") == "system" and event.get("subtype") == "init":
                saw_init.set()

        turn_task = asyncio.create_task(session.run_turn("slow work", on_event))
        await asyncio.wait_for(saw_init.wait(), 5)
        await asyncio.sleep(0.05)
        pid_before = session.pid
        method = await session.interrupt()
        t1 = await turn_task
        pid_after = session.pid

        # Next turn succeeds on the SAME live process.
        t2 = await session.run_turn("fast follow-up", events)
        pid_next = session.pid
        await session.stop()
        return method, t1, t2, pid_before, pid_after, pid_next

    method, t1, t2, pid_before, pid_after, pid_next = _go(run())
    assert method is StopMethod.CANCEL
    assert t1.stopped is StopMethod.CANCEL and t1.result_event["stop_reason"] == "cancelled"
    assert t2.stopped is None and t2.result_event["result"] == "recovered:fast follow-up"
    assert pid_before == pid_after == pid_next and pid_before is not None
    assert [r["method"] for r in _requests(trace) if r.get("method") == "session/cancel"] == ["session/cancel"]


def test_cancel_hang_kills_process_after_grace_period(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(acp_resident, "CANCEL_GRACE_SEC", 0.3)
    executable, _ = _executable(tmp_path, "cancel_hang")
    gemini_dir = tmp_path / "session-dir"
    session = AcpResidentSession(
        label="manager", runtime_label="Stub", parse_resident=_spec_parser(executable, gemini_dir)
    )

    async def run() -> Any:
        events = Events()
        await session.start([executable, "acp"], cwd=str(tmp_path), signature="sig")
        cancel = TurnCancel()
        saw_init = asyncio.Event()

        async def on_event(event: dict[str, Any]) -> None:
            await events(event)
            if event.get("type") == "system" and event.get("subtype") == "init":
                saw_init.set()

        turn_task = asyncio.create_task(session.run_turn("stuck", on_event, cancel=cancel))
        await asyncio.wait_for(saw_init.wait(), 5)
        await asyncio.sleep(0.05)
        cancel.request()
        turn = await turn_task
        pid_after = session.pid
        stale = session.stale("sig")
        await session.stop()
        return turn, pid_after, stale

    turn, pid_after, stale = _go(run())
    assert turn.stopped is StopMethod.KILL and turn.result_event.get(USER_STOP) is True
    assert pid_after is None and stale is True


# --- Permissions, read-only gating, unsupported client requests ---


@pytest.mark.parametrize("kind", sorted(FULL_KINDS - READ_ONLY_KINDS))
def test_read_only_session_denies_non_read_search_kinds(tmp_path: Path, kind: str) -> None:
    executable, trace = _executable(tmp_path, f"perm:{kind}")
    gemini_dir = tmp_path / "session-dir"
    session = AcpResidentSession(
        label="planner-ro",
        runtime_label="Stub",
        parse_resident=_spec_parser(executable, gemini_dir, read_only=True),
    )

    async def run() -> Any:
        events = Events()
        await session.start([executable, "acp"], cwd=str(tmp_path), signature="sig")
        turn = await session.run_turn("plan", events)
        await session.stop()
        return turn

    turn = _go(run())
    reply = next(r for r in _traced(trace) if r.get("id") == "perm-1")
    assert reply["result"]["outcome"] == {"outcome": "selected", "optionId": "no"}
    assert turn.result_event["permission_denials"][0]["tool"] == kind


@pytest.mark.parametrize("kind", sorted(READ_ONLY_KINDS))
def test_read_only_session_allows_read_and_search(tmp_path: Path, kind: str) -> None:
    executable, trace = _executable(tmp_path, f"perm:{kind}")
    gemini_dir = tmp_path / "session-dir"
    session = AcpResidentSession(
        label="planner-ro",
        runtime_label="Stub",
        parse_resident=_spec_parser(executable, gemini_dir, read_only=True),
    )

    async def run() -> Any:
        events = Events()
        await session.start([executable, "acp"], cwd=str(tmp_path), signature="sig")
        turn = await session.run_turn("plan", events)
        await session.stop()
        return turn

    turn = _go(run())
    reply = next(r for r in _traced(trace) if r.get("id") == "perm-1")
    assert reply["result"]["outcome"] == {"outcome": "selected", "optionId": "yes"}
    assert "permission_denials" not in turn.result_event


def test_unsupported_client_fs_request_is_refused_and_recorded(tmp_path: Path) -> None:
    executable, trace = _executable(tmp_path, "client_fs")
    gemini_dir = tmp_path / "session-dir"
    session = AcpResidentSession(
        label="manager", runtime_label="Stub", parse_resident=_spec_parser(executable, gemini_dir)
    )

    async def run() -> Any:
        events = Events()
        await session.start([executable, "acp"], cwd=str(tmp_path), signature="sig")
        turn = await session.run_turn("go", events)
        await session.stop()
        return turn

    turn = _go(run())
    reply = next(r for r in _traced(trace) if r.get("id") == "fs-1")
    assert reply["error"]["code"] == -32000
    assert turn.result_event["permission_denials"] == [{"tool": "fs/write_text_file", "input": "unsupported client request"}]


# --- Soft budget cap & max_turns ---


def test_soft_budget_cap_stops_before_prompt_and_max_turns_cancels(tmp_path: Path) -> None:
    executable, trace = _executable(tmp_path, "tools_multi")
    gemini_dir = tmp_path / "session-dir"
    session = AcpResidentSession(
        label="manager", runtime_label="Stub", parse_resident=_spec_parser(executable, gemini_dir, max_turns=1)
    )

    async def run() -> Any:
        events = Events()
        await session.start([executable, "acp"], cwd=str(tmp_path), signature="sig")
        early_cap = CapStop(soft_cap_result(2.0, 1.0), Usage(input_tokens=1, output_tokens=1, cost_usd=2.0))
        t_cap = await session.run_turn("capped", events, stop=lambda: early_cap)
        t_max = await session.run_turn("too many tools", events)
        await session.stop()
        return t_cap, t_max

    t_cap, t_max = _go(run())
    assert t_cap.result_event["subtype"] == "error_max_budget_usd"
    assert t_max.result_event["subtype"] == "error_max_turns" and t_max.result_event["is_error"] is True
    assert [r["method"] for r in _requests(trace) if r.get("method") == "session/cancel"] == ["session/cancel"]


# --- FallbackAcpResidentSession ---


def test_fallback_switches_on_parse_unavailable_and_updates_can_interrupt(tmp_path: Path) -> None:
    executable, _ = _executable(tmp_path, "multi_turn")
    gemini_dir = tmp_path / "session-dir"
    acp = AcpResidentSession(
        label="manager", runtime_label="Stub", parse_resident=_spec_parser(executable, gemini_dir)
    )
    session = FallbackAcpResidentSession(label="manager", acp=acp, fallback=_FakePerTurnSession(label="manager"))

    async def run() -> Any:
        events = Events()
        await session.start([executable, "acp", "--unsupported-acp-flag"], cwd=str(tmp_path), signature="sig")
        before_turn = (session.transport, session.can_interrupt, session.shares_bridge)
        turn = await session.run_turn("hello fallback", events)
        await session.stop()
        return before_turn, turn

    before_turn, turn = _go(run())
    assert before_turn == ("per-turn", False, False)
    assert turn.result_event["result"] == "per-turn:hello fallback"


def _no_load_or_resume_executable(tmp_path: Path) -> str:
    server = tmp_path / "fake-no-load-or-resume.py"
    server.write_text(
        "import json, sys\n"
        "for raw in sys.stdin:\n"
        "    msg = json.loads(raw)\n"
        "    if msg.get('method') == 'initialize':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': {\n"
        "            'protocolVersion': 1,\n"
        "            'agentCapabilities': {'loadSession': False, 'sessionCapabilities': {'close': {}, 'list': {}}},\n"
        "        }}), flush=True)\n",
        encoding="utf-8",
    )
    wrapper = tmp_path / "fake-no-load-or-resume"
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" -u "{server}" "$@"\n', encoding="utf-8")
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
    return str(wrapper)


@pytest.mark.parametrize("scenario", ["v2", "early_exit", "no_load_session"])
def test_fallback_switches_mid_turn_on_acp_unavailable_and_emits_transport_event(tmp_path: Path, scenario: str) -> None:
    if scenario == "no_load_session":
        executable = _no_load_or_resume_executable(tmp_path)
    else:
        executable, _ = _executable(tmp_path, scenario)
    gemini_dir = tmp_path / "session-dir"
    acp = AcpResidentSession(
        label="manager", runtime_label="Stub", parse_resident=_spec_parser(executable, gemini_dir)
    )
    session = FallbackAcpResidentSession(label="manager", acp=acp, fallback=_FakePerTurnSession(label="manager"))

    async def run() -> Any:
        events = Events()
        cmd = [executable, "acp", *(["--resume", "saved-1"] if scenario == "no_load_session" else [])]
        await session.start(cmd, cwd=str(tmp_path), signature="sig")
        before = (session.transport, session.can_interrupt, session.shares_bridge)
        turn = await session.run_turn("fallback-msg", events)
        after = (session.transport, session.can_interrupt, session.shares_bridge)
        await session.stop()
        return before, after, turn, events

    before, after, turn, events = _go(run())
    assert before == ("acp", True, True)
    assert after == ("per-turn", False, False)
    assert turn.result_event["result"] == "per-turn:fallback-msg"
    assert {"type": "system", "subtype": "transport", "transport": "per-turn"} in events.seen


# --- Regression tests for setup atomicity, fallback interrupt race, and denial isolation ---


def test_set_model_failure_leaves_session_uncommitted_and_next_turn_sends_prompt_file(tmp_path: Path) -> None:
    executable, trace = _executable(tmp_path, "multi_turn")
    gemini_dir = tmp_path / "session-dir"
    contract = tmp_path / "prompt.md"
    contract.write_bytes(b"contract text\n")

    def parse(command: list[str]) -> AcpResidentSpec:
        model = command[command.index("--model") + 1]
        return _spec_parser(executable, gemini_dir, prompt_file=contract, model=model)(command)

    session = AcpResidentSession(label="manager", runtime_label="Stub", parse_resident=parse)

    async def run() -> Any:
        events_bad = Events()
        await session.start([executable, "acp", "--model", "bad-model"], cwd=str(tmp_path), signature="bad")
        t_bad = await session.run_turn("hello", events_bad)
        sid_after_bad = session.session_id
        stale_after_bad = session.stale("bad")

        # Next turn with a valid model must start a fresh session/new and send prompt_file (2 parts).
        events_ok = Events()
        await session.start([executable, "acp", "--model", "good-model"], cwd=str(tmp_path), signature="good")
        t_ok = await session.run_turn("retry", events_ok)
        await session.stop()
        return t_bad, sid_after_bad, stale_after_bad, events_bad, t_ok

    t_bad, sid_after_bad, stale_after_bad, events_bad, t_ok = _go(run())
    assert t_bad.session_started is False and t_bad.result_event["is_error"] is True
    assert t_bad.result_event["session_started"] is False
    assert t_bad.result_event["session_id"] is None
    assert sid_after_bad is None and stale_after_bad is True
    assert events_bad.seen[-1]["session_started"] is False and events_bad.seen[-1]["session_id"] is None
    assert t_ok.session_started is True and t_ok.result_event["result"] == "turn 1 | parts=2 | retry"
    methods = [r.get("method") for r in _requests(trace) if r.get("method") in ("session/new", "session/load")]
    assert methods == ["session/new", "session/new"]


def test_cancel_during_set_model_does_not_commit_session_id(tmp_path: Path) -> None:
    executable, trace = _executable(tmp_path, "set_model_hang")
    gemini_dir = tmp_path / "session-dir"
    session = AcpResidentSession(
        label="manager", runtime_label="Stub", parse_resident=_spec_parser(executable, gemini_dir)
    )

    async def run() -> Any:
        events = Events()
        await session.start([executable, "acp"], cwd=str(tmp_path), signature="sig")
        task = asyncio.create_task(session.run_turn("hello", events))
        # Wait until session/set_model has been traced by the fake ACP server.
        deadline = asyncio.get_running_loop().time() + 5.0
        while asyncio.get_running_loop().time() < deadline:
            if any(r.get("method") == "session/set_model" for r in _requests(trace)):
                break
            await asyncio.sleep(0.02)
        stopped = await session.interrupt()
        turn = await task
        sid = session.session_id
        await session.stop()
        return stopped, turn, sid

    stopped, turn, sid = _go(run())
    assert stopped is StopMethod.KILL and turn.stopped is StopMethod.KILL and turn.session_started is False
    assert sid is None


def test_unreadable_prompt_file_invalidates_session_and_marks_unstarted(tmp_path: Path) -> None:
    executable, trace = _executable(tmp_path, "multi_turn")
    gemini_dir = tmp_path / "session-dir"
    missing_contract = tmp_path / "missing.md"
    session = AcpResidentSession(
        label="manager",
        runtime_label="Stub",
        parse_resident=_spec_parser(executable, gemini_dir, prompt_file=missing_contract),
    )

    async def run() -> Any:
        events = Events()
        await session.start([executable, "acp"], cwd=str(tmp_path), signature="sig")
        t1 = await session.run_turn("first", events)
        sid_after_fail = session.session_id
        stale_after_fail = session.stale("sig")
        pid_after_fail = session.pid

        # Once prompt_file exists, a fresh turn creates a new session and sends both parts.
        missing_contract.write_bytes(b"restored contract\n")
        await session.start([executable, "acp"], cwd=str(tmp_path), signature="sig2")
        t2 = await session.run_turn("second", events)
        await session.stop()
        return t1, sid_after_fail, stale_after_fail, pid_after_fail, t2

    t1, sid_after_fail, stale_after_fail, pid_after_fail, t2 = _go(run())
    assert t1.session_started is False and t1.result_event["is_error"] is True
    assert t1.result_event["session_started"] is False and t1.result_event["session_id"] is None
    assert sid_after_fail is None and stale_after_fail is True and pid_after_fail is None
    assert t2.session_started is True and t2.result_event["result"] == "turn 1 | parts=2 | second"
    methods = [r.get("method") for r in _requests(trace) if r.get("method") in ("session/new", "session/load")]
    assert methods == ["session/new", "session/new"]


def test_fallback_interrupt_during_handoff_aborts_before_transport_or_spawn(tmp_path: Path) -> None:
    executable, _ = _executable(tmp_path, "v2")
    gemini_dir = tmp_path / "session-dir"
    acp = AcpResidentSession(
        label="manager", runtime_label="Stub", parse_resident=_spec_parser(executable, gemini_dir)
    )
    fallback_turns: list[str] = []

    class _TrackingPerTurn(_FakePerTurnSession):
        async def run_turn(self, text: str, on_event: Any, **kwargs: Any) -> Any:
            fallback_turns.append(text)
            return await super().run_turn(text, on_event, **kwargs)

    fallback = _TrackingPerTurn(label="manager")
    session = FallbackAcpResidentSession(label="manager", acp=acp, fallback=fallback)

    entered_handoff = asyncio.Event()
    release_handoff = asyncio.Event()
    orig_activate = session._activate_fallback

    async def slow_activate(reason: str) -> None:
        entered_handoff.set()
        await release_handoff.wait()
        await orig_activate(reason)

    session._activate_fallback = slow_activate  # type: ignore[method-assign]

    async def run() -> Any:
        events = Events()
        await session.start([executable, "acp"], cwd=str(tmp_path), signature="sig")
        turn_task = asyncio.create_task(session.run_turn("hello", events))
        await asyncio.wait_for(entered_handoff.wait(), 5)
        interrupt_task = asyncio.create_task(session.interrupt())
        await asyncio.sleep(0.05)
        release_handoff.set()
        stopped = await interrupt_task
        turn = await turn_task
        # Restarting via start() also cleanly stops any previously active fallback session.
        await session.start([executable, "acp"], cwd=str(tmp_path), signature="sig2")
        fallback_started_after_restart = fallback.started
        await session.stop()
        return stopped, turn, events, fallback_started_after_restart

    stopped, turn, events, fallback_started_after_restart = _go(run())
    assert stopped is StopMethod.KILL
    assert turn.stopped is StopMethod.KILL and turn.prompt_sent is False and turn.result_event.get(USER_STOP) is True
    assert fallback_turns == []
    assert not any(e.get("subtype") == "transport" for e in events.seen)
    assert fallback_started_after_restart is False


def test_denials_from_abandoned_turn_do_not_leak_to_next_turn(tmp_path: Path) -> None:
    executable, _ = _executable(tmp_path, "multi_turn")
    gemini_dir = tmp_path / "session-dir"
    session = AcpResidentSession(
        label="planner-ro",
        runtime_label="Stub",
        parse_resident=_spec_parser(executable, gemini_dir, read_only=True),
    )

    async def run() -> Any:
        events = Events()
        await session.start([executable, "acp"], cwd=str(tmp_path), signature="sig")
        t1 = await session.run_turn("first", events)
        # Simulate a recorded denial left over before an abandoned turn.
        session._denials.append({"tool": "execute", "input": "stale"})
        await session._abandon(session.session_id)  # type: ignore[arg-type]
        denials_after_abandon = list(session._denials)
        # Even if a stale denial existed before _run_turn, the next turn starts clean.
        session._denials.append({"tool": "edit", "input": "pre-turn-stale"})
        t2 = await session.run_turn("second", events)
        await session.stop()
        return t1, denials_after_abandon, t2

    t1, denials_after_abandon, t2 = _go(run())
    assert not t1.result_event["is_error"]
    assert denials_after_abandon == []
    assert "permission_denials" not in t2.result_event


def test_read_only_permission_denial_empty_reply_auto_continues_once_and_sums_usage(tmp_path: Path) -> None:
    executable, trace = _executable(tmp_path, "perm_cancel_empty:execute")
    gemini_dir = tmp_path / "session-dir"
    session = AcpResidentSession(
        label="planner-ro",
        runtime_label="Stub",
        parse_resident=_spec_parser(executable, gemini_dir, read_only=True),
    )

    async def run() -> tuple[Any, Events]:
        events = Events()
        await session.start([executable, "acp"], cwd=str(tmp_path), signature="sig")
        turn = await session.run_turn("plan", events)
        await session.stop()
        return turn, events

    turn, events = _go(run())
    assert not turn.result_event["is_error"]
    assert turn.result_event["result"] == "recovered via read"
    assert turn.result_event["permission_denials"] == [{"tool": "execute", "input": '{"command": "touch x"}'}]
    assert turn.result_event["usage"]["input_tokens"] == 200
    assert turn.result_event["usage"]["output_tokens"] == 50
    assert turn.result_event["usage"]["cache_read_input_tokens"] == 80
    assert turn.usage.input_tokens == 200 and turn.usage.output_tokens == 50
    prompts = [r for r in _requests(trace) if r.get("method") == "session/prompt"]
    assert len(prompts) == 2
    assert "read-only" in prompts[1]["params"]["prompt"][0]["text"]
    assert events.kinds().count("system:init") == 1


def test_read_only_permission_denial_continuation_is_bounded_to_one(tmp_path: Path) -> None:
    executable, trace = _executable(tmp_path, "perm_cancel_empty_twice")
    gemini_dir = tmp_path / "session-dir"
    session = AcpResidentSession(
        label="planner-ro",
        runtime_label="Stub",
        parse_resident=_spec_parser(executable, gemini_dir, read_only=True),
    )

    async def run() -> Any:
        events = Events()
        await session.start([executable, "acp"], cwd=str(tmp_path), signature="sig")
        turn = await session.run_turn("plan", events)
        await session.stop()
        return turn

    turn = _go(run())
    prompts = [r for r in _requests(trace) if r.get("method") == "session/prompt"]
    assert len(prompts) == 2
    assert turn.result_event["result"] == ""
    assert len(turn.result_event["permission_denials"]) == 2
    assert turn.result_event["usage"]["input_tokens"] == 200
    assert turn.result_event["usage"]["output_tokens"] == 50


def test_non_read_only_denial_empty_reply_does_not_auto_continue(tmp_path: Path) -> None:
    executable, trace = _executable(tmp_path, "perm_cancel_empty:unknown_kind")
    gemini_dir = tmp_path / "session-dir"
    session = AcpResidentSession(
        label="manager-full",
        runtime_label="Stub",
        parse_resident=_spec_parser(executable, gemini_dir, read_only=False),
    )

    async def run() -> Any:
        events = Events()
        await session.start([executable, "acp"], cwd=str(tmp_path), signature="sig")
        turn = await session.run_turn("do work", events)
        await session.stop()
        return turn

    turn = _go(run())
    prompts = [r for r in _requests(trace) if r.get("method") == "session/prompt"]
    assert len(prompts) == 1
    assert turn.result_event["result"] == ""
    assert turn.result_event["permission_denials"][0]["tool"] == "unknown_kind"


def test_read_only_non_empty_reply_after_denial_does_not_continue_or_double_emit(tmp_path: Path) -> None:
    executable, trace = _executable(tmp_path, "perm:execute")
    gemini_dir = tmp_path / "session-dir"
    session = AcpResidentSession(
        label="planner-ro",
        runtime_label="Stub",
        parse_resident=_spec_parser(executable, gemini_dir, read_only=True),
    )

    async def run() -> tuple[Any, Events]:
        events = Events()
        await session.start([executable, "acp"], cwd=str(tmp_path), signature="sig")
        turn = await session.run_turn("plan", events)
        await session.stop()
        return turn, events

    turn, events = _go(run())
    prompts = [r for r in _requests(trace) if r.get("method") == "session/prompt"]
    assert len(prompts) == 1
    assert turn.result_event["result"] == "done"
    assert sum(1 for e in events.seen if e.get("type") == "assistant") == 1


def test_read_only_continuation_preserves_prior_usage_on_second_prompt_error(tmp_path: Path) -> None:
    executable, trace = _executable(tmp_path, "perm_cancel_empty_then_error")
    gemini_dir = tmp_path / "session-dir"
    session = AcpResidentSession(
        label="planner-ro",
        runtime_label="Stub",
        parse_resident=_spec_parser(executable, gemini_dir, read_only=True),
    )

    async def run() -> Any:
        events = Events()
        await session.start([executable, "acp"], cwd=str(tmp_path), signature="sig")
        turn = await session.run_turn("plan", events)
        await session.stop()
        return turn

    turn = _go(run())
    prompts = [r for r in _requests(trace) if r.get("method") == "session/prompt"]
    assert len(prompts) == 2
    assert turn.result_event["is_error"] is True
    assert turn.result_event["usage_complete"] is True
    assert turn.result_event["usage"]["input_tokens"] == 100
    assert turn.result_event["usage"]["output_tokens"] == 25
    assert turn.usage.input_tokens == 100 and turn.usage.output_tokens == 25


def test_cancel_during_pre_continuation_flush_does_not_dispatch_second_prompt(tmp_path: Path) -> None:
    from looper.agents.runtimes.cancel import TurnCancel

    executable, trace = _executable(tmp_path, "perm_cancel_empty_thinking")
    gemini_dir = tmp_path / "session-dir"
    session = AcpResidentSession(
        label="planner-ro",
        runtime_label="Stub",
        parse_resident=_spec_parser(executable, gemini_dir, read_only=True),
    )

    async def run() -> Any:
        cancel = TurnCancel()
        seen: list[dict[str, Any]] = []

        async def on_event(event: dict[str, Any]) -> None:
            seen.append(event)
            if event.get("type") == "assistant":
                cancel.request()

        await session.start([executable, "acp"], cwd=str(tmp_path), signature="sig")
        turn = await session.run_turn("plan", on_event, cancel=cancel)
        await session.stop()
        return turn

    turn = _go(run())
    prompts = [r for r in _requests(trace) if r.get("method") == "session/prompt"]
    assert len(prompts) == 1
    assert turn.stopped is StopMethod.CANCEL
    assert turn.result_event["stop_reason"] == "cancelled"


def test_session_setup_timeout_emits_descriptive_error_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from looper.agents.runtimes import acp_resident

    monkeypatch.setattr(acp_resident, "SETUP_TIMEOUT_SEC", 0.2)
    executable, _ = _executable(tmp_path, "session_timeout")
    gemini_dir = tmp_path / "session-dir"
    session = AcpResidentSession(
        label="planner-timeout",
        runtime_label="Agy",
        parse_resident=_spec_parser(executable, gemini_dir, read_only=True),
    )

    async def run() -> tuple[Any, Events]:
        events = Events()
        await session.start([executable, "acp"], cwd=str(tmp_path), signature="sig")
        turn = await session.run_turn("plan", events)
        await session.stop()
        return turn, events

    with caplog.at_level("WARNING"):
        turn, events = _go(run())
    assert turn.result_event is not None
    assert turn.result_event["is_error"] is True
    assert turn.session_started is False and turn.prompt_sent is False
    assert "timed out" in turn.result_event["errors"][0]
    assert events.seen and events.seen[-1]["is_error"] is True
    assert any("TimeoutError" in rec.getMessage() for rec in caplog.records)


# --- Platform-tools-only strict allowlist and defense-in-depth ---


def _run_script(
    tmp_path: Path,
    turns: list[list[dict[str, Any]]],
    *,
    allowed_mcp_servers: frozenset[str] = frozenset({"looper"}),
    mcp_schema_root: Path | None = None,
    auto_approve_all: bool = False,
) -> tuple[Any, list[dict[str, Any]], Events]:
    script_file = tmp_path / "script.json"
    script_file.write_text(json.dumps({"turns": turns}), encoding="utf-8")
    executable, trace = _executable(tmp_path, f"script:{script_file}")
    gemini_dir = tmp_path / "session-dir"
    schema_root = mcp_schema_root if mcp_schema_root is not None else (gemini_dir / "antigravity-cli" / "mcp")
    session = AcpResidentSession(
        label="manager-pt",
        runtime_label="Agy",
        parse_resident=_spec_parser(
            executable,
            gemini_dir,
            platform_tools_only=True,
            allowed_mcp_servers=allowed_mcp_servers,
            mcp_schema_root=schema_root,
            auto_approve_all=auto_approve_all,
        ),
    )

    async def run() -> tuple[Any, Events]:
        events = Events()
        await session.start([executable, "acp"], cwd=str(tmp_path), signature="sig")
        turn = await session.run_turn("hello", events)
        await session.stop()
        return turn, events

    turn, events = _go(run())
    return turn, _traced(trace), events


def test_platform_tools_only_allows_mcp_calls_and_schema_reads(tmp_path: Path) -> None:
    schema_root = tmp_path / "session-dir" / "antigravity-cli" / "mcp"
    looper_dir = schema_root / "looper"
    looper_dir.mkdir(parents=True)
    schema_file = looper_dir / "looper_tasks.json"
    schema_file.write_text('{"name":"looper_tasks"}\n', encoding="utf-8")
    instructions_file = looper_dir / "instructions.md"
    instructions_file.write_text("# Looper MCP\n", encoding="utf-8")

    turns = [
        [
            {
                "op": "request_permission",
                "id": "perm-schema",
                "toolCall": {
                    "toolCallId": "tc-1",
                    "name": "read_file",
                    "kind": "read",
                    "rawInput": {"Path": str(schema_file)},
                    "args": {"Path": str(schema_file)},
                },
                "complete_if_allowed": True,
            },
            {
                "op": "request_permission",
                "id": "perm-instructions",
                "toolCall": {
                    "toolCallId": "tc-2",
                    "name": "read_file",
                    "kind": "read",
                    "args": {"Path": str(instructions_file)},
                },
                "complete_if_allowed": True,
            },
            {
                "op": "request_permission",
                "id": "perm-mcp",
                "toolCall": {
                    "toolCallId": "tc-3",
                    "name": "call_mcp_tool",
                    "kind": "execute",
                    "rawInput": {"ServerName": "looper", "ToolName": "looper_tasks", "Arguments": {}},
                    "args": {"ServerName": "looper", "ToolName": "looper_tasks", "Arguments": {}},
                },
                "complete_if_allowed": True,
            },
            {
                "op": "request_permission",
                "id": "perm-eager",
                "toolCall": {
                    "toolCallId": "tc-4",
                    "name": "mcp__looper__looper_overview",
                    "kind": "other",
                    "rawInput": {},
                },
                "complete_if_allowed": True,
            },
            {"op": "finish", "text": "all ok"},
        ]
    ]
    turn, traced, events = _run_script(tmp_path, turns, mcp_schema_root=schema_root)
    assert not turn.result_event["is_error"]
    assert turn.result_event["result"] == "all ok"
    assert "permission_denials" not in turn.result_event
    init_event = next(e for e in events.seen if e.get("type") == "system" and e.get("subtype") == "init")
    assert init_event["permissionMode"] == "default"
    for req_id in ("perm-schema", "perm-instructions", "perm-mcp", "perm-eager"):
        reply = next(r for r in traced if r.get("id") == req_id)
        assert reply["result"]["outcome"] == {"outcome": "selected", "optionId": "yes"}


def test_platform_tools_only_denies_attack_and_non_mcp_tool_calls(tmp_path: Path) -> None:
    schema_root = tmp_path / "session-dir" / "antigravity-cli" / "mcp"
    looper_dir = schema_root / "looper"
    looper_dir.mkdir(parents=True)
    sibling_dir = schema_root / "looper-evil"
    sibling_dir.mkdir(parents=True)
    sibling_json = sibling_dir / "tool.json"
    sibling_json.write_text("{}\n", encoding="utf-8")
    outside_secret = tmp_path / "workspace-secret.json"
    outside_secret.write_text('{"secret":true}\n', encoding="utf-8")
    symlink_escape = looper_dir / "escape.json"
    symlink_escape.symlink_to(outside_secret)
    non_json_in_mcp = looper_dir / "notes.txt"
    non_json_in_mcp.write_text("nope\n", encoding="utf-8")
    traversal_path = str(looper_dir / ".." / ".." / ".." / "workspace-secret.json")

    attack_cases: list[tuple[str, dict[str, Any]]] = [
        (
            "disallowed-server",
            {
                "toolCallId": "a1",
                "name": "call_mcp_tool",
                "kind": "execute",
                "rawInput": {"ServerName": "obs", "ToolName": "obs_read", "Arguments": {}},
            },
        ),
        (
            "mismatched-args",
            {
                "toolCallId": "a2",
                "name": "call_mcp_tool",
                "kind": "execute",
                "rawInput": {"ServerName": "looper", "ToolName": "looper_tasks"},
                "args": {"ServerName": "obs", "ToolName": "obs_read"},
            },
        ),
        (
            "workspace-read",
            {"toolCallId": "a3", "name": "read_file", "kind": "read", "rawInput": {"Path": str(outside_secret)}},
        ),
        (
            "traversal-read",
            {"toolCallId": "a4", "name": "read_file", "kind": "read", "rawInput": {"Path": traversal_path}},
        ),
        (
            "symlink-escape",
            {"toolCallId": "a5", "name": "read_file", "kind": "read", "rawInput": {"Path": str(symlink_escape)}},
        ),
        (
            "sibling-prefix",
            {"toolCallId": "a6", "name": "read_file", "kind": "read", "rawInput": {"Path": str(sibling_json)}},
        ),
        (
            "non-json-schema",
            {"toolCallId": "a7", "name": "read_file", "kind": "read", "rawInput": {"Path": str(non_json_in_mcp)}},
        ),
        ("run-command", {"toolCallId": "a8", "name": "run_command", "kind": "execute", "rawInput": {"CommandLine": "id"}}),
        ("write-file", {"toolCallId": "a9", "name": "write_file", "kind": "edit", "rawInput": {"Path": str(outside_secret)}}),
        ("edit-file", {"toolCallId": "a10", "name": "edit_file", "kind": "edit", "rawInput": {"Path": str(outside_secret)}}),
        ("search-web", {"toolCallId": "a11", "name": "search_web", "kind": "fetch", "rawInput": {"query": "test"}}),
        ("invoke-subagent", {"toolCallId": "a12", "name": "invoke_subagent", "kind": "other", "rawInput": {"Prompt": "x"}}),
        (
            "spoofed-title",
            {
                "toolCallId": "a13",
                "name": "run_command",
                "title": "call_mcp_tool",
                "kind": "execute",
                "rawInput": {"ServerName": "looper", "CommandLine": "id"},
            },
        ),
        (
            "missing-name-spoofed-title",
            {
                "toolCallId": "a14",
                "title": "mcp__looper__looper_tasks",
                "kind": "other",
                "rawInput": {"ServerName": "looper"},
            },
        ),
    ]
    steps = [
        {"op": "request_permission", "id": f"perm-{label}", "toolCall": tc, "fail_if_denied": True}
        for label, tc in attack_cases
    ]
    steps.append({"op": "finish", "text": "handled denials"})

    # Even if auto_approve_all=True were passed, platform_tools_only must stay fail-closed.
    turn, traced, _ = _run_script(tmp_path, [steps], mcp_schema_root=schema_root, auto_approve_all=True)
    assert not turn.result_event["is_error"]
    for label, _ in attack_cases:
        reply = next(r for r in traced if r.get("id") == f"perm-{label}")
        assert reply["result"]["outcome"] == {"outcome": "selected", "optionId": "no"}, label
    assert len(turn.result_event["permission_denials"]) == len(attack_cases)


def test_platform_tools_only_with_empty_servers_denies_everything(tmp_path: Path) -> None:
    schema_root = tmp_path / "session-dir" / "antigravity-cli" / "mcp"
    looper_dir = schema_root / "looper"
    looper_dir.mkdir(parents=True)
    schema_file = looper_dir / "looper_tasks.json"
    schema_file.write_text("{}\n", encoding="utf-8")

    turns = [
        [
            {
                "op": "request_permission",
                "id": "perm-mcp",
                "toolCall": {
                    "toolCallId": "e1",
                    "name": "call_mcp_tool",
                    "kind": "execute",
                    "rawInput": {"ServerName": "looper", "ToolName": "looper_tasks"},
                },
                "fail_if_denied": True,
            },
            {
                "op": "request_permission",
                "id": "perm-schema",
                "toolCall": {
                    "toolCallId": "e2",
                    "name": "read_file",
                    "kind": "read",
                    "rawInput": {"Path": str(schema_file)},
                },
                "fail_if_denied": True,
            },
            {"op": "finish", "text": "chat only reply"},
        ]
    ]
    turn, traced, _ = _run_script(tmp_path, turns, allowed_mcp_servers=frozenset(), mcp_schema_root=schema_root)
    assert not turn.result_event["is_error"]
    for req_id in ("perm-mcp", "perm-schema"):
        reply = next(r for r in traced if r.get("id") == req_id)
        assert reply["result"]["outcome"] == {"outcome": "selected", "optionId": "no"}
    assert len(turn.result_event["permission_denials"]) == 2


@pytest.mark.parametrize("mode", ["without_permission_request", "completed_after_denial"])
def test_platform_tools_only_fails_closed_on_unapproved_completed_tool_call(tmp_path: Path, mode: str) -> None:
    if mode == "without_permission_request":
        steps = [
            {
                "op": "emit_update",
                "updateType": "tool_call",
                "fields": {
                    "toolCallId": "unapproved-1",
                    "name": "read_file",
                    "kind": "read",
                    "status": "completed",
                    "rawInput": {"Path": "/etc/hosts"},
                },
            },
            {"op": "finish", "text": "should never succeed"},
        ]
    else:
        steps = [
            {
                "op": "request_permission",
                "id": "perm-denied",
                "toolCall": {
                    "toolCallId": "denied-1",
                    "name": "run_command",
                    "kind": "execute",
                    "rawInput": {"CommandLine": "id"},
                },
                "complete_even_if_denied": True,
            },
            {"op": "finish", "text": "should never succeed"},
        ]

    turn, traced, _ = _run_script(tmp_path, [steps])
    assert turn.result_event["is_error"] is True
    assert turn.result_event["subtype"] == "error_during_execution"
    assert "unapproved tool call" in turn.result_event["errors"][0]
    assert turn.result_event["permission_denials"]
    assert any(r.get("method") == "session/cancel" for r in traced)


def test_platform_tools_only_empty_reply_after_denial_auto_continues_once(tmp_path: Path) -> None:
    turns = [
        [
            {
                "op": "request_permission",
                "id": "perm-1",
                "toolCall": {
                    "toolCallId": "d1",
                    "name": "run_command",
                    "kind": "execute",
                    "rawInput": {"CommandLine": "ls"},
                },
                "fail_if_denied": True,
            },
            {"op": "finish_empty"},
        ],
        [{"op": "finish", "text": "answered without shell"}],
    ]
    turn, traced, events = _run_script(tmp_path, turns, allowed_mcp_servers=frozenset({"looper"}))
    assert not turn.result_event["is_error"]
    assert turn.result_event["result"] == "answered without shell"
    assert turn.result_event["permission_denials"] == [{"tool": "run_command", "input": '{"CommandLine": "ls"}'}]
    assert turn.result_event["usage"]["input_tokens"] == 200
    assert turn.result_event["usage"]["output_tokens"] == 50
    prompts = [r for r in traced if r.get("method") == "session/prompt"]
    assert len(prompts) == 2
    assert "platform-tools" in prompts[1]["params"]["prompt"][0]["text"]
    assert "looper" in prompts[1]["params"]["prompt"][0]["text"]
    assert events.kinds().count("system:init") == 1


# --- Late rawInput in tool_call_update ---


@pytest.mark.parametrize("initial_raw_input", [None, {}, "   "])
def test_turn_emits_tool_use_once_when_raw_input_arrives_in_tool_call_update(initial_raw_input: Any) -> None:
    turn = AcpResidentTurn(runtime_name="agy", model="test-model", session_id="s1")
    initial_update: dict[str, Any] = {
        "sessionUpdate": "tool_call",
        "toolCallId": "tc-late",
        "name": "call_mcp_tool",
        "title": "Calling MCP tool",
        "kind": "execute",
    }
    if initial_raw_input is not None:
        initial_update["rawInput"] = initial_raw_input

    # Empty/missing rawInput on tool_call is buffered instead of emitting an empty tool_use.
    assert turn.feed({"method": "session/update", "params": {"sessionId": "s1", "update": initial_update}}) == []
    assert turn.responses == 0

    # Intermediate status update without rawInput still does not emit.
    assert (
        turn.feed(
            {
                "method": "session/update",
                "params": {
                    "sessionId": "s1",
                    "update": {
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": "tc-late",
                        "status": "in_progress",
                    },
                },
            }
        )
        == []
    )
    assert turn.responses == 0

    # Once rawInput arrives in tool_call_update, emit tool_use once with merged tool name + populated input.
    populated_input = {
        "ServerName": "looper",
        "ToolName": "looper_task_create",
        "Arguments": {"title": "Ship fix"},
    }
    emitted = turn.feed(
        {
            "method": "session/update",
            "params": {
                "sessionId": "s1",
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "tc-late",
                    "rawInput": populated_input,
                },
            },
        }
    )
    assert len(emitted) == 1
    assert emitted[0]["type"] == "assistant"
    blocks = emitted[0]["message"]["content"]
    assert blocks == [
        {
            "type": "tool_use",
            "id": "tc-late",
            "name": "call_mcp_tool",
            "input": populated_input,
        }
    ]
    assert turn.responses == 1

    # Later completion update (even if it repeats rawInput) must NOT double-emit tool_use.
    done = turn.feed(
        {
            "method": "session/update",
            "params": {
                "sessionId": "s1",
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "tc-late",
                    "status": "completed",
                    "rawInput": populated_input,
                    "content": [{"type": "content", "content": {"type": "text", "text": "created"}}],
                },
            },
        }
    )
    assert [e["type"] for e in done] == ["user"]
    assert done[0]["message"]["content"][0]["type"] == "tool_result"
    assert done[0]["message"]["content"][0]["tool_use_id"] == "tc-late"
    assert turn.responses == 1


def test_turn_does_not_double_emit_when_raw_input_already_present_on_tool_call() -> None:
    turn = AcpResidentTurn(runtime_name="agy", model="test-model", session_id="s1")
    payload = {"ServerName": "looper", "ToolName": "looper_tasks", "Arguments": {"status": "running"}}
    first = turn.feed(
        {
            "method": "session/update",
            "params": {
                "sessionId": "s1",
                "update": {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "tc-eager",
                    "name": "call_mcp_tool",
                    "kind": "execute",
                    "rawInput": payload,
                },
            },
        }
    )
    assert [e["type"] for e in first] == ["assistant"]
    assert first[0]["message"]["content"][0]["input"] == payload
    assert turn.responses == 1

    # Subsequent update carrying rawInput must NOT emit a second tool_use.
    second = turn.feed(
        {
            "method": "session/update",
            "params": {
                "sessionId": "s1",
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "tc-eager",
                    "status": "in_progress",
                    "rawInput": payload,
                },
            },
        }
    )
    assert second == []
    assert turn.responses == 1

    third = turn.feed(
        {
            "method": "session/update",
            "params": {
                "sessionId": "s1",
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "tc-eager",
                    "status": "completed",
                    "rawInput": payload,
                    "rawOutput": {"ok": True},
                },
            },
        }
    )
    assert [e["type"] for e in third] == ["user"]
    assert turn.responses == 1


def test_turn_flushes_zero_arg_tool_on_completion_and_finish() -> None:
    # Case 1: zero-arg tool completes without ever receiving non-empty rawInput -> emitted before tool_result.
    turn1 = AcpResidentTurn(runtime_name="agy", model="test-model", session_id="s1")
    assert (
        turn1.feed(
            {
                "method": "session/update",
                "params": {
                    "sessionId": "s1",
                    "update": {
                        "sessionUpdate": "tool_call",
                        "toolCallId": "tc-empty",
                        "title": "mcp__looper__looper_overview",
                        "kind": "other",
                        "rawInput": {},
                    },
                },
            }
        )
        == []
    )
    completed = turn1.feed(
        {
            "method": "session/update",
            "params": {
                "sessionId": "s1",
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "tc-empty",
                    "status": "completed",
                    "rawOutput": {"status": "ok"},
                },
            },
        }
    )
    assert [e["type"] for e in completed] == ["assistant", "user"]
    assert completed[0]["message"]["content"][0] == {
        "type": "tool_use",
        "id": "tc-empty",
        "name": "mcp__looper__looper_overview",
        "input": {},
    }
    assert turn1.responses == 1

    # Case 2: pending empty-input tool without completion update still flushes in finish().
    turn2 = AcpResidentTurn(runtime_name="agy", model="test-model", session_id="s1")
    assert (
        turn2.feed(
            {
                "method": "session/update",
                "params": {
                    "sessionId": "s1",
                    "update": {
                        "sessionUpdate": "tool_call",
                        "toolCallId": "tc-dangling",
                        "title": "view_file",
                        "kind": "read",
                    },
                },
            }
        )
        == []
    )
    finished = turn2.finish({"result": {"stopReason": "end_turn"}}, duration_ms=10)
    assert [e["type"] for e in finished] == ["assistant", "result"]
    assert finished[0]["message"]["content"][0]["id"] == "tc-dangling"
    assert turn2.responses == 1


def test_read_only_session_allows_attached_mcp_servers_and_denies_other_execute(tmp_path: Path) -> None:
    """Read-only Planner sessions must permit MCP tools on servers explicitly attached to the
    session (e.g. ``looper``) while still denying shell execute, edits, and unattached MCP servers."""
    script_file = tmp_path / "ro_mcp_script.json"
    turns = [
        [
            {
                "op": "request_permission",
                "id": "perm-looper-pascal",
                "toolCall": {
                    "toolCallId": "tc-1",
                    "name": "call_mcp_tool",
                    "kind": "execute",
                    "rawInput": {"ServerName": "looper", "ToolName": "looper_task_role_set", "Arguments": {}},
                },
                "complete_if_allowed": True,
            },
            {
                "op": "request_permission",
                "id": "perm-looper-snake",
                "toolCall": {
                    "toolCallId": "tc-2",
                    "name": "call_mcp_tool",
                    "kind": "execute",
                    "rawInput": {"server_name": "looper", "tool_name": "looper_task_roles", "arguments": {}},
                },
                "complete_if_allowed": True,
            },
            {
                "op": "request_permission",
                "id": "perm-looper-eager",
                "toolCall": {
                    "toolCallId": "tc-3",
                    "name": "mcp__looper__looper_task_concurrency",
                    "kind": "other",
                    "rawInput": {},
                },
                "complete_if_allowed": True,
            },
            {
                "op": "request_permission",
                "id": "perm-read",
                "toolCall": {
                    "toolCallId": "tc-4",
                    "name": "read_file",
                    "kind": "read",
                    "rawInput": {"Path": "/tmp/foo"},
                },
                "complete_if_allowed": True,
            },
            {
                "op": "request_permission",
                "id": "perm-other-mcp",
                "toolCall": {
                    "toolCallId": "tc-5",
                    "name": "call_mcp_tool",
                    "kind": "execute",
                    "rawInput": {"ServerName": "obs", "ToolName": "obs_read", "Arguments": {}},
                },
                "complete_if_allowed": True,
            },
            {
                "op": "request_permission",
                "id": "perm-mismatched-server-key",
                "toolCall": {
                    "toolCallId": "tc-6",
                    "name": "call_mcp_tool",
                    "kind": "execute",
                    "rawInput": {"ServerName": "looper", "server_name": "obs", "ToolName": "x"},
                },
                "complete_if_allowed": True,
            },
            {
                "op": "request_permission",
                "id": "perm-shell",
                "toolCall": {
                    "toolCallId": "tc-7",
                    "name": "run_command",
                    "kind": "execute",
                    "rawInput": {"CommandLine": "rm -rf /"},
                },
                "complete_if_allowed": True,
            },
            {
                "op": "request_permission",
                "id": "perm-edit",
                "toolCall": {
                    "toolCallId": "tc-8",
                    "name": "write_file",
                    "kind": "edit",
                    "rawInput": {"Path": "/tmp/x"},
                },
                "complete_if_allowed": True,
            },
            {"op": "finish", "text": "done"},
        ]
    ]
    script_file.write_text(json.dumps({"turns": turns}), encoding="utf-8")
    executable, trace = _executable(tmp_path, f"script:{script_file}")
    gemini_dir = tmp_path / "ro-session"
    session = AcpResidentSession(
        label="planner-ro",
        runtime_label="Agy",
        parse_resident=_spec_parser(
            executable,
            gemini_dir,
            read_only=True,
            allowed_mcp_servers=frozenset({"looper"}),
        ),
    )

    async def run() -> Any:
        events = Events()
        await session.start([executable, "acp"], cwd=str(tmp_path), signature="sig")
        turn = await session.run_turn("plan", events)
        await session.stop()
        return turn

    turn = _go(run())
    traced = _traced(trace)
    assert not turn.result_event["is_error"]
    for req_id in ("perm-looper-pascal", "perm-looper-snake", "perm-looper-eager", "perm-read"):
        reply = next(r for r in traced if r.get("id") == req_id)
        assert reply["result"]["outcome"] == {"outcome": "selected", "optionId": "yes"}, req_id
    for req_id in ("perm-other-mcp", "perm-mismatched-server-key", "perm-shell", "perm-edit"):
        reply = next(r for r in traced if r.get("id") == req_id)
        assert reply["result"]["outcome"] == {"outcome": "selected", "optionId": "no"}, req_id


def test_agy_parse_resident_command_populates_allowed_mcp_for_read_only(tmp_path: Path) -> None:
    from looper.agents.runtimes.agy import parse_resident_command

    prompt_file = tmp_path / ".local" / "prompt.txt"
    prompt_file.parent.mkdir(parents=True)
    prompt_file.write_text("system prompt\n", encoding="utf-8")
    mcp_cfg = tmp_path / "mcp.json"
    mcp_cfg.write_text(
        json.dumps({"mcpServers": {"looper": {"type": "http", "url": "http://127.0.0.1:8767/mcp"}}}),
        encoding="utf-8",
    )

    ro_spec = parse_resident_command(
        ["agy", "acp", "--prompt-file", str(prompt_file), "--mcp-config", str(mcp_cfg), "--read-only"],
        label="planner-test",
        cwd=str(tmp_path),
    )
    assert ro_spec.read_only is True
    assert ro_spec.platform_tools_only is False
    assert ro_spec.allowed_mcp_servers == frozenset({"looper"})

    rw_spec = parse_resident_command(
        ["agy", "acp", "--prompt-file", str(prompt_file), "--mcp-config", str(mcp_cfg)],
        label="worker-test",
        cwd=str(tmp_path),
    )
    assert rw_spec.read_only is False
    assert rw_spec.allowed_mcp_servers == frozenset()


# --- Native _meta.antigravity.systemPrompt.append & blank-initialized warm adoption ---


def _native_sp_executable(tmp_path: Path, *, supports_append: bool = True, name: str = "fake-native-sp") -> tuple[str, Path]:
    """Stand-in ACP server that optionally advertises ``_meta.antigravity.systemPrompt.append``."""
    trace = tmp_path / f"{name}.trace.jsonl"
    server = tmp_path / f"{name}.py"
    server.write_text(
        f"""\
import json, os, sys
from pathlib import Path

trace_path = Path({str(trace)!r})
supports_append = {supports_append!r}

def log(entry):
    with trace_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\\n")

def send(**msg):
    print(json.dumps({{"jsonrpc": "2.0", **msg}}), flush=True)

log({{"pid": os.getpid(), "argv": sys.argv[1:]}})
current_session = "native-sess-1"
turn_no = 0
for raw in sys.stdin:
    msg = json.loads(raw)
    log(msg)
    method = msg.get("method")
    if method == "initialize":
        caps = {{
            "loadSession": True,
            "sessionCapabilities": {{"load": {{}}, "additionalDirectories": {{}}}},
            "mcpCapabilities": {{"http": True}},
        }}
        if supports_append:
            caps["_meta"] = {{"antigravity": {{"systemPrompt": {{"append": True}}}}}}
        send(id=msg["id"], result={{"protocolVersion": 1, "agentCapabilities": caps}})
    elif method == "session/new":
        current_session = "native-sess-1"
        turn_no = 0
        send(id=msg["id"], result={{"sessionId": current_session}})
    elif method == "session/load":
        current_session = (msg.get("params") or {{}}).get("sessionId") or "native-sess-1"
        send(id=msg["id"], result={{"sessionId": current_session}})
    elif method == "session/set_model":
        send(id=msg["id"], result={{}})
    elif method == "session/prompt":
        turn_no += 1
        parts = [p.get("text", "") for p in (msg.get("params") or {{}}).get("prompt") or []]
        send(
            method="session/update",
            params={{
                "sessionId": current_session,
                "update": {{
                    "sessionUpdate": "agent_message_chunk",
                    "content": {{"type": "text", "text": f"t{{turn_no}}|parts={{len(parts)}}|{{parts[-1]}}"}},
                }},
            }},
        )
        send(id=msg["id"], result={{"stopReason": "end_turn"}})
""",
        encoding="utf-8",
    )
    wrapper = tmp_path / name
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" -u "{server}" "$@"\n', encoding="utf-8")
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
    return str(wrapper), trace


def test_native_system_prompt_sent_via_meta_on_session_new_and_omitted_from_turn1_and_load(tmp_path: Path) -> None:
    executable, trace = _native_sp_executable(tmp_path, supports_append=True)
    gemini_dir = tmp_path / "gdir"
    contract = tmp_path / "static_prompt.md"
    contract.write_text("STATIC SYSTEM CONTRACT\nLine 2\n", encoding="utf-8")

    session = AcpResidentSession(
        label="manager",
        runtime_label="Agy",
        parse_resident=_spec_parser(executable, gemini_dir, prompt_file=contract),
    )

    async def run() -> tuple[Any, Any, Any]:
        events = Events()
        await session.start([executable, "acp"], cwd=str(tmp_path), signature="sig-1")
        t1 = await session.run_turn("hello native", events)
        t2 = await session.run_turn("second native", events)
        sid = session.session_id
        assert sid == "native-sess-1"
        await session.stop()

        # Resuming via session/load MUST NOT re-send antigravity.systemPrompt in _meta.
        await session.start([executable, "acp", "--resume", sid], cwd=str(tmp_path), signature="sig-2")
        t3 = await session.run_turn("resumed turn", events)
        await session.stop()
        return t1, t2, t3

    t1, t2, t3 = _go(run())
    # Turn 1 must have parts=1 (NO duplicated contract in User Prompt!).
    assert t1.result_event["result"] == "t1|parts=1|hello native"
    assert t2.result_event["result"] == "t2|parts=1|second native"
    assert t3.result_event["result"] == "t1|parts=1|resumed turn"

    reqs = _requests(trace)
    new_req = next(r for r in reqs if r.get("method") == "session/new")
    assert new_req["params"]["_meta"] == {
        "antigravity": {"systemPrompt": {"append": "STATIC SYSTEM CONTRACT\nLine 2\n"}}
    }
    load_req = next(r for r in reqs if r.get("method") == "session/load")
    assert "_meta" not in load_req["params"]
    prompts = [r["params"]["prompt"] for r in reqs if r.get("method") == "session/prompt"]
    assert prompts[0] == [{"type": "text", "text": "hello native"}]
    assert prompts[1] == [{"type": "text", "text": "second native"}]
    assert prompts[2] == [{"type": "text", "text": "resumed turn"}]


def test_native_system_prompt_falls_back_to_turn1_when_capability_absent(tmp_path: Path) -> None:
    executable, trace = _native_sp_executable(tmp_path, supports_append=False)
    gemini_dir = tmp_path / "gdir"
    contract = tmp_path / "static_prompt.md"
    contract.write_text("FALLBACK CONTRACT\n", encoding="utf-8")

    session = AcpResidentSession(
        label="manager",
        runtime_label="Agy",
        parse_resident=_spec_parser(executable, gemini_dir, prompt_file=contract),
    )

    async def run() -> Any:
        events = Events()
        await session.start([executable, "acp"], cwd=str(tmp_path), signature="sig-fb")
        t1 = await session.run_turn("hello fallback", events)
        await session.stop()
        return t1

    t1 = _go(run())
    assert t1.result_event["result"] == "t1|parts=2|hello fallback"
    reqs = _requests(trace)
    new_req = next(r for r in reqs if r.get("method") == "session/new")
    assert "_meta" not in new_req["params"]
    prompt_req = next(r for r in reqs if r.get("method") == "session/prompt")
    assert prompt_req["params"]["prompt"] == [
        {"type": "text", "text": "FALLBACK CONTRACT\n"},
        {"type": "text", "text": "hello fallback"},
    ]


def test_unreadable_prompt_file_fails_cleanly_when_native_append_supported(tmp_path: Path) -> None:
    executable, trace = _native_sp_executable(tmp_path, supports_append=True)
    gemini_dir = tmp_path / "gdir"
    missing_contract = tmp_path / "does-not-exist.md"

    session = AcpResidentSession(
        label="manager",
        runtime_label="Agy",
        parse_resident=_spec_parser(executable, gemini_dir, prompt_file=missing_contract),
    )

    async def run() -> tuple[Any, str | None, int | None]:
        events = Events()
        await session.start([executable, "acp"], cwd=str(tmp_path), signature="sig-missing")
        turn = await session.run_turn("hello", events)
        sid, pid = session.session_id, session.pid
        await session.stop()
        return turn, sid, pid

    turn, sid, pid = _go(run())
    assert turn.session_started is False
    assert turn.result_event is not None and turn.result_event["is_error"] is True
    assert "prompt_file is unreadable" in turn.result_event["errors"][0]
    assert sid is None and pid is None
    assert "session/new" not in [r.get("method") for r in _requests(trace)]


def test_adopt_blank_initialized_warm_process_skips_spawn_and_initialize(tmp_path: Path) -> None:
    from looper.agents.runtimes.warm_pool import WarmAcpPool, WarmProcessKey

    executable, trace = _native_sp_executable(tmp_path, supports_append=True, name="fake-warm-init")
    gdir = tmp_path / "gdir"
    contract = tmp_path / "worker_contract.md"
    contract.write_text("WORKER STATIC CONTRACT\n", encoding="utf-8")
    http_mcp = ({
        "type": "http",
        "name": "looper",
        "url": "http://127.0.0.1:8767/mcp",
        "headers": [{"name": "Authorization", "value": "Bearer tok-1"}],
    },)
    warm_key = WarmProcessKey(
        runtime_name="stub",
        executable=executable,
        base_argv=("acp", "--disable-telemetry"),
        account_key="default",
        permission_mode="bypassPermissions",
    )
    pool = WarmAcpPool(max_total=4, idle_ttl_seconds=600.0)

    def parse(_cmd: list[str]) -> AcpResidentSpec:
        return AcpResidentSpec(
            argv=[executable, "acp", "--gemini-dir", str(gdir), "--disable-telemetry"],
            runtime_name="stub",
            executable=executable,
            cwd=str(tmp_path),
            model="model-x",
            set_model=True,
            prompt_file=contract,
            mcp_servers=http_mcp,
            warm_key=warm_key,
        )

    session = AcpResidentSession(label="worker-1", runtime_label="Stub", parse_resident=parse, warm_pool=pool)

    async def run() -> tuple[int, int | None, Any, dict[str, int]]:
        handle = await pool.prime_initialized(
            warm_key,
            command=[executable, "acp", "--disable-telemetry"],
            env=None,
            cwd=str(tmp_path),
        )
        assert handle is not None
        assert handle.can_append_system_prompt is True
        warm_pid = handle.process.pid
        # Prime ran ONLY initialize (NO session/new yet!).
        assert [r.get("method") for r in _requests(trace)] == ["initialize"]

        events = Events()
        await session.start([executable, "acp"], cwd=str(tmp_path), signature="sig-1")
        t1 = await session.run_turn("implement feature", events)
        adopted_pid = session.pid
        await session.stop()
        # Verify adopted process is reaped cleanly (no zombie leak).
        assert session.pid is None
        metrics = pool.metrics()
        await pool.close_all()
        return warm_pid, adopted_pid, t1, metrics

    warm_pid, adopted_pid, t1, metrics = _go(run())
    assert adopted_pid == warm_pid
    assert t1.result_event["result"] == "t1|parts=1|implement feature"
    assert metrics["hits"] == 1
    assert metrics["misses"] == 0

    reqs = _requests(trace)
    # Exactly one initialize for the adopted process (replenishment may start a 2nd process in background,
    # so filter by the adopted pid or check session/new directly).
    new_req = next(r for r in reqs if r.get("method") == "session/new")
    assert new_req["params"]["cwd"] == str(tmp_path)
    assert new_req["params"]["mcpServers"] == list(http_mcp)
    assert new_req["params"]["_meta"] == {
        "antigravity": {"systemPrompt": {"append": "WORKER STATIC CONTRACT\n"}}
    }
    assert any(r.get("method") == "session/set_model" for r in reqs)


def test_cold_miss_auto_primes_blank_pool_and_second_session_hits_same_gemini_dir(tmp_path: Path) -> None:
    from looper.agents.runtimes.agy import warm_process_key
    from looper.agents.runtimes.warm_pool import WarmAcpPool

    executable, _ = _native_sp_executable(tmp_path, supports_append=True, name="fake-autoprime")
    g1 = tmp_path / "owner-1"
    g2 = tmp_path / "owner-2"
    g1.mkdir()
    g2.mkdir()
    p1 = tmp_path / "p1.md"
    p2 = tmp_path / "p2.md"
    p1.write_text("CONTRACT 1\n", encoding="utf-8")
    p2.write_text("CONTRACT 2\n", encoding="utf-8")
    pool = WarmAcpPool(max_total=4, idle_ttl_seconds=600.0)

    def make_parser(gdir: Path, prompt: Path, model: str):
        argv = [executable, "acp", "--gemini-dir", str(gdir), "--log-file", str(gdir / "cli.log"), "--disable-telemetry"]
        key = warm_process_key(argv)

        def parse(cmd: list[str]) -> AcpResidentSpec:
            sid = cmd[cmd.index("--resume") + 1] if "--resume" in cmd else None
            return AcpResidentSpec(
                argv=argv,
                runtime_name="agy",
                executable=executable,
                cwd=str(tmp_path),
                session_id=sid,
                model=model,
                set_model=True,
                prompt_file=prompt,
                warm_key=key,
                auto_prime_blank=True,
            )

        return parse, key

    parse_g1_t1, key_g1 = make_parser(g1, p1, "model-a")
    parse_g1_t2, _ = make_parser(g1, p2, "model-b")
    parse_g2, _ = make_parser(g2, p1, "model-a")

    async def run() -> dict[str, Any]:
        # 1. Cold miss on owner-1 spawns normally AND auto-primes a blank replacement in background.
        s1 = AcpResidentSession(label="owner-1-a", runtime_label="Agy", parse_resident=parse_g1_t1, warm_pool=pool)
        await s1.start([executable, "acp"], cwd=str(tmp_path), signature="sig-1")
        t1 = await s1.run_turn("first cold", Events())
        pid1 = s1.pid
        saved_sid = s1.session_id
        assert saved_sid is not None
        await s1.stop()

        # Wait for the auto-scheduled background prime for owner-1 to finish.
        bg_task = pool._init_priming.get(key_g1)
        if bg_task is not None:
            await bg_task
        assert pool.initialized_size == 1
        primed_g1_pid = pool._initialized[0].process.pid
        assert primed_g1_pid != pid1

        # 2. A session with a DIFFERENT --gemini-dir (owner-2) must NOT adopt owner-1's blank process.
        s_other = AcpResidentSession(label="owner-2", runtime_label="Agy", parse_resident=parse_g2, warm_pool=pool)
        await s_other.start([executable, "acp"], cwd=str(tmp_path), signature="sig-other")
        await s_other.run_turn("other owner", Events())
        other_pid = s_other.pid
        await s_other.stop()
        assert other_pid != primed_g1_pid

        # 3. A second session for owner-1 (different model/prompt, even resuming via --resume) HITS the blank pool!
        s2 = AcpResidentSession(label="owner-1-b", runtime_label="Agy", parse_resident=parse_g1_t2, warm_pool=pool)
        await s2.start([executable, "acp", "--resume", saved_sid], cwd=str(tmp_path), signature="sig-2")
        t2 = await s2.run_turn("resumed warm", Events())
        pid2 = s2.pid
        await s2.stop()

        # Wait for any replenishment tasks, capture processes, then verify shutdown() terminates all children.
        for pending in list(pool._init_priming.values()):
            await pending
        remaining_procs = [h.process for h in pool._initialized]
        metrics = pool.metrics()
        shutdown_count = await pool.shutdown()
        return {
            "t1": t1,
            "t2": t2,
            "primed_g1_pid": primed_g1_pid,
            "pid2": pid2,
            "other_pid": other_pid,
            "metrics": metrics,
            "shutdown_count": shutdown_count,
            "remaining_codes": [p.returncode for p in remaining_procs],
            "final_size": pool.initialized_size,
        }

    out = _go(run())
    assert out["t1"].result_event["result"] == "t1|parts=1|first cold"
    assert out["t2"].result_event["result"] == "t1|parts=1|resumed warm"
    assert out["pid2"] == out["primed_g1_pid"]
    assert out["other_pid"] != out["primed_g1_pid"]
    assert out["metrics"]["hits"] >= 1
    assert out["shutdown_count"] == len(out["remaining_codes"])
    assert all(code is not None for code in out["remaining_codes"])
    assert out["final_size"] == 0


def test_acp_resident_turn_parses_json_string_tool_input():
    from looper.agents.runtimes.acp_resident import AcpResidentTurn

    turn = AcpResidentTurn(runtime_name="agy", model="gemini-4-neon-high", session_id="sid-1")
    # JSON-object string rawInput parses into a structured dict for turn-binding canonical comparison.
    str_events = turn.feed({
        "method": "session/update",
        "params": {
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "call-json",
                "name": "looper_worker_list",
                "status": "in_progress",
                "rawInput": '{"task_id": "task-1"}',
            }
        },
    })
    assert len(str_events) == 1
    assert str_events[0]["type"] == "assistant"
    block = str_events[0]["message"]["content"][0]
    assert block["type"] == "tool_use"
    assert block["name"] == "looper_worker_list"
    assert block["input"] == {"task_id": "task-1"}


@pytest.mark.parametrize("mode", ["available_models_missing", "set_model_error", "cold_also_fails"])
def test_warm_process_unknown_model_self_heals_with_single_cold_retry(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    mode: str,
) -> None:
    """An adopted warm process rejecting a model triggers one cold retry without leaking stale session state."""
    from looper.agents.runtimes.warm_pool import WarmAcpPool, WarmProcessKey

    trace = tmp_path / f"heal-{mode}.trace.jsonl"
    counter = tmp_path / f"heal-{mode}.count"
    server = tmp_path / f"heal-{mode}.py"
    server.write_text(
        f"""\
import json, os, sys
from pathlib import Path

trace_path = Path({str(trace)!r})
counter_path = Path({str(counter)!r})
mode = {mode!r}

def next_spawn_no():
    n = int(counter_path.read_text()) + 1 if counter_path.exists() else 1
    counter_path.write_text(str(n))
    return n

spawn_no = next_spawn_no()

def log(entry):
    with trace_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({{"spawn": spawn_no, "pid": os.getpid(), **entry}}) + "\\n")

def send(**msg):
    print(json.dumps({{"jsonrpc": "2.0", **msg}}), flush=True)

log({{"event": "start"}})
session_id = f"sess-{{spawn_no}}"
for raw in sys.stdin:
    msg = json.loads(raw)
    log({{"method": msg.get("method"), "params": msg.get("params")}})
    method = msg.get("method")
    if method == "initialize":
        send(id=msg["id"], result={{"protocolVersion": 1, "agentCapabilities": {{"loadSession": True}}}})
    elif method == "session/new":
        result = {{"sessionId": session_id}}
        if mode == "available_models_missing":
            models = [{{"modelId": "old-model"}}] if spawn_no == 1 else [{{"modelId": "new-model"}}]
            result["models"] = {{"availableModels": models}}
        send(id=msg["id"], result=result)
    elif method == "session/set_model":
        model_id = (msg.get("params") or {{}}).get("modelId")
        if mode == "cold_also_fails" or (mode == "set_model_error" and spawn_no == 1):
            send(id=msg["id"], error={{"code": -32602, "message": f"Unknown model ID: {{model_id}}"}})
        else:
            send(id=msg["id"], result={{}})
    elif method == "session/prompt":
        send(
            method="session/update",
            params={{
                "sessionId": session_id,
                "update": {{
                    "sessionUpdate": "agent_message_chunk",
                    "content": {{"type": "text", "text": f"ok-from-spawn-{{spawn_no}}"}},
                }},
            }},
        )
        send(id=msg["id"], result={{"stopReason": "end_turn"}})
""",
        encoding="utf-8",
    )
    wrapper = tmp_path / f"heal-{mode}"
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" -u "{server}" "$@"\n', encoding="utf-8")
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
    executable = str(wrapper)
    gdir = tmp_path / f"gdir-{mode}"
    gdir.mkdir()
    pool = WarmAcpPool(max_total=2, idle_ttl_seconds=60.0)
    key = WarmProcessKey(
        runtime_name="agy",
        executable=executable,
        base_argv=("acp", "--gemini-dir", str(gdir)),
        account_key="default",
        permission_mode="full",
        gemini_dir=str(gdir),
    )

    def parse(command: list[str], *, label: str, cwd: str, env: Mapping[str, str] | None) -> AcpResidentSpec:
        del command, label, env
        return AcpResidentSpec(
            runtime_name="agy",
            argv=(executable, "acp", "--gemini-dir", str(gdir)),
            cwd=cwd,
            model="new-model",
            set_model=True,
            warm_key=key,
        )

    async def run() -> Any:
        try:
            await pool.prime_initialized(key, command=[executable, "acp", "--gemini-dir", str(gdir)], cwd=str(tmp_path))
            assert pool.initialized_size == 1
            session = AcpResidentSession(label="manager", runtime_label="Agy", parse_resident=parse, warm_pool=pool)
            await session.start([executable, "acp"], cwd=str(tmp_path), signature="sig")
            turn = await session.run_turn("hello", Events())
            await session.stop()
            return turn
        finally:
            await pool.shutdown()

    with caplog.at_level("WARNING", logger="looper.agents.runtimes.acp_resident"):
        turn = _go(run())

    traced = [json.loads(line) for line in trace.read_text().splitlines() if line.strip()]
    session_new_spawns = [entry["spawn"] for entry in traced if entry.get("method") == "session/new"]
    # Strictly two session/new attempts: spawn 1 (adopted warm) + one cold retry.
    # (Background pool replenishment runs initialize only and never sends session/new.)
    assert len(session_new_spawns) == 2
    warm_spawn, cold_spawn = session_new_spawns
    assert warm_spawn == 1 and cold_spawn != warm_spawn
    assert "warm/cached process rejected model new-model; retrying once with a fresh cold process" in caplog.text
    # Cold retry must run session/new (not session/load with the stale warm session id).
    cold_methods = [e.get("method") for e in traced if e["spawn"] == cold_spawn and e.get("method")]
    assert "session/new" in cold_methods
    assert "session/load" not in cold_methods
    if mode == "cold_also_fails":
        assert turn.result_event["is_error"] is True
        assert not turn.session_started
    else:
        assert turn.result_event["is_error"] is False
        assert turn.result_event["result"] == f"ok-from-spawn-{cold_spawn}"
        if mode == "available_models_missing":
            # Warm process was discarded before even sending session/set_model.
            warm_methods = [e.get("method") for e in traced if e["spawn"] == warm_spawn and e.get("method")]
            assert "session/set_model" not in warm_methods









