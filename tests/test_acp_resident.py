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


@pytest.mark.parametrize("scenario", ["v2", "early_exit", "no_load_session"])
def test_fallback_switches_mid_turn_on_acp_unavailable_and_emits_transport_event(tmp_path: Path, scenario: str) -> None:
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
