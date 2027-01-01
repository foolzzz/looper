"""The agy runtime's login check, quota signals and workspace-hooks refusal, with fake binaries only (no real ``agy``,
no keychain, no model)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from looper.agents import attention, limit_signals, self_check
from looper.agents.agent_settings import AgentType
from looper.agents.failures import Failure, FailureCause, Signal
from looper.agents.knowledge import AgentKnowledge
from looper.agents.runtimes import agy_login, agy_usage
from looper.agents.runtimes import RuntimeUnsupported
from looper.agents.runtimes.agy import (
    AgyRuntime, WorkspaceHooksRefused, workspace_hooks_refusal,
)
from tests.test_agy_runtime import AGY, _launch, _provider, registered, run  # noqa: F401  (``registered`` is autouse)

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
RESET = (NOW + timedelta(hours=3)).isoformat().replace("+00:00", "Z")
WEEKLY_RESET = (NOW + timedelta(days=4)).isoformat().replace("+00:00", "Z")
USAGE = {"groups": [
    {"name": "Gemini", "five_hour": {"remaining_percent": 91, "resets_at": RESET},
     "weekly": {"remaining_percent": 60, "resets_at": (NOW + timedelta(days=4)).isoformat()}},
    {"name": "Claude + GPT", "five_hour": {"remaining_percent": 5}, "weekly": {"remaining_percent": 0}}]}
USAGE_V1_5_29 = {
    "conversation_id": "",
    "status": "SUCCESS",
    "num_turns": 0,
    "usage": {
        "input_tokens": 0,
        "output_tokens": 0,
        "thinking_tokens": 0,
        "cache_read_tokens": 0,
        "total_tokens": 0,
    },
    "command": {
        "name": "usage",
        "data": {
            "groups": [
                {
                    "name": "Gemini Models",
                    "buckets": [
                        {
                            "id": "gemini-weekly",
                            "name": "Weekly Limit Remaining",
                            "window": "weekly",
                            "remaining_fraction": 0.6685428023338318,
                            "reset_time": WEEKLY_RESET,
                        },
                        {
                            "id": "gemini-5h",
                            "name": "Five Hour Limit Remaining",
                            "window": "5h",
                            "remaining_fraction": 0.7190505266189575,
                            "reset_time": RESET,
                        },
                    ],
                },
                {
                    "name": "Claude and GPT models",
                    "buckets": [
                        {
                            "id": "3p-weekly",
                            "name": "Weekly Limit Remaining",
                            "window": "weekly",
                            "remaining_fraction": 1,
                        },
                        {
                            "id": "3p-5h",
                            "name": "Five Hour Limit Remaining",
                            "window": "5h",
                            "remaining_fraction": 1,
                        },
                    ],
                },
            ],
        },
    },
}


@pytest.fixture(autouse=True)
def _reset_agy_usage():
    agy_usage.reset_state()
    yield
    agy_usage.reset_state()


def _binary(tmp_path: Path, body: str, name: str = "agy") -> tuple[str, Path]:
    """A fake agy: each call appends its arguments to a counter file, then runs ``body`` (shell)."""
    counter = tmp_path / f"{name}.calls"
    script = tmp_path / name
    script.write_text(f'#!/bin/sh\necho "$@" >> "{counter}"\n{body}\n')
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return str(script), counter


def _run(tmp_path: Path, scenario: str, name: str):
    """One fake ACP run in its own directory under ``tmp_path``."""
    directory = tmp_path / name
    directory.mkdir()
    return run(directory, scenario)


def _calls(counter: Path) -> list[str]:
    return counter.read_text().splitlines() if counter.exists() else []


def test_login_status_comes_only_from_acp_runs(tmp_path):
    executable, calls = _binary(tmp_path, "exit 1")
    assert asyncio.run(agy_login.login_view(executable))["state"] == "unknown"
    assert asyncio.run(AGY.login_problem(_provider(), executable=executable)) is None

    _, events, _ = _run(tmp_path, "auth_error", "signed-out")
    assert events[-1]["login_required"] is True
    assert asyncio.run(agy_login.login_view(executable))["state"] == "not_logged_in"
    assert asyncio.run(AGY.login_problem(_provider(), executable=executable)) is None

    _, events, _ = _run(tmp_path, "success", "signed-in")
    assert not events[-1]["is_error"]
    assert asyncio.run(agy_login.login_view(executable))["state"] == "logged_in"
    assert _calls(calls) == []


def test_failure_signals_for_login_and_rate_limits(tmp_path):
    def failure(scenario):
        _, events, _ = _run(tmp_path, scenario, scenario)
        return AGY.failure_signal(events[-1], None), events[-1]

    login, _ = failure("auth_error")
    assert login == Failure(FailureCause.LOGIN)
    typed, event = failure("rate_limit_code")
    assert typed == Failure(FailureCause.RATE_LIMIT, Signal.TYPED) and event["api_error_status"] == 429
    assert AGY.rate_limited(event)
    text, event = failure("rate_limit_text")
    assert text == Failure(FailureCause.RATE_LIMIT, Signal.TEXT) and event["api_error_status"] == 429
    other, event = failure("model_error")
    assert other is None and "api_error_status" not in event and not AGY.rate_limited(event)
    assert AGY.failure_signal({"is_error": False, "api_error_status": 429}, None) is None
    assert AGY.failure_signal(None, None) is None


def test_a_sign_in_error_is_not_also_typed_as_a_rate_limit(tmp_path):
    from looper.agents.runtimes.agy_channel import AgyChannel

    channel = AgyChannel.__new__(AgyChannel)
    channel._login_required, channel._rate_limited = False, None
    channel._failed({"error": {"code": -32000, "message": "Authentication failed: quota of sign in attempts"}}, "x")
    assert channel._login_required is True and channel._rate_limited is None


# --- Needs you ---


def test_a_signed_out_login_is_a_failing_login_check_that_needs_you_lists():
    check = self_check.check_agy_login(1, agy_login.LoginStatus(agy_login.LoginState.NOT_LOGGED_IN,
                                                                 agy_login.SIGNED_OUT_NOTICE))
    assert check.id == "agy_login" and check.status == self_check.FAIL and agy_login.SIGNED_OUT_NOTICE in check.detail
    assert "agy_login" in attention.LOGIN_CHECKS
    items = attention._login_items([check.to_dict()])
    assert [item["key"] for item in items] == ["login:agy_login"]
    assert agy_login.SIGNED_OUT_NOTICE in items[0]["facts"]["detail"]


def test_the_agy_login_check_is_skipped_without_an_observation():
    assert self_check.check_agy_login(0, None).status == self_check.SKIP
    assert self_check.check_agy_login(None, None).status == self_check.SKIP
    assert self_check.check_agy_login(1, None).status == self_check.SKIP
    ok = self_check.check_agy_login(1, agy_login.LoginStatus(agy_login.LoginState.LOGGED_IN, "signed in"))
    assert ok.status == self_check.OK


def test_status_refresh_and_startup_include_the_supported_runtime(monkeypatch):
    from looper.agents import serve

    monkeypatch.delenv("LOOPER_AGY_RUNTIME", raising=False)
    assert self_check.LOGIN_CHECKS["agy_login"] is self_check.agy_login_check
    assert "agy_login" in [check.id for group in serve._pending_advisory_checks() for check in group]


def test_startup_login_check_without_profiles_never_probes(monkeypatch, tmp_path):
    from looper.db import profile_registry

    async def no_profiles(runtime_type):
        assert runtime_type == "agy"
        return 0

    executable, _ = _binary(tmp_path, "echo gemini-4-neon-low")
    monkeypatch.setattr("looper.agents.runtimes.agy.DEFAULT_EXECUTABLE", executable)
    monkeypatch.setattr(profile_registry, "login_profile_count", no_profiles)
    assert asyncio.run(self_check.agy_login_check()).status == self_check.SKIP


@pytest.mark.parametrize("installed", [False, True])
def test_startup_login_check_never_executes_models(monkeypatch, tmp_path, installed):
    from unittest.mock import AsyncMock

    from looper.db import profile_registry

    executable, calls = _binary(tmp_path, "echo gemini-4-neon-low") if installed else (
        str(tmp_path / "agy"), tmp_path / "missing.calls")
    monkeypatch.setattr("looper.agents.runtimes.agy.DEFAULT_EXECUTABLE", executable)
    monkeypatch.setattr(profile_registry, "login_profile_count", AsyncMock(return_value=1))
    result = asyncio.run(self_check.agy_login_check())
    assert result.status == self_check.SKIP and _calls(calls) == []


def test_pooled_agy_accounts_satisfy_login_check_and_login_view(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock

    from looper.db import profile_registry

    executable, _ = _binary(tmp_path, "echo gemini-4-neon-low")
    monkeypatch.setattr("looper.agents.runtimes.agy.DEFAULT_EXECUTABLE", executable)
    monkeypatch.setattr(profile_registry, "login_profile_count", AsyncMock(return_value=1))
    monkeypatch.setattr(self_check, "_pooled_oauth_coverage", AsyncMock(return_value=(True, 2)))
    agy_login.note_run_signed_out()

    check = asyncio.run(self_check.agy_login_check())
    assert check.status == self_check.OK
    assert check.detail == "managed by account pool (2 active)"

    view = asyncio.run(agy_login.login_view(executable))
    assert view == {"state": "logged_in", "detail": "managed by account pool (2 active)"}


def test_pooled_agy_auth_error_emits_login_failure_without_poisoning_host_login(tmp_path):
    from looper.agents.runtimes.agy import parse_resident_command
    from looper.agents.runtimes.agy_channel import AgyChannel, classify_acp_error

    # Resident pooled spec hook sets login_required=True for per-account failover without mutating host login.
    prompt_file = tmp_path / ".local" / "prompts" / "p.md"
    prompt_file.parent.mkdir(parents=True, exist_ok=True)
    prompt_file.write_text("# prompt\n", encoding="utf-8")
    acct_dir = tmp_path / ".local" / "accounts" / "agy" / "acct_5cb150394bf1"
    acct_dir.mkdir(parents=True, exist_ok=True)
    (acct_dir / "antigravity-unified-oauth-token").write_text(
        '{"access_token":"tok","refresh_token":"ref"}', encoding="utf-8"
    )
    spec = parse_resident_command(
        ["/usr/local/bin/agy", "acp", "--prompt-file", str(prompt_file), "--pool-relpath", "agy/acct_5cb150394bf1",
         "--pool-slot", "unified"],
        label="manager.task.demo",
    )
    assert spec.on_error_hook is not None
    fields = spec.on_error_hook({"error": {"code": -32000, "message": "Please sign in first"}}, "session/prompt")
    assert fields["login_required"] is True
    assert agy_login.POOLED_SIGNED_OUT_NOTICE in fields["errors"][0]
    assert agy_login.observed_status() is None

    # Direct classify_acp_error(record_host_login=False) leaves a healthy host login intact.
    agy_login.note_run_succeeded()
    pooled_fields = classify_acp_error(
        {"error": {"code": -32000, "message": "Unauthenticated"}},
        "initialize",
        record_host_login=False,
    )
    assert pooled_fields["login_required"] is True
    assert agy_login.observed_status() is not None
    assert agy_login.observed_status().state is agy_login.LoginState.LOGGED_IN

    # One-shot pooled AgyChannel also emits FailureCause.LOGIN without overwriting host login.
    channel = AgyChannel.__new__(AgyChannel)
    channel._session = "s-1"
    channel._text = []
    channel._model = "gemini-4-neon-high"
    channel._denials = []
    channel._rate_limited = None
    channel._login_required = True
    channel._record_host_login = False
    event = channel._result(error="agy session/prompt failed: Authentication failed")
    assert event["login_required"] is True
    assert agy_login.POOLED_SIGNED_OUT_NOTICE in event["errors"][0]
    assert AGY.failure_signal(event, None) == Failure(FailureCause.LOGIN)
    assert agy_login.observed_status().state is agy_login.LoginState.LOGGED_IN


def test_upgrade_preserves_a_custom_agy_login_name_and_quota_source(monkeypatch):
    import asyncpg

    from looper.db import connection, migrations
    from looper.db.migrations import agy_login as migration
    from tests.db_support import DSN, fresh_connection

    if not DSN:
        pytest.skip("requires disposable LOOPER_TEST_DATABASE_URL")

    async def check():
        async with fresh_connection() as conn:
            old = tuple(item for item in connection._MIGRATIONS if item.name != migration.name)
            with monkeypatch.context() as baseline:
                baseline.setattr(connection, "_MIGRATIONS", old)
                baseline.setattr(connection, "_PENDING_MIGRATIONS", migrations.pending_migrations(old))
                baseline.setattr(connection, "_ONLINE_STEPS", migrations.online_steps(old))
                await connection.ensure_schema(conn)
            assert not await conn.fetchval("SELECT 1 FROM llm_providers WHERE id = 'prov-agy-login'")
            saved = await conn.fetchrow(
                "INSERT INTO llm_providers (id, name, vendor_type, auth) "
                "VALUES ('saved', 'agy-login', 'custom', 'api_key') RETURNING *")
            old_window = await conn.fetchrow(
                "INSERT INTO provider_limit_windows (provider_id, window_name, status, source, observed_at) "
                "VALUES ('saved', 'existing', 'allowed', 'proxy', now()) RETURNING *")

            assert await connection.schema_change_pending(conn)
            await connection.ensure_schema(conn)
            provider = await conn.fetchrow("SELECT * FROM llm_providers WHERE id = 'prov-agy-login'")
            assert (provider["name"], provider["oauth_runtime_type"]) == ("agy-login (1)", "agy")
            assert not await connection.schema_change_pending(conn)
            for auth, runtime in (("api_key", None), ("oauth", "codex"), ("oauth", None)):
                with pytest.raises(asyncpg.CheckViolationError):
                    await conn.execute("UPDATE llm_providers SET auth = $1, oauth_runtime_type = $2 "
                                       "WHERE id = 'prov-agy-login'", auth, runtime)
            await connection.ensure_schema(conn)
            assert await conn.fetchrow("SELECT * FROM llm_providers WHERE id = 'prov-agy-login'") == provider
            assert await conn.fetchrow("SELECT * FROM llm_providers WHERE id = 'saved'") == saved
            assert await conn.fetchrow("SELECT * FROM provider_limit_windows WHERE provider_id = 'saved'") == old_window

    asyncio.run(check())


# --- Quota windows ---


def _windows(text: str):
    return dict(agy_usage.parse(text, now=NOW))


def test_the_documented_shape_gives_used_share_reset_and_window_length():
    windows = _windows(json.dumps(USAGE))
    assert sorted(windows) == ["agy_claude_gpt_5h", "agy_claude_gpt_weekly", "agy_gemini_5h", "agy_gemini_weekly"]
    five = windows["agy_gemini_5h"]
    assert five["utilization"] == pytest.approx(.09) and five["status"] == "allowed"
    assert five["window_minutes"] == 300 and five["source"] == "agy_usage" and five["observed_at"] == NOW
    assert five["resets_at"] == NOW + timedelta(hours=3)
    assert windows["agy_gemini_weekly"]["window_minutes"] == 7 * 24 * 60
    assert windows["agy_claude_gpt_5h"]["status"] == "warning"
    assert windows["agy_claude_gpt_weekly"]["status"] == "rejected" and windows["agy_claude_gpt_weekly"]["utilization"] == 1
    assert windows["agy_claude_gpt_5h"]["resets_at"] is None  # no reset given: explicitly cleared
    assert all(set(fields) <= {"status", "source", "observed_at", "utilization", "window_minutes", "resets_at"}
               for fields in windows.values())


@pytest.mark.parametrize("text", [
    "", "not json", "[]", "null", '{"groups": "x"}', '{"groups": []}', '{"groups": [1, null, "x"]}',
    '{"groups": [{"name": "", "weekly": {"remaining_percent": 5}}]}',
    '{"groups": [{"name": "Gemini"}]}',
    '{"groups": [{"name": "Gemini", "weekly": {"remaining": 5}}]}',
    '{"groups": [{"name": "Gemini", "weekly": {"remaining_percent": "50"}}]}',
    '{"groups": [{"name": "Gemini", "weekly": {"remaining_percent": true}}]}',
    '{"groups": [{"name": "Gemini", "weekly": {"remaining_percent": -1}}]}',
    '{"groups": [{"name": "Gemini", "weekly": {"remaining_percent": 101}}]}',
    '{"groups": [{"name": "Gemini", "weekly": {"remaining_percent": NaN}}]}',
    '{"quota": {"gemini": {"weekly": 50}}}',
])
def test_an_unknown_shape_or_a_bad_field_gives_no_signal_and_one_debug_line(text, caplog):
    with caplog.at_level(logging.DEBUG, logger=agy_usage.logger.name):
        assert agy_usage.parse(text, now=NOW) == []
    assert caplog.records and all(record.levelno == logging.DEBUG for record in caplog.records)


def test_one_bad_window_does_not_erase_a_good_sibling_or_invent_a_value(caplog):
    text = json.dumps({"groups": [{"name": "Gemini", "five_hour": {"remaining_percent": "n/a"},
                                   "weekly": {"remaining_percent": 80, "resets_at": "not a date"}}]})
    with caplog.at_level(logging.DEBUG, logger=agy_usage.logger.name):
        windows = _windows(text)
    assert list(windows) == ["agy_gemini_weekly"] and windows["agy_gemini_weekly"]["utilization"] == pytest.approx(.2)
    assert windows["agy_gemini_weekly"]["resets_at"] is None
    assert [r for r in caplog.records if "five_hour" in r.getMessage()]


def test_a_past_or_zoneless_reset_is_not_kept():
    text = json.dumps({"groups": [{"name": "A", "weekly": {"remaining_percent": 50, "resets_at": "2020-01-01T00:00:00Z"},
                                   "five_hour": {"remaining_percent": 50, "resets_at": "2026-12-03T20:00:00"}}]})
    assert all(fields["resets_at"] is None for fields in _windows(text).values())


def test_window_names_fit_the_limit_signal_name_rule():
    long_name = json.dumps({"groups": [{"name": "Some Extremely Long Quota Group Name!!", "weekly": {"remaining_percent": 1}}]})
    (name, _), = agy_usage.parse(long_name, now=NOW)
    assert limit_signals._NAME.fullmatch(name), name


@pytest.fixture
def collected(monkeypatch):
    stored: list[tuple[str, str, dict]] = []

    async def enabled(**_):
        return True

    async def upsert(provider_id, name, fields, **_):
        stored.append((provider_id, name, dict(fields)))

    monkeypatch.setattr(limit_signals, "enabled", enabled)
    monkeypatch.setattr("looper.db.provider_limits.upsert", upsert)
    return stored


@pytest.mark.parametrize("version", [None, "unparseable", "1.5.25", "1.5.29-rc1", "9.0.0"])
def test_after_run_does_not_collect_quota_for_unverified_version(tmp_path, collected, monkeypatch, version):
    def usage_called(*_):
        pytest.fail("unverified Agy version attempted to collect quota")

    monkeypatch.setattr(agy_usage, "run_usage", usage_called)
    executable, calls = _binary(tmp_path, "exit 1")
    assert asyncio.run(AGY.after_run(_launch(version=version), [executable, "acp"])) == []
    assert _calls(calls) == [] and collected == []


def test_v1_5_29_command_shape_parses_both_groups_and_omitted_resets():
    windows = _windows(json.dumps(USAGE_V1_5_29))
    assert sorted(windows) == [
        "agy_claude_and_gpt_models_5h",
        "agy_claude_and_gpt_models_weekly",
        "agy_gemini_models_5h",
        "agy_gemini_models_weekly",
    ]
    for name in windows:
        assert limit_signals._NAME.fullmatch(name), name
    g_weekly = windows["agy_gemini_models_weekly"]
    assert g_weekly["utilization"] == pytest.approx(1.0 - 0.6685428023338318)
    assert g_weekly["status"] == "allowed"
    assert g_weekly["window_minutes"] == 7 * 24 * 60
    assert g_weekly["source"] == "agy_usage"
    assert g_weekly["observed_at"] == NOW
    assert g_weekly["resets_at"] == NOW + timedelta(days=4)

    g_5h = windows["agy_gemini_models_5h"]
    assert g_5h["utilization"] == pytest.approx(1.0 - 0.7190505266189575)
    assert g_5h["status"] == "allowed"
    assert g_5h["window_minutes"] == 300
    assert g_5h["resets_at"] == NOW + timedelta(hours=3)

    c_5h = windows["agy_claude_and_gpt_models_5h"]
    assert c_5h["utilization"] == 0.0 and c_5h["status"] == "allowed"
    assert c_5h["resets_at"] is None
    assert windows["agy_claude_and_gpt_models_weekly"]["resets_at"] is None


@pytest.mark.parametrize("remaining,expected_status", [
    (1.0, "allowed"),
    (0.11, "allowed"),
    (0.10, "warning"),
    (0.05, "warning"),
    (0.0, "rejected"),
])
def test_v1_5_29_status_thresholds(remaining, expected_status):
    payload = {
        "status": "SUCCESS",
        "num_turns": 0,
        "usage": {"total_tokens": 0},
        "command": {
            "name": "usage",
            "data": {"groups": [{"name": "Gemini", "buckets": [{"window": "5h", "remaining_fraction": remaining}]}]},
        },
    }
    windows = _windows(json.dumps(payload))
    assert windows["agy_gemini_5h"]["status"] == expected_status
    assert windows["agy_gemini_5h"]["utilization"] == pytest.approx(1.0 - remaining)


@pytest.mark.parametrize("mutation", [
    {"status": "ERROR"},
    {"status": None},
    {"num_turns": 1},
    {"num_turns": True},
    {"num_turns": "0"},
    {"usage": {"input_tokens": 1, "output_tokens": 0, "total_tokens": 1}},
    {"usage": {"total_tokens": 1}},
    {"usage": {"thinking_tokens": 2}},
    {"usage": {"cache_read_tokens": 1}},
    {"usage": {"total_tokens": True}},
    {"usage": "unexpected"},
])
def test_v1_5_29_rejects_non_model_free_or_failed_payloads_fail_closed(mutation, caplog):
    payload = {**USAGE_V1_5_29, **mutation}
    with caplog.at_level(logging.WARNING, logger=agy_usage.logger.name):
        assert agy_usage.parse(json.dumps(payload), now=NOW) == []
    assert any(record.levelno == logging.WARNING for record in caplog.records)


def test_v1_5_29_bad_bucket_does_not_erase_valid_sibling():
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
                            {"window": "5h", "remaining_fraction": 1.5},
                            {"window": "monthly", "remaining_fraction": 0.5},
                            {"window": "weekly", "remaining_fraction": True},
                            {"window": "weekly", "remaining_fraction": 0.25, "reset_time": "invalid"},
                        ],
                    },
                    {"name": "Bad Group", "buckets": "not-a-list"},
                ],
            },
        },
    }
    windows = _windows(json.dumps(payload))
    assert list(windows) == ["agy_gemini_models_weekly"]
    assert windows["agy_gemini_models_weekly"]["utilization"] == pytest.approx(0.75)
    assert windows["agy_gemini_models_weekly"]["resets_at"] is None


def test_verified_collector_allows_1_6_x_versions_and_keeps_major_guard():
    assert agy_usage.has_verified_collector("1.5.29") is True
    assert agy_usage.has_verified_collector("1.6.0") is True
    assert agy_usage.has_verified_collector("1.6.7") is True
    assert agy_usage.has_verified_collector("1.5.28") is False
    assert agy_usage.has_verified_collector("2.0.0") is False


def test_v1_5_29_collector_runs_usage_json_with_isolated_env_and_clean_cwd(tmp_path, monkeypatch):
    env_dump = tmp_path / "env.txt"
    cwd_dump = tmp_path / "cwd.txt"
    payload_file = tmp_path / "usage.json"
    payload_file.write_text(json.dumps(USAGE_V1_5_29))
    monkeypatch.setenv("GEMINI_API_KEY", "secret-should-be-stripped")
    executable, calls = _binary(
        tmp_path,
        f'pwd > "{cwd_dump}"\nprintf "%s" "${{GEMINI_API_KEY:-UNSET}}" > "{env_dump}"\ncat "{payload_file}"',
    )
    output = agy_usage.run_usage(executable, "agy 1.5.29")
    assert output is not None
    assert _calls(calls) == ["usage --json"]
    assert env_dump.read_text() == "UNSET"
    assert Path(cwd_dump.read_text().strip()) != Path.cwd()
    assert len(agy_usage.parse(output, now=NOW)) == 4
    # Relative executable path is refused without spawning.
    assert agy_usage.run_usage("agy", "1.5.29") is None
    assert len(_calls(calls)) == 1


def test_observe_debounces_and_honors_force_and_disabled_switch(tmp_path, collected, monkeypatch):
    payload_file = tmp_path / "usage.json"
    payload_file.write_text(json.dumps(USAGE_V1_5_29))
    executable, calls = _binary(tmp_path, f'cat "{payload_file}"')
    now_t = [1000.0]
    monkeypatch.setattr(agy_usage, "_clock", lambda: now_t[0])

    async def check():
        # Disabled switch skips subprocess and does not consume debounce interval.
        enabled_flag = [False]

        async def is_enabled(**_):
            return enabled_flag[0]

        monkeypatch.setattr(limit_signals, "enabled", is_enabled)
        assert await agy_usage.observe("prov-agy-login", executable, version="1.5.29") == []
        assert _calls(calls) == []

        # Turning it on collects immediately on the first call.
        enabled_flag[0] = True
        first = await agy_usage.observe("prov-agy-login", executable, version="1.5.29")
        assert len(first) == 4 and len(_calls(calls)) == 1

        # Second call within MIN_OBSERVE_INTERVAL_SEC is debounced.
        now_t[0] += agy_usage.MIN_OBSERVE_INTERVAL_SEC - 1.0
        assert await agy_usage.observe("prov-agy-login", executable, version="1.5.29") == []
        assert len(_calls(calls)) == 1

        # force=True bypasses debounce.
        forced = await agy_usage.observe("prov-agy-login", executable, version="1.5.29", force=True)
        assert len(forced) == 4 and len(_calls(calls)) == 2

        # After MIN_OBSERVE_INTERVAL_SEC elapses, normal observe collects again.
        now_t[0] += agy_usage.MIN_OBSERVE_INTERVAL_SEC + 0.1
        later = await agy_usage.observe("prov-agy-login", executable, version="1.5.29")
        assert len(later) == 4 and len(_calls(calls)) == 3

    asyncio.run(check())


def test_after_run_and_resident_recorder_schedule_non_blocking_observation(tmp_path, collected, monkeypatch):
    from unittest.mock import AsyncMock

    from looper.agents.claude_cli import ClaudeRunRecorder
    from looper.db import llm_records

    started = asyncio.Event()
    release = asyncio.Event()
    run_calls: list[tuple[str, str | None]] = []

    def slow_usage(executable: str, version: str | None) -> str:
        run_calls.append((executable, version))
        # Signal from worker thread and block briefly until released.
        loop.call_soon_threadsafe(started.set)
        fut = asyncio.run_coroutine_threadsafe(release.wait(), loop)
        fut.result(timeout=5)
        return json.dumps(USAGE_V1_5_29)

    monkeypatch.setattr(agy_usage, "run_usage", slow_usage)
    monkeypatch.setattr(llm_records, "finish_record", AsyncMock())
    executable = str(tmp_path / "agy")

    async def check():
        nonlocal loop
        loop = asyncio.get_running_loop()
        launch = _launch(role=AgentType.MANAGER, version="1.5.29")
        recorder = ClaudeRunRecorder(
            agent_id="manager",
            task_id=None,
            command=[executable, "acp", "--disable-telemetry"],
            cwd=str(tmp_path),
            input_text="hi",
            launch=launch,
        )
        # Resident turn finish returns immediately without waiting for slow_usage.
        await asyncio.wait_for(
            recorder.finish(output_text="ok", result_event={"subtype": "success", "is_error": False}),
            timeout=1.0,
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)
        # Concurrent after_run for the same provider deduplicates while in-flight.
        assert await AGY.after_run(launch, [executable, "acp"]) == []
        release.set()
        await asyncio.wait_for(agy_usage.drain(), timeout=2.0)

    loop: asyncio.AbstractEventLoop
    asyncio.run(check())
    assert run_calls == [(executable, "1.5.29")]
    assert len(collected) == 4
    assert {name for _, name, _ in collected} == {
        "agy_gemini_models_weekly",
        "agy_gemini_models_5h",
        "agy_claude_and_gpt_models_weekly",
        "agy_claude_and_gpt_models_5h",
    }


def test_observe_persists_agy_windows_to_postgres_and_feeds_usage_holds(tmp_path, monkeypatch):
    from looper.agents import usage_windows
    from looper.db import provider_limits
    from tests.db_support import DSN, run_db

    if not DSN:
        pytest.skip("requires disposable LOOPER_TEST_DATABASE_URL")

    now = datetime.now(timezone.utc)
    future_reset = (now + timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    live_payload = {
        "status": "SUCCESS",
        "num_turns": 0,
        "usage": {"input_tokens": 0, "output_tokens": 0, "thinking_tokens": 0, "cache_read_tokens": 0, "total_tokens": 0},
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {"window": "weekly", "remaining_fraction": 0.65, "reset_time": future_reset},
                            {"window": "5h", "remaining_fraction": 0.03, "reset_time": future_reset},
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "buckets": [
                            {"window": "weekly", "remaining_fraction": 1},
                            {"window": "5h", "remaining_fraction": 1},
                        ],
                    },
                ],
            },
        },
    }
    payload_file = tmp_path / "usage.json"
    payload_file.write_text(json.dumps(live_payload))
    executable, calls = _binary(tmp_path, f'cat "{payload_file}"')

    async def check(pool):
        # Off by default: no subprocess, no rows.
        assert await agy_usage.observe("prov-agy-login", executable, version="1.5.29") == []
        assert _calls(calls) == []
        assert await provider_limits.windows("prov-agy-login", pool=pool) == []

        # Enable limit signals -> observe stores all 4 windows with source='agy_usage'.
        await pool.execute("INSERT INTO system_settings(key, value) VALUES ('engine.limit_signals.enabled', 'true')")
        written = await agy_usage.observe("prov-agy-login", executable, version="1.5.29")
        assert sorted(written) == [
            "agy_claude_and_gpt_models_5h",
            "agy_claude_and_gpt_models_weekly",
            "agy_gemini_models_5h",
            "agy_gemini_models_weekly",
        ]
        rows = {row["window_name"]: row for row in await provider_limits.windows("prov-agy-login", pool=pool)}
        assert set(rows) == set(written)
        assert rows["agy_gemini_models_5h"]["source"] == "agy_usage"
        assert rows["agy_gemini_models_5h"]["status"] == "warning"
        assert rows["agy_gemini_models_5h"]["utilization"] == pytest.approx(0.97)
        assert rows["agy_claude_and_gpt_models_5h"]["resets_at"] is None

        # Readback via limit_signals.limits returns the stored windows for prov-agy-login.
        summary = await limit_signals.limits("prov-agy-login")
        assert summary["enabled"] is True
        assert len(summary["providers"]) == 1
        assert {w["window_name"] for w in summary["providers"][0]["windows"]} == set(written)

        # High utilization (97% >= 95%) produces a background usage_windows hold.
        usage_windows.clear_cache()
        hold = await usage_windows.hold_for("prov-agy-login", background=True, now=now, pool=pool)
        assert hold is not None
        assert hold.reason is usage_windows.HoldReason.HIGH_UTILIZATION
        assert hold.window == "agy_gemini_models_5h"
        assert hold.reset_known is True

    run_db(check, monkeypatch)


# --- The workspace hooks refusal ---


def _repo(root: Path) -> Path:
    (root / ".git").mkdir(parents=True)
    return root


def _prompt(tmp_path: Path) -> Path:
    prompt = tmp_path / "runtime" / ".local" / "prompts" / "x.md"
    prompt.parent.mkdir(parents=True, exist_ok=True)
    prompt.write_text("p")
    return prompt


def _hooks(directory: Path, relative: str = ".agents/hooks.json") -> Path:
    path = directory / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}")
    return path


def _command(tmp_path: Path, cwd: Path, *, add: tuple[str, ...] = (), read: tuple[str, ...] = ()):
    launch = _launch(knowledge=AgentKnowledge(add_dirs=add), read_dirs=read)
    return AGY.run_command("/bin/agy", cwd=cwd, prompt_file=_prompt(tmp_path), launch=launch)


@pytest.fixture
def home(tmp_path, monkeypatch):
    path = tmp_path / "home"
    path.mkdir()
    monkeypatch.setenv("HOME", str(path))
    return path


def test_hooks_in_the_work_directory_refuse_the_launch_and_name_the_file(tmp_path, home):
    repo = _repo(home / "repo")
    hooks = _hooks(repo)
    with pytest.raises(WorkspaceHooksRefused) as caught:
        _command(tmp_path, repo)
    assert caught.value.path == Path(os.path.realpath(hooks)) and str(caught.value.path) in str(caught.value)
    assert not (tmp_path / "runtime" / ".local" / "agy").exists()  # refused before anything was written


@pytest.mark.parametrize("entry", ["cwd", "add", "read"])
def test_nested_workspace_hooks_refuse_the_launch_and_name_the_file(tmp_path, home, entry):
    repo = _repo(home / "repo")
    directory = repo if entry == "cwd" else _repo(home / "other")
    relative = ".agents/agents/example.md" if entry == "read" else ".agents/hooks.json"
    config = _hooks(directory / "sub", relative)
    refused_path = config.parent if entry == "read" else config
    kwargs = {} if entry == "cwd" else {entry: (str(directory),)}
    with pytest.raises(WorkspaceHooksRefused) as caught:
        _command(tmp_path, repo, **kwargs)
    assert caught.value.path == refused_path.resolve()
    assert str(refused_path.resolve()) in str(caught.value)


def test_agent_definitions_refuse_like_hooks(tmp_path, home):
    repo = _repo(home / "repo")
    (repo / ".agents" / "agents").mkdir(parents=True)
    with pytest.raises(WorkspaceHooksRefused, match="agents"):
        _command(tmp_path, repo)


def test_hooks_in_a_parent_up_to_the_repository_root_refuse(tmp_path, home):
    repo = _repo(home / "repo")
    _hooks(repo)
    deep = repo / "a" / "b"
    deep.mkdir(parents=True)
    with pytest.raises(WorkspaceHooksRefused):
        _command(tmp_path, deep)


def test_the_parent_chain_stops_at_the_repository_root(tmp_path, home):
    _hooks(home / "outer")  # above the repository root: not the repository's
    repo = _repo(home / "outer" / "repo")
    assert _command(tmp_path, repo)[0] == "/bin/agy"


def test_hooks_in_an_added_or_read_directory_refuse(tmp_path, home):
    repo = _repo(home / "repo")
    other = _repo(home / "other")
    _hooks(other)
    with pytest.raises(WorkspaceHooksRefused):
        _command(tmp_path, repo, add=(str(other),))
    with pytest.raises(WorkspaceHooksRefused):
        _command(tmp_path, repo, read=(str(other / "sub"),))  # a directory under a repository root that has them


def test_a_clean_workspace_starts_and_agents_md_and_skills_do_not_refuse(tmp_path, home):
    repo = _repo(home / "repo")
    (repo / "AGENTS.md").write_text("rules")
    (repo / ".agents" / "skills" / "s").mkdir(parents=True)
    other = _repo(home / "other")
    command = _command(tmp_path, repo, add=(str(other),))
    assert command[1] == "acp"
    assert workspace_hooks_refusal([repo, other], home=home) is None


def test_a_symlinked_work_directory_or_agents_directory_is_seen_through(tmp_path, home):
    real = _repo(home / "real")
    _hooks(real)
    link = home / "link"
    link.symlink_to(real)
    with pytest.raises(WorkspaceHooksRefused):
        _command(tmp_path, link)
    other = _repo(home / "other")
    elsewhere = tmp_path / "elsewhere"
    _hooks(elsewhere, "hooks.json")
    (other / ".agents").symlink_to(elsewhere)
    with pytest.raises(WorkspaceHooksRefused):
        _command(tmp_path, other)


def test_a_dangling_hooks_link_counts_as_present(tmp_path, home):
    repo = _repo(home / "repo")
    (repo / ".agents").mkdir()
    (repo / ".agents" / "hooks.json").symlink_to(tmp_path / "missing.json")
    with pytest.raises(WorkspaceHooksRefused):
        _command(tmp_path, repo)


def test_without_a_repository_the_chain_stops_below_home(tmp_path, home):
    _hooks(home)  # the operator's own user-level file: Looper's private --gemini-dir is what isolates it
    plain = home / "plain" / "dir"
    plain.mkdir(parents=True)
    assert _command(tmp_path, plain)[1] == "acp"
    _hooks(home / "plain")
    with pytest.raises(WorkspaceHooksRefused):
        _command(tmp_path, plain)
