"""Codex app-server steering, against a protocol-speaking stand-in executable."""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from looper.agents.runtimes.channel import DeliveryResult

from fake_claude import fake_claude
from looper import child_env
from looper.agents.agent_settings import AgentType, AgentSettings, Launch
from looper.agents.bus import MessageBus
from looper.agents.message import MessageEnvelope, MessageType, planner_address, worker_address
from looper.agents.profile_registry import LegacyProviderSpec as ProviderSpec, RuntimeSpec
from tests.runtime_model_helpers import resolved_profile
from tests.test_agent_settings import _row
from looper.agents.runtimes import ApiProtocol, AuthKind, Capability
from looper.agents.runtimes.codex import CodexRuntime, CodexStream
from looper.agents.runtimes.codex_steer import CodexChannel, exec_events, exec_item
from looper.agents.room import MemberKind, RoomDelivery, RoomInput, RoomService, Seat
from looper.agents.tiers.worker import ConsumeStart, RunContext, WorkerConfig, WorkerPool
from tests.run_handle_support import ScriptedRun

CODEX = CodexRuntime()
TOTALS = {"inputTokens": 100, "cachedInputTokens": 30, "cacheWriteInputTokens": 10,
          "outputTokens": 20, "reasoningOutputTokens": 5}

_APP_SERVER = r'''
import json
import os
import sys
import time
from pathlib import Path

args = sys.argv[1:]
if args == ["--version"]:
    home = Path(os.environ["CODEX_HOME"])
    assert home.is_dir() and not any(home.iterdir()), "version probe needs an empty CODEX_HOME"
    print("codex-cli " + os.environ.get("FAKE_CODEX_VERSION", "0.162.0"))
    sys.exit(int(os.environ.get("FAKE_CODEX_VERSION_EXIT", "0")))
if "generate-json-schema" in args:
    home = Path(os.environ["CODEX_HOME"])
    assert home.is_dir() and not any(home.iterdir()), "schema probe needs an empty CODEX_HOME"
    with Path(os.environ["FAKE_CODEX_LOG"]).open("a") as stream:
        stream.write(json.dumps({"probe": "schema", "home": str(home), "empty": True}) + "\n")
    if os.environ.get("FAKE_CODEX_SCHEMA_FAIL"):
        sys.exit(1)
    out = Path(args[args.index("--out") + 1])
    out.mkdir(parents=True, exist_ok=True)
    if not os.environ.get("FAKE_CODEX_SCHEMA_MISSING"):
        (out / "ClientRequest.json").write_text(json.dumps({
            "method": "turn/start" if os.environ.get("FAKE_CODEX_NO_STEER") else "turn/steer"}))
    sys.exit(0)

mode = os.environ.get("FAKE_CODEX_MODE", "normal")
log = Path(os.environ["FAKE_CODEX_LOG"])

def record(value):
    with log.open("a") as stream:
        stream.write(json.dumps(value) + "\n")

def emit(value):
    print(json.dumps(value), flush=True)

def notify(method, **params):
    emit({"method": method, "params": {"threadId": "thread-1", "turnId": "turn-1", **params}})

def response(request, result):
    emit({"id": request["id"], "result": result})

def finish(text):
    if mode == "limits":
        for _ in range(3):
            notify("account/rateLimits/updated", rateLimits={"primary": {"usedPercent": 91, "windowDurationMins": 300}})
    notify("item/completed", item={"id": "command-1", "type": "commandExecution", "command": "sleep 1",
                                  "aggregatedOutput": "done\n", "exitCode": 0, "status": "completed"})
    notify("item/completed", item={"id": "answer-1", "type": "agentMessage", "text": text,
                                  "phase": "final_answer"})
    notify("thread/tokenUsage/updated", tokenUsage={"total": {
        "inputTokens": 100, "cachedInputTokens": 30, "cacheWriteInputTokens": 10,
        "outputTokens": 20, "reasoningOutputTokens": 5}})
    notify("turn/completed", turn={"id": "turn-1", "status": "completed", "error": None})

record({"argv": args})
if "exec" in args:
    record({"prompt": sys.stdin.read(), "instructions": (Path(os.environ["CODEX_HOME"]) / "AGENTS.md").read_text()})
    time.sleep(0.15)
    emit({"type": "thread.started", "thread_id": "thread-exec"})
    emit({"type": "item.completed", "item": {"id": "answer", "type": "agent_message", "text": json.dumps({
        "status": "completed", "summary": "exec prompt received"})}})
    emit({"type": "turn.completed", "usage": {}})
    sys.exit(0)

for line in sys.stdin:
    request = json.loads(line)
    record(request)
    method = request.get("method")
    if method == "initialize":
        if mode == "stall_initialize":
            continue
        if mode == "early":
            time.sleep(0.1)
        if mode == "eof_initialize":
            sys.exit(1)
        if mode == "initialize_error":
            emit({"id": request["id"], "error": {"code": -32600, "message": "initialize rejected"}})
        else:
            response(request, {})
    elif method == "thread/start":
        if mode == "thread_error":
            emit({"id": request["id"], "error": {"code": -32600, "message": "thread rejected"}})
        else:
            response(request, {"thread": {"id": "thread-1"}})
    elif method == "turn/start":
        if mode == "turn_error":
            emit({"id": request["id"], "error": {"code": -32600, "message": "turn rejected"}})
            continue
        response(request, {"turn": {"id": "turn-1"}})
        notify("turn/started", turn={"id": "turn-1"})
        if mode == "noise":
            print("not json", flush=True)
            print("[]", flush=True)
            print("null", flush=True)
            notify("item/agentMessage/delta", delta="not a final answer")
            notify("future/notification", data="ignored")
        notify("item/started", item={"id": "command-1", "type": "commandExecution", "command": "sleep 1",
                                    "aggregatedOutput": "", "exitCode": None, "status": "inProgress"})
        if mode == "crash":
            sys.exit(1)
        if mode == "server_request":
            emit({"id": 900, "method": "item/tool/requestUserInput", "params": {"question": "continue?"}})
        elif not mode.startswith("room_") and mode not in ("hold", "early", "steer_error", "ack_gate", "worker", "worker_steer_error", "steer_crash", "stall_steer"):
            finish("normal answer")
    elif method == "turn/steer":
        if mode == "steer_crash":
            sys.exit(1)
        if mode == "stall_steer":
            continue
        if request["params"]["expectedTurnId"] != "turn-1":
            emit({"id": request["id"], "error": {"code": -32600, "message": "wrong active turn"}})
            continue
        if mode == "ack_gate":
            gate = Path(os.environ["FAKE_CODEX_ACK_GATE"])
            deadline = time.monotonic() + 3
            while not gate.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
        if mode in ("steer_error", "worker_steer_error"):
            emit({"id": request["id"], "error": {"code": -32600, "message": "steer refused"}})
            if mode == "worker_steer_error":
                gate = Path(os.environ["FAKE_CODEX_FINISH_GATE"])
                deadline = time.monotonic() + 3
                while not gate.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                finish(json.dumps({"status": "completed", "summary": "steer was refused"}))
            else:
                finish("steer was refused")
        else:
            text = request["params"]["input"][0]["text"]
            response(request, {"turnId": "turn-1"})
            if mode == "room_end":
                sys.exit(1)
            if mode.startswith("room_"):
                if mode == "room_fallback":
                    notify("item/completed", item={"id": "command-1", "type": "commandExecution",
                                                  "command": "sleep 1", "exitCode": 0, "status": "completed"})
                gate = Path(os.environ["FAKE_CODEX_FINISH_GATE"])
                deadline = time.monotonic() + 3
                while not gate.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                if mode == "room_item":
                    for method in ("item/started", "item/completed"):
                        notify(method, item={"id": "room-user", "type": "userMessage",
                                             "content": [{"type": "text", "text": text}]})
                finish(json.dumps({"status": "completed", "summary": "done"}))
                continue
            notify("item/started", item={"id": "steer-user", "type": "userMessage", "content": [text]})
            finish(json.dumps({"status": "completed", "summary": "got: " + text}) if mode == "worker"
                   else "got: " + text)
    elif request.get("id") == 900:
        finish("server request answered")
'''


@pytest.fixture
def app_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[str, Path]:
    # The stand-in has explicit controls; they are not part of the production allowlist.
    monkeypatch.setattr(child_env, "_allowed", child_env._allowed | {
        "FAKE_CODEX_LOG", "FAKE_CODEX_MODE", "FAKE_CODEX_VERSION", "FAKE_CODEX_VERSION_EXIT",
        "FAKE_CODEX_SCHEMA_FAIL", "FAKE_CODEX_SCHEMA_MISSING", "FAKE_CODEX_NO_STEER",
        "FAKE_CODEX_ACK_GATE", "FAKE_CODEX_FINISH_GATE",
    })
    log = tmp_path / "requests.jsonl"
    monkeypatch.setenv("FAKE_CODEX_LOG", str(log))
    return fake_claude(tmp_path / "codex", _APP_SERVER), log


def _requests(log: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def _launch(executable: str, *, steer: bool = True) -> Launch:
    provider = ProviderSpec("provider", "fake", AuthKind.API_KEY, frozenset({ApiProtocol.OPENAI_RESPONSES}),
                            api_key="fake-key")
    capabilities = CODEX.capabilities | {Capability.STEER} if steer else CODEX.capabilities
    profile = resolved_profile("profile", "codex/test", RuntimeSpec("runtime", "codex", "codex", executable,
                                                                frozenset(capabilities)), provider, "gpt-5.5", "low")
    return Launch(AgentSettings(profile=profile), role=AgentType.TASK_MANAGER, use_id="task_manager")


@asynccontextmanager
async def _channel(executable: str, cwd: Path, *, keep_session: bool = False, effort: str = "low"):
    home = cwd / "channel-home"
    home.mkdir(exist_ok=True)
    process = await asyncio.create_subprocess_exec(executable, "app-server", cwd=cwd,
                                                   env={**os.environ, "CODEX_HOME": str(home)},
                                                   stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                   stderr=asyncio.subprocess.PIPE)
    channel = CodexChannel(process, model="gpt-5.5", effort=effort, cwd=str(cwd), keep_session=keep_session)
    try:
        yield channel, process
    finally:
        channel.end_input()
        try:
            await asyncio.wait_for(process.wait(), 3)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()


async def _collect(channel: CodexChannel) -> list[dict[str, Any]]:
    events = []
    async for event in channel.events():
        events.append(event)
        if event["type"] == "result":
            channel.end_input()
    return events


async def _wait_request(log: Path, method: str) -> dict[str, Any]:
    async with asyncio.timeout(3):
        while True:
            for request in _requests(log):
                if request.get("method") == method:
                    return request
            await asyncio.sleep(0.01)


def _blocks(events: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [block for event in events if event["type"] in ("assistant", "user")
            for block in event["message"]["content"] if block["type"] == kind]


@pytest.mark.parametrize(("item", "expected"), [
    ({"type": "agentMessage", "text": "answer", "phase": "final_answer"},
     {"type": "agent_message", "text": "answer"}),
    ({"type": "reasoning", "summary": [{"text": "one"}], "content": [{"text": "two"}]},
     {"type": "reasoning", "text": "one\ntwo"}),
    ({"type": "reasoning", "summary": ["one"], "content": ["two"]},
     {"type": "reasoning", "text": "one\ntwo"}),
    ({"type": "commandExecution", "command": "pwd", "aggregatedOutput": "/tmp", "exitCode": 0,
      "status": "completed"}, {"type": "command_execution", "command": "pwd", "aggregated_output": "/tmp",
                                  "exit_code": 0, "status": "completed"}),
    ({"type": "commandExecution", "command": "pwd", "aggregatedOutput": "", "exitCode": None,
      "status": "inProgress"}, {"type": "command_execution", "command": "pwd", "aggregated_output": "",
                                   "exit_code": None, "status": "in_progress"}),
    ({"type": "commandExecution", "command": "pwd", "aggregatedOutput": "denied", "exitCode": None,
      "status": "declined"}, {"type": "command_execution", "command": "pwd", "aggregated_output": "denied",
                                 "exit_code": None, "status": "failed"}),
    ({"type": "fileChange", "changes": [{"path": "a.py", "kind": {"type": "add"}},
                                            {"path": "b.py", "kind": {"type": "delete"}},
                                            {"path": "c.py", "kind": {"type": "update", "move_path": None}}],
      "status": "completed"}, {"type": "file_change", "changes": [{"path": "a.py", "kind": "add"},
                                                                     {"path": "b.py", "kind": "delete"},
                                                                     {"path": "c.py", "kind": "update"}],
                                 "status": "completed"}),
    ({"type": "mcpToolCall", "server": "docs", "tool": "read", "arguments": {"path": "a"},
      "result": {"content": [{"type": "text", "text": "ok"}]}, "error": None, "status": "completed"},
     {"type": "mcp_tool_call", "server": "docs", "tool": "read", "arguments": {"path": "a"},
      "result": {"content": [{"type": "text", "text": "ok"}]}, "error": None, "status": "completed"}),
    ({"type": "webSearch", "query": "a query"}, {"type": "web_search", "query": "a query"}),
    ({"type": "plan", "text": "do this"}, {"type": "todo_list", "items": [{"text": "do this", "completed": False}]}),
    ({"type": "futureItem", "data": {"x": 1}}, {"type": "future_item", "data": {"x": 1}}),
    ({"type": "userMessage", "content": [{"type": "text", "text": "private steer"}]},
     {"type": "user_message", "text": "private steer"}),
])
def test_exec_item_conversion(item: dict[str, Any], expected: dict[str, Any] | None) -> None:
    source = {"id": "item-1", **item}
    assert exec_item(source) == ({"id": "item-1", **expected} if expected is not None else None)


@pytest.mark.parametrize(("method", "params", "expected"), [
    ("turn/started", {"turn": {"id": "turn-1"}}, [{"type": "turn.started"}]),
    ("item/started", {"item": {"id": "x", "type": "webSearch", "query": "q"}},
     [{"type": "item.started", "item": {"id": "x", "type": "web_search", "query": "q"}}]),
    ("item/completed", {"item": {"id": "x", "type": "agentMessage", "text": "ok"}},
     [{"type": "item.completed", "item": {"id": "x", "type": "agent_message", "text": "ok"}}]),
    ("item/completed", {"item": {"id": "x", "type": "userMessage", "content": []}},
     [{"type": "item.completed", "item": {"id": "x", "type": "user_message", "text": ""}}]),
    ("turn/completed", {"turn": {"status": "failed", "error": {"message": "failure"}}},
     [{"type": "turn.failed", "error": {"message": "failure"}}]),
    ("turn/completed", {"turn": {"status": "interrupted", "error": None}},
     [{"type": "turn.failed", "error": {"message": "the turn was interrupted"}}]),
    ("error", {"error": {"message": "retry"}, "willRetry": True}, [{"type": "error", "message": "retry"}]),
    ("item/agentMessage/delta", {"delta": "discard"}, []),
    ("account/rateLimits/updated", {}, []),
    ("future/notification", {}, []),
])
def test_exec_events_conversion(method: str, params: dict[str, Any], expected: list[dict[str, Any]]) -> None:
    assert exec_events(method, {"threadId": "thread-1", "turnId": "turn-1", **params}, TOTALS) == expected


def test_app_server_usage_is_identical_to_exec_running_totals() -> None:
    converted = exec_events("turn/completed", {"turn": {"status": "completed", "error": None}}, TOTALS)
    raw = {"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 30,
                                                "cache_write_input_tokens": 10, "output_tokens": 20}}
    assert converted == [raw]
    assert CodexStream(model="gpt-5.5").translate(converted[0]) == CodexStream(model="gpt-5.5").translate(raw)
    usage, result = CodexStream(model="gpt-5.5").translate(converted[0])
    assert usage["usage"]["input_tokens"] == 60
    assert result["modelUsage"]["gpt-5.5"]["outputTokens"] == 20


@pytest.mark.parametrize("mode", ["normal", "noise"])
def test_channel_normal_run_and_ignored_noise(app_server: tuple[str, Path], tmp_path: Path,
                                            monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    executable, log = app_server
    monkeypatch.setenv("FAKE_CODEX_MODE", mode)

    async def run() -> list[dict[str, Any]]:
        async with _channel(executable, tmp_path) as (channel, process):
            await channel.start("the prompt")
            assert not log.exists() or not any(r.get("method") == "thread/start" for r in _requests(log))
            events = await asyncio.wait_for(_collect(channel), 3)
            channel.end_input()
            assert await process.wait() == 0
            return events

    events = asyncio.run(run())
    assert events[0] == {"type": "system", "subtype": "init", "session_id": "thread-1", "runtime": "codex"}
    assert [b["id"] for b in _blocks(events, "tool_use")] == ["command-1"]
    assert [b["content"] for b in _blocks(events, "tool_result")] == ["done\n"]
    assert [b["text"] for b in _blocks(events, "text")] == ["normal answer"]
    assert [e["type"] for e in events[-2:]] == ["usage", "result"]
    assert events[-1]["result"] == "normal answer" and not events[-1]["is_error"]
    requests = _requests(log)
    methods = [r.get("method") for r in requests if "method" in r]
    assert methods == ["initialize", "initialized", "thread/start", "turn/start"]
    initialize = next(r for r in requests if r.get("method") == "initialize")
    assert initialize["params"] == {"clientInfo": {"name": "looper", "title": None, "version": "0"}}
    thread = next(r for r in requests if r.get("method") == "thread/start")
    assert thread["params"] == {"cwd": str(tmp_path), "model": "gpt-5.5", "approvalPolicy": "never",
                                "sandbox": "danger-full-access", "ephemeral": True}
    turn = next(r for r in requests if r.get("method") == "turn/start")
    assert turn["params"] == {"threadId": "thread-1", "input": [{"type": "text", "text": "the prompt"}],
                              "effort": "low"}


@pytest.mark.parametrize("early", [False, True])
def test_steer_waits_for_active_turn_and_uses_its_id(app_server: tuple[str, Path], tmp_path: Path,
                                                  monkeypatch: pytest.MonkeyPatch, early: bool) -> None:
    executable, log = app_server
    monkeypatch.setenv("FAKE_CODEX_MODE", "early" if early else "hold")

    async def run() -> list[dict[str, Any]]:
        async with _channel(executable, tmp_path, keep_session=True) as (channel, _):
            await channel.start("prompt")
            reading = asyncio.create_task(_collect(channel))
            if not early:
                await _wait_request(log, "turn/start")
            await asyncio.wait_for(channel.send("include HERON", uuid="ignored-uuid"), 3)
            return await asyncio.wait_for(reading, 3)

    events = asyncio.run(run())
    assert events[-1]["result"] == "got: include HERON"
    steer = next(r for r in _requests(log) if r.get("method") == "turn/steer")
    assert steer["params"] == {"threadId": "thread-1", "expectedTurnId": "turn-1",
                               "input": [{"type": "text", "text": "include HERON"}]}
    assert next(r for r in _requests(log) if r.get("method") == "thread/start")["params"]["ephemeral"] is False
    assert not any(e.get("subtype") == "codex_item" for e in events)


def test_send_returns_only_after_server_accepts(app_server: tuple[str, Path], tmp_path: Path,
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    executable, log = app_server
    gate = tmp_path / "accept-steer"
    monkeypatch.setenv("FAKE_CODEX_MODE", "ack_gate")
    monkeypatch.setenv("FAKE_CODEX_ACK_GATE", str(gate))

    async def run() -> None:
        async with _channel(executable, tmp_path) as (channel, _):
            await channel.start("prompt")
            reading = asyncio.create_task(_collect(channel))
            sending = asyncio.create_task(channel.send("wait for acceptance"))
            await _wait_request(log, "turn/steer")
            assert not sending.done()
            gate.touch()
            await asyncio.wait_for(sending, 3)
            assert (await asyncio.wait_for(reading, 3))[-1]["result"] == "got: wait for acceptance"

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["hold", "steer_error", "steer_crash"])
def test_send_from_tool_event_reads_the_server_reply(app_server: tuple[str, Path], tmp_path: Path,
                                                    monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    executable, log = app_server
    monkeypatch.setenv("FAKE_CODEX_MODE", mode)

    async def run() -> list[dict[str, Any]]:
        async with _channel(executable, tmp_path) as (channel, _):
            await channel.start("prompt")
            events = []
            async with asyncio.timeout(3):
                async for event in channel.events():
                    events.append(event)
                    if _blocks([event], "tool_use"):
                        # The Worker flushes queued room input here, while events() is suspended.
                        if mode == "steer_error":
                            with pytest.raises(RuntimeError, match="steer refused"):
                                await channel.send("queued room message")
                        else:
                            expected = DeliveryResult.ACCEPTED if mode == "hold" else DeliveryResult.UNKNOWN
                            assert await channel.send("queued room message") is expected
                    if event["type"] == "result":
                        channel.end_input()
            return events

    events = asyncio.run(run())
    assert len([r for r in _requests(log) if r.get("method") == "turn/steer"]) == 1
    if mode == "steer_crash":
        assert not any(e["type"] == "result" for e in events)
    else:
        assert [b["content"] for b in _blocks(events, "tool_result")] == ["done\n"]
        assert events[-1]["result"] == ("got: queued room message" if mode == "hold" else "steer was refused")


def test_send_after_turn_completed_is_refused_without_writing(app_server: tuple[str, Path], tmp_path: Path) -> None:
    executable, log = app_server

    async def run() -> None:
        async with _channel(executable, tmp_path) as (channel, _):
            await channel.start("prompt")
            events = channel.events()
            async for event in events:
                if event["type"] == "result":
                    with pytest.raises(RuntimeError, match="no active turn"):
                        await channel.send("too late")
                    channel.end_input()
            with pytest.raises(RuntimeError, match="the Codex run has ended"):
                await channel.send("after EOF")

    asyncio.run(run())
    assert not any(r.get("method") == "turn/steer" for r in _requests(log))


def test_closing_events_releases_the_stdout_reader(app_server: tuple[str, Path], tmp_path: Path,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    executable, _ = app_server
    monkeypatch.setenv("FAKE_CODEX_MODE", "hold")

    async def run() -> None:
        async with _channel(executable, tmp_path) as (channel, _), asyncio.timeout(3):
            await channel.start("prompt")
            tasks = asyncio.all_tasks()
            events = channel.events()
            async for event in events:
                if _blocks([event], "tool_use"):
                    break
            await events.aclose()
            with pytest.raises(RuntimeError, match="the Codex run has ended"):
                await channel.send("after closing events")
            assert asyncio.all_tasks() <= tasks

    asyncio.run(run())


def test_steer_server_error_is_returned_to_sender(app_server: tuple[str, Path], tmp_path: Path,
                                                monkeypatch: pytest.MonkeyPatch) -> None:
    executable, _ = app_server
    monkeypatch.setenv("FAKE_CODEX_MODE", "steer_error")

    async def run() -> None:
        async with _channel(executable, tmp_path) as (channel, _):
            await channel.start("prompt")
            reading = asyncio.create_task(_collect(channel))
            with pytest.raises(RuntimeError, match="steer refused"):
                await channel.send("rejected")
            await asyncio.wait_for(reading, 3)

    asyncio.run(run())


def test_crash_mid_turn_has_no_result_and_late_send_fails(app_server: tuple[str, Path], tmp_path: Path,
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    executable, _ = app_server
    monkeypatch.setenv("FAKE_CODEX_MODE", "crash")

    async def run() -> None:
        async with _channel(executable, tmp_path) as (channel, process):
            await channel.start("prompt")
            events = await asyncio.wait_for(_collect(channel), 3)
            assert not any(event["type"] == "result" for event in events)
            assert _blocks(events, "tool_use")
            assert await process.wait() == 1
            with pytest.raises((RuntimeError, BrokenPipeError)):
                await channel.send("after crash")

    asyncio.run(run())


def test_server_request_gets_error_response_and_system_event(app_server: tuple[str, Path], tmp_path: Path,
                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    executable, log = app_server
    monkeypatch.setenv("FAKE_CODEX_MODE", "server_request")

    async def run() -> list[dict[str, Any]]:
        async with _channel(executable, tmp_path) as (channel, _):
            await channel.start("prompt")
            return await asyncio.wait_for(_collect(channel), 3)

    events = asyncio.run(run())
    assert {"type": "system", "subtype": "codex_server_request", "method": "item/tool/requestUserInput"} in events
    assert next(r for r in _requests(log) if r.get("id") == 900) == {
        "id": 900, "error": {"code": -32601, "message": "Looper runs Codex without interactive requests"}}
    assert events[-1]["result"] == "server request answered"


@pytest.mark.parametrize(("mode", "message", "methods"), [
    ("initialize_error", "initialize rejected", ["initialize"]),
    ("thread_error", "thread rejected", ["initialize", "initialized", "thread/start"]),
    ("turn_error", "turn rejected", ["initialize", "initialized", "thread/start", "turn/start"]),
    ("eof_initialize", "", ["initialize"]),
])
def test_handshake_failure_emits_one_error_and_never_retries(app_server: tuple[str, Path], tmp_path: Path,
                                                           monkeypatch: pytest.MonkeyPatch, mode: str,
                                                           message: str, methods: list[str]) -> None:
    executable, log = app_server
    monkeypatch.setenv("FAKE_CODEX_MODE", mode)

    async def run() -> list[dict[str, Any]]:
        async with _channel(executable, tmp_path) as (channel, _):
            await channel.start("prompt")
            return await asyncio.wait_for(_collect(channel), 3)

    events = asyncio.run(run())
    results = [event for event in events if event["type"] == "result"]
    assert len(results) == 1
    assert results[0]["subtype"] == "error_during_execution" and results[0]["is_error"]
    assert results[0]["result"] == ""
    assert len(results[0]["errors"]) == 1 and results[0]["errors"][0].startswith("Codex app-server: ")
    assert message in results[0]["errors"][0]
    assert [r["method"] for r in _requests(log) if "method" in r] == methods


@pytest.mark.parametrize("session", [False, True])
def test_steer_command_reuses_run_home_and_only_effort_args(tmp_path: Path, session: bool) -> None:
    launch = _launch("fake-codex")
    prompt_file = tmp_path / ".local" / "prompts" / "worker.md"
    prompt_file.parent.mkdir(parents=True)
    prompt_file.write_text("Worker system instructions")
    session_dir = tmp_path / "session" if session else None
    run = CODEX.run_command("fake-codex", cwd=tmp_path, prompt_file=prompt_file, launch=launch,
                           session_dir=session_dir)
    steer = CODEX.steer_command("fake-codex", cwd=tmp_path, prompt_file=prompt_file, launch=launch,
                               session_dir=session_dir)
    assert steer == ["env", run[1], "fake-codex", "app-server", "-c", 'model_reasoning_effort="low"']
    assert not any(arg in steer for arg in ("exec", "--json", "-m", "--add-dir", "--ephemeral"))
    home = Path(steer[1].removeprefix("CODEX_HOME="))
    if session:
        assert home == session_dir
    assert (home / "config.toml").is_file()
    assert "Worker system instructions" in (home / "AGENTS.md").read_text()


@pytest.mark.parametrize(("variable", "value", "steer"), [
    ("FAKE_CODEX_VERSION", "0.162.0", True),
    ("FAKE_CODEX_VERSION", "0.161.9", False),
    ("FAKE_CODEX_SCHEMA_FAIL", "1", False),
    ("FAKE_CODEX_NO_STEER", "1", False),
    ("FAKE_CODEX_SCHEMA_MISSING", "1", False),
    ("FAKE_CODEX_VERSION_EXIT", "1", False),
])
def test_probe_requires_version_and_schema(app_server: tuple[str, Path], monkeypatch: pytest.MonkeyPatch,
                                           variable: str, value: str, steer: bool) -> None:
    monkeypatch.setenv(variable, value)
    probe = CODEX.probe(app_server[0])
    assert (Capability.STEER in probe.capabilities) is steer
    assert Capability.STEER not in CODEX.capabilities
    schemas = [r for r in _requests(app_server[1]) if r.get("probe") == "schema"]
    if (variable == "FAKE_CODEX_VERSION" and value == "0.161.9") or variable == "FAKE_CODEX_VERSION_EXIT":
        assert not schemas
    else:
        assert len(schemas) == 1 and schemas[0]["empty"]
        assert not Path(schemas[0]["home"]).exists()


def test_missing_executable_has_no_steer(tmp_path: Path) -> None:
    assert Capability.STEER not in CODEX.probe(str(tmp_path / "not-installed")).capabilities


@pytest.mark.parametrize(("steer", "reject"), [
    pytest.param(True, False, id="accepted-steer"),
    pytest.param(False, False, id="exec-fallback"),
    pytest.param(True, True, id="rejected-steer-finishes"),
])
def test_worker_bus_input_uses_detected_steering_capability(agent_db: Any, app_server: tuple[str, Path],
                                                          tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                          steer: bool, reject: bool) -> None:
    executable, log = app_server
    finish_gate = tmp_path / "finish-after-rejection"
    monkeypatch.setenv("FAKE_CODEX_MODE", "worker_steer_error" if reject else "worker")
    monkeypatch.setenv("FAKE_CODEX_FINISH_GATE", str(finish_gate))
    launch = _launch(executable, steer=steer)
    profile = _row(launch.profile)
    from looper.db import profile_registry

    monkeypatch.setattr(profile_registry, "get_api_key", AsyncMock(return_value="fake-key"))
    model = launch.profile.resolved_model.model
    monkeypatch.setattr(profile_registry, "list_models", AsyncMock(return_value=[
        {**asdict(model), "protocol": model.protocol.value}]))
    agent_db.list_layers.return_value = [{"scope": "system", "profile": profile}]

    payload = {"task_id": "s1", "instruction": "add the parser", "context": {"work_dir": str(tmp_path)}}

    async def run() -> tuple[bool, str, str]:
        bus = MessageBus(runtime_root=tmp_path)
        pool = WorkerPool(config=WorkerConfig(), runtime_root=tmp_path)
        await pool.start(bus)
        try:
            await asyncio.sleep(0)
            await bus.publish(MessageEnvelope.create(
                source=planner_address("t1"), target=worker_address("w1"), message_type=MessageType.WORK_ITEM,
                payload=payload,
            ))
            async with asyncio.timeout(5):
                while not pool.accepts_input("w1"):
                    await asyncio.sleep(0.01)
                if steer:
                    await pool._inputs["w1"].wait_input_ready()
            ack = await bus.request(MessageEnvelope.create(
                source=planner_address("t1"), target=worker_address("w1"), message_type=MessageType.WORKER_INPUT,
                payload={"text": "include HERON"},
            ), timeout=5)
            if reject:
                assert ack.payload["delivered"] is False
                finish_gate.touch()
            queue = bus.get_queue("planner-t1")
            async with asyncio.timeout(10):
                while True:
                    result = await queue.get()
                    if result.message_type == MessageType.WORK_RESULT:
                        return ack.payload["delivered"], result.payload["summary"], pool._build_work_prompt(payload)
        finally:
            await pool.stop()
            await bus.shutdown()

    delivered, summary, expected_prompt = asyncio.run(run())
    assert delivered is (steer and not reject)
    requests = _requests(log)
    argv = next(r["argv"] for r in requests if "argv" in r)
    if steer:
        assert "app-server" in argv and "exec" not in argv
        assert summary == ("steer was refused" if reject else "got: include HERON")
        assert next(r for r in requests if r.get("method") == "turn/steer")["params"]["expectedTurnId"] == "turn-1"
    else:
        assert "exec" in argv and "--json" in argv
        assert summary == "exec prompt received"
        first_turn = next(r for r in requests if "prompt" in r)
        assert first_turn["prompt"] == expected_prompt
        assert "add the parser" in first_turn["instructions"]
        assert not any(r.get("method") == "turn/steer" for r in requests)


def test_pending_steer_fails_when_stdout_closes(app_server: tuple[str, Path], tmp_path: Path,
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    executable, _ = app_server
    monkeypatch.setenv("FAKE_CODEX_MODE", "steer_crash")

    async def run() -> None:
        async with _channel(executable, tmp_path) as (channel, _):
            await channel.start("prompt")
            reading = asyncio.create_task(_collect(channel))
            assert await channel.send("crash before acknowledgement") is DeliveryResult.UNKNOWN
            assert not any(e["type"] == "result" for e in await asyncio.wait_for(reading, 3))

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["room_item", "room_end", "room_fallback"])
def test_room_read_cursor_follows_history_or_bounded_fallback(app_server, tmp_path, monkeypatch, agent_db,
                                                             caplog, mode):
    from looper.agents import room as room_module
    from looper.agents.tiers import worker

    executable, _ = app_server
    monkeypatch.setenv("FAKE_CODEX_MODE", mode)
    gate = tmp_path / "finish-gate"
    monkeypatch.setenv("FAKE_CODEX_FINISH_GATE", str(gate))
    monkeypatch.setattr(worker, "ROOM_ITEM_TIMEOUT_SEC", 0.1 if mode == "room_fallback" else 10)
    message = {"id": 42, "sender_seat": "worker@s2", "kind": "question", "audience": ["worker@s1"],
               "audience_all": False, "body": "use port 8123"}
    text = "[Looper room] New in the task's room:\n- #42 from worker@s2 (question, for you): use port 8123"

    async def run():
        last_read = 0
        confirmed = asyncio.Event()
        accepted = asyncio.Event()

        async def mark_read(task_id, seat, through):
            nonlocal last_read
            last_read = through
            confirmed.set()

        monkeypatch.setattr(room_module.db_room, "last_read", AsyncMock(side_effect=lambda *a: last_read))
        monkeypatch.setattr(room_module.db_room, "mark_read", AsyncMock(side_effect=mark_read))
        monkeypatch.setattr(room_module.db_room, "messages", AsyncMock(
            side_effect=lambda task_id, after=0: [message] if after < 42 else []))
        room = RoomService()
        monkeypatch.setattr(room, "_context", AsyncMock(return_value=SimpleNamespace(members=[])))
        monkeypatch.setattr(room, "delivery", AsyncMock(return_value=RoomDelivery(text, 42, (42,), True, 0)))
        launch = _launch(executable)
        pool = WorkerPool(config=WorkerConfig(), runtime_root=tmp_path)
        pool.room_ops = SimpleNamespace(room=room)
        seat = Seat("worker@s1", "worker", MemberKind.WORK, run="w1")
        async with _channel(executable, tmp_path) as (channel, process):
            class Run(ScriptedRun):
                @property
                def channel(self):
                    return channel

                async def wait(self):
                    return await process.wait()

            send = channel.send

            async def accepted_send(*args, **kwargs):
                result = await send(*args, **kwargs)
                accepted.set()
                return result

            monkeypatch.setattr(channel, "send", accepted_send)

            async def record(event):
                if event.get("subtype") == "init":
                    await pool.remind("w1")

            recorder = Mock(cap_stop=None, record=AsyncMock(side_effect=record), finish=AsyncMock())
            ctx = RunContext("w1", "task", "s1", str(tmp_path), "do the step", False, launch, launch.runtime,
                             seat, 5, datetime.now(timezone.utc), False, [])
            consuming = asyncio.create_task(pool._consume_once(ctx, Run([]), recorder, start=ConsumeStart.NEW))
            try:
                await asyncio.wait_for(accepted.wait(), 3)
                assert last_read == 0
                assert pool.room_in_flight("w1") == 42
                if mode == "room_item":
                    gate.touch()
                if mode != "room_end":
                    await asyncio.wait_for(confirmed.wait(), 3)
                    assert last_read == 42
                    gate.touch()
                result = await asyncio.wait_for(consuming, 3)
                assert result["status"] == ("failed" if mode == "room_end" else "completed")
                retry = await room.first_turn("task", seat, mode=RoomInput.PUSHED)
                assert ("use port 8123" in retry) is (mode == "room_end")
                if mode == "room_end":
                    assert last_read == 0
                    room_module.db_room.mark_read.assert_not_awaited()
                    assert all(entry.fallback is None or entry.fallback.cancelled()
                               for entry in pool._reminders["w1"].steered.values())
                else:
                    room_module.db_room.mark_read.assert_awaited_once_with("task", seat.key, 42)
                events = [call.args[0] for call in recorder.record.await_args_list]
                assert [b["text"] for b in _blocks(events, "text")] == ([] if mode == "room_end" else [
                    json.dumps({"status": "completed", "summary": "done"})])
                receipts = [e for e in events if e.get("subtype") == "user_message_receipt"]
                assert bool(receipts) is (mode == "room_item")
                assert not any(launch.runtime.is_model_event(e) for e in receipts)
                assert ("room delivery history item timed out" in caplog.text) is (mode == "room_fallback")
            finally:
                pool._drop_reminders("w1")
                consuming.cancel()
                await asyncio.gather(consuming, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 8))


@pytest.mark.parametrize(("mode", "message"), [
    ("stall_initialize", "did not accept the steer"),
    ("stall_steer", "did not accept the steer"),
])
def test_send_has_bounded_handshake_and_ack_waits(app_server: tuple[str, Path], tmp_path: Path,
                                                monkeypatch: pytest.MonkeyPatch, mode: str, message: str) -> None:
    from looper.agents.runtimes import codex_steer

    executable, log = app_server
    monkeypatch.setenv("FAKE_CODEX_MODE", mode)
    monkeypatch.setattr(codex_steer, "_REQUEST_TIMEOUT_SEC", 0.05)

    async def run() -> None:
        async with _channel(executable, tmp_path) as (channel, _):
            await channel.start("prompt")
            reading = asyncio.create_task(_collect(channel))
            if mode == "stall_steer":
                await _wait_request(log, "turn/start")
                await asyncio.sleep(0.01)
            expected = DeliveryResult.REJECTED if mode == "stall_initialize" else DeliveryResult.UNKNOWN
            assert await channel.send("do not hang") is expected
            channel.end_input()
            await asyncio.wait_for(reading, 3)

    asyncio.run(run())


def test_empty_effort_is_omitted_from_turn_start(app_server: tuple[str, Path], tmp_path: Path) -> None:
    executable, log = app_server

    async def run() -> None:
        async with _channel(executable, tmp_path, effort="") as (channel, _):
            await channel.start("prompt")
            await asyncio.wait_for(_collect(channel), 3)

    asyncio.run(run())
    turn = next(r for r in _requests(log) if r.get("method") == "turn/start")
    assert "effort" not in turn["params"]


def test_handshake_write_failure_is_one_failed_result(app_server: tuple[str, Path], tmp_path: Path,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    executable, log = app_server

    async def run() -> list[dict[str, Any]]:
        async with _channel(executable, tmp_path) as (channel, process):
            await channel.start("prompt")
            monkeypatch.setattr(process.stdin, "drain", AsyncMock(side_effect=BrokenPipeError("closed at handshake")))
            return await asyncio.wait_for(_collect(channel), 3)

    events = asyncio.run(run())
    results = [e for e in events if e["type"] == "result"]
    assert len(results) == 1 and results[0]["is_error"]
    assert results[0]["errors"] == ["Codex app-server: closed at handshake"]
    assert not any(r.get("method") == "turn/start" for r in _requests(log))


def test_schema_probe_timeout_is_not_an_error(app_server: tuple[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    from looper.agents.runtimes import codex

    original = codex.subprocess.run
    schema_home = []

    def run(command: list[str], **kwargs: Any):
        if "generate-json-schema" in command:
            home = Path(kwargs["env"]["CODEX_HOME"])
            assert home.is_dir() and not any(home.iterdir())
            assert kwargs["timeout"] == codex._PROBE_TIMEOUT_SEC
            schema_home.append(home)
            raise codex.subprocess.TimeoutExpired(command, kwargs["timeout"])
        return original(command, **kwargs)

    monkeypatch.setattr(codex.subprocess, "run", run)
    probe = CODEX.probe(app_server[0])
    assert probe.error is None and Capability.STEER not in probe.capabilities
    assert schema_home and not schema_home[0].exists()


def test_unreadable_version_does_not_probe_schema(app_server: tuple[str, Path],
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_CODEX_VERSION", "unknown")
    probe = CODEX.probe(app_server[0])
    assert Capability.STEER not in probe.capabilities
    assert not any(r.get("probe") == "schema" for r in _requests(app_server[1]))


class _StalledStdin:
    """A pipe under backpressure: writes buffer, ``drain`` never returns."""

    def write(self, data: bytes) -> None:
        pass

    async def drain(self) -> None:
        await asyncio.Event().wait()

    def is_closing(self) -> bool:
        return False

    def close(self) -> None:
        pass


class _Process:
    def __init__(self, stdin: Any, lines: list[bytes] | None = None) -> None:
        self.stdin = stdin
        self.stdout = asyncio.StreamReader()
        for line in lines or []:
            self.stdout.feed_data(line)


def test_a_stalled_writer_cannot_outlast_the_one_steer_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    from looper.agents.runtimes import codex_steer

    monkeypatch.setattr(codex_steer, "_REQUEST_TIMEOUT_SEC", 0.2)

    async def run() -> None:
        channel = CodexChannel(_Process(_StalledStdin()), model="m", effort="", cwd="/", keep_session=False)  # type: ignore[arg-type]
        channel._turn_ready.set()
        channel._turn_id, channel._thread_id = "t", "th"
        started = asyncio.get_running_loop().time()
        assert await channel.send("x") is DeliveryResult.UNKNOWN
        assert asyncio.get_running_loop().time() - started < 0.6
        assert channel._pending == {}

    asyncio.run(run())


@pytest.mark.parametrize("envelope", [
    {"id": [], "result": {}}, {"id": True, "result": {}}, {"id": {"a": 1}, "method": "item/x", "params": {}},
    {"method": "turn/started", "params": [1]}, {"id": 1, "result": [1]}, {"method": 5, "params": {}},
    {"method": "thread/tokenUsage/updated", "params": {"tokenUsage": []}},
])
def test_the_reader_survives_malformed_envelopes(envelope: dict[str, Any]) -> None:
    async def run() -> None:
        good = {"method": "turn/started", "params": {}}
        process = _Process(object(), [json.dumps(envelope).encode() + b"\n", json.dumps(good).encode() + b"\n"])
        channel = CodexChannel(process, model="m", effort="", cwd="/", keep_session=False)  # type: ignore[arg-type]
        channel._turn_ready.set()
        process.stdout.feed_eof()
        events = [e async for e in channel.events()]
        assert not any(e.get("is_error") for e in events)

    asyncio.run(run())


@pytest.mark.parametrize("envelope", [
    {"method": "item/started", "params": {"item": [1]}},
    {"method": "item/completed", "params": {"item": {"type": "fileChange", "changes": [1]}}},
    {"method": "turn/completed", "params": {"turn": [1]}},
    {"method": "turn/completed", "params": {"turn": {"status": "failed", "error": [1]}}},
    {"method": "error", "params": {"error": [1]}},
])
def test_the_reader_survives_nested_non_objects(envelope: dict[str, Any]) -> None:
    async def run() -> None:
        process = _Process(object(), [json.dumps(envelope).encode() + b"\n"])
        channel = CodexChannel(process, model="m", effort="", cwd="/", keep_session=False)  # type: ignore[arg-type]
        channel._turn_ready.set()
        process.stdout.feed_eof()
        [e async for e in channel.events()]

    asyncio.run(run())


@pytest.mark.parametrize(("method", "result"), [("thread/start", {"thread": [1]}), ("turn/start", {"turn": [1]})])
def test_a_handshake_result_with_a_non_object_fails_the_launch_cleanly(method: str, result: dict[str, Any]) -> None:
    class Stdin(_StalledStdin):
        async def drain(self) -> None:
            return None

    async def run() -> None:
        process = _Process(Stdin())
        channel = CodexChannel(process, model="m", effort="", cwd="/", keep_session=False)  # type: ignore[arg-type]
        await channel.start("p")
        order = ["initialize", "thread/start", "turn/start"]
        for name in order[: order.index(method) + 1]:
            process.stdout.feed_data(json.dumps({"id": order.index(name) + 1, "result": result if name == method
                                                 else ({"thread": {"id": "t"}} if name == "thread/start" else {})}).encode() + b"\n")
        process.stdout.feed_eof()
        events = [e async for e in channel.events()]
        assert [e["is_error"] for e in events if e["type"] == "result"] == [True]

    asyncio.run(run())


def test_a_secret_used_as_a_key_does_not_reach_the_logs(caplog: pytest.LogCaptureFixture) -> None:
    async def run() -> None:
        line = json.dumps({"SECRET-KEY-xyz": 1, "params": [1]}).encode() + b"\n"
        process = _Process(object(), [line, b"not json SECRET-KEY-xyz\n"])
        channel = CodexChannel(process, model="m", effort="", cwd="/", keep_session=False)  # type: ignore[arg-type]
        channel._turn_ready.set()
        process.stdout.feed_eof()
        [e async for e in channel.events()]

    caplog.set_level("DEBUG")
    asyncio.run(run())
    assert "ignoring" in caplog.text and "SECRET" not in caplog.text


@pytest.mark.parametrize("blocked", ["read_ahead", "lock"])
def test_room_steer_after_last_tool_keeps_report_even_with_queued_output(blocked: str,
                                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    from looper.agents.tiers.worker import delivery_uuid

    async def run() -> None:
        requests = []

        class Stdin(_StalledStdin):
            def write(self, data: bytes) -> None:
                request = json.loads(data)
                requests.append(request)
                process.stdout.feed_data(json.dumps({"id": request["id"], "result": {"turnId": "t"}}).encode() + b"\n")

            async def drain(self) -> None:
                pass

        process = _Process(Stdin())
        channel = CodexChannel(process, model="m", effort="", cwd="/", keep_session=False)  # type: ignore[arg-type]
        channel._turn_ready.set()
        channel._turn_id, channel._thread_id = "t", "th"
        final_seen = asyncio.Event()
        translate = channel._stream.translate

        def observe(raw: dict[str, Any]) -> list[dict[str, Any]]:
            if raw.get("item", {}).get("type") == "agent_message":
                final_seen.set()
            return translate(raw)

        monkeypatch.setattr(channel._stream, "translate", observe)

        def notify(method: str, **params: Any) -> None:
            process.stdout.feed_data(json.dumps({"method": method, "params": params}).encode() + b"\n")

        item = {"id": "cmd", "type": "commandExecution", "command": "work", "status": "inProgress"}
        notify("item/started", item=item)
        iterator = channel.events()
        first = await anext(iterator)
        assert _blocks([first], "tool_use")
        sending = None
        try:
            if blocked == "lock":
                await channel._lock.acquire()
                sending = asyncio.create_task(channel.send("late room delivery", uuid=delivery_uuid(42)))
                await asyncio.sleep(0)
            notify("item/completed", item={**item, "status": "completed", "exitCode": 0})
            notify("item/started", item={"id": "answer", "type": "agentMessage", "text": ""})
            await final_seen.wait()
            # The consumer still holds the tool-start event; the protocol reader must close the window itself.
            if blocked == "lock":
                channel._lock.release()
            else:
                sending = asyncio.create_task(channel.send("late room delivery", uuid=delivery_uuid(42)))
            with pytest.raises(RuntimeError):
                await sending
            assert requests == []
            assert await channel.send("Planner follow-up", uuid="planner-message") is DeliveryResult.ACCEPTED
            report = json.dumps({"status": "completed", "summary": "original report"})
            notify("item/completed", item={"id": "answer", "type": "agentMessage", "text": report})
            notify("turn/completed", turn={"id": "t", "status": "completed"})
            process.stdout.feed_eof()
            events = [event async for event in iterator]
            result, = [event for event in events if event["type"] == "result"]
            assert result["result"] == report
            assert [r["params"]["input"][0]["text"] for r in requests] == ["Planner follow-up"]
        finally:
            if channel._lock.locked():
                channel._lock.release()
            if sending is not None:
                sending.cancel()
                await asyncio.gather(sending, return_exceptions=True)
            await iterator.aclose()

    asyncio.run(asyncio.wait_for(run(), 3))


@pytest.mark.parametrize("enabled", [False, True])
def test_rate_limit_notification_is_forwarded_only_when_enabled(app_server, tmp_path, monkeypatch, enabled):
    from looper.agents import limit_signals
    from looper.db import system_settings
    executable, _ = app_server
    monkeypatch.setenv("FAKE_CODEX_MODE", "limits")
    monkeypatch.setattr(system_settings, "get_settings", AsyncMock(
        return_value={limit_signals.KEY: "true"} if enabled else {}))

    async def run():
        async with _channel(executable, tmp_path) as (channel, process):
            await channel.start("synthetic")
            events = await asyncio.wait_for(_collect(channel), 5)
            await process.wait()
            return events

    events = asyncio.run(run())
    signals = [event for event in events if event["type"] == limit_signals.CODEX_EVENT]
    assert len(signals) == 3 * int(enabled)
    assert system_settings.get_settings.await_count == 1
    if enabled:
        assert signals[0]["rateLimits"]["primary"]["usedPercent"] == 91
    assert events[-1]["type"] == "result" and not events[-1]["is_error"]


@pytest.mark.parametrize("last_setting", [{}, ConnectionRefusedError("unavailable")], ids=["disabled", "unavailable"])
def test_limit_switch_cache_refreshes_and_stops_collection(monkeypatch, last_setting):
    from looper.agents import limit_signals
    from looper.agents.runtimes import codex_steer
    from looper.db import system_settings

    async def run():
        clock = [0.]
        monkeypatch.setattr(codex_steer, "monotonic", lambda: clock[0], raising=False)
        settings = AsyncMock(side_effect=[{limit_signals.KEY: "true"}, last_setting])
        monkeypatch.setattr(system_settings, "get_settings", settings)
        saved = AsyncMock()
        monkeypatch.setattr(limit_signals.db_limits, "upsert", saved)

        async def lines(_):
            for at in (0., 1., 5., 6.):
                clock[0] = at
                yield json.dumps({"method": "account/rateLimits/updated", "params": {
                    "rateLimits": {"primary": {"usedPercent": 30}}}}).encode()

        monkeypatch.setattr(codex_steer, "iter_lines", lines)
        channel = CodexChannel(SimpleNamespace(stdout=object()), model="synthetic", effort="low",
                               cwd="/workspace", keep_session=False)
        queue = asyncio.Queue()
        await channel._read_events(queue)
        signals = []
        while not queue.empty():
            event = queue.get_nowait()
            if event and event.get("type") == limit_signals.CODEX_EVENT:
                signals.append(event)
                await limit_signals.observe(event, "synthetic", None)
        assert len(signals) == 2
        assert saved.await_count == 2
        assert settings.await_count == 2

    asyncio.run(run())


def test_codex_app_server_startup_rpc_timeout_defaults_and_live_monkeypatch(monkeypatch: pytest.MonkeyPatch) -> None:
    from looper.agents.runtimes import codex_steer
    from looper.agents.runtimes.codex_steer import CodexAppServerSession, CodexSharedServerPool

    # Default production budgets: CodexChannel steer stays within WORKER_INPUT_DELIVERY_TIMEOUT (4.5s),
    # while app-server session RPCs default to 15s and cold startup RPCs (initialize/thread/start) get 60s (4x).
    assert codex_steer._REQUEST_TIMEOUT_SEC == pytest.approx(4.0)
    assert codex_steer._APP_SERVER_REQUEST_TIMEOUT_SEC == pytest.approx(15.0)
    assert codex_steer._START_RPC_TIMEOUT_MULTIPLIER == pytest.approx(4.0)
    default_session = CodexAppServerSession(["codex", "app-server"], cwd="/tmp", model="m")
    assert default_session._request_timeout == pytest.approx(15.0)
    assert default_session._start_rpc_timeout() == pytest.approx(60.0)

    # Pools created BEFORE monkeypatching (including _DEFAULT_SHARED_POOL) must resolve live _REQUEST_TIMEOUT_SEC.
    default_pool = CodexSharedServerPool()
    explicit_pool = CodexSharedServerPool(request_timeout_sec=1.5)
    assert default_pool.open_session(["codex", "app-server"], cwd="/tmp", model="m")._start_rpc_timeout() == pytest.approx(60.0)

    monkeypatch.setattr(codex_steer, "_REQUEST_TIMEOUT_SEC", 0.05)
    patched_session = CodexAppServerSession(["codex", "app-server"], cwd="/tmp", model="m")
    assert patched_session._request_timeout == pytest.approx(0.05)
    assert patched_session._start_rpc_timeout() == pytest.approx(0.05 * codex_steer._START_RPC_TIMEOUT_MULTIPLIER)
    assert default_session._request_timeout == pytest.approx(0.05)
    assert default_pool.open_session(["codex", "app-server"], cwd="/tmp", model="m")._request_timeout == pytest.approx(0.05)

    # Explicit overrides stay intact even when module default is monkeypatched.
    assert explicit_pool.open_session(["codex", "app-server"], cwd="/tmp", model="m")._request_timeout == pytest.approx(1.5)
    explicit_session = CodexAppServerSession(["codex", "app-server"], cwd="/tmp", model="m", request_timeout=2.5)
    assert explicit_session._request_timeout == pytest.approx(2.5)
    assert explicit_session._start_rpc_timeout() == pytest.approx(2.5 * codex_steer._START_RPC_TIMEOUT_MULTIPLIER)


@pytest.mark.parametrize("use_shared_pool", [False, True])
def test_codex_app_server_startup_rpcs_use_multiplier_and_respect_monkeypatch(
    monkeypatch: pytest.MonkeyPatch, use_shared_pool: bool,
) -> None:
    from looper.agents.runtimes import codex_steer
    from looper.agents.runtimes.codex_steer import CodexAppServerSession, CodexSharedServerPool

    # Base timeout is 0.10s, startup RPC timeout is 4x = 0.40s.
    # A 0.13s delay on initialize / thread/resume / thread/start exceeds base timeout
    # but succeeds under the startup multiplier; a stalled startup times out quickly (< 1.0s).
    monkeypatch.setattr(codex_steer, "_REQUEST_TIMEOUT_SEC", 0.10)

    class _FakeAppServerProc:
        def __init__(self, *, delay_sec: float, stall: bool = False) -> None:
            self.returncode: int | None = None
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()
            self.stderr.feed_eof()
            self._delay_sec = delay_sec
            self._stall = stall
            self._tasks: list[asyncio.Task[None]] = []
            self.methods: list[str] = []
            proc = self

            class _Stdin:
                def __init__(self) -> None:
                    self._closing = False

                def is_closing(self) -> bool:
                    return self._closing

                def write(self, data: bytes) -> None:
                    msg = json.loads(data.decode("utf-8"))
                    method = msg.get("method")
                    if isinstance(method, str):
                        proc.methods.append(method)
                    if "id" not in msg or proc._stall:
                        return
                    req_id = msg["id"]

                    async def _respond() -> None:
                        await asyncio.sleep(proc._delay_sec)
                        if method == "initialize":
                            reply = {"id": req_id, "result": {}}
                        elif method == "thread/resume":
                            reply = {"id": req_id, "error": {"code": -1, "message": "missing"}}
                        elif method == "thread/start":
                            reply = {"id": req_id, "result": {"thread": {"id": "th-slow-start"}}}
                        else:
                            reply = {"id": req_id, "result": {}}
                        proc.stdout.feed_data((json.dumps(reply) + "\n").encode("utf-8"))

                    proc._tasks.append(asyncio.create_task(_respond()))

                async def drain(self) -> None:
                    return None

                def close(self) -> None:
                    self._closing = True
                    proc.stdout.feed_eof()

            self.stdin = _Stdin()

        def terminate(self) -> None:
            self.returncode = 0
            self.stdin.close()
            for task in self._tasks:
                task.cancel()

        def kill(self) -> None:
            self.terminate()

        async def wait(self) -> int:
            self.returncode = 0
            return 0

    async def run() -> None:
        if use_shared_pool:
            slow_proc = _FakeAppServerProc(delay_sec=0.13)

            async def _spawn_slow(*args: Any, **kwargs: Any) -> Any:
                return slow_proc

            pool = CodexSharedServerPool(idle_timeout_sec=60.0, process_factory=_spawn_slow)
            try:
                session = pool.open_session(
                    ["codex", "app-server"], cwd="/tmp", model="m", resume_session_id="th-old",
                    fallback_to_dedicated=False,
                )
                tid = await session.start()
                assert tid == "th-slow-start"
                assert slow_proc.methods[:3] == ["initialize", "initialized", "thread/resume"]
                assert "thread/start" in slow_proc.methods
                await session.stop()
            finally:
                await pool.close()

            stalled_proc = _FakeAppServerProc(delay_sec=0.0, stall=True)

            async def _spawn_stalled(*args: Any, **kwargs: Any) -> Any:
                return stalled_proc

            stalled_pool = CodexSharedServerPool(idle_timeout_sec=60.0, process_factory=_spawn_stalled)
            try:
                stalled_session = stalled_pool.open_session(
                    ["codex", "app-server"], cwd="/tmp", model="m", fallback_to_dedicated=False,
                )
                t0 = asyncio.get_running_loop().time()
                with pytest.raises(TimeoutError):
                    await stalled_session.start()
                assert asyncio.get_running_loop().time() - t0 < 1.0
            finally:
                await stalled_pool.close()
        else:
            slow_proc = _FakeAppServerProc(delay_sec=0.13)
            session = CodexAppServerSession(
                ["codex", "app-server"], cwd="/tmp", model="m",
                resume_session_id="th-old", process=slow_proc,  # type: ignore[arg-type]
            )
            try:
                tid = await session.start()
                assert tid == "th-slow-start"
                assert slow_proc.methods[:3] == ["initialize", "initialized", "thread/resume"]
                assert "thread/start" in slow_proc.methods
            finally:
                await session.stop()

            stalled_proc = _FakeAppServerProc(delay_sec=0.0, stall=True)
            stalled_session = CodexAppServerSession(
                ["codex", "app-server"], cwd="/tmp", model="m", process=stalled_proc,  # type: ignore[arg-type]
            )
            t0 = asyncio.get_running_loop().time()
            with pytest.raises(TimeoutError):
                await stalled_session.start()
            assert asyncio.get_running_loop().time() - t0 < 1.0

    asyncio.run(run())


@pytest.mark.parametrize("use_shared_pool", [False, True])
@pytest.mark.parametrize("stderr_case", ["empty", "multiline", "long"])
def test_codex_app_server_rpc_timeout_includes_method_deadline_and_stderr_tail(
    monkeypatch: pytest.MonkeyPatch, use_shared_pool: bool, stderr_case: str,
) -> None:
    from looper.agents.runtimes import codex_steer
    from looper.agents.runtimes.codex_steer import CodexAppServerSession, CodexSharedServerPool

    # Base timeout 0.05s -> startup multiplier 4x = 0.2s for thread/start.
    monkeypatch.setattr(codex_steer, "_REQUEST_TIMEOUT_SEC", 0.05)

    if stderr_case == "empty":
        stderr_bytes = b""
    elif stderr_case == "multiline":
        stderr_bytes = b"line one\n  line two\twith spaces  \nfinal error\n"
    else:
        stderr_bytes = b"HEAD_DROPPED\n" + b"err " * 150 + b"\nTAIL_KEPT"

    class _StallThreadStartProc:
        def __init__(self) -> None:
            self.returncode: int | None = None
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()
            if stderr_bytes:
                self.stderr.feed_data(stderr_bytes)
            self.stderr.feed_eof()
            proc = self

            class _Stdin:
                def __init__(self) -> None:
                    self._closing = False

                def is_closing(self) -> bool:
                    return self._closing

                def write(self, data: bytes) -> None:
                    msg = json.loads(data.decode("utf-8"))
                    method = msg.get("method")
                    if method == "initialize" and "id" in msg:
                        reply = {"id": msg["id"], "result": {}}
                        proc.stdout.feed_data((json.dumps(reply) + "\n").encode("utf-8"))
                    # Stall thread/start intentionally without replying.

                async def drain(self) -> None:
                    return None

                def close(self) -> None:
                    self._closing = True
                    proc.stdout.feed_eof()

            self.stdin = _Stdin()

        def terminate(self) -> None:
            self.returncode = 0
            self.stdin.close()

        def kill(self) -> None:
            self.terminate()

        async def wait(self) -> int:
            self.returncode = 0
            return 0

    async def run() -> str:
        proc = _StallThreadStartProc()
        if use_shared_pool:
            async def _spawn(*args: Any, **kwargs: Any) -> Any:
                return proc

            pool = CodexSharedServerPool(idle_timeout_sec=60.0, process_factory=_spawn)
            try:
                session = pool.open_session(
                    ["codex", "app-server"], cwd="/tmp", model="m", fallback_to_dedicated=False,
                )
                with pytest.raises(TimeoutError) as exc_info:
                    await session.start()
                return str(exc_info.value)
            finally:
                await pool.close()
        else:
            session = CodexAppServerSession(
                ["codex", "app-server"], cwd="/tmp", model="m", process=proc,  # type: ignore[arg-type]
            )
            with pytest.raises(TimeoutError) as exc_info:
                await session.start()
            return str(exc_info.value)

    message = asyncio.run(run())
    assert message.startswith("Codex app-server 'thread/start' timed out after 0.2s")
    assert "\n" not in message
    if stderr_case == "empty":
        assert message == "Codex app-server 'thread/start' timed out after 0.2s"
    elif stderr_case == "multiline":
        assert "(stderr: line one line two with spaces final error)" in message
    else:
        assert "TAIL_KEPT" in message
        assert "HEAD_DROPPED" not in message
        _, stderr_part = message.split("(stderr: ", 1)
        assert len(stderr_part.removesuffix(")")) <= 400


@pytest.mark.parametrize("use_shared_pool", [False, True])
def test_codex_app_server_rpc_timeout_redacts_secrets_and_ansi_in_stderr(
    monkeypatch: pytest.MonkeyPatch, use_shared_pool: bool,
) -> None:
    from looper.agents import log_redaction
    from looper.agents.runtimes import codex_steer
    from looper.agents.runtimes.codex_steer import CodexAppServerSession, CodexSharedServerPool

    monkeypatch.setattr(codex_steer, "_REQUEST_TIMEOUT_SEC", 0.05)
    registered_secret = "registered-secret-value-99"
    monkeypatch.setattr(log_redaction, "_secrets", (*log_redaction._secrets, registered_secret))
    raw_stderr = (
        "\x1b[31mauth failed\x1b[0m: Authorization: Bearer top-secret-bearer-token-1234 "
        "api_key=sk-live_1234567890abcdef "
        f"registered={registered_secret} "
        "url=https://api.telegram.org/bot12345678:AAsecretTokenXYZ/getUpdates"
    ).encode("utf-8")

    class _SecretStderrStallProc:
        def __init__(self) -> None:
            self.returncode: int | None = None
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()
            self.stderr.feed_data(raw_stderr)
            self.stderr.feed_eof()
            proc = self

            class _Stdin:
                def __init__(self) -> None:
                    self._closing = False

                def is_closing(self) -> bool:
                    return self._closing

                def write(self, data: bytes) -> None:
                    msg = json.loads(data.decode("utf-8"))
                    if msg.get("method") == "initialize" and "id" in msg:
                        reply = {"id": msg["id"], "result": {}}
                        proc.stdout.feed_data((json.dumps(reply) + "\n").encode("utf-8"))

                async def drain(self) -> None:
                    return None

                def close(self) -> None:
                    self._closing = True
                    proc.stdout.feed_eof()

            self.stdin = _Stdin()

        def terminate(self) -> None:
            self.returncode = 0
            self.stdin.close()

        def kill(self) -> None:
            self.terminate()

        async def wait(self) -> int:
            self.returncode = 0
            return 0

    async def run() -> str:
        proc = _SecretStderrStallProc()
        if use_shared_pool:
            async def _spawn(*args: Any, **kwargs: Any) -> Any:
                return proc

            pool = CodexSharedServerPool(idle_timeout_sec=60.0, process_factory=_spawn)
            try:
                session = pool.open_session(
                    ["codex", "app-server"], cwd="/tmp", model="m", fallback_to_dedicated=False,
                )
                with pytest.raises(TimeoutError) as exc_info:
                    await session.start()
                return str(exc_info.value)
            finally:
                await pool.close()
        else:
            session = CodexAppServerSession(
                ["codex", "app-server"], cwd="/tmp", model="m", process=proc,  # type: ignore[arg-type]
            )
            with pytest.raises(TimeoutError) as exc_info:
                await session.start()
            return str(exc_info.value)

    message = asyncio.run(run())
    assert "Codex app-server 'thread/start' timed out after 0.2s (stderr:" in message
    assert "auth failed" in message
    assert "\x1b" not in message
    assert "top-secret-bearer-token-1234" not in message
    assert "sk-live_1234567890abcdef" not in message
    assert registered_secret not in message
    assert "12345678:AAsecretTokenXYZ" not in message
    assert "[redacted]" in message
    assert "***" in message


class _ControllableAppServerProc:
    """In-memory fake ``codex app-server`` subprocess for lifecycle/retry/crash tests."""

    def __init__(
        self,
        *,
        thread_id: str = "th-1",
        reply_text: str = "ok",
        stall_method: str | None = None,
        stderr_bytes: bytes = b"",
        resume_succeeds: bool = False,
    ) -> None:
        self.returncode: int | None = None
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        if stderr_bytes:
            self.stderr.feed_data(stderr_bytes)
        self.stderr.feed_eof()
        self.methods: list[str] = []
        self.terminated = False
        self.killed = False
        self._thread_id = thread_id
        self._reply_text = reply_text
        self._stall_method = stall_method
        self._resume_succeeds = resume_succeeds
        self._turn_seq = 0
        proc = self

        class _Stdin:
            def __init__(self) -> None:
                self._closing = False

            def is_closing(self) -> bool:
                return self._closing

            def write(self, data: bytes) -> None:
                msg = json.loads(data.decode("utf-8"))
                method = msg.get("method")
                if isinstance(method, str):
                    proc.methods.append(method)
                if "id" not in msg or method == proc._stall_method:
                    return
                req_id = msg["id"]
                if method == "initialize":
                    proc._send({"id": req_id, "result": {}})
                elif method == "thread/resume":
                    if proc._resume_succeeds:
                        proc._send({"id": req_id, "result": {"thread": {"id": proc._thread_id}}})
                    else:
                        proc._send({"id": req_id, "error": {"code": -1, "message": "not found"}})
                elif method == "thread/start":
                    proc._send({"id": req_id, "result": {"thread": {"id": proc._thread_id}}})
                elif method == "turn/start":
                    proc._turn_seq += 1
                    tid = f"turn-{proc._turn_seq}"
                    proc._send({"id": req_id, "result": {"turn": {"id": tid}}})
                    proc._send({"method": "turn/started", "params": {"threadId": proc._thread_id, "turn": {"id": tid}}})
                    proc._send({
                        "method": "item/completed",
                        "params": {
                            "threadId": proc._thread_id,
                            "turnId": tid,
                            "item": {"id": f"msg-{proc._turn_seq}", "type": "agentMessage", "text": proc._reply_text},
                        },
                    })
                    proc._send({
                        "method": "turn/completed",
                        "params": {"threadId": proc._thread_id, "turn": {"id": tid, "status": "completed"}},
                    })
                else:
                    proc._send({"id": req_id, "result": {}})

            async def drain(self) -> None:
                return None

            def close(self) -> None:
                self._closing = True
                proc.stdout.feed_eof()

        self.stdin = _Stdin()

    def _send(self, payload: dict[str, Any]) -> None:
        self.stdout.feed_data((json.dumps(payload) + "\n").encode("utf-8"))

    def crash(self, returncode: int = 137) -> None:
        self.returncode = returncode
        self.stdout.feed_eof()

    def terminate(self) -> None:
        self.terminated = True
        if self.returncode is None:
            self.returncode = 0
        self.stdin.close()

    def kill(self) -> None:
        self.killed = True
        self.terminate()

    async def wait(self) -> int:
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


@pytest.mark.parametrize("stall_method", ["initialize", "thread/start"])
def test_codex_app_server_transient_startup_failure_recovers_on_retry(
    monkeypatch: pytest.MonkeyPatch, stall_method: str,
) -> None:
    from looper.agents.runtimes import codex_steer
    from looper.agents.runtimes.codex_steer import CodexAppServerSession

    monkeypatch.setattr(codex_steer, "_REQUEST_TIMEOUT_SEC", 0.05)

    async def run() -> None:
        first_proc = _ControllableAppServerProc(
            thread_id="th-never",
            stall_method=stall_method,
            stderr_bytes=b"stale startup warning\n",
        )
        second_proc = _ControllableAppServerProc(
            thread_id="th-recovered",
            reply_text="recovered reply",
        )
        third_proc = _ControllableAppServerProc(
            thread_id="th-timeout-again",
            stall_method="thread/start",
            stderr_bytes=b"",
        )
        spawned: list[_ControllableAppServerProc] = []
        procs = iter([first_proc, second_proc, third_proc])

        async def fake_spawn(*args: Any, **kwargs: Any) -> Any:
            proc = next(procs)
            spawned.append(proc)
            return proc

        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_spawn)

        session = CodexAppServerSession(["codex", "app-server"], cwd="/tmp", model="m")
        try:
            with pytest.raises(TimeoutError) as first_exc:
                await session.start()
            assert f"Codex app-server {stall_method!r} timed out" in str(first_exc.value)
            assert "stale startup warning" in str(first_exc.value)
            assert first_proc.terminated is True
            assert session._closed is False
            assert session._started is False
            assert session._process is None
            assert session._reader_task is None
            assert session._stderr_task is None
            assert session._pending == {}

            events = [ev async for ev in session.run_turn("hello after timeout")]
            assert len(spawned) == 2
            assert session.session_id == "th-recovered"
            assert session.alive is True
            results = [e for e in events if e.get("type") == "result"]
            assert len(results) == 1
            assert not results[0]["is_error"]
            assert results[0]["result"] == "recovered reply"

            # Verify stale stderr from first_proc was cleared on fresh spawn and does not leak into a later timeout.
            second_proc.crash(1)
            await asyncio.sleep(0)
            with pytest.raises(TimeoutError) as third_exc:
                await session.start()
            assert "stale startup warning" not in str(third_exc.value)
            assert third_proc.terminated is True
            assert session._closed is False
        finally:
            await session.stop()

    asyncio.run(run())


def test_codex_app_server_crashed_dedicated_process_respawns_on_next_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from looper.agents.runtimes.codex_steer import CodexAppServerSession

    async def run() -> None:
        first_proc = _ControllableAppServerProc(thread_id="th-1", reply_text="turn one")
        second_proc = _ControllableAppServerProc(thread_id="th-2", reply_text="turn two", resume_succeeds=False)
        spawned: list[_ControllableAppServerProc] = []
        procs = iter([first_proc, second_proc])

        async def fake_spawn(*args: Any, **kwargs: Any) -> Any:
            proc = next(procs)
            spawned.append(proc)
            return proc

        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_spawn)

        session = CodexAppServerSession(["codex", "app-server"], cwd="/tmp", model="m")
        try:
            events1 = [ev async for ev in session.run_turn("first")]
            assert any(e.get("type") == "result" and e.get("result") == "turn one" for e in events1)
            assert session.session_id == "th-1"
            assert len(spawned) == 1

            # Simulate unexpected subprocess crash between turns.
            first_proc.crash(137)
            await asyncio.sleep(0)
            assert session.alive is False
            assert session._closed is False

            events2 = [ev async for ev in session.run_turn("second")]
            assert len(spawned) == 2
            assert session.alive is True
            assert session.session_id == "th-2"
            assert "thread/resume" in second_proc.methods
            assert "thread/start" in second_proc.methods
            results2 = [e for e in events2 if e.get("type") == "result"]
            assert len(results2) == 1
            assert not results2[0]["is_error"]
            assert results2[0]["result"] == "turn two"
        finally:
            await session.stop()

    asyncio.run(run())


@pytest.mark.parametrize("use_shared_pool", [False, True])
def test_codex_app_server_explicit_stop_permanently_closes_session(
    monkeypatch: pytest.MonkeyPatch, use_shared_pool: bool,
) -> None:
    from looper.agents.runtimes.codex_steer import CodexAppServerSession, CodexSharedServerPool

    async def run() -> None:
        proc = _ControllableAppServerProc(thread_id="th-stop", reply_text="before stop")

        async def fake_spawn(*args: Any, **kwargs: Any) -> Any:
            return proc

        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_spawn)

        pool = CodexSharedServerPool(idle_timeout_sec=60.0, process_factory=fake_spawn) if use_shared_pool else None
        try:
            if pool is not None:
                session = pool.open_session(
                    ["codex", "app-server"], cwd="/tmp", model="m", fallback_to_dedicated=False,
                )
            else:
                session = CodexAppServerSession(["codex", "app-server"], cwd="/tmp", model="m")

            tid = await session.start()
            assert tid == "th-stop"
            assert session.alive is True

            await session.stop()
            assert session._closed is True
            assert session.alive is False

            with pytest.raises(RuntimeError, match="CodexAppServerSession is closed"):
                await session.start()
            with pytest.raises(RuntimeError, match="CodexAppServerSession is closed"):
                async for _ in session.run_turn("after stop"):
                    pass
        finally:
            if pool is not None:
                await pool.close()

    asyncio.run(run())


def test_codex_app_server_concurrent_stop_during_spawn_closes_and_kills_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from looper.agents.runtimes.codex_steer import CodexAppServerSession, CodexSharedServerPool

    async def run() -> None:
        # 1. Dedicated process spawn race
        proc = _ControllableAppServerProc(thread_id="th-race", reply_text="never")
        spawn_entered = asyncio.Event()
        allow_spawn_return = asyncio.Event()

        async def slow_spawn(*args: Any, **kwargs: Any) -> Any:
            spawn_entered.set()
            await allow_spawn_return.wait()
            return proc

        monkeypatch.setattr(asyncio, "create_subprocess_exec", slow_spawn)
        session = CodexAppServerSession(["codex", "app-server"], cwd="/tmp", model="m")
        start_task = asyncio.create_task(session.start())
        await spawn_entered.wait()
        await session.stop()
        allow_spawn_return.set()

        with pytest.raises(RuntimeError, match="CodexAppServerSession is closed"):
            await start_task
        assert proc.terminated or proc.killed
        assert proc.returncode is not None
        assert session._closed is True
        assert session._process is None
        assert session._started is False
        assert session.alive is False

        # 2. Shared pool acquire race must release lease and NOT fall back to dedicated
        shared_proc = _ControllableAppServerProc(thread_id="th-shared-race")
        shared_entered = asyncio.Event()
        allow_shared_return = asyncio.Event()
        dedicated_spawns = 0

        async def slow_pool_spawn(*args: Any, **kwargs: Any) -> Any:
            shared_entered.set()
            await allow_shared_return.wait()
            return shared_proc

        async def unexpected_dedicated_spawn(*args: Any, **kwargs: Any) -> Any:
            nonlocal dedicated_spawns
            dedicated_spawns += 1
            return _ControllableAppServerProc(thread_id="th-unexpected")

        monkeypatch.setattr(asyncio, "create_subprocess_exec", unexpected_dedicated_spawn)
        pool = CodexSharedServerPool(idle_timeout_sec=60.0, process_factory=slow_pool_spawn)
        try:
            shared_session = pool.open_session(
                ["codex", "app-server"], cwd="/tmp", model="m", fallback_to_dedicated=True,
            )
            shared_start = asyncio.create_task(shared_session.start())
            await shared_entered.wait()
            await shared_session.stop()
            allow_shared_return.set()
            with pytest.raises(RuntimeError, match="CodexAppServerSession is closed"):
                await shared_start
            assert dedicated_spawns == 0
            assert shared_session._shared_server is None
            assert all(srv.leases == 0 for srv in pool._servers.values())
        finally:
            await pool.close()

    asyncio.run(run())


def test_codex_app_server_teardown_dedicated_kills_orphan_when_cancelled() -> None:
    from looper.agents.runtimes.codex_steer import CodexAppServerSession

    async def run() -> None:
        proc = _ControllableAppServerProc(thread_id="th-orphan")
        session = CodexAppServerSession(["codex", "app-server"], cwd="/tmp", model="m", process=proc)  # type: ignore[arg-type]
        session._started = True

        reader_cancelled = asyncio.Event()
        release_reader = asyncio.Event()

        async def stubborn_reader() -> None:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                reader_cancelled.set()
                await release_reader.wait()
                raise

        async def idle_stderr() -> None:
            await asyncio.Event().wait()

        reader_task = asyncio.create_task(stubborn_reader())
        stderr_task = asyncio.create_task(idle_stderr())
        pending_fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        session._reader_task = reader_task
        session._stderr_task = stderr_task
        session._pending[1] = pending_fut
        await asyncio.sleep(0)

        teardown_task = asyncio.create_task(session._teardown_dedicated())
        try:
            await reader_cancelled.wait()
            # State must already be detached synchronously before any await.
            assert session._process is None
            assert session._reader_task is None
            assert session._stderr_task is None
            assert session._started is False
            assert session._pending == {}
            assert pending_fut.done() and isinstance(pending_fut.exception(), ConnectionResetError)

            teardown_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await teardown_task

            assert proc.killed is True
            assert stderr_task.cancelling() > 0 or stderr_task.cancelled()
        finally:
            release_reader.set()
            await asyncio.gather(reader_task, stderr_task, return_exceptions=True)

    asyncio.run(run())


def test_shared_app_server_forwards_rate_limits_updated_as_codex_event(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock

    from looper.agents import limit_signals
    from looper.agents.runtimes.codex import CodexStream
    from looper.agents.runtimes.codex_steer import _SharedAppServer, _ThreadSlot

    monkeypatch.setattr(limit_signals, "enabled", AsyncMock(return_value=True))

    async def run() -> None:
        payload = {
            "method": "account/rateLimits/updated",
            "params": {"rateLimits": {"primary": {"usedPercent": 24, "windowDurationMins": 300}}},
        }
        process = _Process(object(), [json.dumps(payload).encode() + b"\n"])
        process.stdout.feed_eof()

        server = _SharedAppServer(
            key="test-key",
            command=["codex", "app-server"],
            cwd="/tmp",
            env={},
            loop=asyncio.get_running_loop(),
            on_exit=lambda _k, _s: None,
        )
        server.process = process  # type: ignore[assignment]
        slot = _ThreadSlot(thread_id="th-1", stream=CodexStream(), queue=asyncio.Queue())
        server._slots["th-1"] = slot

        await server._read_loop()

        received = []
        while not slot.queue.empty():
            item = slot.queue.get_nowait()
            if item is not None:
                received.append(item)
        assert any(
            evt.get("type") == limit_signals.CODEX_EVENT
            and evt.get("rateLimits", {}).get("primary", {}).get("usedPercent") == 24
            for evt in received
        )

    asyncio.run(run())
