"""Runner routing for the agent test shards: fork events and every failure path stay hosted; the pool is capped."""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / "ci" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


route = _load("phy_route")
checker = _load("check_phy_workflows")
NOW = dt.datetime(2026, 12, 3, 12, 0, tzinfo=dt.timezone.utc)
HOSTED = route.HOSTED
PHY = route.PHY


def _runners(matrix: dict) -> list[str]:
    return [entry["runner"] for entry in matrix["include"]]


def _iso(minutes_ago: float) -> str:
    return (NOW - dt.timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


class Pool:
    """A fake GitHub API: one list of runs, and per-run jobs with (status, created minutes ago, started minutes ago)."""

    def __init__(self, jobs: list[tuple[str, float, float | None]], labels: list[str] | None = None,
                 runs: dict[int, list[dict]] | None = None) -> None:
        self.calls: list[str] = []
        self.jobs = jobs
        self.labels = labels or [PHY]
        self.runs = runs  # run id -> raw job dicts; when given, `jobs` is ignored

    def __call__(self, path: str) -> dict:
        self.calls.append(path)
        if self.runs is not None:
            if path.endswith("/jobs?per_page=100&filter=latest"):
                return {"jobs": self.runs[int(path.split("/runs/")[1].split("/")[0])]}
            return {"workflow_runs": [{"id": run_id} for run_id in self.runs]}
        if path.endswith("/jobs?per_page=100&filter=latest"):
            return {"jobs": [
                {"status": status, "labels": self.labels, "created_at": _iso(created),
                 "started_at": _iso(started) if started is not None else None}
                for status, created, started in self.jobs]}
        if "/actions/runs?" in path:
            return {"workflow_runs": [{"id": 1}]}
        raise AssertionError(path)


def _decide(event="pull_request", head="o/r", base="o/r", requested="auto", fetch=None, **kwargs):
    return route.decide(event, head, base, requested, fetch, NOW, **kwargs)


def _route_job(status: str, finished_minutes_ago: float | None = None) -> dict:
    return {"name": route.ROUTE_JOB, "status": status, "labels": ["ubuntu-24.04"], "created_at": _iso(12),
            "started_at": _iso(11), "completed_at": _iso(finished_minutes_ago) if finished_minutes_ago else None}


def _shard(status: str, runner: str = PHY, conclusion: str | None = None, minutes_ago: float = 3,
           ran_minutes: float | None = None) -> dict:
    job = {"name": f"{route.SHARD_JOB_PREFIX} (shard 1/8)", "status": status, "conclusion": conclusion,
           "labels": [runner], "created_at": _iso(minutes_ago), "started_at": _iso(minutes_ago - 0.1)}
    if ran_minutes is not None:  # finished after running this long
        job["completed_at"] = _iso(minutes_ago - 0.1 - ran_minutes)
    return job


def test_fork_pull_request_is_hosted_and_never_queries_the_pool() -> None:
    def boom(path: str):
        raise AssertionError("a fork pull request must not call the API")
    for requested in ("auto", "phy"):  # the dispatch input does not apply to pull requests
        matrix, reason = _decide(head="fork/r", fetch=boom, requested=requested)
        assert set(_runners(matrix)) == {HOSTED} and "fork" in reason


def test_other_events_and_unknown_inputs_are_hosted() -> None:
    assert set(_runners(_decide(event="push", fetch=Pool([]))[0])) == {HOSTED}
    assert set(_runners(_decide(event="workflow_dispatch", requested="bogus", fetch=Pool([]))[0])) == {HOSTED}


def test_dispatch_hosted_and_phy_are_forced_without_querying_the_pool() -> None:
    def boom(path: str):
        raise AssertionError("forced modes must not call the API")
    assert set(_runners(_decide("workflow_dispatch", requested="hosted", fetch=boom)[0])) == {HOSTED}
    matrix = _decide("workflow_dispatch", requested="phy", fetch=boom)[0]
    assert set(_runners(matrix)) == {PHY} and [e["shard"] for e in matrix["include"]] == list(range(1, 9))


def test_same_repo_pull_request_and_dispatch_auto_use_the_pool_when_it_has_room() -> None:
    for event in ("pull_request", "workflow_dispatch"):
        matrix, _ = _decide(event, fetch=Pool([]))
        assert _runners(matrix) == [PHY] * route.QUOTA + [HOSTED] * (8 - route.QUOTA)


@pytest.mark.parametrize("in_flight,on_pool", [(0, 3), (1, 2), (2, 1), (3, 0), (14, 0), (40, 0)])
def test_pool_slots_are_capped_by_quota_and_by_what_is_left(in_flight: int, on_pool: int) -> None:
    jobs = [("in_progress", 3, 2.9)] * in_flight
    matrix, _ = _decide(fetch=Pool(jobs))
    assert _runners(matrix).count(PHY) == on_pool == min(max(0, route.POOL_CAP - in_flight), route.QUOTA)
    assert _runners(matrix)[:on_pool] == [PHY] * on_pool  # slots go to the lowest shard numbers


def test_a_run_that_routed_but_has_no_shards_yet_still_holds_its_slots() -> None:
    # Two runs routed one after the other, before either has created its shard jobs: the second must see the first.
    just_routed = {7: [_route_job("completed", finished_minutes_ago=1)]}
    matrix, reason = _decide(fetch=Pool([], runs=just_routed))
    assert set(_runners(matrix)) == {HOSTED} and f"reserved {route.QUOTA}" in reason
    # With room left over only the remainder goes to the pool: cap 5, one run reserved 3 -> 2 slots.
    assert _runners(_decide(fetch=Pool([], runs=just_routed), quota=3, pool_cap=5)[0]).count(PHY) == 2
    # A route job still running (a run that predates the serialization) reserves too.
    assert set(_runners(_decide(fetch=Pool([], runs={7: [_route_job("in_progress")]}))[0])) == {HOSTED}


def test_reservations_end_when_shards_exist_or_after_the_reserve_window() -> None:
    routed = _route_job("completed", finished_minutes_ago=1)
    # Its shards exist: only the real pool jobs count (one running -> 2 slots left of 3).
    created = {7: [routed, _shard("in_progress"), _shard("queued", HOSTED)]}
    assert _runners(_decide(fetch=Pool([], runs=created))[0]).count(PHY) == route.POOL_CAP - 1
    # Hosted-only shards (a hosted dispatch) release the reservation as soon as they exist.
    hosted_only = {7: [routed, _shard("in_progress", HOSTED)]}
    assert _runners(_decide(fetch=Pool([], runs=hosted_only))[0]).count(PHY) == route.QUOTA
    # An old route job whose shards never appeared (the changes job failed) stops reserving.
    stale = {7: [_route_job("completed", finished_minutes_ago=route.RESERVE_MIN + 1)]}
    assert _runners(_decide(fetch=Pool([], runs=stale))[0]).count(PHY) == route.QUOTA


def test_the_run_that_is_routing_does_not_reserve_against_itself() -> None:
    own = {7: [_route_job("in_progress")]}
    assert _runners(_decide(fetch=Pool([], runs=own), own_run="7")[0]).count(PHY) == route.QUOTA
    assert set(_runners(_decide(fetch=Pool([], runs=own), own_run="8")[0])) == {HOSTED}


def test_the_pool_never_gets_more_than_the_cap_across_back_to_back_routes() -> None:
    """Simulate k runs routing one after another with no shard created yet: total committed slots <= POOL_CAP."""
    runs: dict[int, list[dict]] = {}
    committed = 0
    for run_id in range(1, 7):
        runs[run_id] = []
        matrix, _ = _decide(fetch=Pool([], runs=dict(runs)), own_run=str(run_id))
        granted = _runners(matrix).count(PHY)
        committed += granted
        runs[run_id] = [_route_job("completed", finished_minutes_ago=1)]
    assert committed == route.POOL_CAP


def test_a_pool_shard_that_timed_out_recently_marks_the_pool_unhealthy() -> None:
    matrix, reason = _decide(fetch=Pool([], runs={1: [_shard("completed", conclusion="timed_out", minutes_ago=20)]}))
    assert set(_runners(matrix)) == {HOSTED} and "timed out" in reason
    # GitHub reports a job that exceeded timeout-minutes as "cancelled": it counts when it ran for the whole timeout.
    ran = route.SHARD_TIMEOUT_MIN
    hit = {1: [_shard("completed", conclusion="cancelled", minutes_ago=ran + 2, ran_minutes=ran)]}
    assert set(_runners(_decide(fetch=Pool([], runs=hit))[0])) == {HOSTED}
    # control: a shard cancelled early (superseded by a newer push) is not a signal
    early = {1: [_shard("completed", conclusion="cancelled", minutes_ago=20, ran_minutes=4)]}
    assert _runners(_decide(fetch=Pool([], runs=early))[0]).count(PHY) == route.QUOTA
    ok = {1: [_shard("completed", conclusion="success", minutes_ago=20)]}  # control: a finished shard is fine
    assert _runners(_decide(fetch=Pool([], runs=ok))[0]).count(PHY) == route.QUOTA
    old = {1: [_shard("completed", conclusion="timed_out", minutes_ago=route.LOOKBACK_MIN + 5)]}
    assert _runners(_decide(fetch=Pool([], runs=old))[0]).count(PHY) == route.QUOTA


def test_pull_requests_from_bot_accounts_stay_hosted() -> None:
    matrix, reason = _decide(fetch=Pool([]), actor="dependabot[bot]")
    assert set(_runners(matrix)) == {HOSTED} and "bot" in reason
    assert _runners(_decide(fetch=Pool([]), actor="someone")[0]).count(PHY) == route.QUOTA  # control
    assert _runners(_decide("workflow_dispatch", fetch=Pool([]), actor="dependabot[bot]")[0]).count(PHY) == route.QUOTA


@pytest.mark.parametrize("raw,expected,warns", [
    (None, 3, 0), ("", 3, 0), ("  ", 3, 0), ("0", 0, 0), ("5", 5, 0), ("8", 8, 0), (" 2 ", 2, 0),
    ("9", 3, 1), ("100", 3, 1), ("-1", 3, 1), ("2.5", 3, 1), ("abc", 3, 1), ("٣", 3, 1),
])
def test_repository_variable_values_accept_only_integers_zero_to_eight(raw, expected, warns) -> None:
    warnings: list[str] = []
    assert route.int_setting(raw, 3, "PHY_SHARD_QUOTA", warnings) == expected
    assert len(warnings) == warns


def test_quota_zero_sends_every_shard_to_hosted_without_querying_the_pool() -> None:
    def boom(path: str):
        raise AssertionError("quota 0 must not call the API")
    for kwargs in ({"quota": 0}, {"pool_cap": 0}):
        matrix, reason = _decide(fetch=boom, **kwargs)
        assert set(_runners(matrix)) == {HOSTED} and "0" in reason
    assert _runners(_decide(fetch=Pool([]), quota=8, pool_cap=8)[0]).count(PHY) == 8  # the highest accepted value
    assert _runners(_decide(fetch=Pool([]), quota=2, pool_cap=8)[0]).count(PHY) == 2


def test_route_command_reads_the_repository_variables_and_warns_once_per_bad_value(monkeypatch, tmp_path, capsys) -> None:
    out = tmp_path / "out"
    for key, value in {"EVENT_NAME": "pull_request", "HEAD_REPO": "o/r", "BASE_REPO": "o/r", "GITHUB_OUTPUT": str(out),
                       "PHY_SHARD_QUOTA": "0", "PHY_POOL_CAP": "99"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    assert route.main(["x", "route"]) == 0
    err = capsys.readouterr().err
    assert err.count("warning:") == 1 and "PHY_POOL_CAP" in err and "PHY_SHARD_QUOTA" not in err.split("route:")[1]
    lines = dict(line.split("=", 1) for line in out.read_text().splitlines())
    assert set(_runners(json.loads(lines["matrix"]))) == {HOSTED} and "quota is 0" in lines["reason"]


def test_only_jobs_on_the_pool_count() -> None:
    matrix, _ = _decide(fetch=Pool([("in_progress", 3, 2.9)] * 14, labels=["ubuntu-24.04"]))
    assert _runners(matrix).count(PHY) == route.QUOTA


def test_a_slow_start_in_the_lookback_window_marks_the_pool_unhealthy() -> None:
    slow = ("completed", 20, 20 - route.UNHEALTHY_WAIT_MIN - 1)  # waited just over the bound
    matrix, reason = _decide(fetch=Pool([slow]))
    assert set(_runners(matrix)) == {HOSTED} and "unhealthy" in reason
    waiting = ("queued", route.UNHEALTHY_WAIT_MIN + 1, None)  # still queued past the bound
    assert set(_runners(_decide(fetch=Pool([waiting]))[0])) == {HOSTED}


def test_fast_starts_and_old_slow_starts_do_not_mark_the_pool_unhealthy() -> None:
    fast = ("completed", 20, 19.9)
    old_slow = ("completed", route.LOOKBACK_MIN + 10, 5)  # slow, but outside the window
    matrix, _ = _decide(fetch=Pool([fast, old_slow]))
    assert _runners(matrix).count(PHY) == route.QUOTA


def test_a_failing_pool_query_falls_back_to_hosted() -> None:
    def failing(path: str):
        raise OSError("api down")
    matrix, reason = _decide(fetch=failing)
    assert set(_runners(matrix)) == {HOSTED} and "unavailable" in reason
    assert set(_runners(_decide(fetch=None)[0])) == {HOSTED}  # no token: no query possible


def test_too_many_active_runs_fall_back_to_hosted() -> None:
    def many(path: str):
        return {"workflow_runs": [{"id": n} for n in range(route.MAX_RUNS + 1)]}
    assert set(_runners(_decide(fetch=many)[0])) == {HOSTED}


@pytest.mark.parametrize("cpu_max,expected", [
    ("1200000 100000", "12"), ("150000 100000", "1"), ("50000 100000", "1"),
    ("max 100000", "4"), ("", "4"), (None, "4"), ("garbage", "4"), ("99999999 100000", "64"), ("100000 0", "4"),
])
def test_worker_count_comes_from_the_cgroup_limit(cpu_max, expected) -> None:
    assert route.cgroup_workers(cpu_max) == expected


def test_hosted_runners_keep_auto_workers(monkeypatch, capsys) -> None:
    monkeypatch.setenv("RUNNER_LABEL", HOSTED)
    assert route.main(["x", "workers"]) == 0
    assert capsys.readouterr().out.strip() == "auto"


def test_route_command_writes_the_matrix_and_never_fails(monkeypatch, tmp_path) -> None:
    out = tmp_path / "out"
    for key, value in {"EVENT_NAME": "pull_request", "HEAD_REPO": "fork/r", "BASE_REPO": "o/r",
                       "GITHUB_OUTPUT": str(out)}.items():
        monkeypatch.setenv(key, value)
    assert route.main(["x", "route"]) == 0
    lines = dict(line.split("=", 1) for line in out.read_text().splitlines())
    assert set(_runners(json.loads(lines["matrix"]))) == {HOSTED}


# --- the workflow wiring -------------------------------------------------------------------------------------------


def _workflow() -> dict:
    return yaml.safe_load((ROOT / ".github/workflows/python-tests.yml").read_text())


def test_python_tests_routes_only_the_agent_shards() -> None:
    jobs = _workflow()["jobs"]
    assert jobs["agent-system"]["runs-on"] == "${{ matrix.runner }}"
    assert "needs.route.outputs.matrix" in jobs["agent-system"]["strategy"]["matrix"]
    for name, job in jobs.items():
        if name != "agent-system":
            assert str(job["runs-on"]).startswith("ubuntu-"), name  # short jobs and the route job stay hosted
    assert jobs["route"]["permissions"] == {"contents": "read", "actions": "read"}
    assert jobs["route"]["steps"][1]["env"]["GITHUB_TOKEN"] == "${{ github.token }}"


def test_route_decisions_are_serialized_and_the_limits_come_from_repository_variables() -> None:
    route_job = _workflow()["jobs"]["route"]
    assert route_job["concurrency"] == {"group": "phy-route", "cancel-in-progress": False}
    assert route_job["name"] == route.ROUTE_JOB  # the script finds other runs' route jobs by this name
    env = route_job["steps"][1]["env"]
    assert env["PHY_SHARD_QUOTA"] == "${{ vars.PHY_SHARD_QUOTA }}" and env["PHY_POOL_CAP"] == "${{ vars.PHY_POOL_CAP }}"
    script = route_job["steps"][1]["run"]
    assert "${{" not in script and "vars." not in script  # values reach the script only through env
    shard = _workflow()["jobs"]["agent-system"]
    assert shard["name"].startswith(route.SHARD_JOB_PREFIX)
    assert shard["timeout-minutes"] == 30  # bounds a running pool shard; queue time is not covered


def test_workflow_never_uses_pull_request_target_and_defaults_to_read_only() -> None:
    doc = _workflow()
    assert "pull_request_target" not in doc[True]
    assert doc["permissions"] == {"contents": "read"}
    assert doc[True]["workflow_dispatch"]["inputs"]["runner"]["options"] == ["auto", "hosted", "phy"]


def test_shard_pytest_workers_come_from_the_picker_step() -> None:
    steps = _workflow()["jobs"]["agent-system"]["steps"]
    pick = next(step for step in steps if step.get("name") == "Pick the pytest worker count")
    run = next(step for step in steps if step.get("name") == "Run the tests")
    assert pick["env"]["RUNNER_LABEL"] == "${{ matrix.runner }}"
    assert 'PYTEST_WORKERS=$(python scripts/ci/phy_route.py workers)' in pick["run"]
    assert '-n "$PYTEST_WORKERS"' in run["run"] and "-n auto" not in run["run"]


def test_pool_shards_get_the_tool_cache_path_their_python_needs() -> None:
    job = _workflow()["jobs"]["agent-system"]
    # Hosted runners already use this path; on the pool, child processes otherwise cannot load libpython.
    assert job["env"]["AGENT_TOOLSDIRECTORY"] == "/opt/hostedtoolcache"
    names = [step.get("name") or step.get("uses") for step in job["steps"]]
    prepare = job["steps"][names.index("Use the hosted tool cache path on the self-hosted pool")]
    assert prepare["if"].endswith("&& matrix.runner == 'phy-looper'")
    assert names.index("Use the hosted tool cache path on the self-hosted pool") < names.index("actions/setup-python@v6")
    check = job["steps"][names.index("Check that Python starts without LD_LIBRARY_PATH")]
    assert check["run"].startswith("env -u LD_LIBRARY_PATH python")


def test_only_pool_shards_turn_database_durability_off() -> None:
    steps = _workflow()["jobs"]["agent-system"]["steps"]
    script = next(step for step in steps if step.get("name") == "Increase PostgreSQL lock capacity")["run"]
    guard = script.index('if [ "${{ matrix.runner }}" = phy-looper ]; then')
    end = script.index("\nfi\n", guard)
    for setting in ("fsync = off", "synchronous_commit = off", "full_page_writes = off"):
        assert script.count(setting) == 1 and guard < script.index(setting) < end, setting
    assert end < script.index("docker restart")


@pytest.mark.parametrize("name", ["release.yml", "installed-tests.yml"])
def test_release_and_installed_workflows_never_use_the_pool(name: str) -> None:
    text = (ROOT / ".github/workflows" / name).read_text()
    assert PHY not in text and "matrix.runner" not in text


# --- the security check --------------------------------------------------------------------------------------------


def _write(tmp_path: Path, name: str, text: str) -> Path:
    (tmp_path / name).write_text(text)
    return tmp_path


SAFE = """
on: [push]
permissions:
  contents: read
jobs:
  a:
    runs-on: phy-looper
    steps: [{run: echo hi}]
"""


def test_the_repository_workflows_pass_the_pool_security_check() -> None:
    assert checker.violations(ROOT / ".github" / "workflows") == []


def test_checker_accepts_a_read_only_pool_job(tmp_path) -> None:
    assert checker.violations(_write(tmp_path, "w.yml", SAFE)) == []


@pytest.mark.parametrize("mutation,needle", [
    (lambda t: t.replace("steps: [{run: echo hi}]", "steps: [{run: \"echo '${{ secrets.TOKEN }}'\"}]"), "secrets"),
    (lambda t: t.replace("steps: [{run: echo hi}]", "steps: [{run: \"echo '${{ github.token }}'\"}]"), "github.token"),
    (lambda t: t.replace("contents: read", "contents: write"), "permissions"),
    (lambda t: t.replace("contents: read", "contents: read\n  actions: read"), "permissions"),
    (lambda t: t.replace("permissions:\n  contents: read\n", ""), "permissions"),
    (lambda t: t.replace("on: [push]", "on: [pull_request_target]"), "forbidden trigger"),
    (lambda t: t.replace("runs-on: phy-looper", "runs-on: ${{ matrix.runner }}").replace(
        "steps:", "strategy: {matrix: {runner: [phy-looper]}}\n    env: {K: '${{ secrets.K }}'}\n    steps:"), "secrets"),
])
def test_checker_rejects_what_would_hand_privileges_to_the_pool(tmp_path, mutation, needle) -> None:
    problems = checker.violations(_write(tmp_path, "w.yml", mutation(SAFE)))
    assert problems and any(needle in p for p in problems), problems


TOP_ENV = SAFE.replace("permissions:", "env:\n  K: ${{ secrets.K }}\npermissions:")


def test_checker_reports_secrets_in_top_level_env_when_a_pool_job_exists(tmp_path) -> None:
    assert any("top-level env" in p for p in checker.violations(_write(tmp_path, "w.yml", TOP_ENV)))
    assert checker.violations(_write(tmp_path, "w.yml", SAFE)) == []  # control: the same file without it
    hosted = TOP_ENV.replace("runs-on: phy-looper", "runs-on: ubuntu-24.04")  # control: no pool-capable job
    assert checker.violations(_write(tmp_path, "w.yml", hosted)) == []
    token = SAFE.replace("permissions:", "env:\n  T: ${{ github.token }}\npermissions:")
    assert any("top-level env" in p for p in checker.violations(_write(tmp_path, "w.yml", token)))
    defaults = SAFE.replace("permissions:", "defaults:\n  run:\n    shell: ${{ secrets.S }}\npermissions:")
    assert any("top-level env" in p for p in checker.violations(_write(tmp_path, "w.yml", defaults)))


def test_checker_reports_secrets_in_a_job_the_pool_job_needs(tmp_path) -> None:
    text = SAFE.replace("    runs-on: phy-looper", "    needs: [b]\n    runs-on: phy-looper") + (
        "  b:\n    runs-on: ubuntu-24.04\n    needs: [c]\n    steps: [{run: echo}]\n"
        "  c:\n    runs-on: ubuntu-24.04\n    steps: [{run: \"echo '${{ secrets.T }}'\"}]\n")
    problems = checker.violations(_write(tmp_path, "w.yml", text))
    assert any("needs job 'c'" in p for p in problems), problems
    clean = text.replace("secrets.T", "env.T")  # control: the same shape without a secret
    assert checker.violations(_write(tmp_path, "w.yml", clean)) == []
    # the read-only default token in a needed job is allowed (the route job passes it to the script)
    assert checker.violations(_write(tmp_path, "w.yml", text.replace("secrets.T", "github.token"))) == []


@pytest.mark.parametrize("trigger", ["issue_comment", "schedule", "pull_request_review", "workflow_call", "repository_dispatch"])
def test_checker_allows_only_the_expected_triggers_on_a_workflow_with_a_pool_job(tmp_path, trigger) -> None:
    problems = checker.violations(_write(tmp_path, "w.yml", SAFE.replace("on: [push]", f"on: [push, {trigger}]")))
    assert any("not allowed" in p and trigger in p for p in problems), problems
    hosted = SAFE.replace("on: [push]", f"on: [{trigger}]").replace("runs-on: phy-looper", "runs-on: ubuntu-24.04")
    assert checker.violations(_write(tmp_path, "w.yml", hosted)) == []  # control: no pool-capable job


@pytest.mark.parametrize("trigger", ["push", "pull_request", "workflow_dispatch"])
def test_checker_accepts_the_allowlisted_triggers(tmp_path, trigger) -> None:
    assert checker.violations(_write(tmp_path, "w.yml", SAFE.replace("on: [push]", f"on: [{trigger}]"))) == []


def test_checker_ignores_secrets_in_hosted_only_jobs(tmp_path) -> None:
    text = SAFE + "  b:\n    runs-on: ubuntu-24.04\n    permissions: {contents: write}\n    steps: [{run: \"echo '${{ secrets.T }}'\"}]\n"
    assert checker.violations(_write(tmp_path, "w.yml", text)) == []


@pytest.mark.parametrize("name", ["release.yml", "installed-tests.yml"])
def test_checker_keeps_release_and_installed_workflows_off_the_pool(tmp_path, name) -> None:
    assert any("hosted" in p for p in checker.violations(_write(tmp_path, name, SAFE)))
