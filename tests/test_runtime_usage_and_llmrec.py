"""Regression tests for multi-runtime usage accounting, llmrec streaming/caching, Pi runner and timeouts."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from unittest.mock import MagicMock

import httpx
import pytest

from looper.agents import proc_tree
from looper.agents.agent_settings import AgentType, resolve
from looper.agents.llmrec import ROUTES_DIR, RouteFile
from looper.agents.llmrec import proxy as proxy_mod
from looper.agents.llmrec.capture import assemble, build_capture, tokens
from looper.agents.model_uses import REGISTRY, Incompatibility, assemble_use, incompatibilities
from looper.agents.profile_registry import CatalogModel, LegacyProviderSpec, RuntimeSpec
from looper.agents.runtimes import ADAPTERS, ApiProtocol, AuthKind, dsh_runner, dsh_sdk_composition as sdk
from looper.agents.runtimes.api import responses as api_responses
from looper.agents.runtimes.api.loop import ToolOutcome
from looper.agents.runtimes.dsh_sdk import SdkCapability, SessionManager, set_capability
from looper.agents.runtimes.dsh_sdk import manager as sdk_manager
from looper.agents.runtimes.dsh_sdk import worker as sdk_worker
from looper.agents.runtimes.pi import PiRuntime
from looper.agents.runtimes.pi_runner import PiRunnerRuntime
from looper.agents.runtimes.runner.turn import RunnerTurn
from tests.runtime_model_helpers import resolved_profile

ROOT = Path(__file__).resolve().parents[1]
_BY_ID = {use.id: use for use in REGISTRY}


def _sse(*events: dict) -> bytes:
    return "".join("data: " + json.dumps(e) + "\n\n" for e in events).encode()


# --- 1. Responses usage without cache_write_tokens & Pi Chat null-choices usage ------------------------------------


@pytest.mark.parametrize("details,expected_uncached,expected_read,expected_write,expected_complete", [
    ({"cached_tokens": 40}, 60, 40, 0, True),
    ({"cached_tokens": 0}, 100, 0, 0, True),
    ({"cached_tokens": 40, "cache_write_tokens": 10}, 50, 40, 10, True),
    ({"cached_tokens": 40, "cache_write_tokens": None}, None, 40, None, False),
    ({"cached_tokens": 40, "cache_write_tokens": True}, None, 40, None, False),
    ({"cached_tokens": 40, "cache_write_tokens": -1}, None, 40, None, False),
    ({"cached_tokens": 40, "cache_write_tokens": "0"}, None, 40, None, False),
    ({}, None, None, None, False),
    (None, None, None, None, False),
])
def test_responses_usage_defaults_omitted_cache_write_to_zero_and_rejects_invalid(
    details, expected_uncached, expected_read, expected_write, expected_complete
):
    usage = {"input_tokens": 100, "output_tokens": 25, "input_tokens_details": details}
    parsed, total = api_responses._usage(usage)
    assert total == 100
    assert (parsed.input_tokens, parsed.output_tokens, parsed.cache_read_tokens,
            parsed.cache_write_tokens, parsed.complete) == (
        expected_uncached, 25, expected_read, expected_write, expected_complete
    )
    captured = tokens("/v1/responses", {"usage": usage})
    assert captured[:4] == (expected_uncached, 25, expected_read, expected_write)
    assert captured[4] == usage


def test_pi_provider_chat_stream_extracts_usage_on_null_or_omitted_choices_and_preserves_it(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    # Build a minimal fake Pi SDK layout so runners/pi/src/provider.ts runs unmodified in Node.
    pkg_dir = tmp_path / "node_modules" / "@earendil-works" / "pi-coding-agent"
    ai_dir = tmp_path / "node_modules" / "@earendil-works" / "pi-ai"
    dist_dir = pkg_dir / "dist"
    ai_dist = ai_dir / "dist"
    ai_api = ai_dist / "api"
    for d in (dist_dir, ai_api):
        d.mkdir(parents=True)
    pi_bin = pkg_dir / "bin" / "pi"
    pi_bin.parent.mkdir(parents=True)
    pi_bin.write_text("#!/bin/sh\nexit 0\n")
    (pkg_dir / "package.json").write_text(json.dumps({"name": "@earendil-works/pi-coding-agent", "version": "1.3.0"}))
    (ai_dir / "package.json").write_text(json.dumps({"name": "@earendil-works/pi-ai", "version": "1.3.0"}))
    exports = (
        "createAgentSession", "ModelRuntime", "SessionManager", "SettingsManager",
        "DefaultResourceLoader", "createReadToolDefinition", "createGrepToolDefinition",
        "createFindToolDefinition", "createLsToolDefinition", "createEditToolDefinition",
        "createWriteToolDefinition", "createBashToolDefinition",
    )
    (dist_dir / "index.js").write_text(
        "".join(f"export function {name}() {{}}\n" for name in exports)
        + "SessionManager.forkFrom = () => {};\n"
    )
    (dist_dir / "core" / "tools").mkdir(parents=True)
    (dist_dir / "core" / "tools" / "path-utils.js").write_text(
        "export const resolveToCwd = p => p; export const resolveReadPathAsync = async p => p;\n"
    )
    (ai_dist / "index.js").write_text(
        "export class InMemoryCredentialStore {}\n"
        "export function isContextOverflow() { return false; }\n"
        "export function createAssistantMessageEventStream() {\n"
        "  const items = []; let ended = false; const waiters = [];\n"
        "  return {\n"
        "    push(ev) { if (waiters.length) waiters.shift()({ value: ev, done: false }); else items.push(ev); },\n"
        "    end() { ended = true; while (waiters.length) waiters.shift()({ value: undefined, done: true }); },\n"
        "    [Symbol.asyncIterator]() {\n"
        "      return { next() {\n"
        "        if (items.length) return Promise.resolve({ value: items.shift(), done: false });\n"
        "        if (ended) return Promise.resolve({ value: undefined, done: true });\n"
        "        return new Promise(r => waiters.push(r));\n"
        "      } };\n"
        "    },\n"
        "  };\n"
        "}\n"
    )
    (ai_api / "openai-responses.js").write_text("export function streamSimple() { throw new Error('unused'); }\n")
    (ai_api / "openai-completions.js").write_text(
        "export function streamSimple(model, context, options) {\n"
        "  return {\n"
        "    async *[Symbol.asyncIterator]() {\n"
        "      const resp = await options.fetch('http://127.0.0.1:9/chat/completions', { method: 'POST', headers: {} });\n"
        "      const reader = resp.body.getReader();\n"
        "      while (!(await reader.read()).done) {}\n"
        "      for (const ev of globalThis.__EVENTS__) {\n"
        "        await options.onProviderStreamEvent(ev, model);\n"
        "      }\n"
        "      yield { type: 'done', message: { role: 'assistant', content: [], usage: {} } };\n"
        "    },\n"
        "  };\n"
        "}\n"
    )
    provider_url = (ROOT / "runners" / "pi" / "src" / "provider.ts").as_uri()
    sdk_url = (ROOT / "runners" / "pi" / "src" / "sdk.ts").as_uri()
    rpc_url = (ROOT / "runners" / "common" / "rpc.ts").as_uri()
    harness = tmp_path / "harness.mts"
    harness.write_text(f"""
import {{ channel }} from 'node:diagnostics_channel';
import * as sdkMod from {json.dumps(sdk_url)};
import * as providerMod from {json.dumps(provider_url)};
import * as rpcMod from {json.dumps(rpc_url)};

await sdkMod.load({json.dumps(str(pi_bin))});
const updates: any[] = [];
const origWrite = process.stdout.write.bind(process.stdout);
(process.stdout as any).write = (chunk: any) => {{
  const text = String(chunk);
  for (const line of text.split('\\n')) {{
    if (!line.trim()) continue;
    const msg = JSON.parse(line);
    if (msg.method === 'budget/authorize') {{
      // Reply synchronously on next tick via stdin? Instead emit directly to rpc loop via handle.
      setImmediate(() => process.stdin.emit('data', Buffer.from(JSON.stringify({{ jsonrpc: '2.0', id: msg.id, result: {{ allow: true }} }}) + '\\n')));
    }} else if (msg.method === 'session/update') {{
      updates.push(msg.params);
    }}
  }}
  return true;
}};
rpcMod.start();

async function runCase(events: any[]) {{
  updates.length = 0;
  (globalThis as any).__EVENTS__ = events;
  const record: any = {{
    id: 's1', accountId: 'acc', model: 'gpt-test',
    agent: {{ abort: async () => {{}} }},
    turn: {{
      trace: 't1', cancel: false, settled: false, settling: false,
      compacting: false, retryPending: false, inflight: new Set(), ended: 0, complete: true, steers: [],
    }},
  }};
  const model = {{ api: 'openai-completions', provider: 'looper', id: 'gpt-test', maxTokens: 1000 }};
  const fakeFetch = async (_url: any, init: any) => {{
    const reqId = init.headers.get('x-looper-request-id');
    channel('undici:client:sendHeaders').publish({{ headers: `x-looper-request-id: ${{reqId}}\\r\\n` }});
    const body = new ReadableStream({{
      start(c) {{ c.enqueue(new TextEncoder().encode('data: [DONE]\\n\\n')); c.close(); }}
    }});
    return new Response(body, {{ status: 200 }});
  }};
  const stream = await providerMod.authorizingStream(record, model, {{ messages: [] }}, {{ fetch: fakeFetch }});
  let doneEvent: any;
  for await (const ev of stream) {{ if (ev.type === 'done') doneEvent = ev; }}
  await new Promise(r => setTimeout(r, 20));
  const reqEnd = updates.find(u => u.kind === 'request_end');
  return {{ usage: doneEvent?.message?.usage, reqEnd }};
}}

const usagePayload = {{ prompt_tokens: 100, completion_tokens: 20, prompt_tokens_details: {{ cached_tokens: 30 }} }};
const results = {{
  null_choices: await runCase([
    {{ choices: [{{ index: 0, delta: {{ content: 'hi' }}, finish_reason: 'stop' }}], usage: null }},
    {{ choices: null, usage: usagePayload }},
  ]),
  omitted_choices_and_trailing_null: await runCase([
    {{ choices: [{{ index: 0, delta: {{ content: 'hi' }}, finish_reason: 'stop' }}] }},
    {{ usage: usagePayload }},
    {{ choices: [], usage: null }},
    {{ choices: [], usage: {{}} }},
  ]),
  premature_usage_rejected: await runCase([
    {{ choices: [], usage: usagePayload }},
    {{ choices: [{{ index: 0, delta: {{ content: 'hi' }}, finish_reason: null }}] }},
    {{ choices: [{{ index: 0, delta: {{}}, finish_reason: 'stop' }}], usage: null }},
  ]),
}};
origWrite(JSON.stringify(results) + '\\n');
process.exit(0);
""")
    proc = subprocess.Popen(
        [node, str(harness)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        stdout = proc.stdout.read()
        stderr = proc.stderr.read()
        returncode = proc.wait(timeout=30)
    finally:
        if proc.stdin is not None:
            proc.stdin.close()
    assert returncode == 0, stderr
    out = json.loads(stdout)
    for key in ("null_choices", "omitted_choices_and_trailing_null"):
        req_end = out[key]["reqEnd"]
        assert req_end["complete"] is True
        assert (req_end["input_uncached"], req_end["output"], req_end["cache_read"], req_end["cache_write"]) == (
            70, 20, 30, 0
        )
    assert out["premature_usage_rejected"]["reqEnd"]["complete"] is False


# --- 2. llmrec/capture.py SSE stream assembly with explicit null fields --------------------------------------------


def test_chat_sse_assembly_tolerates_explicit_null_fields_without_clobbering():
    stream = _sse(
        {"id": "chatcmpl-1", "object": "chat.completion.chunk", "created": 123, "model": "gpt-4o",
         "usage": None, "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Hel"}}]},
        {"id": None, "model": None, "usage": None,
         "choices": [{"index": 0, "delta": {"content": "lo"}}]},
        {"id": None, "model": None, "usage": None,
         "choices": [{"index": 0, "delta": {"content": None, "tool_calls": [
             {"index": 0, "id": "call_1", "type": "function", "function": {"name": "read", "arguments": '{"a":'}}
         ]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [
            {"index": 0, "id": None, "type": None, "function": {"name": None, "arguments": "1}"}},
            {"index": 0, "id": None, "type": None, "function": None},
        ]}, "finish_reason": "tool_calls"}]},
        {"choices": [{"index": 0, "delta": None, "finish_reason": None}]},
        {"choices": None, "usage": {"prompt_tokens": 50, "completion_tokens": 10,
                                    "prompt_tokens_details": {"cached_tokens": 20}}},
        {"choices": [], "usage": None},
    )
    result = assemble("/v1/chat/completions", "text/event-stream", stream)
    assert result.gap is None
    body = result.body
    assert body["id"] == "chatcmpl-1" and body["model"] == "gpt-4o"
    msg = body["choices"][0]["message"]
    assert msg["role"] == "assistant" and msg["content"] == "Hello"
    assert body["choices"][0]["finish_reason"] == "tool_calls"
    assert msg["tool_calls"] == [{
        "index": 0, "id": "call_1", "type": "function",
        "function": {"name": "read", "arguments": '{"a":1}'},
    }] or msg["tool_calls"] == [{
        "id": "call_1", "type": "function",
        "function": {"name": "read", "arguments": '{"a":1}'},
    }]
    assert tokens("/v1/chat/completions", body)[:4] == (30, 10, 20, 0)


def test_anthropic_sse_assembly_ignores_null_usage_fields_in_message_delta():
    stream = _sse(
        {"type": "message_start", "message": {
            "id": "msg_1", "role": "assistant", "content": [],
            "usage": {"input_tokens": 80, "cache_read_input_tokens": 15, "cache_creation_input_tokens": 5,
                      "output_tokens": None},
        }},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}},
        {"type": "message_delta", "delta": None,
         "usage": {"input_tokens": None, "cache_read_input_tokens": None, "output_tokens": 12}},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": None},
        {"type": "message_stop"},
    )
    result = assemble("/v1/messages", "text/event-stream", stream)
    assert result.gap is None
    assert result.body["stop_reason"] == "end_turn"
    assert tokens("/v1/messages", result.body)[:4] == (80, 12, 15, 5)


def test_anthropic_sse_handles_null_usage_in_message_start_and_non_dict_delta_usage():
    stream = _sse(
        {"type": "message_start", "message": {"id": "msg_2", "role": "assistant", "content": [], "usage": None}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
         "usage": {"input_tokens": 10, "output_tokens": 4, "cache_read_input_tokens": None}},
        {"type": "message_delta", "delta": None, "usage": "invalid"},
        {"type": "message_stop"},
    )
    result = assemble("/v1/messages", "text/event-stream", stream)
    assert result.gap is None
    assert result.body["usage"] == {"input_tokens": 10, "output_tokens": 4}
    assert tokens("/v1/messages", result.body)[:2] == (10, 4)


def test_chat_sse_error_frame_preserves_error_and_marks_upstream_error():
    stream = b'data: {"choices": null, "error": {"message": "overloaded"}}\n\n'
    result = assemble("/v1/chat/completions", "text/event-stream", stream)
    assert result.gap is None
    assert result.body["error"] == {"message": "overloaded"}
    capture = build_capture(
        request_body=b'{"model":"gpt-4o","messages":[],"stream":true}',
        response_data=stream,
        path="/v1/chat/completions",
        status=200,
        outcome="completed",
        response_headers={"content-type": "text/event-stream"},
    )
    assert capture.record_gap is None
    assert capture.response_body["error"] == {"message": "overloaded"}
    assert capture.outcome == "upstream_error"


# --- 3. llmrec/proxy.py route cache inode validation & LRU eviction ------------------------------------------------


def _route(route_id: str, upstream: str) -> RouteFile:
    return RouteFile(id=route_id, agent_id="worker-test", upstream=upstream,
                     created_at=datetime.now(timezone.utc).isoformat())


def test_proxy_route_cache_invalidates_on_inode_change_with_same_mtime_and_size(tmp_path):
    proxy = proxy_mod.Proxy(tmp_path, sink=MagicMock())
    route_id = "r" * 22
    path = tmp_path / ROUTES_DIR / f"{route_id}.json"
    first = _route(route_id, "https://one.example.test")
    second = _route(route_id, "https://two.example.test")
    first.write(path)
    orig_stat = path.stat()
    assert proxy._route(route_id).upstream == "https://one.example.test"

    # Replace via a new inode with identical byte length and identical mtime_ns.
    tmp_file = path.with_suffix(".tmp")
    second.write(tmp_file)
    assert tmp_file.stat().st_size == orig_stat.st_size
    assert tmp_file.stat().st_ino != orig_stat.st_ino
    os.utime(tmp_file, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
    os.replace(tmp_file, path)
    new_stat = path.stat()
    assert new_stat.st_mtime_ns == orig_stat.st_mtime_ns and new_stat.st_size == orig_stat.st_size
    assert new_stat.st_ino != orig_stat.st_ino

    loaded = proxy._route(route_id)
    assert loaded is not None and loaded.upstream == "https://two.example.test"


def test_proxy_route_cache_is_bounded_lru(tmp_path, monkeypatch):
    monkeypatch.setattr(proxy_mod, "ROUTES_CACHE_MAX", 3)
    proxy = proxy_mod.Proxy(tmp_path, sink=MagicMock())
    ids = [f"{ch}" * 22 for ch in ("a", "b", "c", "d")]
    for route_id in ids:
        _route(route_id, f"https://{route_id[0]}.example.test").write(tmp_path / ROUTES_DIR / f"{route_id}.json")

    for route_id in ids[:3]:
        assert proxy._route(route_id).id == route_id
    # Touch first route so second becomes least-recently-used.
    assert proxy._route(ids[0]).id == ids[0]
    assert proxy._route(ids[3]).id == ids[3]

    assert len(proxy._routes) == 3
    assert list(proxy._routes) == [ids[2], ids[0], ids[3]]
    assert ids[1] not in proxy._routes


# --- 4. PiRunnerRuntime tool_run_command = False (RFC 0001 §5) -----------------------------------------------------


def test_pi_runner_runtime_rejects_explorer_with_runtime_lacks_cli_command(monkeypatch):
    assert PiRuntime.tool_run_command is True
    assert PiRunnerRuntime.tool_run_command is False

    adapter = PiRuntime()
    model = CatalogModel("test-model", input_usd_per_mtok=1, output_usd_per_mtok=2,
                         cache_read_usd_per_mtok=3, cache_write_usd_per_mtok=4)
    provider = LegacyProviderSpec(
        "prov", "Test provider", AuthKind.API_KEY, frozenset({ApiProtocol.OPENAI_RESPONSES}),
        base_url="http://127.0.0.1:9/v1", api_key="synthetic-key", catalog=(model,),
    )
    profile = resolved_profile(
        "p-pi", "pi/test-model",
        RuntimeSpec("rt-pi", "pi", "pi", "", adapter.capabilities),
        provider, model.name,
    )
    explorer = _BY_ID["explorer"]
    worker = _BY_ID["worker"]

    monkeypatch.setitem(ADAPTERS, "pi", PiRuntime())
    assert incompatibilities(explorer, profile) == ()

    monkeypatch.setitem(ADAPTERS, "pi", PiRunnerRuntime(None, pi=None))
    assert incompatibilities(explorer, profile) == (Incompatibility.RUNTIME_LACKS_CLI_COMMAND,)
    assert incompatibilities(worker, profile) == ()

    settings = {role: resolve(role, {}) for role in AgentType}
    settings[AgentType.EXPLORER] = replace(settings[AgentType.EXPLORER], profile=profile)
    catalog = ((profile.id, profile.name, profile),)
    view = assemble_use(explorer, settings, catalog, ())
    assert "runtime_lacks_cli_command" in view["problem"]
    assert view["compatible_profiles"] == [{
        "profile_id": profile.id, "name": profile.name,
        "compatible": False, "reasons": ["runtime_lacks_cli_command"],
    }]


# --- 5. Subagent waiting tool timeouts (RunnerTurn & dsh_sdk_composition) ------------------------------------------


class _FastTools:
    async def specs(self):
        return []

    async def call(self, call):
        return ToolOutcome("ok", False, True)


@pytest.mark.parametrize("name,wait,expected", [
    ("looper_agent_spawn", 120, 140),
    ("looper_agent_spawn", 150.5, 170.5),
    ("looper_agent_spawn", 100, 120),
    ("looper_agent_spawn", True, 120),
    ("looper_agent_wait", 120, 140),
    ("looper_agent_wait", 180, 200),
    ("looper_agent_wait", -5, 120),
    ("looper_agent_wait", float("nan"), 120),
    ("looper_agent_wait", float("inf"), 120),
    ("looper_agent_wait", float("-inf"), 120),
    ("looper_agent_spawn", float("inf"), 120),
    ("looper_room_inbox", 120, 140),
    ("looper_agent_cancel", 300, 120),
    ("other_tool", 300, 120),
])
def test_runner_turn_extends_timeout_for_all_waiting_platform_tools(monkeypatch, name, wait, expected):
    async def run():
        real_wait_for = asyncio.wait_for
        seen = []

        async def inspect_timeout(awaitable, timeout):
            seen.append(timeout)
            return await real_wait_for(awaitable, 1)

        monkeypatch.setattr(asyncio, "wait_for", inspect_timeout)

        async def limits():
            return {"run_cap": None, "task_cap": None, "task_spent": 0}

        t = RunnerTurn(session_id="s", trace_id="t", role="worker", tools=_FastTools(),
                       provider_id="p", model="m", price=None, limits=limits)
        result = await t.call_tool({"session_id": "s", "trace_id": "t", "call_id": "c",
                                    "name": name, "arguments": {"wait_seconds": wait}})
        assert not result["is_error"] and result["ran"]
        assert seen == [expected]
        await t.drain_tools()

    asyncio.run(run())


def test_dsh_sdk_composition_excludes_platform_tools_from_fixed_timeouts_plugin(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    platform = sdk.PlatformTools(
        url="http://127.0.0.1:9999",
        token="platform-token",
        tools=(
            {"name": "looper_room_inbox", "description": "Inbox.", "inputSchema": {"type": "object", "properties": {}}},
            {"name": "looper_agent_spawn", "description": "Spawn.", "inputSchema": {"type": "object", "properties": {}}},
            {"name": "looper_agent_wait", "description": "Wait.", "inputSchema": {"type": "object", "properties": {}}},
            {"name": "looper_room_post", "description": "Post.", "inputSchema": {"type": "object", "properties": {}}},
        ),
    )
    user = [{"id": "custom", "name": "file:///x/index.js", "config": {}}]
    composition = sdk.compose(
        root=tmp_path / "process", role="worker", route="deepseek-official", model="deepseek-flash",
        base_url="http://127.0.0.1:9", workspace=workspace, inherited={"PATH": "/usr/bin", "LANG": "C"},
        binding={"DEEPSEEK_API_KEY": "synthetic-key"}, platform=platform,
        plugins=user, plugin_tools=["custom_tool"],
    )
    inserts = {item["id"]: item for row in composition.patch for item in row.get("insert", [])}
    guard_allow = set(inserts["looper-dsh-guard"]["config"]["allow"])
    timeout_tools = set(inserts["looper-dsh-timeouts"]["config"]["tools"])
    assert set(platform.names) <= guard_allow
    assert set(platform.names) <= set(composition.tools)
    assert not (set(platform.names) & timeout_tools)
    assert timeout_tools == {"edit", "glob", "grep", "read", "write", "custom_tool"}


# --- 6. dsh_sdk/worker.py normalizes trailing /v1 on upstream base_url ---------------------------------------------


@pytest.mark.parametrize("base_url,expected_upstream", [
    ("http://127.0.0.1:9999/v1", "http://127.0.0.1:9999"),
    ("http://127.0.0.1:9999/anthropic/v1/", "http://127.0.0.1:9999/anthropic"),
    ("http://127.0.0.1:9999/anthropic", "http://127.0.0.1:9999/anthropic"),
    ("http://127.0.0.1:9999/v1beta", "http://127.0.0.1:9999/v1beta"),
])
def test_dsh_sdk_worker_normalizes_v1_upstream_for_gateway(tmp_path, monkeypatch, base_url, expected_upstream):
    from tests.test_dsh_runtime import _run_launch

    monkeypatch.setattr(proc_tree, "_spawns_fenced", False)
    monkeypatch.setattr(proc_tree, "_lease_uncertain", False)
    previous = set_capability(SdkCapability(composition_ready=True))
    work = tmp_path / "work"
    work.mkdir()
    exe = tmp_path / "bin" / "dsh"
    exe.parent.mkdir()
    exe.write_text("#!/bin/sh\nexit 0\n")
    exe.chmod(0o755)
    prompt = tmp_path / ".local" / "prompts" / "system.md"
    prompt.parent.mkdir(parents=True)
    prompt.write_text("instructions")
    monkeypatch.setattr(sdk_manager, "sdk_command", lambda executable, patch_file, profile="sdk": [sys.executable, "-c", ""])
    manager = SessionManager(tmp_path / "runtime", ceiling=2)
    try:
        base = dsh_runner.DshRunnerRuntime(None, dsh=exe.resolve())
        runtime = sdk_worker.SdkWorkerRuntime(base, manager)
        launch = _run_launch(tmp_path, role="worker")
        resolved = launch.profile.resolved_model
        updated_profile = replace(
            launch.profile,
            resolved_model=replace(resolved, endpoint=replace(resolved.endpoint, base_url=base_url)),
        )
        launch = replace(launch, settings=replace(launch.settings, profile=updated_profile))
        handle = runtime.hosted_run(
            str(exe.resolve()), cwd=work, prompt_file=prompt, launch=launch,
            max_turns=10, timeout_s=30, session_dir=None, tools=None, limits=None,
        )
        assert handle._grant.upstream == expected_upstream
        manager.gateway.revoke(handle._grant.session_id)
    finally:
        manager.close()
        set_capability(previous)


def test_dsh_sdk_worker_gateway_forwards_v1_base_url_without_doubling_v1(tmp_path, monkeypatch):
    from tests.dsh_installed_stand_in import MessagesServer
    from tests.test_dsh_runtime import _run_launch

    monkeypatch.setattr(proc_tree, "_spawns_fenced", False)
    monkeypatch.setattr(proc_tree, "_lease_uncertain", False)
    previous = set_capability(SdkCapability(composition_ready=True))
    work = tmp_path / "work"
    work.mkdir()
    exe = tmp_path / "bin" / "dsh"
    exe.parent.mkdir()
    exe.write_text("#!/bin/sh\nexit 0\n")
    exe.chmod(0o755)
    prompt = tmp_path / ".local" / "prompts" / "system.md"
    prompt.parent.mkdir(parents=True)
    prompt.write_text("instructions")
    manager = SessionManager(tmp_path / "runtime", ceiling=2)
    try:
        with MessagesServer([["ok"]]) as upstream:
            base = dsh_runner.DshRunnerRuntime(None, dsh=exe.resolve())
            runtime = sdk_worker.SdkWorkerRuntime(base, manager)
            launch = _run_launch(tmp_path, role="worker")
            resolved = launch.profile.resolved_model
            updated_profile = replace(
                launch.profile,
                resolved_model=replace(resolved, endpoint=replace(resolved.endpoint, base_url=f"{upstream.url}/v1")),
            )
            launch = replace(launch, settings=replace(launch.settings, profile=updated_profile))
            handle = runtime.hosted_run(
                str(exe.resolve()), cwd=work, prompt_file=prompt, launch=launch,
                max_turns=10, timeout_s=30, session_dir=None, tools=None, limits=None,
            )
            grant = handle._grant
            assert grant.upstream == upstream.url
            grant.turn_open = lambda: True
            body = json.dumps({"model": grant.model, "messages": [{"role": "user", "content": "hi"}]})
            with httpx.Client(timeout=10, trust_env=False) as client:
                response = client.post(
                    grant.base_url + "/v1/messages",
                    content=body,
                    headers={"x-api-key": grant.token},
                )
            assert response.status_code == 200
            assert len(upstream.requests) == 1
            manager.gateway.revoke(grant.session_id)
    finally:
        manager.close()
        set_capability(previous)
