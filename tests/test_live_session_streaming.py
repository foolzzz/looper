"""End-to-end streaming tests for ClaudeLiveSession, AgyLiveSession, and CodexLiveSession.

Verifies that all three duplex live session implementations emit canonical fine-grained
events (``thinking_delta``, ``assistant_delta``, ``tool_start``, ``tool_end``, ``steer``)
to ``on_event(kind, text, meta)`` while preserving full backward compatibility with
legacy 1-arg ``on_event(event_dict)`` callers.
"""

from __future__ import annotations

import asyncio
import json
import stat
import sys
import textwrap
from pathlib import Path
from typing import Any

from looper.agents.runtimes.acp_resident import AcpResidentSession, AcpResidentSpec
from looper.agents.runtimes.channel import DeliveryResult
from looper.agents.runtimes.codex_steer import CodexAppServerSession, codex_stream_events
from looper.agents.runtimes.live_session import (
    AcpLiveSession,
    AgyLiveSession,
    ClaudeLiveSession,
    CodexLiveSession,
    LiveStreamState,
    extract_canonical_events,
)


def _write_exec(tmp_path: Path, name: str, body: str) -> str:
    py = tmp_path / f"{name}.py"
    py.write_text(textwrap.dedent(body), encoding="utf-8")
    sh = tmp_path / name
    sh.write_text(f'#!/bin/sh\nexec "{sys.executable}" -u "{py}" "$@"\n', encoding="utf-8")
    sh.chmod(sh.stat().st_mode | stat.S_IXUSR)
    return str(sh)


def test_agy_live_session_alias_and_canonical_streaming_with_steer(tmp_path: Path) -> None:
    assert AgyLiveSession is AcpLiveSession

    acp_exec = _write_exec(
        tmp_path,
        "fake-agy-stream",
        """\
        import json, sys, threading

        def send(**msg):
            print(json.dumps({"jsonrpc": "2.0", **msg}), flush=True)

        def update(update_kind, **fields):
            send(method="session/update", params={"sessionId": "s-agy", "update": {"sessionUpdate": update_kind, **fields}})

        prompt_ids = []
        steered = threading.Event()

        for raw in sys.stdin:
            msg = json.loads(raw)
            method = msg.get("method")
            if method == "initialize":
                send(id=msg["id"], result={
                    "protocolVersion": 1,
                    "agentCapabilities": {
                        "loadSession": True,
                        "_meta": {"antigravity": {"systemPrompt": {"append": True}}},
                    },
                })
            elif method == "session/new":
                send(id=msg["id"], result={"sessionId": "s-agy"})
            elif method == "session/prompt":
                pid = msg["id"]
                prompt_ids.append(pid)
                if len(prompt_ids) == 1:
                    update("agent_thought_chunk", content={"type": "text", "text": "plan "})
                    update("agent_thought_chunk", content={"type": "text", "text": "step 2"})
                    # Tool call arrives BEFORE rawInput completes -> must emit tool_start immediately.
                    update("tool_call", toolCallId="tc-agy-1", name="read_file", title="Read main.py", kind="read")
                    update("tool_call_update", toolCallId="tc-agy-1", rawInput={"path": "main.py"})
                else:
                    # Mid-turn overlapping steer prompt arrived!
                    steer_text = msg["params"]["prompt"][0]["text"]
                    update("tool_call_update", toolCallId="tc-agy-1", status="completed",
                           content=[{"type": "content", "content": {"type": "text", "text": "ok body"}}])
                    update("agent_message_chunk", content={"type": "text", "text": "Done: "})
                    update("agent_message_chunk", content={"type": "text", "text": steer_text})
                    # Complete both overlapping prompts
                    send(id=prompt_ids[0], result={"stopReason": "end_turn"})
                    send(id=pid, result={"stopReason": "end_turn"})
        """,
    )

    def parse(_cmd: list[str]) -> AcpResidentSpec:
        return AcpResidentSpec(
            argv=[acp_exec, "acp"],
            runtime_name="agy",
            executable=acp_exec,
            cwd=str(tmp_path),
            prompt_steers=True,
        )

    async def run() -> tuple[list[tuple[str, str, dict[str, Any]]], Any]:
        resident = AcpResidentSession(
            label="worker-agy",
            runtime_label="Agy",
            parse_resident=parse,
            use_warm_pool=False,
        )
        session = AgyLiveSession(
            resident,
            runtime_type="agy",
            command=[acp_exec, "acp"],
            cwd=str(tmp_path),
            env=None,
            signature="sig-agy",
        )
        canonical: list[tuple[str, str, dict[str, Any]]] = []
        tool_started = asyncio.Event()

        async def on_event(kind: str, text: str, meta: dict[str, Any]) -> None:
            canonical.append((kind, text, meta))
            if kind == "tool_start":
                tool_started.set()

        try:
            task = asyncio.create_task(session.run_turn("start work", on_event))
            await asyncio.wait_for(tool_started.wait(), timeout=5)
            steer_res = await session.steer("focus on tests")
            assert steer_res is DeliveryResult.ACCEPTED
            result = await asyncio.wait_for(task, timeout=5)
            return canonical, result
        finally:
            await session.stop()

    canonical, result = asyncio.run(run())
    assert result.outcome == "succeeded"
    assert result.summary == "Done: focus on tests"

    kinds = [k for k, _, _ in canonical]
    assert "steer" in kinds
    assert kinds.index("steer") > kinds.index("tool_start")
    assert [k for k in kinds if k != "steer"] == [
        "thinking_delta",
        "thinking_delta",
        "tool_start",
        "tool_end",
        "assistant_delta",
        "assistant_delta",
    ]
    assert [t for k, t, _ in canonical if k == "thinking_delta"] == ["plan ", "step 2"]
    assert [t for k, t, _ in canonical if k == "assistant_delta"] == ["Done: ", "focus on tests"]
    tool_start_meta = next(m for k, _, m in canonical if k == "tool_start")
    assert tool_start_meta == {"tool_use_id": "tc-agy-1", "name": "read_file", "label": "Read main.py"}
    tool_end_meta = next(m for k, _, m in canonical if k == "tool_end")
    assert tool_end_meta == {"tool_use_id": "tc-agy-1", "name": "read_file", "is_error": False}
    steer_ev = next((t, m) for k, t, m in canonical if k == "steer")
    assert steer_ev[0] == "focus on tests" and steer_ev[1]["delivery"] == "accepted"


def test_codex_live_session_streams_all_canonical_events_and_steer(tmp_path: Path) -> None:
    codex_exec = _write_exec(
        tmp_path,
        "fake-codex-stream",
        """\
        import json, sys

        def send(obj):
            print(json.dumps({"jsonrpc": "2.0", **obj}), flush=True)

        def notify(method, **params):
            send({"method": method, "params": {"threadId": "thr-1", "turnId": "turn-1", **params}})

        for raw in sys.stdin:
            msg = json.loads(raw)
            method = msg.get("method")
            req_id = msg.get("id")
            if method == "initialize":
                send({"id": req_id, "result": {}})
            elif method == "initialized":
                continue
            elif method == "thread/start":
                send({"id": req_id, "result": {"thread": {"id": "thr-1"}}})
            elif method == "turn/start":
                send({"id": req_id, "result": {"turn": {"id": "turn-1"}}})
                notify("turn/started", turn={"id": "turn-1"})
                notify("item/reasoning/summaryTextDelta", itemId="r1", summaryIndex=0, delta="thinking ")
                notify("item/reasoning/textDelta", itemId="r1", contentIndex=0, delta="deeply")
                notify("item/started", item={
                    "id": "cmd-1",
                    "type": "commandExecution",
                    "command": "pytest -q",
                    "aggregatedOutput": "",
                    "exitCode": None,
                    "status": "inProgress",
                })
            elif method == "turn/steer":
                steer_txt = msg["params"]["input"][0]["text"]
                send({"id": req_id, "result": {"turnId": "turn-1"}})
                notify("item/completed", item={
                    "id": "cmd-1",
                    "type": "commandExecution",
                    "command": "pytest -q",
                    "aggregatedOutput": "failed 1",
                    "exitCode": 1,
                    "status": "completed",
                })
                notify("item/agentMessage/delta", itemId="a1", delta="Fixed ")
                notify("item/agentMessage/delta", itemId="a1", delta=steer_txt)
                notify("item/completed", item={
                    "id": "a1",
                    "type": "agentMessage",
                    "text": f"Fixed {steer_txt}",
                })
                notify("thread/tokenUsage/updated", tokenUsage={"total": {
                    "inputTokens": 200, "cachedInputTokens": 120, "outputTokens": 30
                }})
                notify("turn/completed", turn={"id": "turn-1", "status": "completed"})
        """,
    )

    async def run() -> tuple[list[tuple[str, str, dict[str, Any]]], Any]:
        app = CodexAppServerSession([codex_exec], cwd=str(tmp_path), model="gpt-5-codex")
        session = CodexLiveSession(app, runtime_type="codex")
        canonical: list[tuple[str, str, dict[str, Any]]] = []
        tool_started = asyncio.Event()

        async def on_event(kind: str, text: str, meta: dict[str, Any]) -> None:
            canonical.append((kind, text, meta))
            if kind == "tool_start":
                tool_started.set()

        try:
            task = asyncio.create_task(session.run_turn("run tests", on_event))
            await asyncio.wait_for(tool_started.wait(), timeout=5)
            steer_res = await session.steer("edge case")
            assert steer_res is DeliveryResult.ACCEPTED
            result = await asyncio.wait_for(task, timeout=5)
            return canonical, result
        finally:
            await session.stop()

    canonical, result = asyncio.run(run())
    assert result.outcome == "succeeded"
    assert result.summary == "Fixed edge case"
    assert result.cached_input_tokens == 120

    kinds = [k for k, _, _ in canonical]
    assert "steer" in kinds
    assert kinds.index("steer") > kinds.index("tool_start")
    assert [k for k in kinds if k != "steer"] == [
        "thinking_delta",
        "thinking_delta",
        "tool_start",
        "tool_end",
        "assistant_delta",
        "assistant_delta",
    ]
    assert [t for k, t, _ in canonical if k == "thinking_delta"] == ["thinking ", "deeply"]
    assert [t for k, t, _ in canonical if k == "assistant_delta"] == ["Fixed ", "edge case"]
    tool_start_meta = next(m for k, _, m in canonical if k == "tool_start")
    assert tool_start_meta["tool_use_id"] == "cmd-1" and tool_start_meta["label"] == "pytest -q"
    tool_end_meta = next(m for k, _, m in canonical if k == "tool_end")
    assert tool_end_meta["tool_use_id"] == "cmd-1" and tool_end_meta["is_error"] is True
    assert next(t for k, t, _ in canonical if k == "steer") == "edge case"


def test_claude_live_session_streams_all_canonical_events_and_steer(tmp_path: Path) -> None:
    claude_exec = _write_exec(
        tmp_path,
        "fake-claude-stream",
        """\
        import json, sys

        def emit(obj):
            print(json.dumps(obj), flush=True)

        turn_no = 0
        for raw in sys.stdin:
            msg = json.loads(raw)
            if msg.get("type") != "user":
                continue
            turn_no += 1
            if turn_no == 1:
                emit({"type": "system", "subtype": "init", "session_id": "cl-sess-1"})
                emit({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0,
                      "delta": {"type": "thinking_delta", "thinking": "analyzing "}}})
                emit({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0,
                      "delta": {"type": "thinking_delta", "thinking": "diff"}}})
                emit({"type": "stream_event", "event": {"type": "content_block_start", "index": 1,
                      "content_block": {"type": "tool_use", "id": "tu-cl-1", "name": "Bash"}}})
                emit({"type": "assistant", "session_id": "cl-sess-1", "message": {"role": "assistant", "content": [
                    {"type": "thinking", "thinking": "analyzing diff"},
                    {"type": "tool_use", "id": "tu-cl-1", "name": "Bash", "input": {"command": "ls"}},
                ]}})
            else:
                steer_txt = msg["message"]["content"]
                emit({"type": "user", "isReplay": True, "uuid": msg.get("uuid"), "session_id": "cl-sess-1",
                      "message": msg["message"]})
                emit({"type": "user", "session_id": "cl-sess-1", "message": {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "tu-cl-1", "content": "ok", "is_error": False},
                ]}})
                emit({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0,
                      "delta": {"type": "text_delta", "text": "Reply: "}}})
                emit({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0,
                      "delta": {"type": "text_delta", "text": steer_txt}}})
                emit({"type": "assistant", "session_id": "cl-sess-1", "message": {"role": "assistant", "content": [
                    {"type": "text", "text": f"Reply: {steer_txt}"},
                ]}})
                emit({"type": "result", "subtype": "success", "is_error": False,
                      "session_id": "cl-sess-1", "result": f"Reply: {steer_txt}"})
        """,
    )

    async def run() -> tuple[list[tuple[str, str, dict[str, Any]]], Any]:
        session = ClaudeLiveSession(
            label="worker-claude",
            command=[claude_exec],
            cwd=str(tmp_path),
            env=None,
            signature="sig-cl",
        )
        canonical: list[tuple[str, str, dict[str, Any]]] = []
        tool_started = asyncio.Event()

        async def on_event(kind: str, text: str, meta: dict[str, Any]) -> None:
            canonical.append((kind, text, meta))
            if kind == "tool_start":
                tool_started.set()

        try:
            task = asyncio.create_task(session.run_turn("check repo", on_event))
            await asyncio.wait_for(tool_started.wait(), timeout=5)
            steer_res = await session.steer("keep it brief")
            assert steer_res is DeliveryResult.ACCEPTED
            result = await asyncio.wait_for(task, timeout=5)
            return canonical, result
        finally:
            await session.stop()

    canonical, result = asyncio.run(run())
    assert result.outcome == "succeeded"
    assert result.summary == "Reply: keep it brief"
    assert result.session_id == "cl-sess-1"

    kinds = [k for k, _, _ in canonical]
    assert "steer" in kinds
    assert kinds.index("steer") > kinds.index("tool_start")
    assert [k for k in kinds if k != "steer"] == [
        "thinking_delta",
        "thinking_delta",
        "tool_start",
        "tool_end",
        "assistant_delta",
        "assistant_delta",
    ]
    assert next((t, m) for k, t, m in canonical if k == "steer") == (
        "keep it brief",
        {"runtime": "claude-code", "delivery": "accepted"},
    )
    assert [t for k, t, _ in canonical if k == "thinking_delta"] == ["analyzing ", "diff"]
    assert [t for k, t, _ in canonical if k == "assistant_delta"] == ["Reply: ", "keep it brief"]
    assert next(m for k, _, m in canonical if k == "tool_start") == {
        "tool_use_id": "tu-cl-1",
        "name": "Bash",
        "label": "Bash",
    }
    assert next(m for k, _, m in canonical if k == "tool_end") == {
        "tool_use_id": "tu-cl-1",
        "name": "Bash",
        "is_error": False,
    }


def test_legacy_single_arg_on_event_callback_remains_backward_compatible(tmp_path: Path) -> None:
    codex_exec = _write_exec(
        tmp_path,
        "fake-codex-legacy",
        """\
        import json, sys

        def send(obj):
            print(json.dumps({"jsonrpc": "2.0", **obj}), flush=True)

        def notify(method, **params):
            send({"method": method, "params": {"threadId": "thr-leg", "turnId": "turn-1", **params}})

        for raw in sys.stdin:
            msg = json.loads(raw)
            method = msg.get("method")
            req_id = msg.get("id")
            if method == "initialize":
                send({"id": req_id, "result": {}})
            elif method == "initialized":
                continue
            elif method == "thread/start":
                send({"id": req_id, "result": {"thread": {"id": "thr-leg"}}})
            elif method == "turn/start":
                send({"id": req_id, "result": {"turn": {"id": "turn-1"}}})
                notify("item/agentMessage/delta", itemId="a1", delta="hello")
                notify("item/completed", item={"id": "a1", "type": "agentMessage", "text": "hello"})
                notify("turn/completed", turn={"id": "turn-1", "status": "completed"})
        """,
    )

    async def run() -> list[dict[str, Any]]:
        app = CodexAppServerSession([codex_exec], cwd=str(tmp_path), model="gpt-5-codex")
        session = CodexLiveSession(app, runtime_type="codex")
        raw_events: list[dict[str, Any]] = []

        async def legacy_on_event(event: dict[str, Any]) -> None:
            raw_events.append(event)

        try:
            res = await session.run_turn("hi", legacy_on_event)
            assert res.outcome == "succeeded" and res.summary == "hello"
            return raw_events
        finally:
            await session.stop()

    raw_events = asyncio.run(run())
    assert any(e.get("type") == "stream_event" for e in raw_events)
    assert any(e.get("type") == "assistant" for e in raw_events)
    assert any(e.get("type") == "result" for e in raw_events)


def test_codex_stream_events_and_extract_canonical_events_unit() -> None:
    assert codex_stream_events("item/agentMessage/delta", {"delta": "hi"}) == [{
        "type": "stream_event",
        "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "hi"}},
    }]
    assert codex_stream_events("item/reasoning/summaryTextDelta", {"delta": "hmm"}) == [{
        "type": "stream_event",
        "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "hmm"}},
    }]
    assert codex_stream_events("item/reasoning/textDelta", {"delta": "more"}) == [{
        "type": "stream_event",
        "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "more"}},
    }]

    # Non-streaming assistant fallback still produces assistant_delta & thinking_delta without duplication.
    st = LiveStreamState()
    evs = extract_canonical_events(
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "thinking", "thinking": "full thought"},
                    {"type": "text", "text": "full reply"},
                ]
            },
        },
        state=st,
    )
    assert [(k, t) for k, t, _ in evs] == [("thinking_delta", "full thought"), ("assistant_delta", "full reply")]
