"""Typed limit windows are observations, never scheduling or failure decisions."""
import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from looper.agents import limit_signals
from looper.db import system_settings

NOW = datetime(2026, 11, 20, tzinfo=timezone.utc)
RESET = int((NOW + timedelta(hours=5)).timestamp())


def test_claude_windows_inherit_status_and_top_level_does_not_erase_utilization():
    event = {"type": "rate_limit_event", "rate_limit_info": {
        "status": "allowed_warning", "rateLimitType": "seven_day", "resetsAt": RESET,
        "unifiedWindows": {"seven_day": {"utilization": .96, "resetsAt": RESET},
                           "seven_day_opus": {"status": "rejected", "utilization": 1.2}}}}
    windows = dict(limit_signals.parse(event, now=NOW))
    assert windows["seven_day"]["status"] == "warning"
    assert windows["seven_day"]["utilization"] == .96
    assert windows["seven_day"]["resets_at"].timestamp() == RESET
    assert windows["seven_day_opus"]["utilization"] == 1
    assert windows["seven_day_opus"]["status"] == "rejected"


def test_codex_sparse_windows_and_epoch_seconds():
    windows = dict(limit_signals.parse({"type": limit_signals.CODEX_EVENT, "rateLimits": {
        "primary": {"usedPercent": 25, "windowDurationMins": 300, "resetsAt": RESET},
        "secondary": None}}, now=NOW))
    assert list(windows) == ["primary"]
    assert windows["primary"]["utilization"] == .25
    assert windows["primary"]["resets_at"].timestamp() == RESET
    assert windows["primary"]["window_minutes"] == 300
    sparse = dict(limit_signals.parse({"type": limit_signals.CODEX_EVENT, "rateLimits": {
        "secondary": {"usedPercent": 100}}}, now=NOW))
    assert sparse["secondary"]["status"] == "rejected"
    assert "resets_at" not in sparse["secondary"]


@pytest.mark.parametrize("info", [None, [], {"status": "future", "rateLimitType": "seven_day"},
    {"status": "allowed", "rateLimitType": "bad/name"},
    {"status": "allowed", "rateLimitType": "seven_day", "utilization": float("nan")}])
def test_malformed_claude_signals_are_ignored(info):
    assert limit_signals.parse({"type": "rate_limit_event", "rate_limit_info": info}, now=NOW) == []


@pytest.mark.parametrize("reset", [True, None, "invalid", 10**100, RESET * 1000,
                                  int(NOW.timestamp()) - 1, int((NOW + timedelta(days=9)).timestamp())])
def test_untrusted_reset_preserves_the_last_good_reset(reset):
    result = dict(limit_signals.parse({"type": limit_signals.CODEX_EVENT, "rateLimits": {
        "primary": {"usedPercent": 10, "resetsAt": reset}}}, now=NOW))
    assert "resets_at" not in result["primary"]


def test_off_does_not_parse_or_write_and_live_disable_takes_effect(monkeypatch):
    monkeypatch.setattr(system_settings, "get_settings", AsyncMock(side_effect=[{}, {limit_signals.KEY: "true"}, {}]))
    save = AsyncMock()
    monkeypatch.setattr(limit_signals.db_limits, "upsert", save)
    event = {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "rateLimitType": "five_hour"}}
    async def run():
        await limit_signals.observe(event, "account", 1)
        save.assert_not_awaited()
        await limit_signals.observe(event, "account", 1)
        assert save.await_count == 1
        await limit_signals.observe(event, "account", 1)
        assert save.await_count == 1
    asyncio.run(run())


def test_storage_failure_is_observational(monkeypatch, caplog):
    monkeypatch.setattr(system_settings, "get_settings", AsyncMock(return_value={limit_signals.KEY: "true"}))
    monkeypatch.setattr(limit_signals.db_limits, "upsert", AsyncMock(side_effect=RuntimeError("private payload")))
    asyncio.run(limit_signals.observe({"type": "rate_limit_event", "rate_limit_info": {
        "status": "allowed", "rateLimitType": "five_hour"}}, "account", 1))
    assert "could not save provider limit signal" in caplog.text
    assert "private payload" not in caplog.text


def test_storage_failure_still_wakes_account_admission(monkeypatch):
    from looper.agents import admission

    monkeypatch.setattr(system_settings, "get_settings", AsyncMock(return_value={limit_signals.KEY: "true"}))
    monkeypatch.setattr(limit_signals.db_limits, "upsert", AsyncMock(side_effect=ConnectionError()))
    monkeypatch.setattr(admission, "enabled", lambda: True)
    observed = AsyncMock()
    monkeypatch.setattr(admission, "observed", observed)
    asyncio.run(limit_signals.observe({"type": "rate_limit_event", "rate_limit_info": {
        "status": "allowed", "rateLimitType": "five_hour"}}, "account", 1))
    observed.assert_awaited_once()
    assert observed.await_args.args[0] == "account"


def test_processor_filter_cannot_drop_observations(monkeypatch):
    from looper.agents.claude_cli import ClaudeRunRecorder
    from looper.agents.processor import typed_events
    from tests.runtime_model_helpers import builtin_launch
    from looper.db import llm_records
    monkeypatch.setattr(system_settings, "get_settings", AsyncMock(return_value={limit_signals.KEY: "true"}))
    saved = AsyncMock()
    monkeypatch.setattr(limit_signals.db_limits, "upsert", saved)
    monkeypatch.setattr(llm_records, "touch_record", AsyncMock())
    appended = AsyncMock()
    monkeypatch.setattr(llm_records, "append_events", appended)
    recorder = ClaudeRunRecorder(agent_id="processor:synthetic", task_id=None, command=["claude"],
        cwd="/workspace", input_text="synthetic", launch=builtin_launch(), keep=typed_events)
    recorder._record_id = 1
    event = {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "rateLimitType": "five_hour"}}
    assert typed_events(event) is None
    asyncio.run(recorder.record(event))
    assert saved.await_args.args[:2] == ("prov-claude-subscription", "five_hour")
    appended.assert_not_awaited()


def test_codex_internal_event_is_not_transcript_content(monkeypatch):
    from looper.agents.claude_cli import ClaudeRunRecorder
    from tests.runtime_model_helpers import builtin_launch
    from looper.db import llm_records
    monkeypatch.setattr(system_settings, "get_settings", AsyncMock(return_value={limit_signals.KEY: "true"}))
    saved = AsyncMock()
    monkeypatch.setattr(limit_signals.db_limits, "upsert", saved)
    appended = AsyncMock()
    monkeypatch.setattr(llm_records, "append_events", appended)
    recorder = ClaudeRunRecorder(agent_id="worker:synthetic", task_id=None, command=["codex"],
        cwd="/workspace", input_text="synthetic", launch=builtin_launch())
    recorder._record_id = 1
    async def run():
        event = {"type": limit_signals.CODEX_EVENT, "rateLimits": {"primary": {"usedPercent": 40}}}
        await recorder.record(event)
    asyncio.run(run())
    assert saved.await_count == 1
    appended.assert_not_awaited()


def test_verified_protocol_fixtures_and_sparse_null_preservation():
    import json
    from pathlib import Path
    root = Path(__file__).parent / "fixtures/limit_signals"
    claude = dict(limit_signals.parse(json.loads((root / "claude_windows.json").read_text()), now=NOW))
    assert set(claude) == {"five_hour", "seven_day"}
    assert claude["seven_day"]["status"] == "warning"
    full = json.loads((root / "codex_windows.json").read_text())
    assert len(limit_signals.parse({"type": limit_signals.CODEX_EVENT, **full["params"]}, now=NOW)) == 2
    sparse = json.loads((root / "codex_sparse.json").read_text())
    patch = dict(limit_signals.parse({"type": limit_signals.CODEX_EVENT, **sparse["params"]}, now=NOW))
    assert list(patch) == ["primary"]
    assert patch["primary"]["utilization"] == .43
    assert "resets_at" not in patch["primary"] and "window_minutes" not in patch["primary"]


def test_claude_top_status_does_not_reject_an_unrelated_window():
    windows = dict(limit_signals.parse({"type": "rate_limit_event", "rate_limit_info": {
        "status": "rejected", "rateLimitType": "seven_day", "unifiedWindows": {
            "seven_day": {"utilization": 1}, "five_hour": {"utilization": .1}}}}, now=NOW))
    assert windows["seven_day"]["status"] == "rejected"
    assert windows["five_hour"]["status"] == "allowed"


@pytest.mark.parametrize("error", [ConnectionRefusedError, TimeoutError, OSError])
def test_provider_limit_doctor_probe_tolerates_connection_failure(monkeypatch, error):
    import asyncpg
    from looper.agents import self_check

    monkeypatch.setattr(asyncpg, "connect", AsyncMock(side_effect=error("unavailable")))
    assert asyncio.run(self_check.provider_limit_checks_for_database("postgresql://unused")) == []


def test_provider_limit_doctor_probe_tolerates_invalid_password(monkeypatch):
    import asyncpg
    from looper.agents import self_check

    monkeypatch.setattr(asyncpg, "connect", AsyncMock(side_effect=asyncpg.InvalidPasswordError("private")))
    assert asyncio.run(self_check.provider_limit_checks_for_database("postgresql://unused")) == []


# Account types whose runtimes do not emit a quota event. A missing window is not a warning.
_QUIET_VENDORS = (
    "glm-bigmodel", "glm-zai", "deepseek", "kimi-moonshot-cn", "kimi-moonshot", "cpa", "opencode",
    "sub2api", "grok-login", "cursor-login", "coco-login", "acp-command", "custom",
)


def test_signal_vendors_are_only_the_runtimes_that_emit_quota_events():
    assert limit_signals.SIGNAL_VENDORS == frozenset({"claude-subscription", "codex-login", "agy-login"})
    assert not limit_signals.SIGNAL_VENDORS & set(_QUIET_VENDORS)


@pytest.mark.parametrize("stored", [{}, {limit_signals.KEY: "false"}, {limit_signals.KEY: "yes"}])
def test_missing_or_explicit_off_keeps_collection_off(monkeypatch, stored):
    monkeypatch.setattr(system_settings, "get_settings", AsyncMock(return_value=stored))
    assert asyncio.run(limit_signals.enabled()) is False


def test_explicit_true_keeps_collection_on(monkeypatch):
    monkeypatch.setattr(system_settings, "get_settings", AsyncMock(return_value={limit_signals.KEY: "true"}))
    assert asyncio.run(limit_signals.enabled()) is True


class _Accounts:
    def __init__(self, accounts, ran, last_runs=None):
        self.accounts = accounts
        self.ran = set(ran)
        self.last_runs = dict(last_runs or {})

    async def fetch(self, query, *args):
        if "llm_providers" in query:
            return self.accounts
        assert "llm_records" in query
        ids = set(args[1])
        rows = []
        for provider_id in self.ran | set(self.last_runs):
            if provider_id in ids:
                row = {"provider_id": provider_id}
                if provider_id in self.last_runs:
                    row["last_run_at"] = self.last_runs[provider_id]
                rows.append(row)
        return rows


def _quota_checks(monkeypatch, accounts, ran, windows=(), last_runs=None):
    from looper.agents import self_check

    monkeypatch.setattr(limit_signals, "enabled", AsyncMock(return_value=True))
    monkeypatch.setattr("looper.db.provider_limits.windows", AsyncMock(return_value=list(windows)))
    return asyncio.run(self_check.provider_limit_checks(pool=_Accounts(accounts, ran, last_runs=last_runs)))


def test_quiet_self_check_omits_accounts_that_cannot_emit_a_signal(monkeypatch):
    accounts = [{"id": "acct-" + vendor, "name": vendor, "vendor_type": vendor} for vendor in _QUIET_VENDORS]
    accounts.extend((
        {"id": "acct-claude", "name": "Claude", "vendor_type": "claude-subscription"},
        {"id": "acct-codex", "name": "Codex", "vendor_type": "codex-login"},
        {"id": "acct-agy", "name": "Agy", "vendor_type": "agy-login"},
    ))
    ran = ["acct-" + vendor for vendor in _QUIET_VENDORS] + ["acct-claude"]
    checks = {row.id: row for row in _quota_checks(monkeypatch, accounts, ran)}
    assert set(checks) == {"provider_limits:acct-claude", "provider_limits:acct-codex", "provider_limits:acct-agy"}
    assert checks["provider_limits:acct-claude"].status == "warn"
    assert checks["provider_limits:acct-claude"].detail == "No quota signal observed"
    assert checks["provider_limits:acct-codex"].status == "ok"
    assert checks["provider_limits:acct-codex"].detail == "No runs yet; quota is read from the first run"
    assert checks["provider_limits:acct-agy"].status == "ok"
    assert checks["provider_limits:acct-agy"].detail == "No runs yet; quota is read from the first run"


def test_no_run_quota_check_is_not_logged(caplog):
    import logging
    from looper.agents import self_check

    check = self_check.Check("provider_limits:acct-codex", "Codex quota", self_check.OK,
                             "No runs yet; quota is read from the first run")
    with caplog.at_level(logging.WARNING, logger="looper.agents.self_check"):
        self_check.log_problems([check])
    assert caplog.records == []


def test_self_check_keeps_a_full_or_active_expired_window_warning(monkeypatch):
    from looper.agents import self_check

    now = datetime.now(timezone.utc)
    account = {"id": "acct-claude", "name": "Claude", "vendor_type": "claude-subscription"}
    full = {"provider_id": "acct-claude", "window_name": "seven_day", "utilization": .95,
            "observed_at": now, "resets_at": now + timedelta(days=1), "status": "allowed", "source": "claude_stream"}
    checks = _quota_checks(monkeypatch, [account], [], windows=[full])
    assert len(checks) == 1 and checks[0].status == self_check.WARN
    assert "seven_day: 95% used" in checks[0].detail

    # Idle rollover past resets_at with no subsequent runs is healthy (quota refreshed).
    expired = {**full, "utilization": .2, "resets_at": now - timedelta(minutes=10)}
    checks = _quota_checks(monkeypatch, [account], [], windows=[expired])
    assert checks[0].status == self_check.OK and checks[0].detail.endswith("; reset passed")

    # Zero-used window with stale historical resets_at is healthy.
    zero_expired = {**expired, "utilization": 0.0}
    checks = _quota_checks(monkeypatch, [account], [], windows=[zero_expired])
    assert checks[0].status == self_check.OK

    # Active runs after resets_at without a fresh observation still trigger WARN.
    checks = _quota_checks(
        monkeypatch, [account], ["acct-claude"], windows=[expired],
        last_runs={"acct-claude": now - timedelta(minutes=1)},
    )
    assert checks[0].status == self_check.WARN and checks[0].detail.endswith("; expired")


def test_self_check_ignores_superseded_expired_window_from_older_source(monkeypatch):
    from looper.agents import self_check

    now = datetime.now(timezone.utc)
    account = {"id": "prov-codex-login", "name": "codex-login", "vendor_type": "codex-login"}
    windows = [
        {
            "provider_id": "prov-codex-login",
            "window_name": "primary",
            "utilization": 0.57,
            "observed_at": now - timedelta(days=5),
            "resets_at": now - timedelta(days=2),
            "status": "allowed",
            "source": "codex_app_server",
        },
        {
            "provider_id": "prov-codex-login",
            "window_name": "codex_weekly",
            "utilization": 0.04,
            "observed_at": now - timedelta(minutes=5),
            "resets_at": now + timedelta(days=6),
            "status": "allowed",
            "source": "codex_wham_usage",
        },
    ]
    checks = _quota_checks(
        monkeypatch, [account], ["prov-codex-login"], windows=windows,
        last_runs={"prov-codex-login": now - timedelta(minutes=1)},
    )
    assert len(checks) == 1
    assert checks[0].status == self_check.OK
    assert "codex_weekly: 4% used" in checks[0].detail
    assert "primary" not in checks[0].detail


def test_zero_percent_window_explicitly_clears_resets_at():
    result = dict(limit_signals.parse({"type": limit_signals.CODEX_EVENT, "rateLimits": {
        "primary": {"usedPercent": 0}}}, now=NOW))
    assert "resets_at" in result["primary"] and result["primary"]["resets_at"] is None


def test_http_server_checks_now_refreshes_provider_limits_with_cache(monkeypatch):
    from looper.agents import http_server, self_check

    calls = 0

    async def fake_limits(*, pool=None):
        nonlocal calls
        calls += 1
        return [self_check.Check("provider_limits:prov-agy-login", "agy-login quota", self_check.OK, "healthy")]

    monkeypatch.setattr(self_check, "provider_limit_checks", fake_limits)

    class _DummyLimiter:
        def recent_failures(self):
            return 0

    server = http_server.AgentHTTPServer.__new__(http_server.AgentHTTPServer)
    server._self_checks = [
        {"id": "provider_limits:prov-agy-login", "label": "agy-login quota", "status": "warn",
         "detail": "stale startup warn", "fix": ""},
    ]
    server._claude_bin = "claude"
    server._dashboard_assets_check = None
    server._channels = None
    server._login_limiter = _DummyLimiter()
    server._runtime_root = None
    server._worker_pool = None

    async def run():
        first = await server._checks_now()
        second = await server._checks_now()
        return first, second

    first, second = asyncio.run(run())
    assert calls == 1  # second call served from 45s in-memory cache
    assert first[0]["status"] == "ok" and first[0]["detail"] == "healthy"
    assert second[0]["status"] == "ok"


def test_pool_quota_parsers_explicitly_clear_missing_or_expired_resets_and_warn_on_mirror_error(monkeypatch, caplog):
    import logging
    from looper.agents import pool_quota

    pool_quota.reset_state()
    codex_windows = dict(pool_quota._parse_codex_windows(
        {"rate_limit": {"primary_window": {"used_percent": 0, "limit_window_seconds": 3600, "reset_at": 1}}},
        now=NOW,
    ))
    assert "resets_at" in codex_windows["codex_5h"] and codex_windows["codex_5h"]["resets_at"] is None

    grok_windows = dict(pool_quota._parse_grok_windows(
        {"config": {"creditUsagePercent": 0.0, "currentPeriod": {"type": "WEEKLY", "end": 1}}},
        now=NOW,
    ))
    assert "resets_at" in grok_windows["grok_weekly"] and grok_windows["grok_weekly"]["resets_at"] is None

    monkeypatch.setattr(limit_signals, "enabled", AsyncMock(return_value=True))
    monkeypatch.setattr(pool_quota.db_pool, "list_accounts", AsyncMock(return_value=[{"account_id": "a1", "status": "active"}]))
    monkeypatch.setattr(pool_quota.db_pool, "list_windows", AsyncMock(return_value=[]))
    monkeypatch.setattr(pool_quota.db_pool, "list_cooldowns", AsyncMock(return_value=[]))
    monkeypatch.setattr(pool_quota.db_limits, "upsert", AsyncMock(side_effect=RuntimeError("check violation")))

    async def trigger_twice():
        await pool_quota._mirror_primary_windows("prov-codex-login", "a1", list(codex_windows.items()))
        await pool_quota._mirror_primary_windows("prov-codex-login", "a1", list(codex_windows.items()))

    with caplog.at_level(logging.WARNING, logger=pool_quota.logger.name):
        asyncio.run(trigger_twice())
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "could not mirror pooled windows" in r.getMessage()]
    assert len(warnings) == 1  # rate-limited to one warning per interval
