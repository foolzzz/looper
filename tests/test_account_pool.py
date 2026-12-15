"""Unit and integration tests for Phase E1 Provider Multi-Account Login Pool,
Agy 1.5.30+ quota parsing, per-runtime credential isolation, CAS refresh
write-back, quota-group cooldowns, and thundering-herd-safe auto-failover.
"""

from __future__ import annotations

import asyncio
import base64
import json
import stat
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import account_pool, pool_quota
from looper.agents.failures import Failure, FailureCause
from looper.agents.runtimes import agy, agy_usage, claude_code


def _jwt(payload: dict) -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "RS256"}).encode()).decode().rstrip("=")
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"{header}.{body}.sig"


def _agy_token(
    *,
    access: str = "ya29.access-1",
    refresh: str = "1//refresh-1",
    sub: str = "sub-1",
    email: str = "acct1@example.com",
    unified: bool = True,
    expiry: str = "2026-12-15T12:00:00Z",
) -> str:
    return json.dumps({
        "auth_method": "consumer",
        "unified": unified,
        "id_token": _jwt({"iss": "https://accounts.google.com", "sub": sub, "email": email, "email_verified": True}),
        "token": {
            "access_token": access,
            "refresh_token": refresh,
            "expiry": expiry,
        },
    })


def test_decode_keyring_prefixes_and_parse_agy_slots():
    raw = _agy_token(unified=True, email="alpha@example.com")
    b64 = "go-keyring-base64:" + base64.b64encode(raw.encode("utf-8")).decode("ascii")
    hex_val = "go-keyring-encoded:" + raw.encode("utf-8").hex()

    p1 = account_pool.parse_agy_credential(b64)
    p2 = account_pool.parse_agy_credential(hex_val)
    assert p1.auth_slot == "unified"
    assert p1.email_hint == "alpha@example.com"
    assert p1.subject_hash == p2.subject_hash
    assert p1.refresh_token == "1//refresh-1"

    legacy_raw = json.dumps({"access_token": "ya29.legacy", "refresh_token": "1//legacy-r"})
    p_legacy = account_pool.parse_agy_credential(legacy_raw)
    assert p_legacy.auth_slot == "legacy"
    assert p_legacy.access_token == "ya29.legacy"


def test_resolve_account_dir_rejects_traversal_and_invalid_segments(tmp_path: Path):
    good = account_pool.resolve_account_dir(tmp_path, "agy/acct_0123456789ab")
    assert good == tmp_path / ".local" / "accounts" / "agy" / "acct_0123456789ab"

    for bad in (
        "../escape",
        "/etc/passwd",
        "agy/../../etc",
        "unknown/acct_0123456789ab",
        "agy/not-valid-id",
        "agy/acct_0123456789ab/extra",
    ):
        with pytest.raises(account_pool.AccountPoolError):
            account_pool.resolve_account_dir(tmp_path, bad)


def test_stage_agy_gemini_dir_copies_atomically_and_cas_writes_back_refresh(tmp_path: Path):
    account_id = "acct_0123456789ab"
    relpath = f"agy/{account_id}"
    account_dir = account_pool.resolve_account_dir(tmp_path, relpath)
    account_dir.mkdir(parents=True, mode=0o700)

    initial = _agy_token(access="ya29.old", expiry="2026-12-15T10:00:00Z", unified=True)
    account_pool._atomic_write_private(account_dir / account_pool.AGY_UNIFIED_TOKEN_FILE, initial.encode("utf-8"))
    account_pool._atomic_write_private(account_dir / account_pool.AGY_INSTALLATION_ID_FILE, b"inst-123\n")

    gemini_dir = tmp_path / "run-gemini"
    cli_dir = gemini_dir / "antigravity-cli"
    cli_dir.mkdir(parents=True, mode=0o700)
    # Plant a stale legacy symlink to verify staging strips it and never follows symlinks.
    stale_target = tmp_path / "stale-host-token"
    stale_target.write_text("host-secret", encoding="utf-8")
    (cli_dir / account_pool.AGY_LEGACY_TOKEN_FILE).symlink_to(stale_target)

    account_pool.stage_agy_gemini_dir(gemini_dir, account_dir, "unified")

    staged_token = cli_dir / account_pool.AGY_UNIFIED_TOKEN_FILE
    assert staged_token.is_file() and not staged_token.is_symlink()
    assert (staged_token.stat().st_mode & 0o777) == 0o600
    assert (cli_dir / account_pool.AGY_UNIFIED_SESSION_FILE).is_file()
    assert not (cli_dir / account_pool.AGY_LEGACY_TOKEN_FILE).exists()
    assert (cli_dir / account_pool.AGY_INSTALLATION_ID_FILE).read_text(encoding="utf-8") == "inst-123\n"

    # Simulate agy refreshing the access token with the same refresh token and later expiry.
    refreshed = _agy_token(access="ya29.new", expiry="2026-12-15T14:00:00Z", unified=True)
    staged_token.write_text(refreshed, encoding="utf-8")
    assert asyncio.run(
        account_pool.sync_refreshed_agy_token(
            gemini_dir, account_id, auth_slot="unified", storage_relpath=relpath, runtime_root=tmp_path
        )
    ) is True
    assert "ya29.new" in (account_dir / account_pool.AGY_UNIFIED_TOKEN_FILE).read_text(encoding="utf-8")

    # Different refresh token / subject MUST be rejected by CAS guard!
    foreign = _agy_token(access="ya29.foreign", refresh="1//other", sub="sub-other", expiry="2026-12-16T00:00:00Z")
    staged_token.write_text(foreign, encoding="utf-8")
    assert asyncio.run(
        account_pool.sync_refreshed_agy_token(
            gemini_dir, account_id, auth_slot="unified", storage_relpath=relpath, runtime_root=tmp_path
        )
    ) is False
    assert "ya29.new" in (account_dir / account_pool.AGY_UNIFIED_TOKEN_FILE).read_text(encoding="utf-8")


def test_quota_group_mapping_for_agy_and_other_runtimes():
    assert account_pool.quota_group_for_model("agy", "gemini-4-neon-high") == "gemini"
    assert account_pool.quota_group_for_model("agy", "google/gemma-3-27b") == "gemini"
    assert account_pool.quota_group_for_model("agy", "claude-opus-5-5-high") == "3p"
    assert account_pool.quota_group_for_model("agy", "gpt-5.4-high") == "3p"
    assert account_pool.quota_group_for_model("agy", "unknown-model") == "all"
    assert account_pool.quota_group_for_model("claude-code", "claude-opus-4-6") == "all"
    assert account_pool.quota_group_for_model("codex", "gpt-6-sol") == "all"


def test_agy_usage_supports_1_5_30_and_skips_disabled_buckets():
    assert agy_usage.has_verified_collector("1.5.29")
    assert agy_usage.has_verified_collector("agy 1.5.30")
    assert agy_usage.has_verified_collector("1.5.35")
    assert not agy_usage.has_verified_collector("1.5.25")
    assert not agy_usage.has_verified_collector("1.5.30-rc1")
    assert not agy_usage.has_verified_collector("2.0.0")

    payload = {
        "status": "SUCCESS",
        "num_turns": 0,
        "usage": {"total_tokens": 0},
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {"window": "5h", "remaining_fraction": 0.8},
                            {"window": "weekly", "remaining_fraction": 0.0, "disabled": True},
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "buckets": [
                            {"window": "5h", "remaining_fraction": 0.5},
                        ],
                    },
                ]
            },
        },
    }
    parsed = dict(agy_usage.parse(json.dumps(payload), now=datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)))
    assert sorted(parsed) == ["agy_claude_and_gpt_models_5h", "agy_gemini_models_5h"]
    assert agy_usage.window_quota_group("agy_gemini_models_5h") == "gemini"
    assert agy_usage.window_quota_group("agy_claude_and_gpt_models_5h") == "3p"


def test_runtime_adapters_inject_pool_isolation(tmp_path: Path, monkeypatch):
    acct_id = "acct_aabbccddeeff"
    relpath = f"agy/{acct_id}"
    acct_dir = account_pool.resolve_account_dir(tmp_path, relpath)
    acct_dir.mkdir(parents=True, mode=0o700)
    account_pool._atomic_write_private(
        acct_dir / account_pool.AGY_UNIFIED_TOKEN_FILE,
        _agy_token(unified=True).encode("utf-8"),
    )

    sel = account_pool.PoolAccountSelection(
        account_id=acct_id,
        provider_id="prov-agy-login",
        runtime_type="agy",
        label="Agy 1",
        auth_slot="unified",
        storage_relpath=relpath,
        quota_group="gemini",
    )
    provider = SimpleNamespace(
        id="prov-agy-login",
        name="agy-login",
        auth=agy.AuthKind.OAUTH,
        oauth_runtime_type="agy",
        env=(),
        protocols=frozenset({agy.ApiProtocol.OPENAI_RESPONSES}),
    )
    launch = SimpleNamespace(
        profile=SimpleNamespace(provider=provider, runtime=SimpleNamespace(executable="/usr/local/bin/agy")),
        model="gemini-4-neon-high",
        effort="",
        env=(("AGY_ACCOUNT", "should-be-scrubbed"),),
        pool_account=sel,
    )
    env = agy.AgyRuntime().environment(launch)
    assert env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] == "1"
    assert env["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"
    assert "AGY_ACCOUNT" not in env
    assert "HOME" in env

    # Claude Code injects an isolated CLAUDE_CONFIG_DIR staging dir seeded from the account vault.
    c_rel = "claude-code/acct_112233445566"
    c_dir = account_pool.resolve_account_dir(tmp_path, c_rel)
    c_dir.mkdir(parents=True, mode=0o700)
    account_pool._atomic_write_private(
        c_dir / account_pool.CLAUDE_CREDENTIALS_FILE,
        json.dumps({"claudeAiOauth": {"accessToken": "sk-ant-oat-1", "refreshToken": "rt-1"}}).encode("utf-8"),
    )
    c_sel = account_pool.PoolAccountSelection(
        account_id="acct_112233445566",
        provider_id="prov-claude-subscription",
        runtime_type="claude-code",
        label="Claude 1",
        auth_slot="default",
        storage_relpath=c_rel,
    )
    c_provider = SimpleNamespace(
        id="prov-claude-subscription",
        name="claude-subscription",
        auth=claude_code.AuthKind.OAUTH,
        oauth_runtime_type="claude-code",
        protocols=frozenset({claude_code.ApiProtocol.ANTHROPIC_MESSAGES}),
        catalog=(SimpleNamespace(name="claude-opus-4-6", background_model=None),),
        env=(),
        base_url="",
        api_key="",
    )
    c_runtime = claude_code.ClaudeCodeRuntime()
    c_launch = SimpleNamespace(
        profile=SimpleNamespace(provider=c_provider, runtime=SimpleNamespace(launcher=claude_code.Launcher.NATIVE)),
        runtime=c_runtime,
        model="claude-opus-4-6",
        effort="",
        env=(),
        agent_teams=False,
        llmrec=None,
        pool_account=c_sel,
    )
    from looper.agents.runtimes import instructions as rt_instructions

    monkeypatch.setattr(rt_instructions, "_runtime_root", tmp_path)
    c_env = c_runtime.environment(c_launch)
    staged_dir = Path(c_env["CLAUDE_CONFIG_DIR"])
    assert staged_dir == c_sel.staging_dir(tmp_path)
    assert staged_dir != c_dir
    staged_cred = staged_dir / account_pool.CLAUDE_CREDENTIALS_FILE
    assert staged_cred.is_file() and not staged_cred.is_symlink()
    assert (staged_cred.stat().st_mode & 0o777) == 0o600


def test_thundering_herd_429_rotates_once_and_respects_quota_group_isolation(monkeypatch):
    """4 concurrent 429s on Account A (group=3p) record cooldown once and converge on Account B;
    Account A remains selectable for group=gemini."""
    account_pool.reset_locks()
    now = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
    accounts = [
        {
            "account_id": "acct_aaaaaaaaaaaa",
            "provider_id": "prov-agy-login",
            "runtime_type": "agy",
            "label": "Account A",
            "auth_slot": "unified",
            "status": "active",
            "priority": 10,
            "storage_relpath": "agy/acct_aaaaaaaaaaaa",
            "last_used_at": None,
        },
        {
            "account_id": "acct_bbbbbbbbbbbb",
            "provider_id": "prov-agy-login",
            "runtime_type": "agy",
            "label": "Account B",
            "auth_slot": "unified",
            "status": "active",
            "priority": 20,
            "storage_relpath": "agy/acct_bbbbbbbbbbbb",
            "last_used_at": None,
        },
        {
            "account_id": "acct_cccccccccccc",
            "provider_id": "prov-agy-login",
            "runtime_type": "agy",
            "label": "Account C",
            "auth_slot": "unified",
            "status": "active",
            "priority": 30,
            "storage_relpath": "agy/acct_cccccccccccc",
            "last_used_at": None,
        },
    ]
    cooldowns: dict[tuple[str, str], dict] = {}
    upsert_calls = 0

    async def fake_list_accounts(provider_id=None, **_):
        return [a for a in accounts if provider_id is None or a["provider_id"] == provider_id]

    async def fake_list_cooldowns(provider_id=None, account_id=None, **_):
        return [
            row
            for (aid, _), row in cooldowns.items()
            if (account_id is None or aid == account_id)
        ]

    async def fake_get_cooldown(account_id, quota_group, **_):
        return cooldowns.get((account_id, quota_group))

    async def fake_upsert_cooldown(account_id, quota_group, *, reason, cooldown_until, until_known, backoff_step, record_id=None, **_):
        nonlocal upsert_calls
        upsert_calls += 1
        row = {
            "account_id": account_id,
            "provider_id": "prov-agy-login",
            "quota_group": quota_group,
            "reason": reason,
            "cooldown_until": cooldown_until,
            "until_known": until_known,
            "backoff_step": backoff_step,
            "record_id": record_id,
        }
        cooldowns[(account_id, quota_group)] = row
        return row

    monkeypatch.setattr(account_pool.db_pool, "list_accounts", fake_list_accounts)
    monkeypatch.setattr(account_pool.db_pool, "list_cooldowns", fake_list_cooldowns)
    monkeypatch.setattr(account_pool.db_pool, "get_cooldown", fake_get_cooldown)
    monkeypatch.setattr(account_pool.db_pool, "upsert_cooldown", fake_upsert_cooldown)
    monkeypatch.setattr(account_pool.db_pool, "list_windows", AsyncMock(return_value=[]))
    monkeypatch.setattr(account_pool.db_pool, "touch_account_used", AsyncMock())
    monkeypatch.setattr(pool_quota, "schedule_poll_account", lambda *a, **k: None)

    sel_a = account_pool.PoolAccountSelection(
        account_id="acct_aaaaaaaaaaaa",
        provider_id="prov-agy-login",
        runtime_type="agy",
        label="Account A",
        auth_slot="unified",
        storage_relpath="agy/acct_aaaaaaaaaaaa",
        quota_group="3p",
    )

    async def scenario():
        results = await asyncio.gather(*[
            account_pool.handle_account_failure_and_next(
                sel_a,
                Failure(FailureCause.RATE_LIMIT),
                model="claude-opus-5-5-high",
                exclude=(),
                now=now,
            )
            for _ in range(4)
        ])
        assert upsert_calls == 1
        assert all(r is not None and r.account_id == "acct_bbbbbbbbbbbb" for r in results)

        # Account A's 3p cooldown must NOT block gemini on Account A!
        gemini_pick = await account_pool.select_account_for_launch(
            "prov-agy-login", "agy", "gemini-4-neon-high", now=now, touch=False
        )
        assert gemini_pick is not None and gemini_pick.account_id == "acct_aaaaaaaaaaaa"

        # But 3p requests MUST skip Account A and pick Account B!
        third_party_pick = await account_pool.select_account_for_launch(
            "prov-agy-login", "agy", "claude-opus-5-5-high", now=now, touch=False
        )
        assert third_party_pick is not None and third_party_pick.account_id == "acct_bbbbbbbbbbbb"

    asyncio.run(scenario())


def test_pool_quota_poll_agy_isolated_home_and_signed_out_detection(tmp_path: Path, monkeypatch):
    account_id = "acct_999999999999"
    relpath = f"agy/{account_id}"
    account_dir = account_pool.resolve_account_dir(tmp_path, relpath)
    account_dir.mkdir(parents=True, mode=0o700)
    account_pool._atomic_write_private(
        account_dir / account_pool.AGY_UNIFIED_TOKEN_FILE,
        _agy_token(unified=True).encode("utf-8"),
    )
    account_pool._atomic_write_private(account_dir / account_pool.AGY_INSTALLATION_ID_FILE, b"inst-xyz\n")

    usage_json = {
        "status": "SUCCESS",
        "num_turns": 0,
        "usage": {"total_tokens": 0},
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [{"window": "5h", "remaining_fraction": 0.75}],
                    }
                ]
            },
        },
    }
    fake_agy = tmp_path / "agy"
    fake_agy.write_text(
        "#!/bin/sh\n"
        'if [ "$AGY_CLI_FORCE_FILE_TOKEN_STORAGE" != "1" ]; then exit 2; fi\n'
        'if [ ! -f "$HOME/.gemini/antigravity-cli/antigravity-oauth-token-unified" ]; then\n'
        '  echo "Error: Please sign in to view account usage." >&2\n'
        "  exit 1\n"
        "fi\n"
        f"printf '%s' '{json.dumps(usage_json)}'\n",
        encoding="utf-8",
    )
    fake_agy.chmod(fake_agy.stat().st_mode | stat.S_IXUSR)

    row = {
        "account_id": account_id,
        "provider_id": "prov-agy-login",
        "runtime_type": "agy",
        "label": "Test Agy",
        "auth_slot": "unified",
        "status": "active",
        "storage_relpath": relpath,
    }
    stored_windows: list[tuple[str, str, dict]] = []

    async def fake_upsert_window(aid, pid, wname, fields, **_):
        stored_windows.append((aid, wname, dict(fields)))

    monkeypatch.setattr(pool_quota.db_pool, "get_account", AsyncMock(return_value=row))
    monkeypatch.setattr(pool_quota.db_pool, "upsert_window", fake_upsert_window)
    monkeypatch.setattr(pool_quota.db_pool, "touch_quota_polled", AsyncMock())
    monkeypatch.setattr(pool_quota, "_mirror_primary_windows", AsyncMock())

    res = asyncio.run(
        pool_quota.poll_account_usage(account_id, runtime_root=tmp_path, executable=str(fake_agy))
    )
    assert res["ok"] is True
    assert res["windows"] == ["agy_gemini_models_5h"]
    assert stored_windows[0][2]["quota_group"] == "gemini"
    assert stored_windows[0][2]["utilization"] == pytest.approx(0.25)
