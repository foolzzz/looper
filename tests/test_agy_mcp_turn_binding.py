"""Tests for ACP ``call_mcp_tool`` unwrapping and turn-binding enforcement."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from looper.agents import chat_settings
from looper.agents.ops import Call, Risk, Tool, Turn
from looper.agents.ops.service import ManagerOps, Platform
from looper.agents.runtimes.acp_resident import AcpResidentTurn
from looper.agents.tiers.manager import _looper_call


@pytest.mark.parametrize(
    ("tool_name", "raw_input", "expected"),
    [
        # PascalCase keys with dict Arguments
        (
            "call_mcp_tool",
            {
                "ServerName": "looper",
                "ToolName": "looper_task_create",
                "Arguments": {"title": "Fix bug", "start": True},
            },
            ("looper_task_create", {"title": "Fix bug", "start": True}),
        ),
        # snake_case keys with dict arguments
        (
            "call_mcp_tool",
            {
                "server_name": "looper",
                "tool_name": "looper_task_create",
                "arguments": {"title": "Fix bug"},
            },
            ("looper_task_create", {"title": "Fix bug"}),
        ),
        # JSON-stringified Arguments (PascalCase & snake_case)
        (
            "call_mcp_tool",
            {
                "ServerName": "looper",
                "ToolName": "looper_task_control",
                "Arguments": json.dumps({"task_id": "t-1", "action": "start"}),
            },
            ("looper_task_control", {"task_id": "t-1", "action": "start"}),
        ),
        (
            "call_mcp_tool",
            {
                "server_name": "looper",
                "tool_name": "looper_task_control",
                "arguments": json.dumps({"task_id": "t-2", "action": "stop"}),
            },
            ("looper_task_control", {"task_id": "t-2", "action": "stop"}),
        ),
        # mcp__looper__ and looper__ prefixes inside ToolName
        (
            "call_mcp_tool",
            {
                "ServerName": "looper",
                "ToolName": "mcp__looper__looper_task_create",
                "Arguments": {"title": "Prefixed"},
            },
            ("looper_task_create", {"title": "Prefixed"}),
        ),
        (
            "call_mcp_tool",
            {
                "ToolName": "mcp__looper__looper_task_create",
                "Arguments": {"title": "No server"},
            },
            ("looper_task_create", {"title": "No server"}),
        ),
        (
            "call_mcp_tool",
            {
                "tool_name": "looper__looper_task_update",
                "arguments": {"task_id": "t-1"},
            },
            ("looper_task_update", {"task_id": "t-1"}),
        ),
        # ToolName starting with looper_ when ServerName is omitted
        (
            "call_mcp_tool",
            {
                "ToolName": "looper_task_create",
                "Arguments": {"title": "Implicit server"},
            },
            ("looper_task_create", {"title": "Implicit server"}),
        ),
        # ServerName == looper with unprefixed test tool name
        (
            "call_mcp_tool",
            {
                "ServerName": "looper",
                "ToolName": "t_write",
                "Arguments": {"n": 7},
            },
            ("t_write", {"n": 7}),
        ),
        # Missing / empty Arguments -> safe empty dict
        (
            "call_mcp_tool",
            {"ServerName": "looper", "ToolName": "looper_overview"},
            ("looper_overview", {}),
        ),
        (
            "call_mcp_tool",
            {"ServerName": "looper", "ToolName": "looper_overview", "Arguments": "   "},
            ("looper_overview", {}),
        ),
        # Malformed JSON or non-object JSON -> safe fallback to {}
        (
            "call_mcp_tool",
            {"ServerName": "looper", "ToolName": "looper_task_create", "Arguments": "{not valid json"},
            ("looper_task_create", {}),
        ),
        (
            "call_mcp_tool",
            {"ServerName": "looper", "ToolName": "looper_task_create", "Arguments": "[1, 2, 3]"},
            ("looper_task_create", {}),
        ),
        # Existing Grok use_tool and direct prefixes preserved
        (
            "use_tool",
            {"tool_name": "looper__looper_task_create", "tool_input": json.dumps({"title": "Grok"})},
            ("looper_task_create", {"title": "Grok"}),
        ),
        (
            "mcp__looper__looper_task_create",
            {"title": "Direct"},
            ("looper_task_create", {"title": "Direct"}),
        ),
        (
            "Bash",
            {"command": "ls"},
            ("Bash", {"command": "ls"}),
        ),
    ],
)
def test_looper_call_unwraps_call_mcp_tool_and_preserves_existing_formats(
    tool_name: str,
    raw_input: dict[str, Any],
    expected: tuple[str, dict[str, Any]],
) -> None:
    assert _looper_call(tool_name, raw_input) == expected


@pytest.mark.parametrize(
    "raw_input",
    [
        {"ServerName": "obs", "ToolName": "obs_read", "Arguments": {"path": "README.md"}},
        {"server_name": "obs", "tool_name": "obs_write", "arguments": {"path": "x.md"}},
        # Explicit non-looper server must not unwrap even if ToolName starts with looper_
        {"ServerName": "obs", "ToolName": "looper_task_create", "Arguments": {"title": "Spoof"}},
        {"ServerName": "obs", "ToolName": "mcp__looper__looper_task_create", "Arguments": {}},
        # Missing ServerName and non-looper ToolName
        {"ToolName": "obs_read", "Arguments": {}},
        # Missing or blank ToolName
        {"ServerName": "looper", "Arguments": {}},
        {"ServerName": "looper", "ToolName": "   ", "Arguments": {}},
        {"ServerName": "looper", "ToolName": "mcp__looper__", "Arguments": {}},
        # Non-string ServerName
        {"ServerName": 123, "ToolName": "looper_task_create", "Arguments": {}},
        # Empty input
        {},
    ],
)
def test_looper_call_returns_none_for_non_looper_or_invalid_call_mcp_tool(raw_input: dict[str, Any]) -> None:
    assert _looper_call("call_mcp_tool", raw_input) is None


def test_end_to_end_acp_late_raw_input_satisfies_manager_ops_turn_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An ACP turn whose ``call_mcp_tool`` rawInput arrives in ``tool_call_update`` matches ``ManagerOps``."""
    from looper.agents.ops import service

    monkeypatch.setattr(chat_settings, "_stop_enabled", True)
    monkeypatch.setattr(service, "MATCH_WAIT_SEC", 0.1)

    writes: list[dict[str, Any]] = []

    async def handle_write(call: Call) -> dict[str, Any]:
        writes.append(dict(call.arguments))
        return {"ok": True}

    schema = {
        "type": "object",
        "properties": {"title": {"type": "string"}},
        "required": ["title"],
    }
    ops = ManagerOps(
        Platform(bus=None, task_router=None),
        url="http://127.0.0.1:9/",
        token="tok",
        tools=(Tool("looper_task_create", "create task", schema, Risk.WRITE, handle_write),),
    )
    ops._working_at = ops._clock()

    async def fake_current_scope():
        return ops._scope

    async def fake_record(*args: Any, **kwargs: Any) -> None:
        return None

    async def fake_outside_content(*args: Any, **kwargs: Any) -> tuple[str, ...]:
        return ()

    monkeypatch.setattr(ops, "current_scope", fake_current_scope)
    monkeypatch.setattr(ops, "_record", fake_record)
    monkeypatch.setattr(ops, "_outside_content", fake_outside_content)

    turn = Turn(channel="web", chat="web-1", message_id="m-1", require_match=True, runtime="agy")
    binding = "bind-agy-1"
    ops.begin_turn(turn, binding)

    acp_turn = AcpResidentTurn(runtime_name="agy", model="test-model", session_id="s-1")

    def feed_and_expect(update: dict[str, Any]) -> list[dict[str, Any]]:
        emitted = acp_turn.feed({"method": "session/update", "params": {"sessionId": "s-1", "update": update}})
        for event in emitted:
            if event.get("type") != "assistant":
                continue
            for block in (event.get("message") or {}).get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    unwrapped = _looper_call(block.get("name"), block.get("input"))
                    if unwrapped is None:
                        continue
                    bare, arguments = unwrapped
                    ops.expect(binding, bare, arguments, call_id=block.get("id"))
        return emitted

    async def run() -> tuple[dict[str, Any], dict[str, Any]]:
        # 1. Non-looper MCP call on obs is ignored and must not satisfy looper writes.
        feed_and_expect(
            {
                "sessionUpdate": "tool_call",
                "toolCallId": "tc-obs",
                "name": "call_mcp_tool",
                "kind": "execute",
                "rawInput": {"ServerName": "obs", "ToolName": "obs_read", "Arguments": {"path": "a.md"}},
            }
        )
        unmatched = await ops.call("looper_task_create", {"title": "Unmatched"}, binding=binding)

        # 2. Looper MCP call starts with empty rawInput on tool_call, then receives arguments in tool_call_update.
        assert (
            feed_and_expect(
                {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "tc-create",
                    "name": "call_mcp_tool",
                    "kind": "execute",
                    "rawInput": {},
                }
            )
            == []
        )
        emitted = feed_and_expect(
            {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "tc-create",
                "rawInput": {
                    "ServerName": "looper",
                    "ToolName": "looper_task_create",
                    "Arguments": json.dumps({"title": "Matched task"}),
                },
            }
        )
        assert len(emitted) == 1
        # MCP stdio bridge forwards the tool call without ACP's toolCallId -> matches by (tool, canonical args).
        matched = await ops.call("looper_task_create", {"title": "Matched task"}, binding=binding)
        return unmatched, matched

    unmatched, matched = asyncio.run(run())
    assert unmatched["status"] == "error"
    assert unmatched["error"]["code"] == "not_this_turn"
    assert matched["status"] == "ok"
    assert writes == [{"title": "Matched task"}]
