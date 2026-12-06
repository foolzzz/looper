"""The agy runtime's login check, quota signals and workspace-hooks refusal, with fake binaries only (no real ``agy``,
no keychain, no model)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
import threading
import time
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
USAGE = {"groups": [
    {"name": "Gemini", "five_hour": {"remaining_percent": 91, "resets_at": RESET},
     "weekly": {"remaining_percent": 60, "resets_at": (NOW + timedelta(days=4)).isoformat()}},
    {"name": "Claude + GPT", "five_hour": {"remaining_percent": 5}, "weekly": {"remaining_percent": 0}}]}


@pytest.fixture(autouse=True)
def fresh_state():
    agy_login.forget_probe()
    agy_usage.forget_polls()
    yield
    agy_login.forget_probe()
    agy_usage.forget_polls()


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


# --- The login probe ---


@pytest.mark.parametrize(("body", "state"), [
    ("echo gemini-4-neon-low", agy_login.LoginState.LOGGED_IN),
    ("echo 'Please sign in to continue' >&2; exit 1", agy_login.LoginState.NOT_LOGGED_IN),
    ("echo 'PLEASE SIGN IN' ; exit 1", agy_login.LoginState.NOT_LOGGED_IN),
    ("echo boom >&2; exit 2", agy_login.LoginState.UNKNOWN),
    ("echo 'something else' >&2; exit 1", agy_login.LoginState.UNKNOWN),
])
def test_agy_models_answers_map_to_login_states(tmp_path, body, state):
    executable, counter = _binary(tmp_path, body)
    assert agy_login.probe_login(executable).state is state
    assert _calls(counter) == ["models"]  # `agy models` and nothing that calls a model


def test_a_timeout_is_its_own_state_and_never_signed_out(tmp_path, monkeypatch):
    monkeypatch.setattr(agy_login, "PROBE_TIMEOUT_SEC", 0.3)
    executable, _ = _binary(tmp_path, "exec sleep 5")
    status = agy_login.probe_login(executable)
    assert status.state is agy_login.LoginState.TIMED_OUT
    problem = asyncio.run(agy_login.launch_problem(executable))
    assert problem and problem != agy_login.SIGNED_OUT_NOTICE and "超时" in problem


def test_a_missing_binary_is_unknown_not_signed_out(tmp_path):
    status = agy_login.probe_login(str(tmp_path / "no-agy"))
    assert status.state is agy_login.LoginState.UNKNOWN and "not found" in status.detail


def test_signed_out_gives_the_notice_and_signed_in_gives_none(tmp_path):
    out, _ = _binary(tmp_path, "echo 'Please sign in' >&2; exit 1", "out")
    inside, _ = _binary(tmp_path, "echo ok", "inside")
    assert asyncio.run(agy_login.launch_problem(out)) == "agy 登录失效，请在终端运行 agy 重新登录"
    assert asyncio.run(agy_login.launch_problem(inside)) is None


def test_the_answer_is_cached_for_the_ttl_and_probed_again_after_it(tmp_path, monkeypatch):
    executable, counter = _binary(tmp_path, "echo ok")
    for _ in range(3):
        asyncio.run(agy_login.launch_problem(executable))
    assert len(_calls(counter)) == 1
    monkeypatch.setattr(agy_login, "_PROBE_TTL_SEC", -1.0)
    asyncio.run(agy_login.launch_problem(executable))
    assert len(_calls(counter)) == 2


def test_wait_false_starts_no_probe(tmp_path):
    executable, counter = _binary(tmp_path, "echo 'Please sign in'; exit 1")
    assert asyncio.run(agy_login.launch_problem(executable, wait=False)) is None
    assert _calls(counter) == []
    asyncio.run(agy_login.launch_problem(executable))
    assert asyncio.run(agy_login.launch_problem(executable, wait=False)) == agy_login.SIGNED_OUT_NOTICE


def test_the_probe_runs_the_profiles_absolute_executable_never_the_one_on_path(tmp_path, monkeypatch):
    shim_dir = tmp_path / "shim"
    shim_dir.mkdir()
    shim, shim_calls = _binary(shim_dir, "echo shim", "agy")
    mine, my_calls = _binary(tmp_path, "echo ok", "agy")
    monkeypatch.setenv("PATH", f"{shim_dir}{os.pathsep}{os.environ['PATH']}")
    assert asyncio.run(AGY.login_problem(_provider(), executable=mine)) is None
    assert _calls(my_calls) == ["models"] and _calls(shim_calls) == []
    # With no executable named the adapter uses its absolute default, not a bare "agy".
    assert os.path.isabs(AgyRuntime.default_executable)


def test_the_adapters_login_problem_is_the_signed_out_notice(tmp_path):
    executable, _ = _binary(tmp_path, "echo 'Please sign in' >&2; exit 1")
    assert asyncio.run(AGY.login_problem(_provider(), executable=executable)) == agy_login.SIGNED_OUT_NOTICE


# --- A run's authentication error and the failure types ---


def test_an_acp_authentication_error_in_a_run_shows_the_notice_and_the_next_launch_probes_again(tmp_path):
    inside, counter = _binary(tmp_path, "echo ok")
    assert asyncio.run(agy_login.launch_problem(inside)) is None  # the probe says signed in
    assert len(_calls(counter)) == 1
    _, events, _ = _run(tmp_path, "auth_error", "failing")
    result = events[-1]
    assert result["login_required"] is True and result["errors"][0].startswith(agy_login.SIGNED_OUT_NOTICE)
    # Never a silent failure: the notice shows at once, from what a view knows without asking agy.
    assert agy_login.cached_status(inside).state is agy_login.LoginState.NOT_LOGGED_IN
    # The operator signed in again: the launch is not refused on the run's word, the fresh probe decides and starts.
    assert asyncio.run(agy_login.launch_problem(inside)) is None
    assert len(_calls(counter)) == 2
    assert agy_login.cached_status(inside).state is agy_login.LoginState.LOGGED_IN


def test_still_signed_out_after_an_in_run_failure_the_probe_gives_the_notice(tmp_path):
    outside, counter = _binary(tmp_path, "echo 'Please sign in' >&2; exit 1")
    _run(tmp_path, "auth_error", "failing")
    assert asyncio.run(agy_login.launch_problem(outside)) == agy_login.SIGNED_OUT_NOTICE
    assert len(_calls(counter)) == 1


def test_a_probe_in_flight_when_a_run_reports_a_sign_out_does_not_publish_its_old_answer(tmp_path):
    release = tmp_path / "release"
    inside, counter = _binary(tmp_path, f'while [ ! -e "{release}" ]; do sleep 0.05; done; echo ok')
    done = []
    thread = threading.Thread(target=lambda: done.append(agy_login.cached_probe(inside)))
    thread.start()
    deadline = time.monotonic() + 5
    while not _calls(counter) and time.monotonic() < deadline:
        time.sleep(0.02)
    agy_login.note_run_signed_out()
    release.write_text("go")
    thread.join(10)
    assert done and done[0].state is agy_login.LoginState.LOGGED_IN  # its caller gets the answer
    assert agy_login._probed == {}  # but the cache does not keep it: the next launch asks again


def test_a_launch_after_a_mark_never_takes_the_answer_of_a_probe_that_started_before_it(monkeypatch):
    """Review S1: probe A is in flight, a run reports a sign-out, then a launch begins: it must get its own probe."""
    started = [threading.Event(), threading.Event()]
    release_first = threading.Event()
    calls = []

    def fake_probe(_executable):
        index = len(calls)
        calls.append(index)
        started[index].set()
        if index == 0:
            release_first.wait(10)
            return agy_login.LoginStatus(agy_login.LoginState.LOGGED_IN, "signed in")  # the pre-mark answer
        return agy_login.LoginStatus(agy_login.LoginState.NOT_LOGGED_IN, agy_login.SIGNED_OUT_NOTICE)

    monkeypatch.setattr(agy_login, "probe_login", fake_probe)
    answers = {}
    first = threading.Thread(target=lambda: answers.setdefault("first", agy_login.cached_probe("/x/agy")))
    first.start()
    assert started[0].wait(5)
    agy_login.note_run_signed_out()
    later = threading.Thread(target=lambda: answers.setdefault("later", agy_login.cached_probe("/x/agy")))
    later.start()
    later.join(3)  # with its own probe it answers while the first is still blocked
    release_first.set()
    first.join(10)
    later.join(10)
    assert answers["later"].state is agy_login.LoginState.NOT_LOGGED_IN
    assert answers["first"].state is agy_login.LoginState.LOGGED_IN  # its caller still gets what it asked
    assert len(calls) == 2
    assert agy_login._probed["/x/agy"][1].state is agy_login.LoginState.NOT_LOGGED_IN  # the stale one never published


def test_a_mark_between_a_probes_generation_compare_and_its_publish_is_not_lost(monkeypatch):
    """Review S2: a mark landing after the compare and before the cache write must survive the publish."""

    class MarkingDict(dict):
        armed = True

        def __setitem__(self, key, value):  # the cache write: the point after the compare
            if self.armed:
                self.armed = False
                marker = threading.Thread(target=agy_login.note_run_signed_out)
                marker.start()
                marker.join(1)  # unlocked it finishes right here; under the lock it waits for the publish
                self.marker = marker
            super().__setitem__(key, value)

    marking = MarkingDict()
    monkeypatch.setattr(agy_login, "_probed", marking)
    monkeypatch.setattr(agy_login, "probe_login",
                        lambda _e: agy_login.LoginStatus(agy_login.LoginState.LOGGED_IN, "signed in"))
    agy_login.cached_probe("/x/agy")
    marking.marker.join(10)
    assert agy_login._reported is not None, "the newer suspicion was cleared by the older probe's publish"
    assert agy_login._probed == {}, "the older answer stayed in the cache after the newer mark"


def test_an_unrelated_error_that_mentions_credentials_or_authorization_is_not_a_sign_out(tmp_path):
    for scenario in ("mcp_authorization_error",):
        _, events, _ = _run(tmp_path, scenario, scenario)
        assert "login_required" not in events[-1]
    assert agy_login.cached_status("x") is None


def test_a_probe_that_takes_seconds_never_delays_the_event_loops_notes(tmp_path):
    slow, counter = _binary(tmp_path, "sleep 2; echo ok")
    thread = threading.Thread(target=agy_login.cached_probe, args=(slow,))
    thread.start()
    deadline = time.monotonic() + 5
    while not _calls(counter) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert _calls(counter), "the probe subprocess did not start"
    started = time.monotonic()
    agy_login.note_run_succeeded()
    agy_login.note_run_signed_out()
    agy_login.note_run_succeeded()
    elapsed = time.monotonic() - started
    still_probing = thread.is_alive()
    thread.join(10)
    assert elapsed < 0.5, f"the notes waited {elapsed:.2f} s for the probe"
    assert still_probing, "the probe finished before the notes ran: the measurement means nothing"


def test_callers_during_a_probe_share_it(tmp_path):
    release = tmp_path / "release"
    slow, counter = _binary(tmp_path, f'while [ ! -e "{release}" ]; do sleep 0.05; done; echo ok')
    answers = []
    threads = [threading.Thread(target=lambda: answers.append(agy_login.cached_probe(slow))) for _ in range(4)]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + 5
    while not _calls(counter) and time.monotonic() < deadline:
        time.sleep(0.02)
    time.sleep(0.2)
    release.write_text("go")
    for thread in threads:
        thread.join(10)
    assert len(_calls(counter)) == 1 and [a.state for a in answers] == [agy_login.LoginState.LOGGED_IN] * 4


def test_a_run_success_keeps_a_signed_in_answer_and_drops_a_signed_out_one(tmp_path):
    inside, counter = _binary(tmp_path, "echo ok")
    asyncio.run(agy_login.launch_problem(inside))
    agy_login.note_run_succeeded()
    asyncio.run(agy_login.launch_problem(inside))
    assert len(_calls(counter)) == 1  # successful runs do not multiply probes
    outside, _ = _binary(tmp_path, "echo 'Please sign in'; exit 1", "agy2")
    asyncio.run(agy_login.launch_problem(outside))
    agy_login.note_run_succeeded()
    assert agy_login.cached_status(outside) is None


def test_the_probe_and_the_usage_poll_run_in_a_neutral_directory(tmp_path):
    marker = tmp_path / "cwd.txt"
    executable, _ = _binary(tmp_path, f'pwd -P >> "{marker}"; echo ok')
    agy_login.probe_login(executable)
    agy_usage.run_usage(executable)
    here = {Path(line).resolve() for line in marker.read_text().splitlines()}
    assert here == {Path(os.sep).resolve()}


def test_a_relative_executable_is_refused_by_the_profile_check_and_never_probed(tmp_path, monkeypatch):
    with pytest.raises(RuntimeUnsupported, match="absolute"):
        AGY.check_pairing(_provider(), "gemini-4-neon-low", executable="agy")
    AGY.check_pairing(_provider(), "gemini-4-neon-low", executable=str(tmp_path / "agy"))
    AGY.check_pairing(_provider(), "gemini-4-neon-low", executable="")
    shim, shim_calls = _binary(tmp_path, "echo ok", "agy")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    assert agy_login.probe_login("agy").state is agy_login.LoginState.UNKNOWN
    assert agy_usage.run_usage("agy") is None
    assert _calls(shim_calls) == []


def test_other_run_failures_leave_the_login_state_alone(tmp_path):
    _run(tmp_path, "model_error", "failing")
    assert agy_login.cached_status("x") is None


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


@pytest.mark.parametrize("state", [agy_login.LoginState.TIMED_OUT, agy_login.LoginState.UNKNOWN])
def test_a_timeout_or_unknown_answer_is_a_warning_not_a_login_failure(state):
    check = self_check.check_agy_login(1, agy_login.LoginStatus(state, "detail"))
    assert check.status == self_check.WARN and attention._login_items([check.to_dict()]) == []


def test_the_agy_login_check_is_skipped_without_an_agent_profile_or_a_database():
    assert self_check.check_agy_login(0, None).status == self_check.SKIP
    assert self_check.check_agy_login(None, None).status == self_check.SKIP
    assert self_check.check_agy_login(1, None).status == self_check.PENDING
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
    monkeypatch.setattr(agy_login, "cached_probe", lambda *_: pytest.fail("unexpected probe"))
    assert asyncio.run(self_check.agy_login_check()).status == self_check.SKIP


@pytest.mark.parametrize("installed", [False, True])
def test_startup_login_check_only_probes_an_installed_agy_with_profiles(monkeypatch, tmp_path, installed):
    from unittest.mock import AsyncMock

    from looper.db import profile_registry

    executable, calls = _binary(tmp_path, "echo gemini-4-neon-low") if installed else (
        str(tmp_path / "agy"), tmp_path / "missing.calls")
    monkeypatch.setattr("looper.agents.runtimes.agy.DEFAULT_EXECUTABLE", executable)
    monkeypatch.setattr(profile_registry, "login_profile_count", AsyncMock(return_value=1))
    result = asyncio.run(self_check.agy_login_check())
    assert result.status == (self_check.OK if installed else self_check.SKIP)
    assert _calls(calls) == (["models"] if installed else [])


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
    assert "resets_at" not in windows["agy_claude_gpt_5h"]  # no reset given: none made up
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
    assert "resets_at" not in windows["agy_gemini_weekly"]
    assert [r for r in caplog.records if "five_hour" in r.getMessage()]


def test_a_past_or_zoneless_reset_is_not_kept():
    text = json.dumps({"groups": [{"name": "A", "weekly": {"remaining_percent": 50, "resets_at": "2020-01-01T00:00:00Z"},
                                   "five_hour": {"remaining_percent": 50, "resets_at": "2026-12-03T20:00:00"}}]})
    assert all("resets_at" not in fields for fields in _windows(text).values())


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


def test_usage_is_polled_once_a_minute_per_process_however_many_runs(tmp_path, collected):
    executable, counter = _binary(tmp_path, f"echo '{json.dumps(USAGE)}'")
    first = asyncio.run(agy_usage.observe("prov-a", executable))
    second = asyncio.run(agy_usage.observe("prov-b", executable))
    assert len(first) == 4 and second == [] and _calls(counter) == ["usage --json"]
    assert {provider for provider, _, _ in collected} == {"prov-a"} and len(collected) == 4


def test_a_failed_poll_also_spends_the_interval_and_stores_nothing(tmp_path, collected):
    executable, counter = _binary(tmp_path, "echo garbage; exit 1")
    assert asyncio.run(agy_usage.observe("prov-a", executable)) == []
    assert asyncio.run(agy_usage.observe("prov-a", executable)) == []
    assert _calls(counter) == ["usage --json"] and collected == []


def test_unreadable_output_stores_no_value(tmp_path, collected):
    executable, _ = _binary(tmp_path, "echo '{\"groups\": [{\"name\": \"Gemini\", \"weekly\": {\"remaining\": 5}}]}'")
    assert asyncio.run(agy_usage.observe("prov-a", executable)) == [] and collected == []


def test_nothing_is_polled_while_limit_signals_are_off(tmp_path, monkeypatch):
    async def off(**_):
        return False

    monkeypatch.setattr(limit_signals, "enabled", off)
    executable, counter = _binary(tmp_path, "echo '{}'")
    assert asyncio.run(agy_usage.observe("prov-a", executable)) == [] and _calls(counter) == []


def test_quota_observation_reaches_the_provider_limits_view(tmp_path, monkeypatch):
    from looper.agents import limit_signals
    from looper.db import system_settings
    from tests.db_support import run_db

    future = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()
    payload = {"groups": [{"name": "Gemini", "five_hour": {"remaining_percent": 91, "resets_at": future},
                           "weekly": {"remaining_percent": 60, "resets_at": future}}]}
    executable, calls = _binary(tmp_path, "echo '" + json.dumps(payload) + "'")

    async def check(pool):
        await system_settings.put_settings({limit_signals.KEY: "true"}, pool=pool)
        await agy_usage.observe("prov-agy-login", executable)
        provider, = (await limit_signals.limits("prov-agy-login"))["providers"]
        assert [(window["window_name"], window["source"]) for window in provider["windows"]] == [
            ("agy_gemini_5h", "agy_usage"), ("agy_gemini_weekly", "agy_usage")]
        assert _calls(calls) == ["usage --json"]

    run_db(check, monkeypatch)


def test_after_run_observes_with_the_runs_executable_and_reports_nothing(tmp_path, collected):
    executable, counter = _binary(tmp_path, f"echo '{json.dumps(USAGE)}'")
    assert asyncio.run(AGY.after_run(_launch(), [executable, "acp"])) == []
    assert _calls(counter) == ["usage --json"] and {provider for provider, _, _ in collected} == {"prov-agy"}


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
