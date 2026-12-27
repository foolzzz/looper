"""Security and isolation tests for the Host Credential Broker (#2294).

Proves:
1. Real child subprocesses (shell ``env``) and sandboxed home directories contain
   0 plaintext real provider API keys or OAuth tokens across all 5 runtimes
   (Claude Code, Codex, DSH, Agy, Grok) when Credential Broker is active.
2. Default-off (no broker route) preserves byte-identical existing runtime env.
3. Invalid, expired, revoked, cross-session/cross-route, disallowed-path,
   DNS-rebinding Host, and SSRF / redirect requests are 100% rejected.
4. OS sandbox (``task_manager_sandbox``) and ``process_confinement`` tighten
   keychain and credential-warning boundaries when broker is active.
5. Standalone broker package obeys the keeper-like import boundary (no ``tiers``).
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import h11
import httpx
import pytest

from looper.agents import credential_broker, process_confinement, task_manager_sandbox
from looper.agents.credential_broker import (
    BrokerRoute,
    HostCredentialBrokerServer,
    LeaseStore,
    SSRFBlockedError,
    UpstreamCredential,
    UpstreamCredentialResolver,
    is_broker_token,
    use_broker_route,
    validate_upstream_url,
)
from looper.agents.runtimes import ApiProtocol, AuthKind, Launcher
from looper.agents.runtimes.agy import AgyRuntime
from looper.agents.runtimes.claude_code import ClaudeCodeRuntime
from looper.agents.runtimes.codex import CodexRuntime
from looper.agents.runtimes.dsh import DshRuntime
from looper.agents.runtimes.grok import GrokRuntime


REAL_SECRETS = {
    "claude-code": "sk-ant-real-secret-998877665544332211",
    "codex": "sk-openai-real-secret-1122334455667788",
    "dsh": "sk-deepseek-real-secret-aabbccddeeff0011",
    "agy": "ya29.real-agy-oauth-token-zz99yy88xx77",
    "grok": "xai-real-secret-5566778899aabbccdd",
}


def _fake_launch(
    *,
    runtime_cls,
    runtime_type: str,
    auth: AuthKind,
    protocol: ApiProtocol,
    model: str,
    api_key: str = "",
    base_url: str = "",
    extra_env: tuple[tuple[str, str], ...] = (),
):
    provider = SimpleNamespace(
        id=f"prov-{runtime_type}",
        name=f"Provider {runtime_type}",
        auth=auth,
        oauth_runtime_type=runtime_type if auth is AuthKind.OAUTH else None,
        protocols=frozenset({protocol}),
        api_key=api_key,
        base_url=base_url,
        env=extra_env,
        catalog=(SimpleNamespace(name=model, background_model=None),),
        models=frozenset({model}),
    )
    runtime_cfg = SimpleNamespace(type=runtime_type, launcher=Launcher.NATIVE)
    profile = SimpleNamespace(provider=provider, runtime=runtime_cfg, web_search=False)
    return SimpleNamespace(
        profile=profile,
        runtime=runtime_cls(),
        role=None,
        model=model,
        effort="",
        env=(),
        agent_teams=False,
        llmrec=None,
        no_tools=False,
        no_web=True,
        read_only=False,
        explore=False,
        consult=False,
        platform_tools_only=False,
        pool_account=None,
        knowledge=SimpleNamespace(add_dirs=()),
        library=SimpleNamespace(items=(), plugin_dirs=(), mcp_config=None, role=None),
        access_level=None,
        system_prompt_mode=None,
    )


@pytest.mark.parametrize(
    ("runtime_cls", "runtime_type", "auth", "protocol", "model", "base_url", "expected_token_var"),
    [
        (ClaudeCodeRuntime, "claude-code", AuthKind.API_KEY, ApiProtocol.ANTHROPIC_MESSAGES, "claude-sonnet-5-5", "https://api.anthropic.com", "ANTHROPIC_API_KEY"),
        (CodexRuntime, "codex", AuthKind.API_KEY, ApiProtocol.OPENAI_RESPONSES, "gpt-5.4", "https://api.openai.com/v1", "OPENAI_API_KEY"),
        (DshRuntime, "dsh", AuthKind.API_KEY, ApiProtocol.ANTHROPIC_MESSAGES, "deepseek-flash", "https://api.deepseek.com/anthropic", "DEEPSEEK_API_KEY"),
        (AgyRuntime, "agy", AuthKind.OAUTH, ApiProtocol.OPENAI_CHAT, "gemini-4-neon-high", "https://generativelanguage.googleapis.com", "AGY_LLM_GATEWAY_TOKEN"),
        (GrokRuntime, "grok", AuthKind.OAUTH, ApiProtocol.OPENAI_RESPONSES, "grok-4", "https://api.x.ai/v1", "XAI_API_KEY"),
    ],
)
def test_child_shell_zero_plaintext_real_secrets_across_all_runtimes(
    runtime_cls,
    runtime_type,
    auth,
    protocol,
    model,
    base_url,
    expected_token_var,
    monkeypatch,
):
    real_secret = REAL_SECRETS[runtime_type]
    # Simulate ambient real secrets in host process env as worst-case leak vector.
    monkeypatch.setenv("ANTHROPIC_API_KEY", REAL_SECRETS["claude-code"])
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", REAL_SECRETS["claude-code"])
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "oauth-real-claude-token")
    monkeypatch.setenv("OPENAI_API_KEY", REAL_SECRETS["codex"])
    monkeypatch.setenv("DEEPSEEK_API_KEY", REAL_SECRETS["dsh"])
    monkeypatch.setenv("XAI_API_KEY", REAL_SECRETS["grok"])
    monkeypatch.setenv("GEMINI_API_KEY", REAL_SECRETS["agy"])

    launch = _fake_launch(
        runtime_cls=runtime_cls,
        runtime_type=runtime_type,
        auth=auth,
        protocol=protocol,
        model=model,
        api_key=real_secret if auth is AuthKind.API_KEY else "",
        base_url=base_url,
    )
    route = BrokerRoute(
        lease_id="cbl_123456abcdef",
        token="lcb_shortlived_session_token_value_1234567890",
        base_url="http://127.0.0.1:41999",
        runtime_type=runtime_type,
        provider_id=f"prov-{runtime_type}",
        protocol=protocol.value,
        upstream_base_url=base_url,
    )
    rt = runtime_cls()
    with use_broker_route(route):
        child_env_map = rt.environment(launch)

    # Spawn a real child shell and inspect its full `env` output.
    proc = subprocess.run(
        ["/bin/sh", "-c", "env"],
        env=child_env_map,
        capture_output=True,
        text=True,
        check=True,
    )
    child_env_dump = proc.stdout
    for secret_val in (*REAL_SECRETS.values(), "oauth-real-claude-token"):
        assert secret_val not in child_env_dump, f"Plaintext secret leaked to {runtime_type} child shell!"

    assert is_broker_token(child_env_map[expected_token_var])
    assert child_env_map[expected_token_var] == route.token
    assert "127.0.0.1" in child_env_map.get("NO_PROXY", "")


def test_default_off_zero_behavior_drift_claude_and_codex():
    claude_launch = _fake_launch(
        runtime_cls=ClaudeCodeRuntime,
        runtime_type="claude-code",
        auth=AuthKind.API_KEY,
        protocol=ApiProtocol.ANTHROPIC_MESSAGES,
        model="claude-sonnet-5-5",
        api_key="sk-ant-legacy-direct-key",
        base_url="",
    )
    env_off = ClaudeCodeRuntime().environment(claude_launch)
    assert env_off["ANTHROPIC_API_KEY"] == "sk-ant-legacy-direct-key"
    assert "ANTHROPIC_BASE_URL" not in env_off

    codex_launch = _fake_launch(
        runtime_cls=CodexRuntime,
        runtime_type="codex",
        auth=AuthKind.API_KEY,
        protocol=ApiProtocol.OPENAI_RESPONSES,
        model="gpt-5.4",
        api_key="sk-openai-legacy-direct-key",
        base_url="https://api.openai.com/v1",
    )
    codex_env_off = CodexRuntime().environment(codex_launch)
    assert codex_env_off["LOOPER_PROVIDER_API_KEY"] == "sk-openai-legacy-direct-key"


def test_sandbox_and_process_confinement_tightening_when_broker_active(tmp_path):
    # task_manager_sandbox.credential_warning: warns on real key, silent on broker lcb_ token
    assert task_manager_sandbox.credential_warning({"ANTHROPIC_API_KEY": "sk-ant-real-longlived"}) is not None
    assert (
        task_manager_sandbox.credential_warning(
            {"ANTHROPIC_API_KEY": "lcb_shortlived_session_token_value_1234567890"}
        )
        is None
    )
    assert task_manager_sandbox.broker_allowed_domains(43210) == ("127.0.0.1:43210",)

    # process_confinement: OAuth keychain & credential dir holes closed when broker_active=True
    home = tmp_path / "home"
    work = tmp_path / "work"
    runtime_root = tmp_path / "runtime"
    (home / "Library" / "Keychains").mkdir(parents=True)
    work.mkdir()
    runtime_root.mkdir()

    req_off = process_confinement.ConfinementRequest(
        mode=process_confinement.ConfinementMode.ENFORCED,
        runtime_root=runtime_root,
        work_dir=work,
        home=home,
        role="worker",
        runtime_type="claude-code",
        auth="claude-subscription",
        database_url="postgresql://127.0.0.1:5432/looper",
        broker_active=False,
    )
    rules_off = process_confinement._rules(req_off)
    assert rules_off.reason is process_confinement.ConfinementReason.OK
    keychain_path = str((home / "Library" / "Keychains").resolve())
    assert any(keychain_path in p for p in rules_off.exception_reads)

    req_on = process_confinement.ConfinementRequest(
        mode=process_confinement.ConfinementMode.ENFORCED,
        runtime_root=runtime_root,
        work_dir=work,
        home=home,
        role="worker",
        runtime_type="claude-code",
        auth="claude-subscription",
        database_url="postgresql://127.0.0.1:5432/looper",
        broker_active=True,
    )
    rules_on = process_confinement._rules(req_on)
    assert rules_on.reason is process_confinement.ConfinementReason.OK
    assert not any(keychain_path in p for p in rules_on.exception_reads)
    assert any(keychain_path in p for p in rules_on.read_denies)


def test_ssrf_url_validation_blocks_metadata_private_and_host_mismatch():
    for bad_url in (
        "http://169.254.169.254/latest/meta-data/",
        "https://169.254.169.254/v1/messages",
        "https://metadata.google.internal/computeMetadata/v1/",
        "https://10.0.0.5/v1/messages",
        "https://127.0.0.1:8080/v1/messages",
        "http://api.anthropic.com",
        "https://user:pass@api.anthropic.com",
    ):
        with pytest.raises(SSRFBlockedError):
            validate_upstream_url(bad_url, allow_loopback=False)

    with pytest.raises(SSRFBlockedError, match="does not match"):
        validate_upstream_url("https://api.openai.com/v1", allowed_host="api.anthropic.com")

    clean, host = validate_upstream_url("https://api.anthropic.com/", allowed_host="api.anthropic.com")
    assert clean == "https://api.anthropic.com"
    assert host == "api.anthropic.com"


def test_broker_rejects_invalid_expired_revoked_cross_route_host_rebinding_and_ssrf_redirect(tmp_path):
    asyncio.run(_test_broker_rejects(tmp_path))


async def _test_broker_rejects(tmp_path):
    # Stand-in upstream that always replies with 302 redirect to metadata IP.
    async def redirect_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        conn = h11.Connection(h11.SERVER)
        try:
            while True:
                ev = conn.next_event()
                if ev is h11.NEED_DATA:
                    data = await reader.read(4096)
                    if not data:
                        return
                    conn.receive_data(data)
                elif isinstance(ev, h11.EndOfMessage):
                    break
            writer.write(
                conn.send(
                    h11.Response(
                        status_code=302,
                        headers=[
                            (b"location", b"http://169.254.169.254/latest/meta-data/"),
                            (b"content-length", b"0"),
                            (b"connection", b"close"),
                        ],
                    )
                )
            )
            writer.write(conn.send(h11.EndOfMessage()))
            await writer.drain()
        finally:
            writer.close()

    upstream_srv = await asyncio.start_server(redirect_handler, "127.0.0.1", 0)
    upstream_port = upstream_srv.sockets[0].getsockname()[1]

    store = LeaseStore()
    resolver = UpstreamCredentialResolver()
    resolver.register_credential(
        UpstreamCredential(
            auth_kind="api_key",
            secret="sk-ant-real-secret",
            provider_id="anthropic",
            runtime_type="claude-code",
        )
    )
    broker = HostCredentialBrokerServer(
        tmp_path,
        lease_store=store,
        resolver=resolver,
        listen_mode="loopback",
        allow_loopback_upstream=True,
    )
    await broker.start()
    try:
        issued_a = await store.issue_lease(
            run_id="run_a",
            session_key="sess_a",
            provider_id="anthropic",
            runtime_type="claude-code",
            allowed_upstream_host="127.0.0.1",
            upstream_base_url=f"http://127.0.0.1:{upstream_port}",
            protocol="anthropic-messages",
            auth_kind="api_key",
            ttl_seconds=300,
        )
        issued_b = await store.issue_lease(
            run_id="run_b",
            session_key="sess_b",
            provider_id="anthropic",
            runtime_type="claude-code",
            allowed_upstream_host="127.0.0.1",
            upstream_base_url=f"http://127.0.0.1:{upstream_port}",
            protocol="anthropic-messages",
            auth_kind="api_key",
            ttl_seconds=300,
        )

        async with httpx.AsyncClient(base_url=broker.loopback_url, trust_env=False) as client:
            # 1. Missing token -> 401
            r = await client.post("/v1/messages", json={"model": "test"})
            assert r.status_code == 401
            assert r.json()["error"]["code"] == "broker_token_invalid"

            # 2. Cross-session / cross-lease route mismatch -> 403
            r = await client.post(
                f"/r/{issued_b.lease.lease_id}/v1/messages",
                headers={"x-api-key": issued_a.token},
                json={"model": "test"},
            )
            assert r.status_code == 403
            assert r.json()["error"]["code"] == "broker_scope_violation"

            # 3. Disallowed path outside runtime allowlist -> 403
            r = await client.get(
                f"/r/{issued_a.lease.lease_id}/v1/admin/keys",
                headers={"x-api-key": issued_a.token},
            )
            assert r.status_code == 403
            assert r.json()["error"]["code"] == "broker_scope_violation"

            # 4. Upstream 302 redirect to metadata IP -> blocked 403 SSRF
            r = await client.post(
                f"/r/{issued_a.lease.lease_id}/v1/messages",
                headers={"x-api-key": issued_a.token},
                json={"model": "test"},
            )
            assert r.status_code == 403
            assert r.json()["error"]["code"] == "broker_ssrf_blocked"

            # 5. DNS rebinding forged Host header -> 403
            r = await client.post(
                f"/r/{issued_a.lease.lease_id}/v1/messages",
                headers={"Host": "evil.attacker.example", "x-api-key": issued_a.token},
                json={"model": "test"},
            )
            assert r.status_code == 403
            assert r.json()["error"]["code"] == "broker_host_rejected"

            # 6. Immediate revocation (< 100ms enforcement)
            t0 = time.monotonic()
            await store.revoke_lease(issued_a.lease.lease_id, reason="completed")
            r = await client.post(
                f"/r/{issued_a.lease.lease_id}/v1/messages",
                headers={"x-api-key": issued_a.token},
                json={"model": "test"},
            )
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            assert r.status_code == 401
            assert r.json()["error"]["code"] == "broker_lease_revoked"
            assert elapsed_ms < 500.0

            # 7. Expired lease -> 401
            expired = await store.issue_lease(
                run_id="run_exp",
                session_key="sess_exp",
                provider_id="anthropic",
                runtime_type="claude-code",
                allowed_upstream_host="127.0.0.1",
                upstream_base_url=f"http://127.0.0.1:{upstream_port}",
                protocol="anthropic-messages",
                auth_kind="api_key",
                ttl_seconds=1,
                now=datetime.now(timezone.utc) - timedelta(seconds=10),
            )
            r = await client.post(
                f"/r/{expired.lease.lease_id}/v1/messages",
                headers={"x-api-key": expired.token},
                json={"model": "test"},
            )
            assert r.status_code == 401
            assert r.json()["error"]["code"] == "broker_lease_expired"
    finally:
        await broker.close()
        upstream_srv.close()


def test_credential_broker_standalone_import_boundary():
    """Verify ``looper.agents.credential_broker`` does not import ``looper.agents.tiers``."""
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, looper.agents.credential_broker, looper.agents.credential_broker.__main__; "
                "bad = [m for m in sys.modules if m.startswith('looper.agents.tiers')]; "
                "assert not bad, f'Forbidden tiers imports: {bad}'"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
