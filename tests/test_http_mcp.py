"""Tests for in-process Streamable HTTP MCP (POST /api/agent/v1/mcp) and HTTP MCP server configs."""

from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper import __version__
from looper.agents import http_mcp
from looper.agents.channels.web import WebChannelAdapter
from looper.agents.http_server import AgentHTTPServer
from looper.agents.library import AgentLibrary
from looper.agents.ops import Audience, ErrorCode, OpError, RestrictedTool, Risk, Tool
from looper.agents.ops.room import RoomOps
from looper.agents.ops.service import (
    MCP_TRANSPORT_ENV,
    ManagerOps,
    Platform,
    Turn,
    http_mcp_enabled,
    http_server_config,
    library_with_server,
    server_config,
)
from looper.agents.room import MemberKind, RoomService, Seat


def _http_call(
    url: str,
    *,
    method: str = "POST",
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=5.0) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, dict(exc.headers.items()), exc.read()


class _FakePlannerOps:
    TOKEN_PREFIX = "planner."

    def __init__(self, token: str) -> None:
        self._token = token
        self.calls: list[tuple[str, dict[str, Any], str | None]] = []

    def claims(self, header: str | None) -> bool:
        return bool(header and header.lower().startswith("bearer ") and header.split(" ", 1)[1].strip().startswith(self.TOKEN_PREFIX))

    async def works(self, header: str | None) -> bool:
        return header == f"Bearer {self._token}"

    async def listing(self, header: str | None) -> list[dict[str, Any]]:
        assert header == f"Bearer {self._token}"
        return [{"name": "looper_task_profiles", "description": "List profiles", "inputSchema": {"type": "object"}}]

    async def call(self, header: str | None, name: str, raw: Any, *, call_id: str | None = None) -> dict[str, Any]:
        self.calls.append((name, dict(raw or {}), call_id))
        return {"status": "ok", "result": {"tool": name, "call_id": call_id}}


class _FakeTaskManagerOps:
    TOKEN_PREFIX = "taskmgr."

    def __init__(self, token: str) -> None:
        self._token = token
        self.calls: list[tuple[str, dict[str, Any], str | None]] = []

    def claims(self, header: str | None) -> bool:
        return bool(header and header.lower().startswith("bearer ") and header.split(" ", 1)[1].strip().startswith(self.TOKEN_PREFIX))

    def authorized(self, header: str | None) -> bool:
        return header == f"Bearer {self._token}"

    async def task_exists(self, header: str | None) -> bool:
        return self.authorized(header)

    async def listing(self, header: str | None) -> list[dict[str, Any]]:
        return [{"name": "task_status", "description": "Read task", "inputSchema": {"type": "object"}}]

    async def call(self, header: str | None, name: str, raw: Any, *, call_id: str | None = None) -> dict[str, Any]:
        self.calls.append((name, dict(raw or {}), call_id))
        return {"status": "ok", "result": {"task_tool": name}}


async def _start_server(
    *,
    manager_ops: ManagerOps | None = None,
    planner_ops: Any = None,
    task_manager_ops: Any = None,
    room_ops: RoomOps | None = None,
) -> tuple[AgentHTTPServer, str]:
    server = AgentHTTPServer(
        host="127.0.0.1",
        port=0,
        web_adapter=WebChannelAdapter(),
        task_router=SimpleNamespace(),
        supervisor=SimpleNamespace(agents=[]),
        manager_ops=manager_ops,
        planner_ops=planner_ops,
        task_manager_ops=task_manager_ops,
        room_ops=room_ops,
    )
    await server.start()
    assert server._server is not None
    port = server._server.sockets[0].getsockname()[1]
    return server, f"http://127.0.0.1:{port}"


def test_http_mcp_auth_methods_lifecycle_and_errors(tmp_path: Path) -> None:
    seen_calls: list[dict[str, Any]] = []

    async def _echo_tool(call: Any) -> dict[str, Any]:
        seen_calls.append({"args": dict(call.arguments)})
        if call.arguments.get("fail"):
            raise OpError(ErrorCode.INVALID, "bad input requested")
        return {"echo": call.arguments.get("msg", "")}

    echo = Tool(
        name="looper_echo",
        description="Echo test tool",
        schema={"type": "object", "properties": {"msg": {"type": "string"}, "fail": {"type": "boolean"}}},
        risk=Risk.READ,
        run=_echo_tool,
    )
    mgr_token = "mgr-secret-token-xyz-987654"
    manager_ops = ManagerOps(Platform(bus=None, task_router=None), url="http://127.0.0.1:1", token=mgr_token, tools=[echo])

    async def _run() -> None:
        server, base_url = await _start_server(manager_ops=manager_ops)
        mcp_url = f"{base_url}/api/agent/v1/mcp"
        try:
            # 1) Missing / invalid token -> 401 JSON error, never leaking token
            status, _, raw = await asyncio.to_thread(
                _http_call, mcp_url, body=b'{"jsonrpc":"2.0","id":1,"method":"ping"}'
            )
            assert status == 401
            assert mgr_token not in raw.decode()

            status, _, raw = await asyncio.to_thread(
                _http_call,
                mcp_url,
                body=b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
                headers={"Authorization": "Bearer wrong-token"},
            )
            assert status == 401
            assert mgr_token not in raw.decode()

            auth_headers = {"Authorization": f"Bearer {mgr_token}", "Content-Type": "application/json"}

            # 2) GET /api/agent/v1/mcp -> 405 Method Not Allowed with Allow: POST
            status, resp_headers, _ = await asyncio.to_thread(
                _http_call, mcp_url, method="GET", headers={"Authorization": f"Bearer {mgr_token}"}
            )
            assert status == 405
            assert resp_headers.get("Allow") == "POST"

            # 3) initialize
            status, _, raw = await asyncio.to_thread(
                _http_call,
                mcp_url,
                body=json.dumps({
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-06-18"},
                }).encode(),
                headers=auth_headers,
            )
            assert status == 200
            init_resp = json.loads(raw)
            assert init_resp == {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "looper", "version": __version__},
                },
            }

            # 4) Notification (no id) -> 202 Accepted with empty body
            status, _, raw = await asyncio.to_thread(
                _http_call,
                mcp_url,
                body=json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode(),
                headers=auth_headers,
            )
            assert status == 202
            assert raw == b""

            # 5) ping
            status, _, raw = await asyncio.to_thread(
                _http_call,
                mcp_url,
                body=json.dumps({"jsonrpc": "2.0", "id": "p1", "method": "ping"}).encode(),
                headers=auth_headers,
            )
            assert status == 200
            assert json.loads(raw) == {"jsonrpc": "2.0", "id": "p1", "result": {}}

            # 6) tools/list (in-process, zero subprocess)
            status, _, raw = await asyncio.to_thread(
                _http_call,
                mcp_url,
                body=json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}).encode(),
                headers=auth_headers,
            )
            assert status == 200
            listed = json.loads(raw)
            assert any(t["name"] == "looper_echo" for t in listed["result"]["tools"])

            # 7) tools/call success + _meta toolUseId & X-Looper-Turn forwarding
            recorded_call_kwargs: list[dict[str, Any]] = []
            orig_call = manager_ops.call

            async def _spy_call(name: str, raw_args: Any, **kw: Any) -> dict[str, Any]:
                recorded_call_kwargs.append({"name": name, **kw})
                return await orig_call(name, raw_args, **kw)

            manager_ops.call = _spy_call  # type: ignore[method-assign]
            status, _, raw = await asyncio.to_thread(
                _http_call,
                mcp_url,
                body=json.dumps({
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "looper_echo",
                        "arguments": {"msg": "hello-http-mcp"},
                        "_meta": {"claudecode/toolUseId": "tu_meta_123"},
                    },
                }).encode(),
                headers={**auth_headers, "X-Looper-Turn": "turn-bind-42"},
            )
            assert status == 200
            call_resp = json.loads(raw)
            assert call_resp["result"]["isError"] is False
            tool_payload = json.loads(call_resp["result"]["content"][0]["text"])
            assert tool_payload["status"] == "ok"
            assert tool_payload["result"] == {"echo": "hello-http-mcp"}
            assert recorded_call_kwargs[-1]["binding"] == "turn-bind-42"
            assert recorded_call_kwargs[-1]["call_id"] == "tu_meta_123"

            # 8) tools/call error -> isError: True
            status, _, raw = await asyncio.to_thread(
                _http_call,
                mcp_url,
                body=json.dumps({
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "looper_echo", "arguments": {"fail": True}},
                }).encode(),
                headers={**auth_headers, "X-Looper-Call": "hdr_call_99"},
            )
            assert status == 200
            err_resp = json.loads(raw)
            assert err_resp["result"]["isError"] is True
            assert recorded_call_kwargs[-1]["call_id"] == "hdr_call_99"

            # 9) JSON-RPC error codes: -32700, -32600, -32601, -32602
            status, _, raw = await asyncio.to_thread(_http_call, mcp_url, body=b"{not-json", headers=auth_headers)
            assert json.loads(raw)["error"]["code"] == http_mcp.PARSE_ERROR

            status, _, raw = await asyncio.to_thread(_http_call, mcp_url, body=b"[]", headers=auth_headers)
            assert json.loads(raw)["error"]["code"] == http_mcp.INVALID_REQUEST

            status, _, raw = await asyncio.to_thread(
                _http_call,
                mcp_url,
                body=json.dumps({"jsonrpc": "2.0", "id": 5, "method": "nope/unknown"}).encode(),
                headers=auth_headers,
            )
            assert json.loads(raw)["error"]["code"] == http_mcp.METHOD_NOT_FOUND

            status, _, raw = await asyncio.to_thread(
                _http_call,
                mcp_url,
                body=json.dumps({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": ""}}).encode(),
                headers=auth_headers,
            )
            assert json.loads(raw)["error"]["code"] == http_mcp.INVALID_PARAMS
        finally:
            await server.stop()

    asyncio.run(_run())


def test_http_mcp_scopes_planner_task_manager_and_room_ops(tmp_path: Path) -> None:
    planner_token = "planner.secret-planner-token"
    task_mgr_token = "taskmgr.secret-taskmgr-token"
    planner_ops = _FakePlannerOps(planner_token)
    task_mgr_ops = _FakeTaskManagerOps(task_mgr_token)
    room_service = RoomService(bus=None, worker_pool=None)
    room_ops = RoomOps(room_service, url="http://127.0.0.1:1", runtime_root=tmp_path)
    seat = Seat(key="backend@s1", role="backend", kind=MemberKind.WORK, step_key="s1", run="run-1")
    room_token = room_ops.issue("task-1", seat, room=True, live_worker=True)

    async def _run() -> None:
        server, base_url = await _start_server(
            planner_ops=planner_ops,
            task_manager_ops=task_mgr_ops,
            room_ops=room_ops,
        )
        mcp_url = f"{base_url}/api/agent/v1/mcp"
        try:
            # PlannerOps scope
            status, _, raw = await asyncio.to_thread(
                _http_call,
                mcp_url,
                body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode(),
                headers={"Authorization": f"Bearer {planner_token}"},
            )
            assert status == 200
            assert [t["name"] for t in json.loads(raw)["result"]["tools"]] == ["looper_task_profiles"]

            status, _, raw = await asyncio.to_thread(
                _http_call,
                mcp_url,
                body=json.dumps({
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "looper_task_profiles", "arguments": {}, "_meta": {"toolCallId": "pl-1"}},
                }).encode(),
                headers={"Authorization": f"Bearer {planner_token}"},
            )
            assert status == 200
            assert planner_ops.calls == [("looper_task_profiles", {}, "pl-1")]

            # TaskManagerOps scope
            status, _, raw = await asyncio.to_thread(
                _http_call,
                mcp_url,
                body=json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}).encode(),
                headers={"Authorization": f"Bearer {task_mgr_token}"},
            )
            assert status == 200
            assert [t["name"] for t in json.loads(raw)["result"]["tools"]] == ["task_status"]

            # RoomOps scope (with live_worker=True -> includes looper_worker_done)
            status, _, raw = await asyncio.to_thread(
                _http_call,
                mcp_url,
                body=json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/list"}).encode(),
                headers={"Authorization": f"Bearer {room_token}"},
            )
            assert status == 200
            room_tool_names = {t["name"] for t in json.loads(raw)["result"]["tools"]}
            assert {"looper_room_roster", "looper_room_post", "looper_worker_done"} <= room_tool_names

            # Revoked room token -> 401
            room_ops.revoke_run("run-1")
            status, _, _ = await asyncio.to_thread(
                _http_call,
                mcp_url,
                body=json.dumps({"jsonrpc": "2.0", "id": 5, "method": "tools/list"}).encode(),
                headers={"Authorization": f"Bearer {room_token}"},
            )
            assert status == 401
        finally:
            await server.stop()

    asyncio.run(_run())


def test_http_mcp_library_config_and_transport_selection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = http_server_config("http://127.0.0.1:8767/", "tok-123")
    assert cfg == {
        "type": "http",
        "url": "http://127.0.0.1:8767/api/agent/v1/mcp",
        "headers": {"Authorization": "Bearer tok-123"},
    }
    assert server_config("http://127.0.0.1:8767", "tok-123", transport="http") == cfg
    stdio_cfg = server_config("http://127.0.0.1:8767", "tok-123")
    assert "command" in stdio_cfg and stdio_cfg["env"]["LOOPER_AGENT_TOKEN"] == "tok-123"

    # Transport resolution honors explicit transport and env override
    monkeypatch.setenv(MCP_TRANSPORT_ENV, "http")
    assert http_mcp_enabled("claude-code") is True
    monkeypatch.setenv(MCP_TRANSPORT_ENV, "stdio")
    assert http_mcp_enabled("claude-code") is False
    assert http_mcp_enabled("claude-code", transport="http") is True
    assert http_mcp_enabled("dsh", transport="stdio") is False

    async def _run() -> None:
        ops = ManagerOps(Platform(bus=None, task_router=None), url="http://127.0.0.1:8767", token="tok-mgr")
        lib_http = await ops.library_with_server(AgentLibrary(), tmp_path, transport="http")
        assert lib_http.mcp_transport == "http"
        assert lib_http.mcp_config is not None
        loaded = json.loads(Path(lib_http.mcp_config).read_text(encoding="utf-8"))
        assert loaded["mcpServers"]["looper"] == {
            "type": "http",
            "url": "http://127.0.0.1:8767/api/agent/v1/mcp",
            "headers": {"Authorization": "Bearer tok-mgr"},
        }

        lib_stdio = await ops.library_with_server(AgentLibrary(), tmp_path, transport="stdio")
        assert lib_stdio.mcp_transport == "stdio"

        room_ops = RoomOps(RoomService(bus=None, worker_pool=None), url="http://127.0.0.1:8767", runtime_root=tmp_path)
        token = room_ops.issue("task-9", Seat(key="w@s1", role="worker", kind=MemberKind.WORK, run="r9"))
        room_lib = await room_ops.library_with_server(AgentLibrary(), tmp_path, token, "r9", transport="http")
        assert room_lib.mcp_transport == "http"
        room_loaded = json.loads(Path(room_lib.mcp_config).read_text(encoding="utf-8"))
        assert room_loaded["mcpServers"]["looper"]["url"] == "http://127.0.0.1:8767/api/agent/v1/mcp"
        assert room_loaded["mcpServers"]["looper"]["headers"]["Authorization"] == f"Bearer {token}"

    asyncio.run(_run())


def test_http_mcp_manager_published_binding_fallback_non_main_session() -> None:
    """Real HTTP MCP clients do not send X-Looper-Turn; the server must fall back to
    ManagerOps.published_binding(session_key) so write and Audience.OPERATOR tools succeed
    on non-main sessions (e.g. operator:t1) during an active turn and fail once cleared."""
    async def _write_tool(call: Any) -> dict[str, Any]:
        return {"written": call.arguments.get("value", "")}

    async def _operator_tool(call: Any) -> dict[str, Any]:
        return {"op_only": call.arguments.get("flag", True)}

    tools = [
        Tool(
            name="looper_write_sample",
            description="Write sample",
            schema={"type": "object", "properties": {"value": {"type": "string"}}},
            risk=Risk.WRITE,
            run=_write_tool,
        ),
        RestrictedTool(
            name="looper_operator_sample",
            description="Operator-only write tool",
            schema={"type": "object", "properties": {"flag": {"type": "boolean"}}},
            risk=Risk.WRITE,
            audience=Audience.OPERATOR,
            refusal="operator only",
            run=_operator_tool,
        ),
    ]
    manager_ops = ManagerOps(
        Platform(bus=None, task_router=None),
        url="http://127.0.0.1:1",
        token="mgr-main-token",
        tools=tools,
    )
    from looper.agents import session_routing

    route = session_routing.operator_key("op-" + "a" * 32)
    session_key = route.text
    manager_ops.bind_route(route)
    session_token = manager_ops.http_mcp_config(session_key=session_key)["headers"]["Authorization"].split(" ", 1)[1]
    turn = Turn(channel="web", chat="web-op-1", message_id="m-op-1")
    binding = "turn-binding-op-1"
    manager_ops.begin_turn(turn, binding, session_key=session_key)
    manager_ops.publish_binding(binding, session_key=session_key)
    assert manager_ops.published_binding(session_key) == binding

    async def _run() -> None:
        server, base_url = await _start_server(manager_ops=manager_ops)
        mcp_url = f"{base_url}/api/agent/v1/mcp"
        headers = {"Authorization": f"Bearer {session_token}", "Content-Type": "application/json"}
        try:
            # 1) Manager write tool on non-main session WITHOUT X-Looper-Turn succeeds via published_binding fallback
            status, _, raw = await asyncio.to_thread(
                _http_call,
                mcp_url,
                body=json.dumps({
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {"name": "looper_write_sample", "arguments": {"value": "ok-write"}},
                }).encode(),
                headers=headers,
            )
            assert status == 200
            resp1 = json.loads(raw)["result"]
            assert resp1["isError"] is False
            assert json.loads(resp1["content"][0]["text"]) == {"status": "ok", "result": {"written": "ok-write"}}

            # 2) Audience.OPERATOR tool on non-main session WITHOUT X-Looper-Turn succeeds
            status, _, raw = await asyncio.to_thread(
                _http_call,
                mcp_url,
                body=json.dumps({
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "tools/call",
                    "params": {"name": "looper_operator_sample", "arguments": {"flag": True}},
                }).encode(),
                headers=headers,
            )
            assert status == 200
            resp2 = json.loads(raw)["result"]
            assert resp2["isError"] is False
            assert json.loads(resp2["content"][0]["text"]) == {"status": "ok", "result": {"op_only": True}}

            # 3) After clearing the published binding & ending the turn, write tool fails with needs_user_turn
            manager_ops.clear_binding(binding, session_key=session_key)
            manager_ops.end_turn(turn)
            assert manager_ops.published_binding(session_key) is None
            status, _, raw = await asyncio.to_thread(
                _http_call,
                mcp_url,
                body=json.dumps({
                    "jsonrpc": "2.0",
                    "id": 12,
                    "method": "tools/call",
                    "params": {"name": "looper_write_sample", "arguments": {"value": "after-end"}},
                }).encode(),
                headers=headers,
            )
            assert status == 200
            resp3 = json.loads(raw)["result"]
            assert resp3["isError"] is True
            assert json.loads(resp3["content"][0]["text"])["error"]["code"] == ErrorCode.NEEDS_USER_TURN.value
        finally:
            await server.stop()

    asyncio.run(_run())


def test_fake_claude_mcp_supports_http_mcp_config(tmp_path: Path) -> None:
    """evals.prompt_regression.fake_claude._mcp must support Streamable HTTP MCP configs."""
    from evals.prompt_regression import fake_claude as eval_fake_claude

    async def _ping_tool(call: Any) -> dict[str, Any]:
        return {"pong": call.arguments.get("v", "ok")}

    tool = Tool(
        name="looper_ping_http",
        description="Ping over HTTP MCP",
        schema={"type": "object", "properties": {"v": {"type": "string"}}},
        risk=Risk.READ,
        run=_ping_tool,
    )
    manager_ops = ManagerOps(
        Platform(bus=None, task_router=None),
        url="http://127.0.0.1:1",
        token="fake-claude-http-tok",
        tools=[tool],
    )

    async def _run() -> None:
        server, base_url = await _start_server(manager_ops=manager_ops)
        try:
            mcp_file = tmp_path / "mcp-http.json"
            mcp_file.write_text(
                json.dumps({"mcpServers": {"looper": http_server_config(base_url, "fake-claude-http-tok")}}),
                encoding="utf-8",
            )
            rpc = await asyncio.to_thread(eval_fake_claude._mcp, ["--mcp-config", str(mcp_file)])
            listed = await asyncio.to_thread(rpc, "tools/list", {})
            assert any(t["name"] == "looper_ping_http" for t in listed["result"]["tools"])
            called = await asyncio.to_thread(
                rpc, "tools/call", {"name": "looper_ping_http", "arguments": {"v": "hello"}}
            )
            assert called["result"]["isError"] is False
            assert json.loads(called["result"]["content"][0]["text"]) == {"status": "ok", "result": {"pong": "hello"}}
        finally:
            await server.stop()

    asyncio.run(_run())
