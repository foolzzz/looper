"""Unit and integration tests for Phase E1 Provider Multi-Account Login Pool,
Agy 1.5.30+ quota parsing, per-runtime credential isolation, CAS refresh
write-back, quota-group cooldowns, and thundering-herd-safe auto-failover.
"""

from __future__ import annotations

import asyncio
import base64
import json
import stat
from datetime import datetime, timedelta, timezone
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


def test_new_session_dispatch_vetoes_above_97_percent_and_prefers_headroom(monkeypatch):
    """Accounts above 97% active utilization never receive new sessions; <= 97% stays eligible,
    unreset weekly windows persist beyond 20m, and lower utilization breaks equal-priority ties."""
    account_pool.reset_locks()
    now = datetime(2026, 12, 16, 3, 0, tzinfo=timezone.utc)
    accounts = [
        {
            "account_id": "acct_high98000001",
            "provider_id": "prov-agy-login",
            "runtime_type": "agy",
            "label": "high@example.com",
            "auth_slot": "unified",
            "status": "active",
            "priority": 100,
            "storage_relpath": "agy/acct_high98000001",
            "last_used_at": now - timedelta(hours=4),
        },
        {
            "account_id": "acct_edge97000002",
            "provider_id": "prov-agy-login",
            "runtime_type": "agy",
            "label": "edge@example.com",
            "auth_slot": "unified",
            "status": "active",
            "priority": 100,
            "storage_relpath": "agy/acct_edge97000002",
            "last_used_at": now - timedelta(hours=3),
        },
        {
            "account_id": "acct_low15000003",
            "provider_id": "prov-agy-login",
            "runtime_type": "agy",
            "label": "low@example.com",
            "auth_slot": "unified",
            "status": "active",
            "priority": 100,
            "storage_relpath": "agy/acct_low15000003",
            "last_used_at": now - timedelta(minutes=1),
        },
    ]
    # Observed 45m ago (> 20m FRESH_WINDOW_MAX_AGE) but resets_at is 2 days ahead -> MUST remain active!
    windows = [
        {
            "account_id": "acct_high98000001",
            "provider_id": "prov-agy-login",
            "quota_group": "gemini",
            "window_name": "agy_gemini_models_weekly",
            "status": "warning",
            "utilization": 0.9701,
            "resets_at": now + timedelta(days=2),
            "observed_at": now - timedelta(minutes=45),
        },
        {
            "account_id": "acct_edge97000002",
            "provider_id": "prov-agy-login",
            "quota_group": "gemini",
            "window_name": "agy_gemini_models_weekly",
            "status": "warning",
            "utilization": 0.97,
            "resets_at": now + timedelta(days=2),
            "observed_at": now - timedelta(minutes=45),
        },
        {
            "account_id": "acct_low15000003",
            "provider_id": "prov-agy-login",
            "quota_group": "gemini",
            "window_name": "agy_gemini_models_weekly",
            "status": "allowed",
            "utilization": 0.15,
            "resets_at": now + timedelta(days=5),
            "observed_at": now - timedelta(minutes=10),
        },
    ]

    monkeypatch.setattr(account_pool.db_pool, "list_accounts", AsyncMock(return_value=accounts))
    monkeypatch.setattr(account_pool.db_pool, "list_cooldowns", AsyncMock(return_value=[]))
    monkeypatch.setattr(account_pool.db_pool, "list_windows", AsyncMock(return_value=windows))
    monkeypatch.setattr(account_pool.db_pool, "touch_account_used", AsyncMock())
    monkeypatch.setattr(account_pool, "hydrate_bindings", AsyncMock())
    monkeypatch.setattr(account_pool, "get_pinned_account", lambda *_: None)
    monkeypatch.setattr(account_pool, "get_profile_account", lambda *_: None)

    async def scenario():
        # 1. Headroom-first tie-break picks 15% account even though it has the newest last_used_at.
        pick = await account_pool.select_account_for_launch(
            "prov-agy-login", "agy", "gemini-4-neon-high", now=now, touch=False, new_session=True
        )
        assert pick is not None and pick.account_id == "acct_low15000003"

        # 2. Excluding the 15% account: 97.0% exact boundary is still allowed; 97.01% is strictly skipped.
        pick_edge = await account_pool.select_account_for_launch(
            "prov-agy-login",
            "agy",
            "gemini-4-neon-high",
            exclude=("acct_low15000003",),
            now=now,
            touch=False,
            new_session=True,
        )
        assert pick_edge is not None and pick_edge.account_id == "acct_edge97000002"

        # 3. Excluding both <=97% accounts: >97% account MUST NOT be dispatched a new session (returns None).
        pick_none = await account_pool.select_account_for_launch(
            "prov-agy-login",
            "agy",
            "gemini-4-neon-high",
            exclude=("acct_low15000003", "acct_edge97000002"),
            now=now,
            touch=False,
            new_session=True,
        )
        assert pick_none is None

        # 4. Even an explicit session pin to the >97% account falls through to <=97% on a new session.
        pick_pinned_new = await account_pool.select_account_for_launch(
            "prov-agy-login",
            "agy",
            "gemini-4-neon-high",
            preferred_account_id="acct_high98000001",
            now=now,
            touch=False,
            new_session=True,
        )
        assert pick_pinned_new is not None and pick_pinned_new.account_id == "acct_low15000003"
        assert pick_pinned_new.fallback_note and "high_utilization" in pick_pinned_new.fallback_note

        # 5. Sticky existing resident session at 97.01% (<100%) stays on its bound account without losing context.
        pick_sticky = await account_pool.select_account_for_launch(
            "prov-agy-login",
            "agy",
            "gemini-4-neon-high",
            now=now,
            touch=False,
            new_session=False,
            sticky_account_id="acct_high98000001",
        )
        assert pick_sticky is not None and pick_sticky.account_id == "acct_high98000001"
        assert pick_sticky.selection_source == "sticky_session"

        # 6. Once sticky account hits hard 100% exhaustion and fails over, backup account at >97% is still vetoed
        #    because failing over to another account starts a brand-new session there!
        windows_hard = [
            {**windows[0], "utilization": 1.0},
            {**windows[1], "utilization": 0.98},
            {**windows[2], "utilization": 0.99},
        ]
        monkeypatch.setattr(account_pool.db_pool, "list_windows", AsyncMock(return_value=windows_hard))
        pick_failover_blocked = await account_pool.select_account_for_launch(
            "prov-agy-login",
            "agy",
            "gemini-4-neon-high",
            now=now,
            touch=False,
            new_session=False,
            sticky_account_id="acct_high98000001",
        )
        assert pick_failover_blocked is None

        # 7. Once resets_at passes, the previously >97% account becomes eligible again immediately.
        pick_after_reset = await account_pool.select_account_for_launch(
            "prov-agy-login",
            "agy",
            "gemini-4-neon-high",
            now=now + timedelta(days=3),
            touch=False,
            new_session=True,
        )
        assert pick_after_reset is not None

    asyncio.run(scenario())


def test_check_profile_settings_refuses_new_session_when_pool_or_unpooled_exceeds_97_percent(monkeypatch):
    """When all pooled accounts exceed 97%, _check_profile_settings must set profile_error instead of
    silently leaking to the unpooled host login; unpooled OAuth providers also refuse >97% new sessions."""
    from dataclasses import replace as dc_replace
    from looper.agents import agent_settings
    from looper.agents.profile_registry import AuthKind

    now = datetime(2026, 12, 16, 3, 0, tzinfo=timezone.utc)
    provider = dc_replace(
        agent_settings.BUILTIN_SETTINGS.profile.provider,
        id="prov-agy-login",
        name="Agy Login",
        auth=AuthKind.OAUTH,
    )
    runtime = dc_replace(
        agent_settings.BUILTIN_SETTINGS.profile.runtime,
        id="rt-agy",
        name="Agy",
        type="agy",
        executable="agy",
    )
    profile = dc_replace(
        agent_settings.BUILTIN_SETTINGS.profile,
        id="prof-agy",
        name="Agy Neon",
        provider=provider,
        runtime=runtime,
        model="gemini-4-neon-high",
    )
    base_settings = dc_replace(agent_settings.BUILTIN_SETTINGS, profile=profile, pool_account=None)

    accounts = [
        {
            "account_id": "acct_only98000001",
            "provider_id": "prov-agy-login",
            "runtime_type": "agy",
            "label": "only@example.com",
            "auth_slot": "unified",
            "status": "active",
            "priority": 100,
            "storage_relpath": "agy/acct_only98000001",
            "last_used_at": None,
        }
    ]
    windows = [
        {
            "account_id": "acct_only98000001",
            "provider_id": "prov-agy-login",
            "quota_group": "gemini",
            "window_name": "agy_gemini_models_weekly",
            "status": "warning",
            "utilization": 0.98,
            "resets_at": now + timedelta(days=1),
            "observed_at": now - timedelta(minutes=5),
        }
    ]

    monkeypatch.setattr(agent_settings, "profile_problem", lambda *a, **k: None)
    monkeypatch.setattr(account_pool, "hydrate_bindings", AsyncMock())
    monkeypatch.setattr(account_pool, "get_pinned_account", lambda *_: None)
    monkeypatch.setattr(account_pool, "get_profile_account", lambda *_: None)
    monkeypatch.setattr(account_pool.db_pool, "count_accounts", AsyncMock(return_value=1))
    monkeypatch.setattr(account_pool.db_pool, "list_accounts", AsyncMock(return_value=accounts))
    monkeypatch.setattr(account_pool.db_pool, "list_cooldowns", AsyncMock(return_value=[]))
    monkeypatch.setattr(account_pool.db_pool, "list_windows", AsyncMock(return_value=windows))

    async def scenario():
        # Pooled provider at 98%: new session is refused with profile_error (never silent host fallback).
        checked = await agent_settings._check_profile_settings(
            base_settings, agent_settings.AgentType.MANAGER, wait=True, new_session=True
        )
        assert checked.pool_account is None
        assert checked.profile_error is not None
        assert "97%" in checked.profile_error
        assert "refusing to dispatch a new session" in checked.profile_error

        # Unpooled OAuth provider at 98% (with limit signals enabled): new session is also refused.
        monkeypatch.setattr(account_pool.db_pool, "count_accounts", AsyncMock(return_value=0))
        monkeypatch.setattr(agent_settings, "_login_problem", AsyncMock(return_value=None))
        from looper.agents import limit_signals
        from looper.db import provider_limits as db_limits

        monkeypatch.setattr(limit_signals, "enabled", AsyncMock(return_value=True))

        monkeypatch.setattr(
            db_limits,
            "windows",
            AsyncMock(
                return_value=[
                    {
                        "window_name": "agy_gemini_models_weekly",
                        "status": "warning",
                        "utilization": 0.98,
                        "resets_at": now + timedelta(days=1),
                        "observed_at": now - timedelta(minutes=5),
                    }
                ]
            ),
        )
        checked_unpooled = await agent_settings._check_profile_settings(
            base_settings, agent_settings.AgentType.MANAGER, wait=True, new_session=True
        )
        assert checked_unpooled.profile_error is not None
        assert "97%" in checked_unpooled.profile_error

        # Existing session (new_session=False) on unpooled 98% (<100%) is NOT blocked mid-conversation.
        checked_existing = await agent_settings._check_profile_settings(
            base_settings, agent_settings.AgentType.MANAGER, wait=True, new_session=False
        )
        assert checked_existing.profile_error is None

    asyncio.run(scenario())


def test_unpooled_new_session_problem_respects_limit_signals_and_cost_guard(monkeypatch):
    """Unpooled 97% guard never reads provider_limits when limit_signals is disabled, and yields
    hard-rejected windows and scheduled background runs to cost_guard when enforcing."""
    from looper.agents import cost_guard, cost_guard_settings, limit_signals
    from looper.db import provider_limits as db_limits

    now = datetime(2026, 12, 16, 3, 0, tzinfo=timezone.utc)
    windows_mock = AsyncMock(
        return_value=[
            {
                "window_name": "five_hour",
                "status": "rejected",
                "utilization": 1.0,
                "resets_at": now + timedelta(hours=1),
                "observed_at": now - timedelta(minutes=1),
            }
        ]
    )
    monkeypatch.setattr(db_limits, "windows", windows_mock)

    async def scenario():
        # 1. Limit signals off -> never queries provider_limits.windows.
        monkeypatch.setattr(limit_signals, "enabled", AsyncMock(return_value=False))
        res_off = await account_pool.unpooled_new_session_problem(
            "prov-claude-subscription", "claude", "claude-sonnet", now=now
        )
        assert res_off is None
        windows_mock.assert_not_awaited()

        # 2. Limit signals on + cost_guard enforcing: hard-rejected (100%/rejected) yields to cost_guard.
        monkeypatch.setattr(limit_signals, "enabled", AsyncMock(return_value=True))
        fake_guard = SimpleNamespace(config=SimpleNamespace(mode=cost_guard_settings.Mode.ENFORCE))
        monkeypatch.setattr(cost_guard, "current", lambda: fake_guard)
        res_hard = await account_pool.unpooled_new_session_problem(
            "prov-claude-subscription", "claude", "claude-sonnet", now=now
        )
        assert res_hard is None

        # 3. Warning 98% on foreground new session IS refused, while scheduled background yields to cost_guard.
        windows_mock.return_value = [
            {
                "window_name": "five_hour",
                "status": "warning",
                "utilization": 0.98,
                "resets_at": now + timedelta(hours=1),
                "observed_at": now - timedelta(minutes=1),
            }
        ]
        res_fg = await account_pool.unpooled_new_session_problem(
            "prov-claude-subscription", "claude", "claude-sonnet", background=False, now=now
        )
        assert res_fg is not None and "97%" in res_fg
        res_bg = await account_pool.unpooled_new_session_problem(
            "prov-claude-subscription", "claude", "claude-sonnet", background=True, now=now
        )
        assert res_bg is None

    asyncio.run(scenario())


def test_mirror_primary_windows_uses_healthiest_active_pooled_account(monkeypatch):
    """_mirror_primary_windows mirrors the minimum utilization across active non-cooling accounts
    so a single 98% account does not false-pause background admission when a 15% sibling exists."""
    now = datetime.now(timezone.utc)
    accounts = [
        {"account_id": "acct_high00000001", "provider_id": "prov-agy-login", "status": "active", "priority": 100},
        {"account_id": "acct_low000000002", "provider_id": "prov-agy-login", "status": "active", "priority": 100},
    ]
    all_windows = [
        {
            "account_id": "acct_high00000001",
            "provider_id": "prov-agy-login",
            "window_name": "agy_gemini_models_weekly",
            "quota_group": "gemini",
            "status": "warning",
            "utilization": 0.98,
            "resets_at": now + timedelta(days=2),
            "observed_at": now,
        },
        {
            "account_id": "acct_low000000002",
            "provider_id": "prov-agy-login",
            "window_name": "agy_gemini_models_weekly",
            "quota_group": "gemini",
            "status": "allowed",
            "utilization": 0.15,
            "resets_at": now + timedelta(days=5),
            "observed_at": now,
        },
    ]
    upserted: list[tuple[str, str, dict]] = []

    async def fake_upsert(pid, wname, fields):
        upserted.append((pid, wname, dict(fields)))

    monkeypatch.setattr(pool_quota.limit_signals, "enabled", AsyncMock(return_value=True))
    monkeypatch.setattr(pool_quota.db_pool, "list_accounts", AsyncMock(return_value=accounts))
    monkeypatch.setattr(pool_quota.db_pool, "list_windows", AsyncMock(return_value=all_windows))
    monkeypatch.setattr(pool_quota.db_pool, "list_cooldowns", AsyncMock(return_value=[]))
    monkeypatch.setattr(pool_quota.db_limits, "upsert", fake_upsert)

    asyncio.run(
        pool_quota._mirror_primary_windows(
            "prov-agy-login",
            "acct_high00000001",
            [("agy_gemini_models_weekly", {"quota_group": "gemini", "status": "warning", "utilization": 0.98})],
        )
    )
    assert len(upserted) == 1
    assert upserted[0][0] == "prov-agy-login"
    assert upserted[0][1] == "agy_gemini_models_weekly"
    assert upserted[0][2]["utilization"] == pytest.approx(0.15)
    assert upserted[0][2]["status"] == "allowed"


def test_pooled_codex_and_grok_session_homes_never_trigger_linked_login_fork(tmp_path: Path, monkeypatch):
    """Pooled Codex/Grok session homes write .looper-pooled-account so startup linked_login inspection
    never mistakes isolated pooled auth.json copies for host login forks; unpooled forks are still caught
    and summarized; self_check reports OK when OAuth providers are fully covered by active pool accounts."""
    from looper.agents import self_check
    from looper.agents.runtimes import codex, codex_login, grok, grok_login, linked_login

    local = tmp_path / ".local"
    host_codex_auth = tmp_path / "host-codex-auth.json"
    host_codex_auth.write_text('{"tokens":{"access_token":"host"}}', encoding="utf-8")
    host_grok_auth = tmp_path / "host-grok-auth.json"
    host_grok_auth.write_text('{"auth":{"access_token":"host"}}', encoding="utf-8")

    # 1. Seed pooled Codex account and sync into codex/sessions/worker-1.
    codex_vault = local / "accounts" / "codex" / "acct_dfc9ebf43cb8"
    codex_vault.mkdir(parents=True)
    (codex_vault / "auth.json").write_text('{"tokens":{"access_token":"pooled-codex"}}', encoding="utf-8")
    codex_sel = account_pool.PoolAccountSelection(
        account_id="acct_dfc9ebf43cb8",
        provider_id="prov-codex-login",
        runtime_type="codex",
        label="codex@example.com",
        auth_slot="default",
        storage_relpath="codex/acct_dfc9ebf43cb8",
    )
    codex_pool_home = codex.write_pool_home(
        local, f"{codex_login.CONFIG_MARKER}\nmodel = 'gpt-5'\n", "agents", pool_account=codex_sel
    )
    codex_session_home = local / "codex" / "sessions" / "worker-1"
    codex._sync_home(codex_pool_home, codex_session_home)
    assert (codex_session_home / linked_login.POOLED_HOME_MARKER).is_file()
    assert (codex_session_home / "auth.json").is_file() and not (codex_session_home / "auth.json").is_symlink()

    # inspect_homes must skip the pooled session home and keep its isolated auth.json intact.
    assert codex_login.inspect_homes(local / "codex", host_codex_auth) == []
    assert not (codex_session_home / "auth.json").is_symlink()
    assert "pooled-codex" in (codex_session_home / "auth.json").read_text(encoding="utf-8")

    # 2. Seed pooled Grok account and sync into grok/sessions/worker-1.
    grok_vault = local / "accounts" / "grok" / "acct_999988887777"
    grok_vault.mkdir(parents=True)
    (grok_vault / "auth.json").write_text('{"auth":{"access_token":"pooled-grok"}}', encoding="utf-8")
    grok_sel = account_pool.PoolAccountSelection(
        account_id="acct_999988887777",
        provider_id="prov-grok-login",
        runtime_type="grok",
        label="grok@example.com",
        auth_slot="default",
        storage_relpath="grok/acct_999988887777",
    )
    grok_pool_home = grok.write_pool_home(local, "model = 'grok-4'\n", "rules", pool_account=grok_sel)
    grok_session_home = local / "grok" / "sessions" / "worker-1"
    grok._sync_home(grok_pool_home, grok_session_home)
    assert (grok_session_home / linked_login.POOLED_HOME_MARKER).is_file()
    assert grok_login.inspect_homes(local / "grok", host_grok_auth) == []
    assert not (grok_session_home / "auth.json").is_symlink()

    # 3. Unpooled homes whose symlink was replaced by a regular copy are STILL detected,
    #    and >3 problems are summarized cleanly instead of flooding the banner.
    for idx in range(5):
        bad_home = local / "codex" / "runs" / f"unpooled-{idx}"
        bad_home.mkdir(parents=True)
        (bad_home / "config.toml").write_text(f"{codex_login.CONFIG_MARKER}\n", encoding="utf-8")
        (bad_home / "auth.json").write_text('{"tokens":{"access_token":"forked"}}', encoding="utf-8")
    found = codex_login.inspect_homes(local / "codex", host_codex_auth)
    assert len(found) == 5

    saved_settings: dict[str, str] = {}

    async def fake_put_settings(mapping):
        saved_settings.update(mapping)

    from looper.db import system_settings as db_sys

    monkeypatch.setattr(db_sys, "put_settings", fake_put_settings)
    detail = asyncio.run(linked_login.record_problems(codex_login.FORK_KEY, found))
    assert "(+2 more homes)" in detail
    assert detail.count("had become a copy") == 3

    # 4. self_check reports OK when Codex OAuth providers are covered by active pooled accounts.
    from looper.db import profile_registry

    monkeypatch.setattr(profile_registry, "login_profile_count", AsyncMock(return_value=2))
    monkeypatch.setattr(self_check, "_pooled_oauth_coverage", AsyncMock(return_value=(True, 1)))
    monkeypatch.setattr(codex_login, "recorded_problem", AsyncMock(return_value={"at": "2026-12-16", "detail": "old"}))
    chk = asyncio.run(self_check.codex_login_check())
    assert chk.status == self_check.OK
    assert "managed by account pool" in chk.detail
