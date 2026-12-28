"""Tests for smart_routing runtime/telemetry wiring and Credential Broker launch wiring."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from looper.agents import agent_settings, credential_broker, mode_selection
from looper.agents.agent_settings import AgentSettings, AgentType, Launch
from looper.agents.live_workers import LiveWorkerPool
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
from looper.agents.runtimes.dsh_acp import DshAcpRuntime


@pytest.fixture(autouse=True)
def _cleanup_broker():
    yield
    asyncio.run(credential_broker.stop_global_broker())


def _make_dsh_launch(
    *,
    base_url: str,
    api_key: str = "sk-real-secret-key-9999",
    protocol: ApiProtocol = ApiProtocol.OPENAI_CHAT,
    provider_id: str = "prov-test-api",
    smart_routing_meta: dict[str, Any] | None = None,
) -> Launch:
    runtime = RuntimeSpec(id="rt-dsh", name="DSH", type="dsh")
    provider = ProviderSpec(
        id=provider_id,
        name="test-api",
        vendor_type="deepseek",
        auth=AuthKind.API_KEY,
        api_key=api_key,
    )
    endpoint = Endpoint(provider_id=provider_id, protocol=protocol, base_url=base_url)
    model = ModelSpec(
        id="model-test-1",
        provider_id=provider_id,
        name="deepseek-v4.1-flash",
        protocol=protocol,
    )
    resolved = ResolvedModel(model=model, provider=provider, endpoint=endpoint)
    profile = ResolvedAgentProfile(
        id="prof-dsh-1",
        name="dsh/test",
        runtime=runtime,
        model_id="model-test-1",
        resolved_model=resolved,
    )
    settings = AgentSettings(
        profile=profile,
        smart_routing=smart_routing_meta,
        profile_chosen_by="smart_routing:fast:tier_match:fast" if smart_routing_meta else None,
    )
    return Launch(settings=settings, role=AgentType.WORKER, use_id="worker")


def _make_oauth_launch() -> Launch:
    runtime = RuntimeSpec(id="rt-agy", name="Agy", type="agy")
    provider = ProviderSpec(
        id="prov-agy-login",
        name="agy-login",
        vendor_type="agy-login",
        auth=AuthKind.OAUTH,
        oauth_runtime_type="agy",
        api_key=None,
    )
    endpoint = Endpoint(provider_id="prov-agy-login", protocol=ApiProtocol.OPENAI_RESPONSES, base_url="")
    model = ModelSpec(
        id="model-agy-1",
        provider_id="prov-agy-login",
        name="gemini-4-neon-high",
        protocol=ApiProtocol.OPENAI_RESPONSES,
    )
    resolved = ResolvedModel(model=model, provider=provider, endpoint=endpoint)
    profile = ResolvedAgentProfile(
        id="prof-agy-1",
        name="agy/test",
        runtime=runtime,
        model_id="model-agy-1",
        resolved_model=resolved,
    )
    return Launch(settings=AgentSettings(profile=profile), role=AgentType.WORKER, use_id="worker")


def test_mode_selection_source_for_handles_smart_routing_provenance() -> None:
    launch = _make_dsh_launch(
        base_url="https://api.example.com/v1",
        smart_routing_meta={
            "routed": True,
            "tier": "fast",
            "reason": "tier_match:fast",
            "profile_id": "prof-fast",
            "baseline_profile_id": "prof-base",
            "bucket": 3,
            "effective_rollout_percent": 20,
            "circuit_state": "closed",
            "complexity_score": 1,
        },
    )
    assert mode_selection.source_for(launch.settings) is mode_selection.ChoiceSource.OPERATOR


def test_launch_record_and_live_worker_metadata_emit_smart_routing() -> None:
    sr_meta = {
        "routed": True,
        "tier": "fast",
        "reason": "tier_match:fast",
        "profile_id": "prof-fast",
        "baseline_profile_id": "prof-base",
        "bucket": 5,
        "effective_rollout_percent": 20,
        "circuit_state": "closed",
        "complexity_score": 1,
    }
    launch = _make_dsh_launch(base_url="https://api.example.com/v1", smart_routing_meta=sr_meta)
    rec = launch.record()
    assert rec["smart_routing"] == sr_meta

    fake_handle = SimpleNamespace(
        seat_key="worker-1",
        dispatch_id="lw-1",
        role_kind="work",
        role_key="worker",
        dispatch_kind="task",
        work_dir="/tmp",
        specialist_id=None,
        launch_settings=launch.settings,
        launch=launch,
    )
    meta = LiveWorkerPool._build_record_metadata(fake_handle)  # type: ignore[arg-type]
    assert meta["smart_routing"] == sr_meta


def test_credential_broker_attach_skips_when_disabled_or_oauth() -> None:
    async def scenario() -> None:
        dsh_launch = _make_dsh_launch(base_url="https://api.example.com/v1")
        same = await credential_broker.attach_broker_route(dsh_launch, run_id="run-disabled")
        assert same.credential_broker_route is None

        oauth_launch = _make_oauth_launch()
        same_oauth = await credential_broker.attach_broker_route(oauth_launch, run_id="run-oauth")
        assert same_oauth.credential_broker_route is None

    asyncio.run(scenario())


def test_credential_broker_end_to_end_api_key_loopback_proxy_and_dsh_patch(tmp_path: Path) -> None:
    received_headers: list[dict[str, str]] = []
    received_paths: list[str] = []

    async def upstream_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        raw = await reader.read(65536)
        head = raw.decode("latin-1").split("\r\n\r\n", 1)[0]
        lines = head.split("\r\n")
        path = lines[0].split(" ")[1] if lines else ""
        hdrs: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                hdrs[k.strip().lower()] = v.strip()
        received_paths.append(path)
        received_headers.append(hdrs)
        body = json.dumps({"ok": True, "echo_path": path}).encode("utf-8")
        resp = (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: application/json\r\n"
            + f"Content-Length: {len(body)}\r\n".encode("ascii")
            + b"Connection: close\r\n\r\n"
            + body
        )
        writer.write(resp)
        await writer.drain()
        writer.close()

    async def scenario() -> None:
        upstream = await asyncio.start_server(upstream_handler, "127.0.0.1", 0)
        upstream_port = int(upstream.sockets[0].getsockname()[1])
        try:
            broker = await credential_broker.sync_global_broker(
                tmp_path,
                config={"enabled": True, "default_ttl_seconds": 600, "listen_mode": "loopback"},
            )
            assert broker is not None and broker.running

            # Host OAuth launch must remain untouched even when broker is running.
            oauth_launch = _make_oauth_launch()
            oauth_attached = await credential_broker.attach_broker_route(oauth_launch, run_id="run-oauth-live")
            assert oauth_attached.credential_broker_route is None

            # API-key loopback provider launch gets a broker route with 0 plaintext key in child env.
            real_secret = "sk-real-secret-key-9999"
            launch = _make_dsh_launch(
                base_url=f"http://127.0.0.1:{upstream_port}/v1",
                api_key=real_secret,
                protocol=ApiProtocol.OPENAI_CHAT,
            )
            attached = await credential_broker.attach_broker_route(
                launch,
                run_id="run-dsh-1",
                session_key="task-1",
            )
            route = attached.credential_broker_route
            assert route is not None
            assert credential_broker.is_broker_token(route.token)
            assert real_secret not in route.token

            child_env = attached.environment()
            assert child_env["DEEPSEEK_API_KEY"] == route.token
            assert child_env["OPENAI_BASE_URL"] == f"{route.routed_base_url}/v1"
            assert all(real_secret not in v for v in child_env.values())

            # Launch record includes non-secret broker metadata.
            rec = attached.record()
            assert rec["credential_broker"]["lease_id"] == route.lease_id
            assert real_secret not in json.dumps(rec)

            # DSH ACP patch points at the broker routed URL, not the raw upstream.
            adapter = DshAcpRuntime()
            patch_path = adapter._patch_for_launch(attached, tmp_path / "session-patch", "full")
            patch_text = patch_path.read_text(encoding="utf-8")
            assert f"{route.routed_base_url}/v1" in patch_text
            assert real_secret not in patch_text

            # Real HTTP request through broker proxy injects real API key on host side.
            async with httpx.AsyncClient(trust_env=False) as client:
                resp = await client.post(
                    f"{route.routed_base_url}/v1/chat/completions",
                    headers={"Authorization": f"Bearer {route.token}"},
                    json={"model": "deepseek-v4.1-flash", "messages": []},
                )
            assert resp.status_code == 200
            assert received_paths == ["/v1/chat/completions"]
            assert received_headers[0].get("authorization") == f"Bearer {real_secret}"
            assert broker.lease_store.active_count() == 1
            assert broker.stats["requests_proxied"] == 1
            assert any(e["event_kind"] == "issued" for e in broker.lease_store.audit_log)

            # Release revokes the lease cleanly.
            revoked = await credential_broker.release_broker_route(attached, reason="test_done")
            assert revoked is True
            assert broker.lease_store.active_count() == 0
            assert any(e["event_kind"] == "revoked" for e in broker.lease_store.audit_log)
        finally:
            upstream.close()
            await upstream.wait_closed()

    asyncio.run(scenario())
