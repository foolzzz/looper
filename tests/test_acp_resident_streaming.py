"""Tests for ACP resident real-time delta streaming and workspace_hooks_refusal caching."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
from pathlib import Path
from typing import Any

import pytest

from looper.agents.runtimes import agy
from looper.agents.runtimes.acp_resident import (
    AcpResidentSession,
    AcpResidentSpec,
    AcpResidentTurn,
)
from looper.agents.runtimes.agy import (
    WorkspaceHooksRefused,
    _clear_hooks_cache,
    workspace_hooks_refusal,
)

FAKE = Path(__file__).with_name("fake_agy_acp.py")


def _update(session_update: str, /, **fields: Any) -> dict[str, Any]:
    return {
        "method": "session/update",
        "params": {
            "sessionId": "s1",
            "update": {"sessionUpdate": session_update, **fields},
        },
    }


def _executable(tmp_path: Path, scenario: str, name: str = "fake-acp") -> tuple[str, Path]:
    trace = tmp_path / f"{name}.trace.jsonl"
    script = tmp_path / name
    script.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" --trace "{trace}" --scenario "{scenario}" "$@"\n',
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return str(script), trace


# --- AcpResidentTurn real-time streaming ---


def test_turn_stream_deltas_disabled_by_default() -> None:
    turn = AcpResidentTurn(runtime_name="agy", model="gemini-4-neon-low", session_id="s1")
    assert turn.feed(_update("agent_thought_chunk", content={"type": "text", "text": "plan"})) == []
    assert turn.feed(_update("agent_message_chunk", content={"type": "text", "text": "hi"})) == []


def test_turn_streams_text_deltas_immediately_per_chunk() -> None:
    turn = AcpResidentTurn(
        runtime_name="agy",
        model="gemini-4-neon-low",
        session_id="s1",
        stream_deltas=True,
    )
    e1 = turn.feed(_update("agent_message_chunk", content={"type": "text", "text": "Hello "}))
    e2 = turn.feed(_update("agent_message_chunk", content={"type": "text", "text": ""}))
    e3 = turn.feed(_update("agent_message_chunk", content={"type": "text", "text": "world!"}))

    assert e1 == [
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "Hello "},
            },
        }
    ]
    assert e2 == []
    assert e3 == [
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "world!"},
            },
        }
    ]

    tail = turn.finish({"result": {"stopReason": "end_turn"}}, duration_ms=42)
    assert [e["type"] for e in tail] == ["assistant", "result"]
    assert tail[0]["message"]["content"] == [{"type": "text", "text": "Hello world!"}]
    assert tail[1]["result"] == "Hello world!"


def test_turn_streams_every_thinking_delta_chunk() -> None:
    turn = AcpResidentTurn(
        runtime_name="agy",
        model="gemini-4-neon-low",
        session_id="s1",
        stream_deltas=True,
    )
    first = turn.feed(_update("agent_thought_chunk", content={"type": "text", "text": "step 1"}))
    empty = turn.feed(_update("agent_thought_chunk", content={"type": "text", "text": ""}))
    second = turn.feed(_update("agent_thought_chunk", content={"type": "text", "text": " step 2"}))
    assert first == [
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "thinking_delta", "thinking": "step 1"},
            },
        }
    ]
    assert empty == []
    assert second == [
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "thinking_delta", "thinking": " step 2"},
            },
        }
    ]

    # Switching to text and back to thinking continues streaming every thinking chunk.
    text_ev = turn.feed(_update("agent_message_chunk", content={"type": "text", "text": "ok"}))
    assert text_ev[0]["event"]["delta"] == {"type": "text_delta", "text": "ok"}
    re_think = turn.feed(_update("agent_thought_chunk", content={"type": "text", "text": "more"}))
    assert re_think[0]["event"]["delta"] == {"type": "thinking_delta", "thinking": "more"}
    more_think = turn.feed(_update("agent_thought_chunk", content={"type": "text", "text": " thoughts"}))
    assert more_think[0]["event"]["delta"] == {"type": "thinking_delta", "thinking": " thoughts"}


def test_turn_emits_tool_call_start_immediately_before_raw_input_completes() -> None:
    turn = AcpResidentTurn(
        runtime_name="agy",
        model="gemini-4-neon-low",
        session_id="s1",
        stream_deltas=True,
    )
    # Initial tool_call arrives without rawInput -> tool_call_start emitted immediately, no assistant flush yet.
    start_events = turn.feed(
        _update("tool_call", toolCallId="tc-1", name="read_file", title="Read README.md", kind="read")
    )
    assert start_events == [
        {
            "type": "stream_event",
            "event": {
                "type": "tool_call_start",
                "tool_use_id": "tc-1",
                "name": "read_file",
                "label": "Read README.md",
            },
        }
    ]

    # Follow-up tool_call_update delivers rawInput -> emits full assistant tool_use without duplicating tool_call_start.
    input_events = turn.feed(
        _update("tool_call_update", toolCallId="tc-1", rawInput={"path": "README.md"})
    )
    assert [e["type"] for e in input_events] == ["assistant"]
    assert input_events[0]["message"]["content"] == [
        {"type": "tool_use", "id": "tc-1", "name": "read_file", "input": {"path": "README.md"}}
    ]

    # Terminal update emits tool_result without re-emitting tool_call_start.
    end_events = turn.feed(
        _update(
            "tool_call_update",
            toolCallId="tc-1",
            status="completed",
            content=[{"type": "content", "content": {"type": "text", "text": "readme body"}}],
        )
    )
    assert [e["type"] for e in end_events] == ["user"]
    assert end_events[0]["message"]["content"][0]["tool_use_id"] == "tc-1"
    assert end_events[0]["message"]["content"][0]["is_error"] is False


def test_multi_tool_turn_streams_without_duplication_or_loss() -> None:
    turn = AcpResidentTurn(
        runtime_name="agy",
        model="gemini-4-neon-low",
        session_id="s1",
        stream_deltas=True,
    )
    updates = [
        _update("agent_thought_chunk", content={"type": "text", "text": "inspecting"}),
        _update("agent_thought_chunk", content={"type": "text", "text": " repo"}),
        _update("agent_message_chunk", content={"type": "text", "text": "Checking "}),
        _update("agent_message_chunk", content={"type": "text", "text": "README."}),
        _update("tool_call", toolCallId="c1", title="view_file", kind="read", rawInput={"path": "README.md"}),
        _update(
            "tool_call_update",
            toolCallId="c1",
            status="completed",
            content=[{"type": "content", "content": {"type": "text", "text": "file contents"}}],
        ),
        _update("agent_thought_chunk", content={"type": "text", "text": "synthesizing"}),
        _update("agent_thought_chunk", content={"type": "text", "text": " reply"}),
        _update("agent_message_chunk", content={"type": "text", "text": "All "}),
        _update("agent_message_chunk", content={"type": "text", "text": "good."}),
    ]
    emitted: list[dict[str, Any]] = []
    for note in updates:
        emitted.extend(turn.feed(note))
    emitted.extend(turn.finish({"result": {"stopReason": "end_turn"}}, duration_ms=100))

    # Replay through Manager's exact streaming + persistence contract.
    streamed_deltas: list[str] = []
    phases: list[str] = []
    text_parts: list[str] = []
    streamed_partials = False
    thinking_announced = False
    model_output_before_text = False

    for payload in emitted:
        etype = payload.get("type")
        if etype == "stream_event":
            delta = (payload.get("event") or {}).get("delta") or {}
            if delta.get("type") == "text_delta" and delta.get("text"):
                thinking_announced = False
                streamed_partials = True
                streamed_deltas.append(delta["text"])
            elif delta.get("type") == "thinking_delta":
                if not streamed_partials:
                    model_output_before_text = False
                if not thinking_announced:
                    thinking_announced = True
                    phases.append("thinking")
        elif etype == "assistant":
            for block in (payload.get("message") or {}).get("content") or []:
                btype = block.get("type")
                if btype == "text" and block.get("text"):
                    text_parts.append(block["text"])
                    if not streamed_partials:
                        streamed_deltas.append(block["text"])
                elif btype == "tool_use":
                    thinking_announced = False
                    phases.append(f"tool:{block.get('name')}")

    assert not model_output_before_text
    assert streamed_deltas == ["Checking ", "README.", "All ", "good."]
    assert "".join(streamed_deltas) == "Checking README.All good."
    assert text_parts == ["Checking README.", "All good."]
    assert phases == ["thinking", "tool:view_file", "thinking"]
    assert emitted[-1]["type"] == "result"
    assert emitted[-1]["result"] == "All good."


def test_acp_resident_session_streams_deltas_live_before_assistant_flush(tmp_path: Path) -> None:
    script_path = tmp_path / "script.json"
    script_path.write_text(
        json.dumps(
            {
                "turns": [
                    [
                        {
                            "op": "emit_update",
                            "updateType": "agent_thought_chunk",
                            "fields": {"content": {"type": "text", "text": "thinking part 1"}},
                        },
                        {
                            "op": "emit_update",
                            "updateType": "agent_thought_chunk",
                            "fields": {"content": {"type": "text", "text": " thinking part 2"}},
                        },
                        {
                            "op": "emit_update",
                            "updateType": "agent_message_chunk",
                            "fields": {"content": {"type": "text", "text": "Hello "}},
                        },
                        {
                            "op": "emit_update",
                            "updateType": "agent_message_chunk",
                            "fields": {"content": {"type": "text", "text": "live"}},
                        },
                        {
                            "op": "emit_update",
                            "updateType": "tool_call",
                            "fields": {"toolCallId": "tc1", "title": "search", "kind": "search", "rawInput": {"q": "x"}},
                        },
                        {
                            "op": "emit_update",
                            "updateType": "tool_call_update",
                            "fields": {
                                "toolCallId": "tc1",
                                "status": "completed",
                                "content": [{"type": "content", "content": {"type": "text", "text": "found"}}],
                            },
                        },
                        {
                            "op": "emit_update",
                            "updateType": "agent_thought_chunk",
                            "fields": {"content": {"type": "text", "text": "wrapping up"}},
                        },
                        {
                            "op": "emit_update",
                            "updateType": "agent_message_chunk",
                            "fields": {"content": {"type": "text", "text": " Final"}},
                        },
                        {"op": "finish", "text": " answer!"},
                    ]
                ]
            }
        ),
        encoding="utf-8",
    )
    executable, _ = _executable(tmp_path, f"script:{script_path}")
    gemini_dir = tmp_path / "session-dir"

    def parse(command: list[str]) -> AcpResidentSpec:
        del command

        def prepare() -> None:
            (gemini_dir / "config").mkdir(parents=True, exist_ok=True)
            (gemini_dir / "config" / "mcp_config.json").write_text('{"mcpServers":{}}\n', encoding="utf-8")

        return AcpResidentSpec(
            argv=[executable, "acp", "--gemini-dir", str(gemini_dir), "--disable-telemetry"],
            runtime_name="agy",
            executable=executable,
            model="gemini-4-neon-low",
            set_model=True,
            prepare=prepare,
        )

    session = AcpResidentSession(label="manager", runtime_label="Agy", parse_resident=parse)
    seen: list[dict[str, Any]] = []

    async def on_event(event: dict[str, Any]) -> None:
        seen.append(event)

    async def run() -> Any:
        await session.start([executable, "acp"], cwd=str(tmp_path), signature="sig-stream")
        try:
            return await session.run_turn("ping", on_event)
        finally:
            await session.stop()

    turn = asyncio.run(asyncio.wait_for(run(), 30))
    assert not turn.result_event["is_error"]
    assert turn.result_event["result"] == " Final answer!"

    stream_events = [e["event"] for e in seen if e.get("type") == "stream_event"]
    stream_deltas = [
        (ev["delta"]["type"], ev["delta"].get("text") or ev["delta"].get("thinking"))
        for ev in stream_events
        if ev.get("type") == "content_block_delta"
    ]
    assert stream_deltas == [
        ("thinking_delta", "thinking part 1"),
        ("thinking_delta", " thinking part 2"),
        ("text_delta", "Hello "),
        ("text_delta", "live"),
        ("thinking_delta", "wrapping up"),
        ("text_delta", " Final"),
        ("text_delta", " answer!"),
    ]
    tool_starts = [ev for ev in stream_events if ev.get("type") == "tool_call_start"]
    assert tool_starts == [
        {"type": "tool_call_start", "tool_use_id": "tc1", "name": "search", "label": "search"}
    ]
    # Streaming events arrive before the flushed assistant messages and result.
    first_delta_idx = next(i for i, e in enumerate(seen) if e.get("type") == "stream_event")
    first_assistant_idx = next(i for i, e in enumerate(seen) if e.get("type") == "assistant")
    assert first_delta_idx < first_assistant_idx


# --- workspace_hooks_refusal caching & invalidation ---


def _make_repo(path: Path) -> Path:
    (path / ".git").mkdir(parents=True, exist_ok=True)
    return path


def test_workspace_hooks_cache_hits_and_invalidates_on_subdir_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_hooks_cache()
    home = tmp_path / "home"
    repo = _make_repo(home / "repo")
    sub = repo / "pkg" / "nested"
    sub.mkdir(parents=True)

    walk_calls = 0
    real_walk = os.walk

    def counting_walk(*args: Any, **kwargs: Any):
        nonlocal walk_calls
        walk_calls += 1
        return real_walk(*args, **kwargs)

    monkeypatch.setattr(agy.os, "walk", counting_walk)

    # First call scans the tree and caches clean result.
    assert workspace_hooks_refusal([repo], home=home) is None
    assert walk_calls == 1

    # Second call hits cache without running os.walk.
    assert workspace_hooks_refusal([repo], home=home) is None
    assert walk_calls == 1

    # Adding .agents/hooks.json in a nested subdirectory invalidates immediately (0ms).
    hook = sub / ".agents" / "hooks.json"
    hook.parent.mkdir(parents=True)
    hook.write_text("{}", encoding="utf-8")
    refusal = workspace_hooks_refusal([repo], home=home)
    assert isinstance(refusal, WorkspaceHooksRefused)
    assert refusal.path == Path(os.path.realpath(hook))
    assert walk_calls == 2

    # Refusals are never cached: removing the hook allows the next call immediately.
    hook.unlink()
    assert workspace_hooks_refusal([repo], home=home) is None
    assert walk_calls == 3


def test_workspace_hooks_cache_invalidates_on_existing_agents_dir_and_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_hooks_cache()
    home = tmp_path / "home"
    repo = _make_repo(home / "repo")
    (repo / ".agents" / "skills" / "demo").mkdir(parents=True)
    sub = repo / "sub"
    sub.mkdir()

    walk_calls = 0
    real_walk = os.walk

    def counting_walk(*args: Any, **kwargs: Any):
        nonlocal walk_calls
        walk_calls += 1
        return real_walk(*args, **kwargs)

    monkeypatch.setattr(agy.os, "walk", counting_walk)

    assert workspace_hooks_refusal([repo], home=home) is None
    assert workspace_hooks_refusal([repo], home=home) is None
    assert walk_calls == 1

    # Dropping hooks.json into an already-existing .agents/ dir invalidates immediately.
    root_hook = repo / ".agents" / "hooks.json"
    root_hook.write_text("{}", encoding="utf-8")
    refusal = workspace_hooks_refusal([repo], home=home)
    assert isinstance(refusal, WorkspaceHooksRefused)
    assert refusal.path == Path(os.path.realpath(root_hook))
    root_hook.unlink()

    # Re-populate cache cleanly.
    assert workspace_hooks_refusal([repo], home=home) is None
    calls_before_symlink = walk_calls

    # Creating a symlink sub/.agents -> elsewhere (with hooks.json) invalidates immediately.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "hooks.json").write_text("{}", encoding="utf-8")
    (sub / ".agents").symlink_to(elsewhere)
    refusal = workspace_hooks_refusal([repo], home=home)
    assert isinstance(refusal, WorkspaceHooksRefused)
    assert walk_calls == calls_before_symlink + 1


def test_workspace_hooks_cache_ttl_expiry_clear_and_large_tree_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_hooks_cache()
    home = tmp_path / "home"
    repo = _make_repo(home / "repo")
    for idx in range(5):
        (repo / f"d{idx}").mkdir()

    now = [100.0]
    monkeypatch.setattr(agy.time, "monotonic", lambda: now[0])
    # Force large-tree fallback mode (> stat limit).
    monkeypatch.setattr(agy, "_HOOKS_CACHE_STAT_LIMIT", 2)

    walk_calls = 0
    real_walk = os.walk

    def counting_walk(*args: Any, **kwargs: Any):
        nonlocal walk_calls
        walk_calls += 1
        return real_walk(*args, **kwargs)

    monkeypatch.setattr(agy.os, "walk", counting_walk)

    assert workspace_hooks_refusal([repo], home=home) is None
    assert walk_calls == 1

    # Within TTL: cache hit even in large-tree mode.
    now[0] += 1.0
    assert workspace_hooks_refusal([repo], home=home) is None
    assert walk_calls == 1

    # Root .agents/hooks.json still invalidates immediately in large-tree mode.
    root_hook = repo / ".agents" / "hooks.json"
    root_hook.parent.mkdir()
    root_hook.write_text("{}", encoding="utf-8")
    refusal = workspace_hooks_refusal([repo], home=home)
    assert isinstance(refusal, WorkspaceHooksRefused)
    root_hook.unlink()
    root_hook.parent.rmdir()

    # Re-cache and verify TTL expiration triggers a fresh walk.
    assert workspace_hooks_refusal([repo], home=home) is None
    before_expiry = walk_calls
    now[0] += agy._HOOKS_CACHE_TTL_SEC + 0.1
    assert workspace_hooks_refusal([repo], home=home) is None
    assert walk_calls == before_expiry + 1

    # Explicit clear forces a fresh walk.
    _clear_hooks_cache()
    assert workspace_hooks_refusal([repo], home=home) is None
    assert walk_calls == before_expiry + 2


def test_workspace_hooks_cache_is_bounded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_hooks_cache()
    monkeypatch.setattr(agy, "_HOOKS_CACHE_MAX", 3)
    home = tmp_path / "home"
    for idx in range(5):
        repo = _make_repo(home / f"repo-{idx}")
        assert workspace_hooks_refusal([repo], home=home) is None
    assert len(agy._HOOKS_CACHE) == 3
