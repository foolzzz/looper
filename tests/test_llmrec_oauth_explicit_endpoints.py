"""Tests for explicit local endpoint OAuth recording (agy, codex, grok), zstd/CCPA capture, and Trace Inspector."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import gzip
import json
from pathlib import Path
from unittest.mock import AsyncMock


def _zstd_compress(data: bytes) -> bytes | None:
    try:
        from compression import zstd as _zstd
        return _zstd.compress(data)
    except ImportError:
        try:
            import zstandard as _zstandard
            return _zstandard.ZstdCompressor().compress(data)
        except ImportError:
            return None

import httpx
import pytest

from looper import child_env
from looper.agents import runtimes
from looper.agents.agent_settings import AgentSettings, AgentType, Launch
from looper.agents.llmrec import LlmrecRoute, RouteFile, ROUTES_DIR
from looper.agents.llmrec import capture, control, trace_inspector
from looper.agents.llmrec.proxy import Proxy
from looper.agents.profile_registry import CatalogModel, LegacyProviderSpec, RuntimeSpec
from looper.agents.runtimes import ApiProtocol, AuthKind, Launcher
from looper.agents.runtimes.agy import AgyRuntime, DEFAULT_CLOUD_CODE_ENDPOINT, parse_resident_command
from looper.agents.runtimes.codex import (
    CodexRuntime,
    OAUTH_LLMREC_PROVIDER_ID,
    OAUTH_LLMREC_UPSTREAM,
    config_toml as codex_config_toml,
)
from looper.agents.runtimes.grok import GrokRuntime, config_toml as grok_config_toml
from tests.launch_test_support import launch_use_id
from tests.runtime_model_helpers import resolved_profile


class _ListSink:
    healthy = True

    def __init__(self) -> None:
        self.items: list[capture.Capture] = []

    def offer(self, item: capture.Capture) -> bool:
        self.items.append(item)
        return True


def _oauth_launch(runtime_type: str, monkeypatch: pytest.MonkeyPatch) -> Launch:
    adapter_cls = {"agy": AgyRuntime, "codex": CodexRuntime, "grok": GrokRuntime}[runtime_type]
    runtime = adapter_cls()
    monkeypatch.setitem(runtimes.ADAPTERS, runtime.type, runtime)
    protocol = ApiProtocol.OPENAI_RESPONSES
    model = {"agy": "gemini-4-neon-high", "codex": "gpt-6.3-astra", "grok": "grok-4.7"}[runtime_type]
    provider = LegacyProviderSpec(
        f"{runtime_type}-oauth",
        f"{runtime_type} OAuth",
        AuthKind.OAUTH,
        frozenset({protocol}),
        oauth_runtime_type=runtime_type,
        catalog=(CatalogModel(model, context_window=200_000),),
    )
    profile = resolved_profile(
        f"test-{runtime_type}",
        f"Test {runtime_type}",
        RuntimeSpec(f"rt-{runtime_type}", runtime.label, runtime.type, launcher=Launcher.NATIVE),
        provider,
        model,
    )
    return Launch(AgentSettings(profile=profile), role=AgentType.WORKER, use_id=launch_use_id(AgentType.WORKER))


@pytest.mark.parametrize(
    "runtime_type,expected_upstream",
    [
        ("agy", DEFAULT_CLOUD_CODE_ENDPOINT),
        ("codex", OAUTH_LLMREC_UPSTREAM),
        ("grok", GrokRuntime.oauth_llmrec_upstream),
    ],
)
def test_oauth_runtimes_gate_on_enabled_and_include_oauth(runtime_type, expected_upstream, tmp_path, monkeypatch):
    monkeypatch.setattr(child_env, "inherited", lambda: {"NO_PROXY": "corp.invalid", "no_proxy": "corp.invalid"})
    launch = _oauth_launch(runtime_type, monkeypatch)
    assert launch.runtime.llmrec_upstream(launch) == expected_upstream

    # 1. enabled=False, include_oauth=True -> untouched
    off = control.ProxyControl(tmp_path, "", enabled=False, include_oauth=True)
    monkeypatch.setattr(off, "_health", AsyncMock(side_effect=AssertionError("disabled must not probe proxy")))
    assert asyncio.run(off.attach(launch, agent_id="agent-1", task_id=None)) is launch

    # 2. enabled=True, include_oauth=False -> untouched (zero behavior change)
    no_oauth = control.ProxyControl(tmp_path, "", enabled=True, include_oauth=False)
    monkeypatch.setattr(no_oauth, "_health", AsyncMock(side_effect=AssertionError("include_oauth=False must not probe")))
    assert asyncio.run(no_oauth.attach(launch, agent_id="agent-1", task_id=None)) is launch

    # 3. enabled=True, include_oauth=True -> attaches LlmrecRoute
    on = control.ProxyControl(tmp_path, "", enabled=True, include_oauth=True)
    monkeypatch.setattr(on, "_health", AsyncMock(return_value={"requests": 0}))
    monkeypatch.setattr(on, "_read_state", AsyncMock(return_value={"port": 41234, "pid": 123, "instance": "i"}))
    routed = asyncio.run(on.attach(launch, agent_id="agent-1", task_id="task-1"))
    assert isinstance(routed.llmrec, LlmrecRoute)
    assert routed.llmrec.upstream == expected_upstream
    assert routed.llmrec.url.startswith("http://127.0.0.1:41234/r/")
    env = routed.environment()
    assert "127.0.0.1" in env["NO_PROXY"].split(",")
    assert "127.0.0.1" in env["no_proxy"].split(",")


def test_agy_explicit_endpoint_flags_on_run_and_resident(tmp_path, monkeypatch):
    launch = _oauth_launch("agy", monkeypatch)
    route = LlmrecRoute("abcdefghijklmnopqrstuv", "http://127.0.0.1:41234/r/abcdefghijklmnopqrstuv",
                        DEFAULT_CLOUD_CODE_ENDPOINT)
    routed = replace(launch, llmrec=route)

    assert "--cloud_code_endpoint" not in launch.runtime.launch_args(launch)
    args = routed.runtime.launch_args(routed)
    idx = args.index("--cloud_code_endpoint")
    assert args[idx + 1] == route.url

    prompt_file = tmp_path / ".local" / "prompts" / "p.md"
    prompt_file.parent.mkdir(parents=True)
    prompt_file.write_text("hello", encoding="utf-8")
    res_cmd = routed.runtime.resident_command("/usr/bin/agy", cwd=tmp_path, prompt_file=prompt_file, launch=routed)
    assert "--cloud_code_endpoint" in res_cmd
    spec = parse_resident_command(res_cmd, label="mgr", cwd=str(tmp_path))
    assert "--cloud_code_endpoint" in spec.argv
    assert spec.argv[spec.argv.index("--cloud_code_endpoint") + 1] == route.url
    assert "--cloud_code_endpoint" in spec.warm_key.base_argv


def test_codex_oauth_config_toml_and_shared_server_key(tmp_path, monkeypatch):
    launch = _oauth_launch("codex", monkeypatch)
    shell_home = tmp_path / "shell-home"
    plain_cfg = codex_config_toml(launch, shell_home=shell_home)
    assert OAUTH_LLMREC_PROVIDER_ID not in plain_cfg
    assert "responses_websockets = false" not in plain_cfg

    route = LlmrecRoute("abcdefghijklmnopqrstuv", "http://127.0.0.1:41234/r/abcdefghijklmnopqrstuv",
                        OAUTH_LLMREC_UPSTREAM)
    routed = replace(launch, llmrec=route)
    routed_cfg = codex_config_toml(routed, shell_home=shell_home)
    assert f'model_provider = "{OAUTH_LLMREC_PROVIDER_ID}"' in routed_cfg
    assert f"[model_providers.{OAUTH_LLMREC_PROVIDER_ID}]" in routed_cfg
    assert f'base_url = "{route.url}"' in routed_cfg
    assert "requires_openai_auth = true" in routed_cfg
    assert "responses_websockets = false" in routed_cfg
    assert "responses_websockets_v2 = false" in routed_cfg

    k_plain = launch.runtime.shared_server_launch_key("/usr/bin/codex", launch=launch, home=tmp_path)
    k_routed = routed.runtime.shared_server_launch_key("/usr/bin/codex", launch=routed, home=tmp_path)
    assert k_plain != k_routed


def test_grok_oauth_config_toml_endpoints_override(tmp_path, monkeypatch):
    launch = _oauth_launch("grok", monkeypatch)
    shell_home = tmp_path / "shell-home"
    plain_cfg = grok_config_toml(launch, shell_home=shell_home)
    assert "[endpoints]" not in plain_cfg
    assert "cli_chat_proxy_base_url" not in plain_cfg

    route = LlmrecRoute("abcdefghijklmnopqrstuv", "http://127.0.0.1:41234/r/abcdefghijklmnopqrstuv",
                        GrokRuntime.oauth_llmrec_upstream)
    routed = replace(launch, llmrec=route)
    routed_cfg = grok_config_toml(routed, shell_home=shell_home)
    assert "[endpoints]" in routed_cfg
    assert f'cli_chat_proxy_base_url = "{route.url}"' in routed_cfg


def test_proxy_end_to_end_ccpa_gemini_and_zstd_responses_with_redaction(tmp_path):
    """End-to-end loopback proxy test for Agy CCPA SSE and Codex/Grok zstd Responses SSE."""
    async def run():
        seen_upstream_paths: list[str] = []

        async def mock_upstream(request: httpx.Request) -> httpx.Response:
            seen_upstream_paths.append(request.url.path)
            if request.url.path.endswith(":streamGenerateContent"):
                sse = (
                    'data: {"response":{"candidates":[{"index":0,"content":{"role":"model","parts":[{"text":"Thinking...","thought":true}]}}],"modelVersion":"gemini-4-neon-high"},"traceId":"t-1"}\n\n'
                    'data: {"response":{"candidates":[{"index":0,"content":{"role":"model","parts":[{"text":"PO"}]}}]},"traceId":"t-1"}\n\n'
                    'data: {"response":{"candidates":[{"index":0,"content":{"role":"model","parts":[{"text":"NG"}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":1200,"cachedContentTokenCount":800,"candidatesTokenCount":3,"thoughtsTokenCount":10}},"traceId":"t-1"}\n\n'
                ).encode()
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=httpx.ByteStream(sse))
            if request.url.path.endswith("/responses"):
                sse = (
                    'event: response.created\n'
                    'data: {"type":"response.created","response":{"id":"resp_1","status":"in_progress"}}\n\n'
                    'event: response.completed\n'
                    'data: {"type":"response.completed","response":{"id":"resp_1","status":"completed","output":[{"type":"reasoning","summary":[{"type":"summary_text","text":"checked"}]},{"type":"message","content":[{"type":"output_text","text":"PONG"}]}],"usage":{"input_tokens":500,"output_tokens":7,"input_tokens_details":{"cached_tokens":300}}}}\n\n'
                ).encode()
                # Codex OAuth returns empty content-type on /responses SSE; Grok may return zstd/gzip.
                if request.headers.get("x-test-mode") == "codex":
                    return httpx.Response(200, headers={"content-type": ""}, stream=httpx.ByteStream(sse))
                zstd_sse = _zstd_compress(sse)
                if zstd_sse is not None:
                    return httpx.Response(
                        200,
                        headers={"content-type": "text/event-stream", "content-encoding": "zstd"},
                        stream=httpx.ByteStream(zstd_sse),
                    )
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream", "content-encoding": "gzip"},
                    stream=httpx.ByteStream(gzip.compress(sse)),
                )
            return httpx.Response(404, json={"error": "not found"})

        sink = _ListSink()
        proxy = Proxy(tmp_path, sink=sink)

        agy_route = RouteFile(
            id="agyroute0123456789abcd",
            upstream=DEFAULT_CLOUD_CODE_ENDPOINT,
            runtime_type="agy",
            agent_id="worker-agy",
            created_at="2027-01-01T00:00:00+00:00",
        )
        codex_route = RouteFile(
            id="cdxroute0123456789abcd",
            upstream=OAUTH_LLMREC_UPSTREAM,
            runtime_type="codex",
            agent_id="worker-codex",
            created_at="2027-01-01T00:00:00+00:00",
        )
        agy_route.write(tmp_path / ROUTES_DIR / f"{agy_route.id}.json")
        codex_route.write(tmp_path / ROUTES_DIR / f"{codex_route.id}.json")

        await proxy.start()
        old_client = proxy._client
        proxy._client = httpx.AsyncClient(transport=httpx.MockTransport(mock_upstream))
        if old_client is not None:
            await old_client.aclose()
        try:
            async with httpx.AsyncClient(trust_env=False) as client:
                # 1. Agy CCPA request with OAuth token in header & secret in systemInstruction
                agy_payload = {
                    "model": "gemini-4-neon-high",
                    "project": "test-project",
                    "request": {
                        "systemInstruction": {
                            "role": "user",
                            "parts": [{"text": "You are Agy. Token ya29.a0ARrdaM_super_secret_oauth_token_12345678"}],
                        },
                        "tools": [{
                            "functionDeclarations": [
                                {"name": "read_file", "description": "Read a file", "parameters": {"type": "object"}},
                            ]
                        }],
                        "contents": [{"role": "user", "parts": [{"text": "Reply PONG"}]}],
                    },
                }
                r_agy = await client.post(
                    f"http://127.0.0.1:{proxy.port}/r/{agy_route.id}/v1internal:streamGenerateContent?alt=sse",
                    headers={
                        "authorization": "Bearer ya29.a0ARrdaM_header_secret_token_99999999",
                        "cookie": "session=secret_cookie_value",
                        "x-goog-api-key": "AIzaSySecretKey12345678901234567890",
                        "content-type": "application/json",
                    },
                    json=agy_payload,
                )
                assert r_agy.status_code == 200
                assert "PONG" in r_agy.text or '"NG"' in r_agy.text

                # 2. Codex OAuth compressed /responses with empty content-type SSE response
                codex_payload = {
                    "model": "gpt-6.3-astra",
                    "instructions": "You are Codex. Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyIn0.sig12345678",
                    "tools": [{"type": "function", "name": "shell", "description": "Run shell", "parameters": {"type": "object"}}],
                    "input": [{"role": "user", "content": [{"type": "input_text", "text": "Reply PONG"}]}],
                    "stream": True,
                }
                raw_codex = json.dumps(codex_payload).encode()
                zstd_codex = _zstd_compress(raw_codex)
                req_encoding = "zstd" if zstd_codex is not None else "gzip"
                req_bytes = zstd_codex if zstd_codex is not None else gzip.compress(raw_codex)
                r_cdx = await client.post(
                    f"http://127.0.0.1:{proxy.port}/r/{codex_route.id}/responses",
                    headers={
                        "authorization": "Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJoZWFkZXIifQ.sig99999999",
                        "cookie": "__Secure-next-auth.session-token=secret_session",
                        "chatgpt-account-id": "acct-secret-id",
                        "content-type": "application/json",
                        "content-encoding": req_encoding,
                        "x-test-mode": "codex",
                    },
                    content=req_bytes,
                )
                assert r_cdx.status_code == 200

                # 3. Grok OAuth compressed request + compressed SSE response
                r_grok = await client.post(
                    f"http://127.0.0.1:{proxy.port}/r/{codex_route.id}/responses",
                    headers={
                        "authorization": "Bearer grok_secret_oauth_token_123456",
                        "x-xai-token-auth": "secret-xai-auth",
                        "content-type": "application/json",
                        "content-encoding": req_encoding,
                        "x-test-mode": "grok",
                    },
                    content=req_bytes,
                )
                assert r_grok.status_code == 200
        finally:
            await proxy.close()
            await proxy._client.aclose()

        assert len(sink.items) == 3
        agy_cap, cdx_cap, grok_cap = sink.items

        # Verify Agy CCPA capture
        assert agy_cap.kind == "model"
        assert agy_cap.model == "gemini-4-neon-high"
        assert agy_cap.stream is True
        assert agy_cap.record_gap is None
        assert agy_cap.input_tokens == 400
        assert agy_cap.cache_read_tokens == 800
        assert agy_cap.output_tokens == 13
        assert agy_cap.body_sanitized is True
        assert agy_cap.request_headers["authorization"] == "<redacted>"
        assert agy_cap.request_headers["cookie"] == "<redacted>"
        assert agy_cap.request_headers["x-goog-api-key"] == "<redacted>"
        dumped_agy = json.dumps({"h": agy_cap.request_headers, "p": agy_cap.parts, "s": agy_cap.skeleton})
        assert "ya29." not in dumped_agy
        assert "secret_cookie_value" not in dumped_agy
        assert "AIzaSySecretKey" not in dumped_agy

        # Also verify cross-route blob splitting & redaction for CCPA/Gemini
        sk, _parts, blobs, sys_hash, changed = capture.split_request_blobs(
            agy_payload, "/v1internal:streamGenerateContent?alt=sse"
        )
        assert sys_hash is not None
        assert changed is True
        assert "$llmrec_blob" in sk["request"]["systemInstruction"]
        assert "ya29." not in json.dumps({k: v for k, (_, v) in blobs.items()})

        # Verify Codex OAuth capture (zstd request + empty content-type SSE)
        assert cdx_cap.kind == "model"
        assert cdx_cap.model == "gpt-6.3-astra"
        assert cdx_cap.record_gap is None
        assert cdx_cap.input_tokens == 200
        assert cdx_cap.cache_read_tokens == 300
        assert cdx_cap.output_tokens == 7
        assert cdx_cap.body_sanitized is True
        assert cdx_cap.request_headers["authorization"] == "<redacted>"
        assert cdx_cap.request_headers["cookie"] == "<redacted>"
        assert cdx_cap.request_headers["chatgpt-account-id"] == "<redacted>"
        dumped_cdx = json.dumps({"h": cdx_cap.request_headers, "p": cdx_cap.parts, "s": cdx_cap.skeleton})
        assert "eyJhbGciOiJIUzI1NiJ9" not in dumped_cdx
        assert "secret_session" not in dumped_cdx
        assert "acct-secret-id" not in dumped_cdx

        # Also verify cross-route blob splitting & redaction for Responses API
        sk_cdx, _parts_cdx, blobs_cdx, sys_hash_cdx, changed_cdx = capture.split_request_blobs(
            codex_payload, "/responses"
        )
        assert sys_hash_cdx is not None
        assert changed_cdx is True
        assert "$llmrec_blob" in sk_cdx["instructions"]
        assert "eyJhbGciOiJIUzI1NiJ9" not in json.dumps({k: v for k, (_, v) in blobs_cdx.items()})

        # Verify Grok OAuth capture (zstd request + zstd SSE response)
        assert grok_cap.kind == "model"
        assert grok_cap.record_gap is None
        assert grok_cap.input_tokens == 200
        assert grok_cap.output_tokens == 7
        assert grok_cap.request_headers["x-xai-token-auth"] == "<redacted>"
        assert "grok_secret_oauth_token_123456" not in json.dumps(grok_cap.request_headers)

    asyncio.run(run())


def test_trace_inspector_extracts_ccpa_gemini_and_responses_payloads():
    # 1. CCPA / Gemini (Agy)
    ccpa_turn1 = {
        "id": 1,
        "path": "/v1internal:streamGenerateContent?alt=sse",
        "input_tokens": 1000,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "request_body": {
            "model": "gemini-4-neon-high",
            "request": {
                "systemInstruction": {"role": "user", "parts": [{"text": "Agy built-in system prompt"}]},
                "tools": [{"functionDeclarations": [
                    {"name": "read_file", "description": "Read file", "parameters": {"type": "object"}},
                ]}],
                "contents": [{"role": "user", "parts": [{"text": "Turn 1"}]}],
            },
        },
    }
    ccpa_turn2 = {
        **ccpa_turn1,
        "id": 2,
        "input_tokens": 1200,
        "request_body": {
            "model": "gemini-4-neon-high",
            "request": {
                **ccpa_turn1["request_body"]["request"],
                "contents": [
                    {"role": "user", "parts": [{"text": "Turn 1"}]},
                    {"role": "model", "parts": [{"text": "Reply 1"}]},
                    {"role": "user", "parts": [{"text": "Turn 2"}]},
                ],
            },
        },
    }
    sys_blocks = trace_inspector._extract_system_blocks(ccpa_turn1["request_body"], ccpa_turn1["path"])
    assert len(sys_blocks) == 1
    assert sys_blocks[0]["text"] == "Agy built-in system prompt"
    tools = trace_inspector._extract_tools_schema(ccpa_turn1["request_body"])
    assert [t["name"] for t in tools] == ["read_file"]
    msgs = trace_inspector._extract_messages(ccpa_turn2["request_body"], ccpa_turn2["path"])
    assert [m["role"] for m in msgs] == ["user", "model", "user"]

    diff_ok = trace_inspector.diff_turns_payload(ccpa_turn1, ccpa_turn2)
    assert diff_ok["prefix_broken"] is False
    assert diff_ok["sections"]["messages_added_count"] == 2

    ccpa_resp = {
        "candidates": [{
            "index": 0,
            "content": {
                "role": "model",
                "parts": [
                    {"text": "Let me think", "thought": True},
                    {"text": "PONG"},
                    {"functionCall": {"name": "read_file", "args": {"path": "a.py"}}},
                ],
            },
        }]
    }
    thinking, resp_blocks = trace_inspector._extract_thinking_and_response(ccpa_resp)
    assert len(thinking) == 1 and thinking[0]["text"] == "Let me think"
    assert [b["type"] for b in resp_blocks] == ["thinking", "text", "tool_use"]

    # 2. Responses API (Codex / Grok)
    resp_turn1 = {
        "id": 3,
        "path": "/responses",
        "input_tokens": 500,
        "cache_read_tokens": 200,
        "cache_write_tokens": 0,
        "request_body": {
            "model": "gpt-6.3-astra",
            "instructions": "Codex built-in instructions",
            "tools": [{"type": "function", "name": "shell", "description": "Run shell", "parameters": {"type": "object"}}],
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "Hi"}]}],
        },
    }
    resp_turn2 = {
        **resp_turn1,
        "id": 4,
        "request_body": {
            **resp_turn1["request_body"],
            "instructions": "Codex mutated instructions",
        },
    }
    diff_broken = trace_inspector.diff_turns_payload(resp_turn1, resp_turn2)
    assert diff_broken["prefix_broken"] is True
    assert diff_broken["first_diverged_section"] == "system"
    assert "Codex built-in instructions" in (diff_broken["sections"]["system_diff"] or "")

    responses_output = {
        "output": [
            {"type": "reasoning", "summary": [{"type": "summary_text", "text": "reasoning step"}]},
            {"type": "message", "content": [{"type": "output_text", "text": "Done"}]},
            {"type": "function_call", "name": "shell", "arguments": '{"cmd":"ls"}'},
        ]
    }
    r_thinking, r_blocks = trace_inspector._extract_thinking_and_response(responses_output)
    assert len(r_thinking) == 1 and r_thinking[0]["text"] == "reasoning step"
    assert [b["type"] for b in r_blocks] == ["reasoning", "text", "tool_use"]
