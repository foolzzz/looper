"""Process-isolated multi-account credential staging, CAS write-back invariants,
durable session_pin > profile_binding > quota_pool precedence, zero-kill resident
session hot-switch, and provider_pool v1 API + mobile read-only denial tests.
"""

from __future__ import annotations

import asyncio
import base64
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import account_pool, agent_settings, api_v1, mobile_auth, pool_quota, session_routing
from looper.agents.agent_settings import AgentSettings, AgentType, Launch
from looper.agents.profile_registry import builtin_resolved_profile
from looper.agents.runtimes import (
    ApiProtocol,
    AuthKind,
    Capability,
    Launcher,
    agy,
    claude_code,
    codex,
    codex_login,
    grok,
    grok_acp,
    grok_login,
    instructions as rt_instructions,
)
from looper.agents.tiers.manager import ManagerAgent
from looper.agents.tiers.manager_session import MAIN_SESSION, ManagerSession
from looper.agents.v1_domains import provider_pool as pool_domain


def _jwt(payload: dict) -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "RS256"}).encode()).decode().rstrip("=")
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"{header}.{body}.sig"


def _agy_token(
    *,
    access: str,
    refresh: str,
    sub: str,
    email: str,
    expiry: str,
    unified: bool = True,
) -> str:
    return json.dumps({
        "auth_method": "consumer",
        "unified": unified,
        "id_token": _jwt({"iss": "https://accounts.google.com", "sub": sub, "email": email}),
        "token": {"access_token": access, "refresh_token": refresh, "expiry": expiry},
    })


def _claude_token(
    *,
    access: str,
    refresh: str,
    expires_at_ms: int,
    email: str = "",
) -> str:
    oauth: dict[str, object] = {
        "accessToken": access,
        "refreshToken": refresh,
        "expiresAt": expires_at_ms,
    }
    if email:
        oauth["email"] = email
    return json.dumps({"claudeAiOauth": oauth})


def _codex_token(
    *,
    access: str,
    refresh: str,
    account_id: str,
    email: str,
    sub: str,
    exp: int,
    last_refresh: str,
) -> str:
    return json.dumps({
        "last_refresh": last_refresh,
        "tokens": {
            "access_token": access,
            "refresh_token": refresh,
            "account_id": account_id,
            "id_token": _jwt({"sub": sub, "email": email, "exp": exp}),
        },
    })


def _seed_vault(runtime_root: Path, runtime: str, acct_id: str, filename: str, payload: str) -> Path:
    acct_dir = account_pool.resolve_account_dir(runtime_root, f"{runtime}/{acct_id}")
    account_pool._atomic_write_private(acct_dir / filename, payload.encode("utf-8"))
    return acct_dir


def _prompt_file(runtime_root: Path) -> Path:
    prompt = runtime_root / ".local" / "prompts" / "test-prompt.md"
    prompt.parent.mkdir(parents=True, exist_ok=True)
    prompt.write_text("System instructions\n", encoding="utf-8")
    return prompt


# --- 1. Concurrent A & B staging directory isolation across all 4 runtimes ---


def test_concurrent_staging_isolation_and_cas_writeback_claude_code(tmp_path: Path, monkeypatch):
    account_pool.reset_locks()
    monkeypatch.setattr(rt_instructions, "_runtime_root", tmp_path)
    monkeypatch.setattr(pool_quota, "schedule_poll_account", lambda *a, **k: None)

    host_claude_dir = tmp_path / "host-home" / ".claude"
    host_claude_dir.mkdir(parents=True, mode=0o700)
    host_cred_path = host_claude_dir / account_pool.CLAUDE_CREDENTIALS_FILE
    host_cred_raw = _claude_token(access="host-access", refresh="host-refresh", expires_at_ms=1_800_000_000_000)
    host_cred_path.write_text(host_cred_raw, encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path / "host-home"))

    acct_a = "acct_aaaaaaaaaaaa"
    acct_b = "acct_bbbbbbbbbbbb"
    raw_a = _claude_token(access="oat-a-1", refresh="rt-a", expires_at_ms=1_700_000_000_000, email="a@example.com")
    raw_b = _claude_token(access="oat-b-1", refresh="rt-b", expires_at_ms=1_700_000_000_000, email="b@example.com")
    vault_a = _seed_vault(tmp_path, "claude-code", acct_a, account_pool.CLAUDE_CREDENTIALS_FILE, raw_a)
    vault_b = _seed_vault(tmp_path, "claude-code", acct_b, account_pool.CLAUDE_CREDENTIALS_FILE, raw_b)

    sel_a = account_pool.PoolAccountSelection(
        account_id=acct_a,
        provider_id="prov-claude",
        runtime_type="claude-code",
        label="Claude A",
        auth_slot="default",
        storage_relpath=f"claude-code/{acct_a}",
    )
    sel_b = account_pool.PoolAccountSelection(
        account_id=acct_b,
        provider_id="prov-claude",
        runtime_type="claude-code",
        label="Claude B",
        auth_slot="default",
        storage_relpath=f"claude-code/{acct_b}",
    )
    provider = SimpleNamespace(
        id="prov-claude",
        name="claude-subscription",
        auth=AuthKind.OAUTH,
        oauth_runtime_type="claude-code",
        protocols=frozenset({ApiProtocol.ANTHROPIC_MESSAGES}),
        catalog=(SimpleNamespace(name="claude-sonnet-4", background_model=None),),
        env=(),
        base_url="",
        api_key="",
    )
    rt = claude_code.ClaudeCodeRuntime()
    launch_a = SimpleNamespace(
        profile=SimpleNamespace(provider=provider, runtime=SimpleNamespace(launcher=Launcher.NATIVE)),
        runtime=rt,
        model="claude-sonnet-4",
        effort="",
        env=(),
        agent_teams=False,
        llmrec=None,
        pool_account=sel_a,
    )
    launch_b = SimpleNamespace(
        profile=SimpleNamespace(provider=provider, runtime=SimpleNamespace(launcher=Launcher.NATIVE)),
        runtime=rt,
        model="claude-sonnet-4",
        effort="",
        env=(),
        agent_teams=False,
        llmrec=None,
        pool_account=sel_b,
    )

    env_a = rt.environment(launch_a)
    env_b = rt.environment(launch_b)
    stage_a = Path(env_a["CLAUDE_CONFIG_DIR"])
    stage_b = Path(env_b["CLAUDE_CONFIG_DIR"])

    # Strictly disjoint staging dirs, neither vault nor host ~/.claude.
    assert stage_a != stage_b
    assert stage_a != vault_a and stage_b != vault_b
    assert stage_a != host_claude_dir and stage_b != host_claude_dir
    assert (stage_a.stat().st_mode & 0o777) == 0o700
    assert (stage_b.stat().st_mode & 0o777) == 0o700
    cred_a = stage_a / account_pool.CLAUDE_CREDENTIALS_FILE
    cred_b = stage_b / account_pool.CLAUDE_CREDENTIALS_FILE
    assert cred_a.is_file() and not cred_a.is_symlink() and (cred_a.stat().st_mode & 0o777) == 0o600
    assert cred_b.is_file() and not cred_b.is_symlink() and (cred_b.stat().st_mode & 0o777) == 0o600

    # Process A refreshes its token; after_run CAS-writes back ONLY to vault A.
    refreshed_a = _claude_token(access="oat-a-2", refresh="rt-a", expires_at_ms=1_700_005_000_000, email="a@example.com")
    cred_a.write_text(refreshed_a, encoding="utf-8")
    asyncio.run(rt.after_run(launch_a, ["claude"]))
    assert "oat-a-2" in (vault_a / account_pool.CLAUDE_CREDENTIALS_FILE).read_text(encoding="utf-8")
    assert "oat-b-1" in (vault_b / account_pool.CLAUDE_CREDENTIALS_FILE).read_text(encoding="utf-8")
    assert host_cred_path.read_text(encoding="utf-8") == host_cred_raw

    # Stale older refresh from an older process on Account A MUST be rejected by CAS guard!
    stale_a = _claude_token(access="oat-a-old", refresh="rt-a", expires_at_ms=1_699_000_000_000, email="a@example.com")
    cred_a.write_text(stale_a, encoding="utf-8")
    assert asyncio.run(
        account_pool.sync_refreshed_claude_token(
            stage_a, acct_a, storage_relpath=f"claude-code/{acct_a}", runtime_root=tmp_path
        )
    ) is False
    assert "oat-a-2" in (vault_a / account_pool.CLAUDE_CREDENTIALS_FILE).read_text(encoding="utf-8")

    # Foreign email payload in Account A's staging dir MUST be rejected!
    foreign_a = _claude_token(access="oat-foreign", refresh="rt-b", expires_at_ms=1_800_000_000_000, email="b@example.com")
    cred_a.write_text(foreign_a, encoding="utf-8")
    assert asyncio.run(
        account_pool.sync_refreshed_claude_token(
            stage_a, acct_a, storage_relpath=f"claude-code/{acct_a}", runtime_root=tmp_path
        )
    ) is False
    assert "oat-a-2" in (vault_a / account_pool.CLAUDE_CREDENTIALS_FILE).read_text(encoding="utf-8")


@pytest.mark.parametrize("runtime_name", ["codex", "grok"])
def test_concurrent_staging_isolation_and_cas_writeback_codex_and_grok(
    runtime_name: str, tmp_path: Path, monkeypatch
):
    account_pool.reset_locks()
    monkeypatch.setattr(rt_instructions, "_runtime_root", tmp_path)
    monkeypatch.setattr(pool_quota, "schedule_poll_account", lambda *a, **k: None)

    host_dir = tmp_path / f"host-{runtime_name}"
    host_dir.mkdir(parents=True, mode=0o700)
    host_auth = host_dir / "auth.json"
    host_raw = _codex_token(
        access="host-tok",
        refresh="host-rt",
        account_id="host-acct",
        email="host@example.com",
        sub="host-sub",
        exp=1_800_000_000,
        last_refresh="2026-12-15T00:00:00Z",
    )
    host_auth.write_text(host_raw, encoding="utf-8")
    env_var = "CODEX_HOME" if runtime_name == "codex" else "GROK_HOME"
    monkeypatch.setenv(env_var, str(host_dir))

    acct_a = "acct_111111111111"
    acct_b = "acct_222222222222"
    raw_a = _codex_token(
        access="tok-a-1",
        refresh="rt-a",
        account_id="org-a",
        email="a@example.com",
        sub="sub-a",
        exp=1_750_000_000,
        last_refresh="2026-12-15T10:00:00Z",
    )
    raw_b = _codex_token(
        access="tok-b-1",
        refresh="rt-b",
        account_id="org-b",
        email="b@example.com",
        sub="sub-b",
        exp=1_750_000_000,
        last_refresh="2026-12-15T10:00:00Z",
    )
    vault_a = _seed_vault(tmp_path, runtime_name, acct_a, "auth.json", raw_a)
    vault_b = _seed_vault(tmp_path, runtime_name, acct_b, "auth.json", raw_b)

    prompt = _prompt_file(tmp_path)
    sel_a = account_pool.PoolAccountSelection(
        account_id=acct_a,
        provider_id=f"prov-{runtime_name}",
        runtime_type=runtime_name,
        label=f"{runtime_name} A",
        auth_slot="default",
        storage_relpath=f"{runtime_name}/{acct_a}",
    )
    sel_b = account_pool.PoolAccountSelection(
        account_id=acct_b,
        provider_id=f"prov-{runtime_name}",
        runtime_type=runtime_name,
        label=f"{runtime_name} B",
        auth_slot="default",
        storage_relpath=f"{runtime_name}/{acct_b}",
    )

    rt = codex.CodexRuntime() if runtime_name == "codex" else grok.GrokRuntime()
    model_name = "test-codex-model" if runtime_name == "codex" else "test-grok-model"
    provider = SimpleNamespace(
        id=f"prov-{runtime_name}",
        name=f"{runtime_name}-login",
        auth=AuthKind.OAUTH,
        oauth_runtime_type=runtime_name,
        protocols=frozenset({ApiProtocol.OPENAI_RESPONSES}),
        catalog=(SimpleNamespace(name=model_name, background_model=None),),
        env=(),
        base_url="",
        api_key="",
    )

    def _mk_launch(sel):
        return SimpleNamespace(
            profile=SimpleNamespace(
                provider=provider,
                runtime=SimpleNamespace(launcher=Launcher.NATIVE, type=runtime_name),
                web_search=True,
                custom_prompt="",
            ),
            runtime=rt,
            role=AgentType.WORKER,
            access_level=agent_settings.Access.FULL,
            system_prompt_mode=agent_settings.SystemPromptMode.APPEND,
            model=model_name,
            effort="",
            env=(),
            library=agent_settings.EMPTY_LIBRARY,
            knowledge=agent_settings.EMPTY_KNOWLEDGE,
            read_only=False,
            no_web=False,
            explore=False,
            pool_account=sel,
        )

    launch_a = _mk_launch(sel_a)
    launch_b = _mk_launch(sel_b)
    cmd_a = rt.run_command(runtime_name, cwd=tmp_path, prompt_file=prompt, launch=launch_a)
    cmd_b = rt.run_command(runtime_name, cwd=tmp_path, prompt_file=prompt, launch=launch_b)

    home_a = Path(cmd_a[1].partition("=")[2])
    home_b = Path(cmd_b[1].partition("=")[2])
    assert home_a != home_b
    assert home_a != vault_a and home_b != vault_b
    assert home_a != host_dir and home_b != host_dir
    assert (home_a / "auth.json").is_file() and not (home_a / "auth.json").is_symlink()
    assert (home_b / "auth.json").is_file() and not (home_b / "auth.json").is_symlink()
    assert ((home_a / "auth.json").stat().st_mode & 0o777) == 0o600
    assert ((home_b / "auth.json").stat().st_mode & 0o777) == 0o600

    # Host linked_login inspector MUST NOT falsely flag pooled homes as forked host logins!
    if runtime_name == "codex":
        assert codex_login.inspect_homes(tmp_path / ".local" / "codex", host_auth) == []
    else:
        assert grok_login.inspect_homes(tmp_path / ".local" / "grok", host_auth) == []

    # Resident session directories are also isolated per account!
    if runtime_name == "codex":
        res_a = codex.ResidentCodex(label="manager")
        res_a._base = cmd_a[:-2]
        res_b = codex.ResidentCodex(label="manager")
        res_b._base = cmd_b[:-2]
        argv_a = res_a._turn_argv()
        argv_b = res_b._turn_argv()
        res_home_a = Path(argv_a[1].partition("=")[2])
        res_home_b = Path(argv_b[1].partition("=")[2])
    else:
        res_a = grok_acp.AcpGrok(label="manager")
        res_a._base = cmd_a
        res_b = grok_acp.AcpGrok(label="manager")
        res_b._base = cmd_b
        res_home_a = res_a._home()
        res_home_b = res_b._home()
    assert res_home_a != res_home_b
    assert acct_a in str(res_home_a) and acct_b in str(res_home_b)

    # Refresh token in Account A staging home -> CAS writes back ONLY to vault A, never B or host!
    refreshed_a = _codex_token(
        access="tok-a-2",
        refresh="rt-a",
        account_id="org-a",
        email="a@example.com",
        sub="sub-a",
        exp=1_760_000_000,
        last_refresh="2026-12-15T12:00:00Z",
    )
    (home_a / "auth.json").write_text(refreshed_a, encoding="utf-8")
    asyncio.run(rt.after_run(launch_a, cmd_a))
    assert "tok-a-2" in (vault_a / "auth.json").read_text(encoding="utf-8")
    assert "tok-b-1" in (vault_b / "auth.json").read_text(encoding="utf-8")
    assert host_auth.read_text(encoding="utf-8") == host_raw

    # Older refresh or foreign account MUST be rejected!
    stale_a = _codex_token(
        access="tok-a-old",
        refresh="rt-a",
        account_id="org-a",
        email="a@example.com",
        sub="sub-a",
        exp=1_740_000_000,
        last_refresh="2026-12-15T08:00:00Z",
    )
    (home_a / "auth.json").write_text(stale_a, encoding="utf-8")
    assert asyncio.run(
        account_pool.sync_refreshed_codex_family_token(
            home_a, acct_a, runtime_type=runtime_name, storage_relpath=f"{runtime_name}/{acct_a}", runtime_root=tmp_path
        )
    ) is False
    foreign_a = _codex_token(
        access="tok-foreign",
        refresh="rt-b",
        account_id="org-b",
        email="b@example.com",
        sub="sub-b",
        exp=1_850_000_000,
        last_refresh="2026-12-16T00:00:00Z",
    )
    (home_a / "auth.json").write_text(foreign_a, encoding="utf-8")
    assert asyncio.run(
        account_pool.sync_refreshed_codex_family_token(
            home_a, acct_a, runtime_type=runtime_name, storage_relpath=f"{runtime_name}/{acct_a}", runtime_root=tmp_path
        )
    ) is False
    assert "tok-a-2" in (vault_a / "auth.json").read_text(encoding="utf-8")


def test_agy_resident_owner_gemini_dir_isolates_per_account_and_cas_writes_back(tmp_path: Path):
    account_pool.reset_locks()
    acct_a = "acct_aaaa00001111"
    acct_b = "acct_bbbb00002222"
    raw_a = _agy_token(
        access="ya29.a-1",
        refresh="1//rt-a",
        sub="sub-a",
        email="a@example.com",
        expiry="2026-12-15T10:00:00Z",
    )
    raw_b = _agy_token(
        access="ya29.b-1",
        refresh="1//rt-b",
        sub="sub-b",
        email="b@example.com",
        expiry="2026-12-15T10:00:00Z",
    )
    vault_a = _seed_vault(tmp_path, "agy", acct_a, account_pool.AGY_UNIFIED_TOKEN_FILE, raw_a)
    vault_b = _seed_vault(tmp_path, "agy", acct_b, account_pool.AGY_UNIFIED_TOKEN_FILE, raw_b)
    local = tmp_path / ".local"

    dir_a = agy.owner_gemini_dir(local, "manager", pool_relpath=f"agy/{acct_a}", pool_slot="unified")
    dir_b = agy.owner_gemini_dir(local, "manager", pool_relpath=f"agy/{acct_b}", pool_slot="unified")
    assert dir_a != dir_b
    assert acct_a in str(dir_a) and acct_b in str(dir_b)
    tok_a = dir_a / "antigravity-cli" / account_pool.AGY_UNIFIED_TOKEN_FILE
    tok_b = dir_b / "antigravity-cli" / account_pool.AGY_UNIFIED_TOKEN_FILE
    assert tok_a.is_file() and not tok_a.is_symlink()
    assert tok_b.is_file() and not tok_b.is_symlink()

    # Refresh Account A in its isolated dir and verify CAS sync updates only vault A.
    refreshed_a = _agy_token(
        access="ya29.a-2",
        refresh="1//rt-a",
        sub="sub-a",
        email="a@example.com",
        expiry="2026-12-15T14:00:00Z",
    )
    tok_a.write_text(refreshed_a, encoding="utf-8")
    assert account_pool.sync_refreshed_agy_token_sync(
        dir_a, auth_slot="unified", storage_relpath=f"agy/{acct_a}", runtime_root=tmp_path
    ) is True
    assert "ya29.a-2" in (vault_a / account_pool.AGY_UNIFIED_TOKEN_FILE).read_text(encoding="utf-8")
    assert "ya29.b-1" in (vault_b / account_pool.AGY_UNIFIED_TOKEN_FILE).read_text(encoding="utf-8")


# --- 2. Durable bindings & session_pin > profile_binding > pool precedence ---


def test_durable_bindings_survive_restart_and_enforce_precedence(monkeypatch):
    account_pool.reset_locks()
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    fake_settings: dict[str, str] = {}

    async def fake_get_settings(keys, *, pool=None):
        return {k: fake_settings[k] for k in keys if k in fake_settings}

    async def fake_put_settings(values, *, pool=None):
        for k, v in values.items():
            if v is None:
                fake_settings.pop(k, None)
            else:
                fake_settings[k] = v

    accounts = [
        {
            "account_id": "acct_aaaaaaaaaaaa",
            "provider_id": "prov-agy-login",
            "runtime_type": "agy",
            "label": "Account A",
            "auth_slot": "unified",
            "storage_relpath": "agy/acct_aaaaaaaaaaaa",
            "status": "active",
            "priority": 10,
        },
        {
            "account_id": "acct_bbbbbbbbbbbb",
            "provider_id": "prov-agy-login",
            "runtime_type": "agy",
            "label": "Account B",
            "auth_slot": "unified",
            "storage_relpath": "agy/acct_bbbbbbbbbbbb",
            "status": "active",
            "priority": 20,
        },
        {
            "account_id": "acct_cccccccccccc",
            "provider_id": "prov-agy-login",
            "runtime_type": "agy",
            "label": "Account C",
            "auth_slot": "unified",
            "storage_relpath": "agy/acct_cccccccccccc",
            "status": "active",
            "priority": 30,
        },
    ]
    cooldowns: list[dict] = []

    monkeypatch.setattr(account_pool.db_system_settings, "get_settings", fake_get_settings)
    monkeypatch.setattr(account_pool.db_system_settings, "put_settings", fake_put_settings)
    monkeypatch.setattr(account_pool.db_pool, "list_accounts", AsyncMock(side_effect=lambda pid=None: list(accounts)))
    monkeypatch.setattr(
        account_pool.db_pool,
        "get_account",
        AsyncMock(side_effect=lambda aid: next((a for a in accounts if a["account_id"] == aid), None)),
    )
    monkeypatch.setattr(account_pool.db_pool, "list_cooldowns", AsyncMock(side_effect=lambda **k: list(cooldowns)))
    monkeypatch.setattr(account_pool.db_pool, "list_windows", AsyncMock(return_value=[]))
    monkeypatch.setattr(account_pool.db_pool, "touch_account_used", AsyncMock())

    async def scenario():
        # Persist profile binding (Account B) and session pin (Account C) via API domain ops.
        bind_op = api_v1.find("POST", "/api/v1/provider_pool/bind_profile_account")
        bindings_op = api_v1.find("POST", "/api/v1/provider_pool/profile_bindings")
        pin_op = api_v1.find("POST", "/api/v1/provider_pool/pin_session_account")
        get_pin_op = api_v1.find("POST", "/api/v1/provider_pool/get_session_account")
        assert bind_op and bindings_op and pin_op and get_pin_op

        server = SimpleNamespace()
        await pool_domain.run(
            server, bind_op, {"profile_id": "prof-1", "account_id": "acct_bbbbbbbbbbbb"}, None, {}
        )
        await pool_domain.run(
            server, pin_op, {"session_key": "manager:sess-1", "account_id": "acct_cccccccccccc"}, None, {}
        )
        assert account_pool.PROFILE_BINDINGS_SETTING_KEY in fake_settings
        assert account_pool.SESSION_PINS_SETTING_KEY in fake_settings

        # Simulate full `looper serve` restart by wiping in-memory caches!
        account_pool.reset_locks()
        assert account_pool.get_profile_bindings() == {}
        assert account_pool.get_pinned_account("manager:sess-1") is None

        # Reading via API hydrates from system_settings automatically!
        loaded_bindings = await pool_domain.run(server, bindings_op, {}, None, {})
        assert loaded_bindings == {"bindings": {"prof-1": "acct_bbbbbbbbbbbb"}}
        loaded_pin = await pool_domain.run(server, get_pin_op, {"session_key": "manager:sess-1"}, None, {})
        assert loaded_pin == {"session_key": "manager:sess-1", "account_id": "acct_cccccccccccc"}

        # Precedence 1: session_pin (C) beats profile_binding (B) and pool priority (A)
        pick1 = await account_pool.select_account_for_launch(
            "prov-agy-login", "agy", session_key="manager:sess-1", profile_id="prof-1", now=now, touch=False
        )
        assert pick1 is not None
        assert pick1.account_id == "acct_cccccccccccc"
        assert pick1.selection_source == "session_pin"
        assert pick1.fallback_note is None

        # Precedence 2: when session_pin (C) enters cooldown, falls back to profile_binding (B) with clear note!
        cooldowns.append({
            "account_id": "acct_cccccccccccc",
            "quota_group": "all",
            "cooldown_until": now + timedelta(minutes=15),
        })
        pick2 = await account_pool.select_account_for_launch(
            "prov-agy-login", "agy", session_key="manager:sess-1", profile_id="prof-1", now=now, touch=False
        )
        assert pick2 is not None
        assert pick2.account_id == "acct_bbbbbbbbbbbb"
        assert pick2.selection_source == "profile_binding"
        assert pick2.fallback_note and "cooling_down" in pick2.fallback_note

        # Precedence 3: different session (no pin) with prof-1 picks profile_binding (B)
        pick3 = await account_pool.select_account_for_launch(
            "prov-agy-login", "agy", session_key="manager:sess-other", profile_id="prof-1", now=now, touch=False
        )
        assert pick3 is not None
        assert pick3.account_id == "acct_bbbbbbbbbbbb"
        assert pick3.selection_source == "profile_binding"

        # Precedence 4: when profile_binding (B) is paused, falls back to automatic pool priority (A)
        accounts[1]["status"] = "paused"
        pick4 = await account_pool.select_account_for_launch(
            "prov-agy-login", "agy", session_key="manager:sess-other", profile_id="prof-1", now=now, touch=False
        )
        assert pick4 is not None
        assert pick4.account_id == "acct_aaaaaaaaaaaa"
        assert pick4.selection_source == "pool"
        assert pick4.fallback_note and "paused" in pick4.fallback_note

    asyncio.run(scenario())


# --- 3. Zero-Kill Resident Session Hot-Switch & Launch.binding_sha256 ---


def test_launch_binding_sha256_changes_on_pool_account_switch():
    resolved = builtin_resolved_profile()
    provider_id = resolved.provider.id
    sel_a = account_pool.PoolAccountSelection(
        account_id="acct_aaaaaaaaaaaa",
        provider_id=provider_id,
        runtime_type="claude-code",
        label="A",
        auth_slot="default",
        storage_relpath="claude-code/acct_aaaaaaaaaaaa",
    )
    sel_b = account_pool.PoolAccountSelection(
        account_id="acct_bbbbbbbbbbbb",
        provider_id=provider_id,
        runtime_type="claude-code",
        label="B",
        auth_slot="default",
        storage_relpath="claude-code/acct_bbbbbbbbbbbb",
    )

    launch_none = Launch(settings=AgentSettings(profile=resolved, pool_account=None), role=AgentType.MANAGER, use_id="manager")
    launch_a = Launch(settings=AgentSettings(profile=resolved, pool_account=sel_a), role=AgentType.MANAGER, use_id="manager")
    launch_b = Launch(settings=AgentSettings(profile=resolved, pool_account=sel_b), role=AgentType.MANAGER, use_id="manager")

    assert launch_a.binding_sha256 != launch_b.binding_sha256
    assert launch_a.binding_sha256 != launch_none.binding_sha256


def test_zero_kill_targeted_session_hot_switch_idle_busy_and_sibling(monkeypatch):
    account_pool.reset_locks()

    class FakeResident:
        def __init__(self, *, started: bool = True) -> None:
            self.started = started
            self.stop_calls = 0

        async def stop(self, *, kill: bool = False) -> None:
            self.stop_calls += 1
            self.started = False

    def _make_session(key: str, *, started: bool = True) -> ManagerSession:
        route = (
            session_routing.SessionKey(session_routing.SessionKind.MAIN, "", "")
            if key == MAIN_SESSION
            else session_routing.SessionKey(session_routing.SessionKind.OPERATOR, "web", key)
        )
        return ManagerSession(
            key=route.text,
            route=route,
            claude=FakeResident(started=started),
            claude_runtime=SimpleNamespace(type="claude-code"),
            last_activity=0.0,
        )

    idle_thread = "op-" + "1" * 32
    busy_thread = "op-" + "2" * 32
    sibling_thread = "op-" + "3" * 32
    idle_session = _make_session(idle_thread, started=True)
    busy_session = _make_session(busy_thread, started=True)
    sibling_session = _make_session(sibling_thread, started=True)

    agent = object.__new__(ManagerAgent)
    agent._definition = SimpleNamespace(id="manager")
    agent._sessions = {
        idle_session.key: idle_session,
        busy_session.key: busy_session,
        sibling_session.key: sibling_session,
    }
    agent._pool_account_override = None

    monkeypatch.setattr(
        account_pool.db_pool,
        "get_account",
        AsyncMock(return_value={"account_id": "acct_bbbbbbbbbbbb", "provider_id": "prov-agy-login"}),
    )

    class FakeFleet:
        async def rotate_session_account(self, session_key: str):
            return [await agent.rotate_session_account(session_key)]

    server = SimpleNamespace(_managers=FakeFleet())
    pin_op = api_v1.find("POST", "/api/v1/provider_pool/pin_session_account")
    assert pin_op is not None

    async def scenario():
        # 1. Idle target session is recycled cleanly; sibling session is UNTOUCHED!
        res = await pool_domain.run(
            server, pin_op, {"session_key": f"manager:{idle_thread}", "account_id": "acct_bbbbbbbbbbbb"}, None, {}
        )
        assert res == {"session_key": f"manager:{idle_thread}", "account_id": "acct_bbbbbbbbbbbb"}
        assert idle_session.claude.stop_calls == 1
        assert idle_session.account_rotation_pending is False
        assert sibling_session.claude.stop_calls == 0
        assert busy_session.claude.stop_calls == 0

        # 2. Busy target session is NEVER killed while turn_lock is held; marked pending instead!
        async with busy_session.turn_lock:
            outcome = await agent.rotate_session_account(f"manager:{busy_thread}")
            assert outcome["action"] == "deferred_to_next_turn"
            assert busy_session.claude.stop_calls == 0
            assert busy_session.account_rotation_pending is True
            assert sibling_session.claude.stop_calls == 0

    asyncio.run(scenario())


# --- 4. Mobile read-only denial for new operations ---


def test_bind_profile_account_denied_for_read_only_mobile_and_bindings_allowed():
    bind_op = api_v1.find("POST", "/api/v1/provider_pool/bind_profile_account")
    bindings_op = api_v1.find("POST", "/api/v1/provider_pool/profile_bindings")
    assert bind_op is not None and bindings_op is not None
    assert bind_op.operator_only is True and bindings_op.operator_only is True
    assert mobile_auth.is_read_only_allowed(bind_op) is False
    assert mobile_auth.is_read_only_allowed(bindings_op) is True
