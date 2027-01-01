"""End-to-end tests for chaining Host Credential Broker with llmrec request recording."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from looper.agents import credential_broker, runtimes
from looper.agents.agent_settings import AgentSettings, AgentType, Launch
from looper.agents.llmrec import LlmrecRoute, RouteKind, STATE_FILE, control as llmrec_control
from looper.agents.llmrec.capture import join_request
from looper.agents.llmrec.proxy import Proxy
from looper.agents.profile_registry import (
    ApiProtocol,
    AuthKind,
    Endpoint,
    ModelSpec,
    ProviderSpec,
    ResolvedAgentProfile,
    ResolvedModel,
    RuntimeSpec,
)
from looper.agents.runtimes.claude_code import ClaudeCodeRuntime
from looper.agents.runtimes.dsh_acp import DshAcpRuntime


class _MemorySink:
    def __init__(self) -> None:
        self.captures: list[Any] = []
        self.recorded = 0
        self.gaps = 0
        self.gap_reasons: dict[str, int] = {}
        self.write_errors = 0
        self.pending = 0
        self.healthy = True

    def offer(self, capture: Any) -> bool:
        self.captures.append(capture)
        if capture.record_gap:
            self.gaps += 1
            self.gap_reasons[capture.record_gap] = self.gap_reasons.get(capture.record_gap, 0) + 1
        else:
            self.recorded += 1
        return True


@pytest.fixture(autouse=True)
def _cleanup_globals():
    yield
    asyncio.run(credential_broker.stop_global_broker())
    llmrec_control.install(None)


def _make_launch(
    *,
    runtime_type: str,
    runtime_adapter: Any,
    base_url: str,
    protocol: ApiProtocol,
    api_key: str | None = "sk-real-secret-key-9999",
    auth: AuthKind = AuthKind.API_KEY,
    model_name: str = "test-model",
    provider_id: str = "prov-test-chain",
    monkeypatch: pytest.MonkeyPatch,
) -> Launch:
    monkeypatch.setitem(runtimes.ADAPTERS, runtime_type, runtime_adapter)
    runtime = RuntimeSpec(id=f"rt-{runtime_type}", name=runtime_type.upper(), type=runtime_type)
    provider = ProviderSpec(
        id=provider_id,
        name="test-provider",
        vendor_type=(
            "deepseek"
            if runtime_type == "dsh"
            else ("claude-subscription" if (runtime_type == "claude-code" and auth is AuthKind.OAUTH) else "custom")
        ),
        auth=auth,
        oauth_runtime_type=runtime_type if auth is AuthKind.OAUTH else None,
        api_key=api_key,
    )
    endpoint = Endpoint(provider_id=provider_id, protocol=protocol, base_url=base_url)
    model = ModelSpec(
        id="model-test-1",
        provider_id=provider_id,
        name=model_name,
        protocol=protocol,
    )
    resolved = ResolvedModel(model=model, provider=provider, endpoint=endpoint)
    profile = ResolvedAgentProfile(
        id=f"prof-{runtime_type}-1",
        name=f"{runtime_type}/test",
        runtime=runtime,
        model_id="model-test-1",
        resolved_model=resolved,
    )
    return Launch(settings=AgentSettings(profile=profile), role=AgentType.WORKER, use_id="worker")


async def _start_inproc_llmrec(tmp_path: Path, *, enabled: bool = True, include_oauth: bool = False):
    sink = _MemorySink()
    proxy = Proxy(tmp_path, sink=sink, port=0)
    port = await proxy.start()
    owner = llmrec_control.ProxyControl(tmp_path, "", enabled=enabled, include_oauth=include_oauth)
    state_path = tmp_path / STATE_FILE
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "pid": 12345,
                "start_time": "Mon Jan  1 00:00:00 2026",
                "port": port,
                "instance": proxy.instance,
            }
        ),
        encoding="utf-8",
    )

    async def _fake_health(*, cached: bool = False) -> dict[str, Any]:
        del cached
        return {
            "instance": proxy.instance,
            "pid": 12345,
            "port": port,
            "writer_healthy": True,
            "code_sha256": proxy._code_sha256,
            "route_format": 5,
            "features": {"translate": 1},
        }

    owner._health = _fake_health  # type: ignore[method-assign]
    llmrec_control.install(owner)
    return proxy, sink, owner


@pytest.mark.parametrize("attach_order", ["broker_first", "llmrec_first"])
def test_broker_and_llmrec_chain_dsh_acp_openai_sse_zero_secret_leak(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    attach_order: str,
) -> None:
    real_secret = "sk-real-upstream-secret-dsh-001"
    received: list[dict[str, Any]] = []

    async def upstream_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        raw = await reader.read(65536)
        head, _, body = raw.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        path = lines[0].split(" ")[1] if lines else ""
        hdrs: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                hdrs[k.strip().lower()] = v.strip()
        received.append({"path": path, "headers": hdrs, "body": json.loads(body.decode("utf-8"))})
        chunks = [
            b'data: {"id":"chatcmpl-1","object":"chat.completion.chunk","model":"deepseek-flash","choices":[{"index":0,"delta":{"role":"assistant","content":"Hello "},"finish_reason":null}]}\n\n',
            b'data: {"id":"chatcmpl-1","object":"chat.completion.chunk","model":"deepseek-flash","choices":[{"index":0,"delta":{"content":"world!"},"finish_reason":"stop"}],"usage":{"prompt_tokens":12,"completion_tokens":4,"total_tokens":16}}\n\n',
            b"data: [DONE]\n\n",
        ]
        writer.write(
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: text/event-stream\r\n"
            b"Transfer-Encoding: chunked\r\n"
            b"Connection: close\r\n\r\n"
        )
        await writer.drain()
        for chunk in chunks:
            writer.write(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n")
            await writer.drain()
        writer.write(b"0\r\n\r\n")
        await writer.drain()
        writer.close()

    async def scenario() -> None:
        upstream = await asyncio.start_server(upstream_handler, "127.0.0.1", 0)
        upstream_port = int(upstream.sockets[0].getsockname()[1])
        proxy, sink, _owner = await _start_inproc_llmrec(tmp_path, enabled=True)
        try:
            broker = await credential_broker.sync_global_broker(
                tmp_path,
                config={"enabled": True, "default_ttl_seconds": 600, "listen_mode": "loopback"},
            )
            assert broker is not None and broker.running

            adapter = DshAcpRuntime(runtime_root=tmp_path)
            launch = _make_launch(
                runtime_type="dsh",
                runtime_adapter=adapter,
                base_url=f"http://127.0.0.1:{upstream_port}/v1",
                protocol=ApiProtocol.OPENAI_CHAT,
                api_key=real_secret,
                model_name="deepseek-flash",
                monkeypatch=monkeypatch,
            )
            if attach_order == "broker_first":
                launch = await credential_broker.attach_broker_route(launch, run_id="run-dsh-chain", session_key="s1")
                launch = await llmrec_control.attach(launch, agent_id="agent-dsh", task_id="task-1", cwd=str(tmp_path))
            else:
                launch = await llmrec_control.attach(launch, agent_id="agent-dsh", task_id="task-1", cwd=str(tmp_path))
                launch = await credential_broker.attach_broker_route(launch, run_id="run-dsh-chain", session_key="s1")

            broker_route = launch.credential_broker_route
            llmrec_route = launch.llmrec
            assert broker_route is not None
            assert isinstance(llmrec_route, LlmrecRoute)
            assert llmrec_route.upstream == f"{broker_route.routed_base_url}/v1"

            # Child env has ONLY broker lease token and llmrec base URL — ZERO real API key!
            child_env = launch.environment()
            assert child_env["DEEPSEEK_API_KEY"] == broker_route.token
            assert child_env["OPENAI_BASE_URL"] == llmrec_route.url
            assert all(real_secret not in v for v in child_env.values())
            assert "127.0.0.1" in child_env["NO_PROXY"].split(",")

            # DSH ACP patch points at llmrec URL — ZERO real API key!
            patch_path = adapter._patch_for_launch(launch, tmp_path / "session-patch", "full")
            patch_text = patch_path.read_text(encoding="utf-8")
            assert llmrec_route.url in patch_text
            assert real_secret not in patch_text

            # Send a real streaming request from child -> llmrec -> broker -> upstream.
            req_payload = {
                "model": "deepseek-flash",
                "stream": True,
                "messages": [
                    {"role": "system", "content": "You are a helpful test system prompt."},
                    {"role": "user", "content": "Say hello"},
                ],
                "tools": [{"type": "function", "function": {"name": "ping", "parameters": {"type": "object"}}}],
            }
            async with httpx.AsyncClient(trust_env=False) as client:
                async with client.stream(
                    "POST",
                    f"{llmrec_route.url}/chat/completions",
                    headers={"Authorization": f"Bearer {broker_route.token}"},
                    json=req_payload,
                ) as resp:
                    assert resp.status_code == 200
                    streamed_bytes = await resp.aread()
            assert b"Hello " in streamed_bytes and b"world!" in streamed_bytes

            # Upstream received real API key, never the broker lease token.
            assert len(received) == 1
            assert received[0]["path"] == "/v1/chat/completions"
            assert received[0]["headers"].get("authorization") == f"Bearer {real_secret}"
            assert broker_route.token not in json.dumps(received[0]["headers"])
            assert broker.stats["requests_proxied"] == 1

            # llmrec runs build_capture() in a worker thread after flushing EndOfMessage.
            for _ in range(100):
                if sink.captures:
                    break
                await asyncio.sleep(0.01)

            # llmrec captured full request (system prompt, messages, tools) and assembled response,
            # with ZERO real upstream secrets and ZERO lease tokens in recorded headers!
            assert len(sink.captures) == 1
            cap = sink.captures[0]
            assert cap.record_gap is None
            assert cap.path == "/v1/chat/completions"
            assert cap.request_headers.get("authorization") == "<redacted>"
            assert real_secret not in json.dumps(cap.request_headers)
            assert broker_route.token not in json.dumps(cap.request_headers)
            reconstructed = join_request(cap.skeleton, cap.parts, cap.path)
            assert reconstructed["messages"][0]["content"] == "You are a helpful test system prompt."
            assert reconstructed["tools"][0]["function"]["name"] == "ping"
            assert cap.response_body["choices"][0]["message"]["content"] == "Hello world!"
        finally:
            await proxy.close()
            upstream.close()
            await upstream.wait_closed()

    asyncio.run(scenario())


def test_broker_and_llmrec_chain_claude_code_anthropic_messages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_secret = "sk-ant-real-secret-key-777"
    received: list[dict[str, Any]] = []

    async def upstream_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        raw = await reader.read(65536)
        head, _, body = raw.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        path = lines[0].split(" ")[1] if lines else ""
        hdrs: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                hdrs[k.strip().lower()] = v.strip()
        received.append({"path": path, "headers": hdrs, "body": json.loads(body.decode("utf-8"))})
        payload = json.dumps(
            {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "content": [{"type": "text", "text": "pong"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 10, "output_tokens": 2},
            }
        ).encode("utf-8")
        writer.write(
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: application/json\r\n"
            + f"Content-Length: {len(payload)}\r\n".encode("ascii")
            + b"Connection: close\r\n\r\n"
            + payload
        )
        await writer.drain()
        writer.close()

    async def scenario() -> None:
        upstream = await asyncio.start_server(upstream_handler, "127.0.0.1", 0)
        upstream_port = int(upstream.sockets[0].getsockname()[1])
        proxy, sink, _owner = await _start_inproc_llmrec(tmp_path, enabled=True)
        try:
            broker = await credential_broker.sync_global_broker(
                tmp_path,
                config={"enabled": True, "default_ttl_seconds": 600, "listen_mode": "loopback"},
            )
            assert broker is not None and broker.running

            launch = _make_launch(
                runtime_type="claude-code",
                runtime_adapter=ClaudeCodeRuntime(),
                base_url=f"http://127.0.0.1:{upstream_port}",
                protocol=ApiProtocol.ANTHROPIC_MESSAGES,
                api_key=real_secret,
                model_name="claude-sonnet-4-6",
                monkeypatch=monkeypatch,
            )
            launch = await credential_broker.attach_broker_route(launch, run_id="run-cc-chain", session_key="s2")
            launch = await llmrec_control.attach(launch, agent_id="agent-cc", task_id="task-2", cwd=str(tmp_path))

            broker_route = launch.credential_broker_route
            llmrec_route = launch.llmrec
            assert broker_route is not None
            assert isinstance(llmrec_route, LlmrecRoute)
            assert llmrec_route.upstream == broker_route.routed_base_url

            child_env = launch.environment()
            assert child_env["ANTHROPIC_BASE_URL"] == llmrec_route.url
            assert child_env["ANTHROPIC_API_KEY"] == broker_route.token
            assert all(real_secret not in v for v in child_env.values())

            req_payload = {
                "model": "claude-sonnet-4-6",
                "max_tokens": 64,
                "system": "System instructions for claude-code.",
                "messages": [{"role": "user", "content": "ping"}],
            }
            async with httpx.AsyncClient(trust_env=False) as client:
                resp = await client.post(
                    f"{llmrec_route.url}/v1/messages",
                    headers={"x-api-key": broker_route.token, "anthropic-version": "2023-06-01"},
                    json=req_payload,
                )
            assert resp.status_code == 200
            assert received[0]["path"] == "/v1/messages"
            assert received[0]["headers"].get("x-api-key") == real_secret
            assert broker.stats["requests_proxied"] == 1

            for _ in range(100):
                if sink.captures:
                    break
                await asyncio.sleep(0.01)

            assert len(sink.captures) == 1
            cap = sink.captures[0]
            assert cap.record_gap is None
            assert cap.path == "/v1/messages"
            assert cap.request_headers.get("x-api-key") == "<redacted>"
            assert real_secret not in json.dumps(cap.request_headers)
            assert broker_route.token not in json.dumps(cap.request_headers)
            reconstructed = join_request(cap.skeleton, cap.parts, cap.path)
            assert reconstructed["system"] == "System instructions for claude-code."
            assert cap.response_body["content"][0]["text"] == "pong"
        finally:
            await proxy.close()
            upstream.close()
            await upstream.wait_closed()

    asyncio.run(scenario())


def test_broker_disabled_keeps_direct_llmrec_behavior(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        proxy, _sink, _owner = await _start_inproc_llmrec(tmp_path, enabled=True, include_oauth=True)
        try:
            # DSH ACP with broker OFF points llmrec directly at provider base_url.
            adapter = DshAcpRuntime(runtime_root=tmp_path)
            dsh_launch = _make_launch(
                runtime_type="dsh",
                runtime_adapter=adapter,
                base_url="https://api.deepseek.com/v1",
                protocol=ApiProtocol.OPENAI_CHAT,
                api_key="sk-direct-key",
                model_name="deepseek-flash",
                monkeypatch=monkeypatch,
            )
            dsh_launch = await credential_broker.attach_broker_route(dsh_launch, run_id="run-no-broker")
            assert dsh_launch.credential_broker_route is None
            dsh_launch = await llmrec_control.attach(dsh_launch, agent_id="agent-dsh-direct", task_id=None, cwd=str(tmp_path))
            assert isinstance(dsh_launch.llmrec, LlmrecRoute)
            assert dsh_launch.llmrec.upstream == "https://api.deepseek.com/v1"
            patch_path = adapter._patch_for_launch(dsh_launch, tmp_path / "direct-patch", "full")
            assert dsh_launch.llmrec.url in patch_path.read_text(encoding="utf-8")

            # Claude Code OAuth with include_oauth=True still records directly.
            cc_oauth = _make_launch(
                runtime_type="claude-code",
                runtime_adapter=ClaudeCodeRuntime(),
                base_url="",
                protocol=ApiProtocol.ANTHROPIC_MESSAGES,
                api_key=None,
                auth=AuthKind.OAUTH,
                model_name="claude-sonnet-4-6",
                provider_id="claude-subscription",
                monkeypatch=monkeypatch,
            )
            cc_oauth = await llmrec_control.attach(cc_oauth, agent_id="agent-cc-oauth", task_id=None, cwd=str(tmp_path))
            assert isinstance(cc_oauth.llmrec, LlmrecRoute)
            assert cc_oauth.llmrec.upstream == "https://api.anthropic.com"
            assert cc_oauth.environment()["ANTHROPIC_BASE_URL"] == cc_oauth.llmrec.url
        finally:
            await proxy.close()

    asyncio.run(scenario())


def test_llmrec_disabled_broker_bypasses_llmrec_directly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        proxy, _sink, _owner = await _start_inproc_llmrec(tmp_path, enabled=False)
        try:
            broker = await credential_broker.sync_global_broker(
                tmp_path,
                config={"enabled": True, "default_ttl_seconds": 600, "listen_mode": "loopback"},
            )
            assert broker is not None and broker.running

            adapter = DshAcpRuntime(runtime_root=tmp_path)
            launch = _make_launch(
                runtime_type="dsh",
                runtime_adapter=adapter,
                base_url="https://api.deepseek.com/v1",
                protocol=ApiProtocol.OPENAI_CHAT,
                api_key="sk-broker-only",
                model_name="deepseek-flash",
                monkeypatch=monkeypatch,
            )
            launch = await credential_broker.attach_broker_route(launch, run_id="run-broker-only")
            launch = await llmrec_control.attach(launch, agent_id="agent-dsh-only", task_id=None, cwd=str(tmp_path))
            assert launch.llmrec is None
            assert launch.credential_broker_route is not None
            child_env = launch.environment()
            assert child_env["OPENAI_BASE_URL"] == f"{launch.credential_broker_route.routed_base_url}/v1"
            assert child_env["DEEPSEEK_API_KEY"] == launch.credential_broker_route.token
            assert "sk-broker-only" not in json.dumps(child_env)
        finally:
            await proxy.close()

    asyncio.run(scenario())


def test_attach_broker_route_skips_translated_claude_code_even_before_llmrec_attach(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        broker = await credential_broker.sync_global_broker(
            tmp_path,
            config={"enabled": True, "default_ttl_seconds": 600, "listen_mode": "loopback"},
        )
        assert broker is not None and broker.running

        launch = _make_launch(
            runtime_type="claude-code",
            runtime_adapter=ClaudeCodeRuntime(),
            base_url="https://api.openai.com/v1",
            protocol=ApiProtocol.OPENAI_CHAT,
            api_key="sk-translated-secret",
            model_name="gpt-4o",
            monkeypatch=monkeypatch,
        )
        attached = await credential_broker.attach_broker_route(launch, run_id="run-translated")
        assert attached.credential_broker_route is None

    asyncio.run(scenario())
