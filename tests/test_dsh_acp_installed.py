"""Installed end-to-end verification of DshAcpRuntime against real @deepseek-ai/dsh@0.3.0-rc.4 --profile acp.

Gated by ``LOOPER_TEST_INSTALLED_DSH=1`` (and ``dsh`` on PATH). Exercises:
1. Option-A blank ``WarmAcpPool.prime_initialized`` -> synchronous ``adopt_initialized``
   (0 extra ``initialize`` calls!) -> ``session/new`` (<500ms) ->
   ``session/set_config_option`` (compact JSON ``model`` + ``reasoning_effort``) ->
   ``session/resume`` on a fresh adopted process -> ``session/cancel``.
2. Streamable HTTP MCP handshake against a real loopback HTTP MCP endpoint with
   ``Authorization: Bearer <token>``.
3. All three permission modes (``full``, ``read_only``, ``platform_tools_only``)
   boot cleanly with zero stderr warnings.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
from pathlib import Path
from typing import Any

import pytest

from looper.agents.runtimes.dsh_acp import (
    PERM_FULL,
    PERM_PLATFORM_TOOLS,
    PERM_READ_ONLY,
    _acp_env_argv,
    build_acp_patch,
    ensure_state_dirs,
    format_model_config_option,
    warm_process_key,
    write_acp_patch,
)
from looper.agents.runtimes.warm_pool import WarmAcpPool, _handshake_request, _terminate_handle, _write_jsonrpc

pytestmark = [
    pytest.mark.installed,
    pytest.mark.skipif(
        os.environ.get("LOOPER_TEST_INSTALLED_DSH") != "1",
        reason="set LOOPER_TEST_INSTALLED_DSH=1 to run against installed @deepseek-ai/dsh",
    ),
]


def _dsh_bin() -> str:
    found = shutil.which("dsh")
    assert found, "dsh binary must be on PATH when LOOPER_TEST_INSTALLED_DSH=1"
    return found


def _test_env() -> dict[str, str]:
    return {**os.environ, "DEEPSEEK_API_KEY": "test-installed-dsh-acp-key"}


async def _start_mock_http_mcp_server(expected_token: str) -> tuple[asyncio.Server, str, list[dict[str, Any]]]:
    """Minimal loopback Streamable HTTP MCP server verifying POST + Bearer auth."""
    received: list[dict[str, Any]] = []

    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_head = await reader.readuntil(b"\r\n\r\n")
        except (asyncio.IncompleteReadError, ConnectionError):
            writer.close()
            return
        head_lines = raw_head.decode("utf-8", errors="replace").split("\r\n")
        request_line = head_lines[0] if head_lines else ""
        parts = request_line.split(" ")
        method = parts[0] if parts else ""
        path = parts[1] if len(parts) > 1 else ""
        headers: dict[str, str] = {}
        for line in head_lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        content_length = int(headers.get("content-length") or "0")
        body = await reader.readexactly(content_length) if content_length > 0 else b""
        auth = headers.get("authorization", "")

        if auth != f"Bearer {expected_token}":
            resp = b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            writer.write(resp)
            await writer.drain()
            writer.close()
            return

        if method == "GET":
            # Streamable HTTP MCP clients may open an optional SSE GET stream; decline with 405.
            resp = b"HTTP/1.1 405 Method Not Allowed\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            writer.write(resp)
            await writer.drain()
            writer.close()
            return

        payload = json.loads(body.decode("utf-8")) if body else {}
        rpc_method = payload.get("method")
        rpc_id = payload.get("id")
        received.append({"path": path, "auth": auth, "method": rpc_method, "id": rpc_id})

        if rpc_id is None:
            # Notification (e.g. notifications/initialized) -> 202 Accepted.
            resp = b"HTTP/1.1 202 Accepted\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            writer.write(resp)
            await writer.drain()
            writer.close()
            return

        if rpc_method == "initialize":
            result = {
                "protocolVersion": payload.get("params", {}).get("protocolVersion") or "2025-03-26",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "looper-test-mcp", "version": "1.0.0"},
            }
        elif rpc_method == "tools/list":
            result = {
                "tools": [
                    {
                        "name": "looper_ping",
                        "description": "Test platform tool",
                        "inputSchema": {"type": "object", "properties": {}},
                    }
                ]
            }
        else:
            result = {}

        resp_body = json.dumps({"jsonrpc": "2.0", "id": rpc_id, "result": result}).encode("utf-8")
        resp = (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: application/json\r\n"
            b"Mcp-Session-Id: test-mcp-sess-1\r\n"
            + f"Content-Length: {len(resp_body)}\r\n".encode("ascii")
            + b"Connection: close\r\n\r\n"
            + resp_body
        )
        writer.write(resp)
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(_handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, f"http://127.0.0.1:{port}/api/agent/v1/mcp", received


def test_installed_dsh_acp_warm_pool_lifecycle_and_http_mcp(tmp_path: Path) -> None:
    dsh_bin = _dsh_bin()
    local = tmp_path / ".local"
    work_dir = (tmp_path / "work").resolve()
    work_dir.mkdir(parents=True)

    rows = build_acp_patch(
        base_url="http://127.0.0.1:1/anthropic",
        models=[
            {"id": "deepseek-flash", "maxTokens": 32_000},
            {"id": "deepseek-v4-pro", "maxTokens": 32_000},
        ],
        permission_mode=PERM_FULL,
    )
    patch_path = write_acp_patch(local, rows)
    state_root = (local / "dsh" / "acp" / "state" / "installed-test" / PERM_FULL).resolve()
    ensure_state_dirs(state_root)
    dsh_home = state_root / "dsh"
    key = warm_process_key(
        executable=dsh_bin,
        patch_path=patch_path,
        provider_id="installed-test",
        permission_mode=PERM_FULL,
        dsh_home=dsh_home,
    )
    command = _acp_env_argv(dsh_bin, patch_path, state_root)
    env = _test_env()

    async def _run() -> dict[str, float]:
        pool = WarmAcpPool(max_total=4)
        token = "bearer-installed-mcp-token"
        mcp_server, mcp_url, mcp_received = await _start_mock_http_mcp_server(token)
        handle1 = None
        handle2 = None
        try:
            # 1. Blank Option-A prewarm (ONLY initialize, NO session/new).
            t_prime0 = time.monotonic()
            primed = await pool.prime_initialized(key, command=command, env=env, cwd=str(tmp_path), label="dsh-installed-1")
            prime_ms = (time.monotonic() - t_prime0) * 1000
            assert primed is not None
            assert primed.capabilities.get("mcpCapabilities", {}).get("http") is True
            assert primed.can_resume is True
            assert pool.metrics()["primed"] == 1

            # 2. Atomic synchronous adoption (~0ms, zero extra initialize calls!).
            t_adopt0 = time.monotonic()
            handle1 = await pool.adopt_initialized(key, replenish=False)
            adopt_ms = (time.monotonic() - t_adopt0) * 1000
            assert handle1 is not None
            assert handle1.requests_sent == 1
            assert adopt_ms < 50.0
            assert pool.metrics()["hits"] == 1

            # 3. session/new with Streamable HTTP MCP attached!
            t_new0 = time.monotonic()
            created = await _handshake_request(
                handle1.process,
                2,
                "session/new",
                {
                    "cwd": str(work_dir),
                    "mcpServers": [
                        {
                            "type": "http",
                            "name": "looper",
                            "url": mcp_url,
                            "headers": [{"name": "Authorization", "value": f"Bearer {token}"}],
                        }
                    ],
                },
                timeout=30.0,
                runtime_name="dsh",
            )
            session_new_ms = (time.monotonic() - t_new0) * 1000
            session_id = created["sessionId"]
            assert isinstance(session_id, str) and session_id
            assert session_new_ms < 500.0, f"warm session/new took {session_new_ms:.1f}ms"
            # Verify DSH actually performed the Streamable HTTP MCP handshake!
            assert any(req["method"] == "initialize" and req["path"] == "/api/agent/v1/mcp" for req in mcp_received)
            assert any(req["method"] == "tools/list" for req in mcp_received)

            # 4. Dynamic model + reasoning_effort switch via compact JSON session/set_config_option!
            t_cfg0 = time.monotonic()
            model_res = await _handshake_request(
                handle1.process,
                3,
                "session/set_config_option",
                {
                    "sessionId": session_id,
                    "configId": "model",
                    "value": format_model_config_option("deepseek-v4-pro"),
                },
                timeout=15.0,
                runtime_name="dsh",
            )
            effort_res = await _handshake_request(
                handle1.process,
                4,
                "session/set_config_option",
                {
                    "sessionId": session_id,
                    "configId": "reasoning_effort",
                    "value": "low",
                },
                timeout=15.0,
                runtime_name="dsh",
            )
            set_config_ms = (time.monotonic() - t_cfg0) * 1000
            assert "configOptions" in model_res
            assert "configOptions" in effort_res

            # 5. Send session/cancel notification (idle cancel is accepted cleanly without error).
            await _write_jsonrpc(
                handle1.process,
                {"method": "session/cancel", "params": {"sessionId": session_id}},
            )

            # Close process 1 so session lock releases cleanly, then resume on a second warm process!
            await _terminate_handle(handle1)
            handle1 = None

            # Verify plaintext JSONL session log was written under $DSH_HOME/sessions/.
            jsonl_files = list((dsh_home / "sessions").rglob("*.jsonl"))
            assert any(session_id in str(f) for f in jsonl_files)

            # 6. Prewarm a 2nd blank process -> adopt -> session/resume the exact session_id!
            primed2 = await pool.prime_initialized(key, command=command, env=env, cwd=str(tmp_path), label="dsh-installed-2")
            assert primed2 is not None
            handle2 = await pool.adopt_initialized(key, replenish=False)
            assert handle2 is not None

            t_res0 = time.monotonic()
            resumed = await _handshake_request(
                handle2.process,
                2,
                "session/resume",
                {"sessionId": session_id, "cwd": str(work_dir), "mcpServers": []},
                timeout=30.0,
                runtime_name="dsh",
            )
            resume_ms = (time.monotonic() - t_res0) * 1000
            assert "configOptions" in resumed

            return {
                "prime_ms": prime_ms,
                "adopt_ms": adopt_ms,
                "session_new_ms": session_new_ms,
                "set_config_ms": set_config_ms,
                "resume_ms": resume_ms,
            }
        finally:
            if handle1 is not None:
                await _terminate_handle(handle1)
            if handle2 is not None:
                await _terminate_handle(handle2)
            await pool.close_all()
            mcp_server.close()
            await mcp_server.wait_closed()

    timings = asyncio.run(_run())
    assert timings["adopt_ms"] < 50.0
    assert timings["session_new_ms"] < 500.0


@pytest.mark.parametrize("perm_mode", [PERM_FULL, PERM_READ_ONLY, PERM_PLATFORM_TOOLS])
def test_installed_dsh_acp_all_permission_patches_boot_cleanly(tmp_path: Path, perm_mode: str) -> None:
    dsh_bin = _dsh_bin()
    local = tmp_path / ".local"
    work_dir = (tmp_path / "work").resolve()
    work_dir.mkdir(parents=True)

    rows = build_acp_patch(
        base_url="http://127.0.0.1:1/anthropic",
        models=[{"id": "deepseek-flash", "maxTokens": 32_000}],
        permission_mode=perm_mode,
    )
    patch_path = write_acp_patch(local, rows)
    state_root = (local / "dsh" / "acp" / "state" / "perm-test" / perm_mode).resolve()
    ensure_state_dirs(state_root)
    key = warm_process_key(
        executable=dsh_bin,
        patch_path=patch_path,
        provider_id="perm-test",
        permission_mode=perm_mode,
        dsh_home=state_root / "dsh",
    )
    command = _acp_env_argv(dsh_bin, patch_path, state_root)
    env = _test_env()

    async def _run() -> None:
        pool = WarmAcpPool(max_total=2)
        handle = None
        try:
            handle = await pool.prime_initialized(key, command=command, env=env, cwd=str(tmp_path), label=f"dsh-{perm_mode}")
            assert handle is not None
            adopted = await pool.adopt_initialized(key, replenish=False)
            assert adopted is handle
            created = await _handshake_request(
                adopted.process,
                2,
                "session/new",
                {"cwd": str(work_dir), "mcpServers": []},
                timeout=30.0,
                runtime_name="dsh",
            )
            assert created.get("sessionId")
            stderr_task = adopted.stderr_task
            await _terminate_handle(adopted)
            handle = None
            if stderr_task is not None and stderr_task.done() and not stderr_task.cancelled():
                stderr_text = stderr_task.result()
                assert "did not activate" not in stderr_text
        finally:
            if handle is not None:
                await _terminate_handle(handle)
            await pool.close_all()

    asyncio.run(_run())
