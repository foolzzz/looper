"""Runner routing for the agent test shards: a run is all pool (4 pods) or all hosted (8 shards); every failure path is hosted."""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import re
import subprocess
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
                 "started_at": _iso(created if status == "queued" else started)}  # GitHub: queued -> started_at == created_at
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
           "labels": [runner], "created_at": _iso(minutes_ago),
           "started_at": _iso(minutes_ago if status == "queued" else minutes_ago - 0.1)}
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
    assert set(_runners(matrix)) == {PHY} and [e["shard"] for e in matrix["include"]] == list(range(1, route.PER_RUN + 1))
    assert {e["total"] for e in matrix["include"]} == {route.PER_RUN}  # the pool split


def test_a_hosted_run_is_split_by_eight_and_a_pool_run_by_four_never_mixed() -> None:
    hosted = route.hosted_matrix()
    assert [e["shard"] for e in hosted["include"]] == list(range(1, 9)) and {e["total"] for e in hosted["include"]} == {8}
    assert (route.PER_RUN, route.POD_CAP) == (4, 6)
    for fetch in (Pool([]), Pool([("in_progress", 3, 2.9)] * 8)):  # room / no room
        matrix = _decide(fetch=fetch)[0]
        assert len({e["runner"] for e in matrix["include"]}) == 1 and len({e["total"] for e in matrix["include"]}) == 1


def test_same_repo_pull_request_and_dispatch_auto_use_the_pool_when_it_has_room() -> None:
    for event in ("pull_request", "workflow_dispatch"):
        matrix, reason = _decide(event, fetch=Pool([]))
        assert _runners(matrix) == [PHY] * route.PER_RUN and "whole run on the pool" in reason
        assert route.summary_runner(matrix) == PHY


@pytest.mark.parametrize("in_flight,on_pool", [(0, True), (2, True), (3, False), (4, False), (6, False), (40, False)])
def test_the_whole_run_goes_to_the_pool_only_when_all_its_pods_fit(in_flight: int, on_pool: bool) -> None:
    matrix, reason = _decide(fetch=Pool([("in_progress", 3, 2.9)] * in_flight))
    assert on_pool == (route.POD_CAP - in_flight >= route.PER_RUN)
    if on_pool:
        assert _runners(matrix) == [PHY] * route.PER_RUN
    else:  # never a partial split: all eight shards hosted, and the summary job stays hosted
        assert _runners(matrix) == [HOSTED] * 8 and "whole run hosted" in reason
        assert route.summary_runner(matrix) == HOSTED


def test_the_summary_runner_is_the_pool_only_when_every_shard_is() -> None:
    mixed = {"include": [{"shard": 1, "total": 2, "runner": PHY}, {"shard": 2, "total": 2, "runner": HOSTED}]}
    assert route.summary_runner(mixed) == HOSTED
    assert route.summary_runner(route.pool_matrix()) == PHY and route.summary_runner(route.hosted_matrix()) == HOSTED


def test_a_run_that_routed_but_has_no_shards_yet_still_holds_its_pods() -> None:
    # The arithmetic below is written for a cap of 8 (two runs of four), passed explicitly; the default is 6.
    # Two runs routed one after the other, before either has created its shard jobs: the second must see the first.
    just_routed = {7: [_route_job("completed", finished_minutes_ago=1)]}
    matrix, reason = _decide(pod_cap=8, fetch=Pool([], runs=just_routed))
    assert _runners(matrix).count(PHY) == 4 and f"reserved {route.PER_RUN}" in reason  # 8 - 4 = 4 >= 4: still fits
    two = {7: [_route_job("completed", finished_minutes_ago=1)], 8: [_route_job("completed", finished_minutes_ago=1)]}
    assert set(_runners(_decide(pod_cap=8, fetch=Pool([], runs=two))[0])) == {HOSTED}  # 8 - 8 = 0 < 4
    # The cap is a setting: with room for exactly one more run it fits, with one pod less it does not.
    assert set(_runners(_decide(fetch=Pool([], runs=two), pod_cap=12)[0])) == {PHY}
    assert set(_runners(_decide(fetch=Pool([], runs=two), pod_cap=11)[0])) == {HOSTED}
    # Runs are not serialized: a route job still running, or still queued, reserves too.
    running = {7: [_route_job("in_progress")], 8: [_route_job("in_progress")]}
    assert set(_runners(_decide(pod_cap=8, fetch=Pool([], runs=running))[0])) == {HOSTED}
    queued = {7: [_route_job("queued")], 8: [_route_job("queued")]}
    assert set(_runners(_decide(pod_cap=8, fetch=Pool([], runs=queued))[0])) == {HOSTED}
    assert set(_runners(_decide(pod_cap=8, fetch=Pool([], runs={7: [_route_job("queued")]}))[0])) == {PHY}  # one reserves 4 of 8


def test_at_the_default_cap_a_reserved_run_sends_the_next_run_whole_to_hosted() -> None:
    # Cap 6: a run that routed and has no shards yet reserves 4, leaving 2, so the next run goes hosted in one piece.
    assert route.POD_CAP == 6
    reserved = {7: [_route_job("completed", finished_minutes_ago=1)]}
    matrix, reason = _decide(fetch=Pool([], runs=reserved))
    assert _runners(matrix) == [HOSTED] * 8 and "whole run hosted" in reason
    assert len({e["total"] for e in matrix["include"]}) == 1
    # Two review pods next to nothing else still leave room for one whole run.
    matrix, _ = _decide(fetch=Pool([("in_progress", 3, 2.9)] * 2))
    assert _runners(matrix) == [PHY] * route.PER_RUN and {e["total"] for e in matrix["include"]} == {route.PER_RUN}


def _done_pool_shards(conclusion: str = "success", runner: str = PHY) -> list[dict]:
    return [_shard("completed", runner, conclusion, minutes_ago=20, ran_minutes=15) for _ in range(route.PER_RUN)]


def _review_job(status: str = "in_progress") -> dict:
    return {"name": "Review tests", "status": status, "labels": [PHY], "created_at": _iso(10), "started_at": _iso(9.9)}


def test_a_summary_job_due_on_the_pool_holds_one_slot_until_it_exists() -> None:
    # The summary job is created only after the hosted prerequisites finish; until then the run reserves one pod.
    routed = _route_job("completed", finished_minutes_ago=25)
    waiting = {7: [routed] + _done_pool_shards()}
    assert route.pool_state(Pool([], runs=waiting), "o/r", NOW)[:2] == (0, 1)
    # With two review pods in flight the cap of 6 has 6 - 2 - 1 = 3 left: the next run goes hosted, whole.
    reviews = {8: [_review_job(), _review_job()]}
    matrix, reason = _decide(fetch=Pool([], runs={**waiting, **reviews}))
    assert _runners(matrix) == [HOSTED] * 8 and "reserved 1" in reason
    assert _runners(_decide(fetch=Pool([], runs=reviews))[0]) == [PHY] * route.PER_RUN  # control: no waiting summary
    # Once created and queued, the summary job counts as in flight through its label, not twice.
    summary = {"name": route.SUMMARY_JOB, "status": "queued", "labels": [PHY], "created_at": _iso(1), "started_at": _iso(1)}
    assert route.pool_state(Pool([], runs={7: [routed, *_done_pool_shards(), summary]}), "o/r", NOW)[:2] == (1, 0)


def test_no_summary_slot_when_the_summary_job_will_not_run_on_the_pool() -> None:
    routed = _route_job("completed", finished_minutes_ago=25)
    for jobs in (_done_pool_shards(conclusion="failure"), _done_pool_shards(runner=HOSTED),
                 _done_pool_shards()[:-1] + [_shard("in_progress", minutes_ago=20)]):
        assert route.pool_state(Pool([], runs={7: [routed] + jobs}), "o/r", NOW)[1] == 0
    # The run that is routing never reserves against itself, and a finished run reserves nothing.
    assert route.pool_state(Pool([], runs={7: [routed] + _done_pool_shards()}), "o/r", NOW, own_run="7")[1] == 0

    def finished(path: str) -> dict:
        if path.endswith("/jobs?per_page=100&filter=latest"):
            return {"jobs": [routed] + _done_pool_shards()}
        return {"workflow_runs": [{"id": 7, "status": "completed"}]}
    assert route.pool_state(finished, "o/r", NOW)[1] == 0


def test_reservations_end_when_shards_exist_or_after_the_reserve_window() -> None:
    # The arithmetic below is written for a cap of 8 (two runs of four), passed explicitly; the default is 6.
    routed = _route_job("completed", finished_minutes_ago=1)
    # Its shards exist: only the real pool jobs count (5 running -> 3 left, a run needs 4 -> hosted; 4 -> pool).
    five = {7: [routed] + [_shard("in_progress")] * 5}
    assert set(_runners(_decide(pod_cap=8, fetch=Pool([], runs=five))[0])) == {HOSTED}
    four = {7: [routed] + [_shard("in_progress")] * 4}
    assert set(_runners(_decide(pod_cap=8, fetch=Pool([], runs=four))[0])) == {PHY}
    # Hosted-only shards (a hosted dispatch) release the reservation as soon as they exist.
    hosted_only = {7: [routed, _shard("in_progress", HOSTED)], 8: [routed, _shard("in_progress", HOSTED)],
                   9: [routed, _shard("in_progress", HOSTED)]}
    assert set(_runners(_decide(pod_cap=8, fetch=Pool([], runs=hosted_only))[0])) == {PHY}
    # An old route job whose shards never appeared (the changes job failed) stops reserving.
    stale = {n: [_route_job("completed", finished_minutes_ago=route.RESERVE_MIN + 1)] for n in (7, 8, 9)}
    assert set(_runners(_decide(pod_cap=8, fetch=Pool([], runs=stale))[0])) == {PHY}


def test_the_run_that_is_routing_does_not_reserve_against_itself() -> None:
    # The arithmetic below is written for a cap of 8 (two runs of four), passed explicitly; the default is 6.
    own = {7: [_route_job("in_progress")], 6: [_route_job("in_progress")]}
    assert set(_runners(_decide(pod_cap=8, fetch=Pool([], runs=own), own_run="7")[0])) == {PHY}  # only run 6 reserves: 4 of 8
    three = {**own, 5: [_route_job("in_progress")]}
    assert set(_runners(_decide(pod_cap=8, fetch=Pool([], runs=three), own_run="7")[0])) == {HOSTED}  # runs 5 and 6 hold 8 of 8
    assert set(_runners(_decide(pod_cap=8, fetch=Pool([], runs=three), own_run="8")[0])) == {HOSTED}


def test_concurrent_runs_under_cap_six_give_lowest_run_id_the_pool_instead_of_starving_all() -> None:
    """When k PRs route simultaneously on an idle pool (cap=6, per_run=4), the earliest run_id takes the pool."""
    burst = {101: [_route_job("in_progress")], 102: [_route_job("in_progress")], 103: [_route_job("queued")]}
    m1, _ = _decide(fetch=Pool([], runs=burst), own_run="101")
    m2, _ = _decide(fetch=Pool([], runs=burst), own_run="102")
    m3, _ = _decide(fetch=Pool([], runs=burst), own_run="103")
    assert _runners(m1) == [PHY] * route.PER_RUN
    assert _runners(m2) == [HOSTED] * 8
    assert _runners(m3) == [HOSTED] * 8
    committed = sum(_runners(m).count(PHY) for m in (m1, m2, m3))
    assert committed == route.PER_RUN <= route.POD_CAP


def test_the_pool_never_gets_more_pods_than_the_cap_across_back_to_back_routes() -> None:
    """Simulate k runs routing one after another with no shard created yet: committed pods <= POD_CAP."""
    runs: dict[int, list[dict]] = {}
    committed = 0
    for run_id in range(1, 9):
        runs[run_id] = []
        matrix, _ = _decide(fetch=Pool([], runs=dict(runs)), own_run=str(run_id))
        committed += _runners(matrix).count(PHY)
        runs[run_id] = [_route_job("completed", finished_minutes_ago=1)]
    assert committed == 4 <= route.POD_CAP  # one run of four fits; every later run is hosted


def test_a_pool_shard_that_timed_out_recently_marks_the_pool_unhealthy() -> None:
    matrix, reason = _decide(fetch=Pool([], runs={1: [_shard("completed", conclusion="timed_out", minutes_ago=20)]}))
    assert set(_runners(matrix)) == {HOSTED} and "timed out" in reason
    # GitHub reports a job that exceeded timeout-minutes as "cancelled": it counts when it ran for the whole timeout.
    ran = route.SHARD_TIMEOUT_MIN
    hit = {1: [_shard("completed", conclusion="cancelled", minutes_ago=ran + 2, ran_minutes=ran)]}
    assert set(_runners(_decide(fetch=Pool([], runs=hit))[0])) == {HOSTED}
    # control: a shard cancelled early (superseded by a newer push) is not a signal
    early = {1: [_shard("completed", conclusion="cancelled", minutes_ago=20, ran_minutes=4)]}
    assert _runners(_decide(fetch=Pool([], runs=early))[0]).count(PHY) == route.PER_RUN
    ok = {1: [_shard("completed", conclusion="success", minutes_ago=20)]}  # control: a finished shard is fine
    assert _runners(_decide(fetch=Pool([], runs=ok))[0]).count(PHY) == route.PER_RUN
    old = {1: [_shard("completed", conclusion="timed_out", minutes_ago=route.LOOKBACK_MIN + 40, ran_minutes=30)]}
    assert _runners(_decide(fetch=Pool([], runs=old))[0]).count(PHY) == route.PER_RUN


def test_a_pool_shard_that_failed_at_the_test_deadline_marks_the_pool_unhealthy() -> None:
    """Main interrupts the test step before the job limit, so a slow pool shard ends as `failure`, not `timed_out`."""
    ran = route.deadline_min()
    slow = {1: [_shard("completed", conclusion="failure", minutes_ago=ran + 2, ran_minutes=ran + 1)]}
    matrix, reason = _decide(fetch=Pool([], runs=slow))
    assert set(_runners(matrix)) == {HOSTED} and "timed out" in reason
    # control: an ordinary early test failure is not a pool-health signal
    early = {1: [_shard("completed", conclusion="failure", minutes_ago=20, ran_minutes=8)]}
    assert _runners(_decide(fetch=Pool([], runs=early))[0]).count(PHY) == route.PER_RUN
    # the threshold is the job limit minus the margin the workflow step uses, not a copied number
    just_under = {1: [_shard("completed", conclusion="failure", minutes_ago=ran + 2, ran_minutes=ran - 1)]}
    assert _runners(_decide(fetch=Pool([], runs=just_under))[0]).count(PHY) == route.PER_RUN


def test_the_deadline_threshold_comes_from_the_workflow_constant() -> None:
    steps = yaml.safe_load(route.WORKFLOW.read_text(encoding="utf-8"))["jobs"]["agent-system"]["steps"]
    record = next(step for step in steps if step.get("name") == "Record the job deadline")
    assert route.interrupt_margin_min() == int(record["env"]["INTERRUPT_MARGIN_MINUTES"])
    assert route.deadline_min() == int(record["env"]["JOB_LIMIT_MINUTES"]) - route.interrupt_margin_min()
    other = Path(__file__).parent / "does-not-exist.yml"
    with pytest.raises(FileNotFoundError):
        route.deadline_min(other)


def test_pull_requests_from_bot_accounts_stay_hosted() -> None:
    matrix, reason = _decide(fetch=Pool([]), actor="dependabot[bot]")
    assert set(_runners(matrix)) == {HOSTED} and "bot" in reason
    assert _runners(_decide(fetch=Pool([]), actor="someone")[0]).count(PHY) == route.PER_RUN  # control
    assert _runners(_decide("workflow_dispatch", fetch=Pool([]), actor="dependabot[bot]")[0]).count(PHY) == route.PER_RUN


@pytest.mark.parametrize("raw,expected,warns", [
    (None, 6, 0), ("", 6, 0), ("  ", 6, 0), ("0", 0, 0), ("5", 5, 0), ("6", 6, 0), (" 4 ", 4, 0),
    ("7", 6, 1), ("16", 6, 1), ("-1", 6, 1), ("2.5", 6, 1), ("abc", 6, 1), ("٣", 6, 1),
])
def test_pod_cap_variable_accepts_only_integers_zero_to_six(raw, expected, warns) -> None:
    warnings: list[str] = []
    assert route.int_setting(raw, route.POD_CAP, "PHY_POD_CAP", warnings, 0, route.MAX_POD_CAP) == expected
    assert len(warnings) == warns


@pytest.mark.parametrize("raw,expected,warns", [
    (None, 4, 0), ("", 4, 0), ("1", 1, 0), ("8", 8, 0), ("0", 4, 1), ("9", 4, 1), ("x", 4, 1), ("-3", 4, 1),
])
def test_run_pods_variable_accepts_only_integers_one_to_eight(raw, expected, warns) -> None:
    warnings: list[str] = []
    assert route.int_setting(raw, route.PER_RUN, "PHY_RUN_PODS", warnings, 1, route.SHARDS) == expected
    assert len(warnings) == warns


def test_pod_cap_zero_sends_every_run_to_hosted_without_querying_the_pool() -> None:
    def boom(path: str):
        raise AssertionError("pod cap 0 must not call the API")
    matrix, reason = _decide(fetch=boom, pod_cap=0)
    assert _runners(matrix) == [HOSTED] * 8 and "0" in reason
    assert _runners(_decide(fetch=Pool([]), pod_cap=6)[0]).count(PHY) == 4  # the highest accepted value
    assert _runners(_decide(fetch=Pool([]), per_run=2)[0]) == [PHY] * 2  # a smaller run
    assert {e["total"] for e in _decide(fetch=Pool([]), per_run=2)[0]["include"]} == {2}
    assert set(_runners(_decide(fetch=Pool([]), per_run=8, pod_cap=7)[0])) == {HOSTED}


def test_route_command_reads_the_repository_variables_and_warns_once_per_bad_value(monkeypatch, tmp_path, capsys) -> None:
    out = tmp_path / "out"
    for key, value in {"EVENT_NAME": "pull_request", "HEAD_REPO": "o/r", "BASE_REPO": "o/r", "GITHUB_OUTPUT": str(out),
                       "PHY_POD_CAP": "0", "PHY_RUN_PODS": "99"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    assert route.main(["x", "route"]) == 0
    err = capsys.readouterr().err
    assert err.count("warning:") == 1 and "PHY_RUN_PODS" in err and "PHY_POD_CAP" not in err.split("route:")[1]
    lines = dict(line.split("=", 1) for line in out.read_text().splitlines())
    assert set(_runners(json.loads(lines["matrix"]))) == {HOSTED} and "cap is 0" in lines["reason"]
    assert lines["summary_runner"] == HOSTED and lines["pool"] == "false"


def test_only_jobs_on_the_pool_count() -> None:
    matrix, _ = _decide(fetch=Pool([("in_progress", 3, 2.9)] * 14, labels=["ubuntu-24.04"]))
    assert _runners(matrix).count(PHY) == route.PER_RUN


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
    assert _runners(matrix).count(PHY) == route.PER_RUN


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
        if name == "agent-system-result":  # the required check follows the route: the pool only if every shard is there
            assert "needs.route.outputs.summary_runner == 'phy-looper'" in job["runs-on"]  # see the summary test below
        elif name == "darwin-kernel":  # routed to mac-looper when healthy/available, else macos-15-intel
            assert job["runs-on"] == "${{ needs.route.outputs.darwin_runner || 'macos-15-intel' }}"
        elif name != "agent-system":
            assert str(job["runs-on"]).startswith(("ubuntu-", "macos-")), name  # short jobs and route stay hosted
    assert jobs["route"]["permissions"] == {"contents": "read", "actions": "read"}
    assert jobs["route"]["steps"][1]["env"]["GITHUB_TOKEN"] == "${{ github.token }}"


def test_route_decisions_are_serialized_and_the_limits_come_from_repository_variables() -> None:
    route_job = _workflow()["jobs"]["route"]
    # One group per run: a group shared by all runs keeps one WAITING job and cancelled the route job of a second run
    # dispatched at the same time.
    assert route_job["concurrency"] == {"group": "phy-route-${{ github.run_id }}", "cancel-in-progress": False}
    assert route_job["name"] == route.ROUTE_JOB  # the script finds other runs' route jobs by this name
    env = route_job["steps"][1]["env"]
    assert env["PHY_POD_CAP"] == "${{ vars.PHY_POD_CAP }}" and env["PHY_RUN_PODS"] == "${{ vars.PHY_RUN_PODS }}"
    assert env["MAC_RUNNER_CAP"] == "${{ vars.MAC_RUNNER_CAP }}"
    assert env["MAC_RUNNER_ONLINE"] == "${{ vars.MAC_RUNNER_ONLINE }}"
    assert env["MAC_HOSTED_FALLBACK"] == "${{ vars.MAC_HOSTED_FALLBACK }}"
    assert "PHY_SHARD_QUOTA" not in env and "PHY_POOL_CAP" not in env
    assert route_job["outputs"]["summary_runner"] == "${{ steps.route.outputs.summary_runner }}"
    assert route_job["outputs"]["darwin_runner"] == "${{ steps.route.outputs.darwin_runner }}"
    script = route_job["steps"][1]["run"]
    assert "${{" not in script and "vars." not in script  # values reach the script only through env
    shard = _workflow()["jobs"]["agent-system"]
    assert shard["name"].startswith(route.SHARD_JOB_PREFIX)
    assert shard["timeout-minutes"] == route.SHARD_TIMEOUT_MIN  # bounds a running pool shard; queue time is not covered
    assert _workflow()["jobs"]["darwin-kernel"]["name"] == route.DARWIN_JOB_NAME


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
    # The pool's runner image owns that directory and has Python 3.11 in it; no job step creates it any more.
    names = [step.get("name") or step.get("uses") for step in job["steps"]]
    assert not any("hostedtoolcache" in (step.get("run") or "") for step in job["steps"])
    check = job["steps"][names.index("Check that Python starts without LD_LIBRARY_PATH")]
    assert check["run"].startswith("env -u LD_LIBRARY_PATH python")


def test_every_shard_pulls_postgres_16_and_only_the_pool_honours_the_image_variable() -> None:
    image = _workflow()["jobs"]["agent-system"]["services"]["postgres"]["image"]
    # The pool's Docker daemons pull Docker Hub through the pool's own cache, so both kinds of runner name postgres:16;
    # the repository variable POOL_POSTGRES_IMAGE overrides the pool's image only (an empty variable falls through).
    assert image == "${{ matrix.runner == 'phy-looper' && vars.POOL_POSTGRES_IMAGE || 'postgres:16' }}"


def step_env(job: dict, name: str) -> dict:
    return next(step for step in job["steps"] if step.get("name") == name)["env"]


def test_every_pool_shard_puts_the_database_on_tmpfs_with_its_settings_in_an_init_script() -> None:
    job = _workflow()["jobs"]["agent-system"]
    options = job["services"]["postgres"]["options"]
    cap = "--tmpfs /var/lib/postgresql/data:size=10g --memory 13g --memory-swap 13g"
    # The tmpfs option and the memory limit are one matrix expression: every pool shard gets the identical options,
    # and no hosted shard gets them. The tmpfs is smaller than the memory limit, so a full tmpfs ends as ENOSPC in
    # the database, never as a kernel OOM kill. No per-shard disk exception remains.
    assert f"${{{{ matrix.runner == 'phy-looper' && '{cap}' || '' }}}}" in options
    assert options.count("tmpfs") == 1 and options.count("--memory ") == 1
    assert int(re.search(r"size=(\d+)g", cap).group(1)) < int(re.search(r"--memory (\d+)g", cap).group(1))
    assert "POOL_DISK_SHARD" not in yaml.safe_dump(job)
    script = next(step for step in job["steps"] if step.get("name") == "Increase PostgreSQL lock capacity")["run"]
    assert "POOL_DISK_SHARD" not in script and "df -hT" not in script
    guard = script.index('if [ "$RUNNER_LABEL" = phy-looper ]; then')
    other = script.index("\nelse\n", guard)
    for setting in ("fsync = off", "synchronous_commit = off", "full_page_writes = off", "max_wal_size = '1GB'", "max_connections = 400"):
        assert script[guard:other].count(setting) == 1 and guard < script.index(setting) < other, setting
    assert guard < script.index('"max_locks_per_transaction = 1024"') < other  # in the init script, not only ALTER SYSTEM
    assert "docker-entrypoint-initdb.d" in script[guard:other] and "ALTER SYSTEM" not in script[guard:other]
    # Hosted keeps the old ALTER SYSTEM way; the pool branch no longer carries any ALTER SYSTEM setting.
    assert other < script.index("ALTER SYSTEM SET max_locks_per_transaction = 1024")
    hosted = script[other:script.index("docker restart")]
    assert "docker-entrypoint-initdb.d" not in hosted
    # The restart empties the tmpfs, so the wait is over TCP for the final server, then the setting is asserted.
    assert script.index("docker-entrypoint-initdb.d") < script.index("docker restart") < script.index("-h 127.0.0.1")
    assert "SHOW max_locks_per_transaction" in script and '" = 1024' in script


MEMORY_STAT_LINE = (
    'echo "$1 memory.stat: anon=$(cg_field "$2" memory.stat anon) file=$(cg_field "$2" memory.stat file) '
    'shmem=$(cg_field "$2" memory.stat shmem) file_mapped=$(cg_field "$2" memory.stat file_mapped) '
    'file_dirty=$(cg_field "$2" memory.stat file_dirty) '
    'file_writeback=$(cg_field "$2" memory.stat file_writeback) events: high=$(cg_field "$2" memory.events high) '
    'max=$(cg_field "$2" memory.events max) oom=$(cg_field "$2" memory.events oom) '
    'oom_kill=$(cg_field "$2" memory.events oom_kill)"'
)


def _memory_report_run() -> str:
    job = _workflow()["jobs"]["agent-system"]
    step = next(step for step in job["steps"] if step.get("name") == "Report the pool shard's memory use")
    return step["run"]


def _mem_stat_snippet(run: str) -> str:
    # The body of the single-quoted MEM_STAT string; the YAML block scalar strips the step's indentation, so both
    # the opening line and the line that is only the closing quote start at column 0.
    match = re.search(r"MEM_STAT='\n(?P<body>.*?)\n'$", run, re.DOTALL | re.MULTILINE)
    assert match, "the MEM_STAT snippet must stay a single-quoted POSIX sh block"
    return match.group("body")


def test_the_memory_report_prints_a_memory_stat_breakdown_for_both_cgroups() -> None:
    run = _memory_report_run()
    # One memory.stat line per cgroup: the job's own cgroup and the database container's.
    assert 'sh -c "$MEM_STAT" sh job /sys/fs/cgroup || true' in run
    assert 'docker exec "$PG_ID" sh -c "$MEM_STAT" sh "database container" /sys/fs/cgroup || true' in run
    assert MEMORY_STAT_LINE in run  # the exact fields, in order, numbers only
    # Every lookup degrades to n/a, and every report call (both breakdown lines included) is guarded.
    assert "value=n/a" in run
    assert run.count("|| true") >= 4
    # The disk exception's data-directory reporting is gone with the exception itself.
    assert "du -sm" not in run and "data dir" not in run


def test_the_memory_stat_snippet_prints_the_documented_line(tmp_path: Path) -> None:
    (tmp_path / "memory.stat").write_text(
        "anon 111\nfile 222\nshmem 333\nfile_mapped 444\nfile_dirty 555\nfile_writeback 666\n")
    (tmp_path / "memory.events").write_text("high 1\nmax 2\noom 3\noom_kill 4\n")
    result = subprocess.run(
        ["sh", "-c", _mem_stat_snippet(_memory_report_run()), "sh", "database container", str(tmp_path)],
        capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert re.fullmatch(
        r"database container memory\.stat: anon=111 file=222 shmem=333 file_mapped=444 "
        r"file_dirty=555 file_writeback=666 events: high=1 max=2 oom=3 oom_kill=4",
        result.stdout.strip())


def test_the_memory_stat_snippet_degrades_to_n_a_when_a_file_is_missing(tmp_path: Path) -> None:
    result = subprocess.run(
        ["sh", "-c", _mem_stat_snippet(_memory_report_run()), "sh", "job", str(tmp_path)],
        capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == (
        "job memory.stat: anon=n/a file=n/a shmem=n/a file_mapped=n/a file_dirty=n/a file_writeback=n/a "
        "events: high=n/a max=n/a oom=n/a oom_kill=n/a")


def test_only_hosted_shards_install_the_postgresql_client_and_every_shard_puts_it_on_path() -> None:
    job = _workflow()["jobs"]["agent-system"]
    # The pool's runner image has postgresql-client-16, make and LANG=C.UTF-8; hosted images lack only the client.
    assert "LANG" not in job["env"]  # a job-level LANG would change hosted shards too
    assert not any("LANG=" in (step.get("run") or "") or "make" in (step.get("run") or "").split() for step in job["steps"])
    install = next(step for step in job["steps"] if step.get("name") == "Install PostgreSQL clients matching the service")
    assert install["env"]["RUNNER_LABEL"] == "${{ matrix.runner }}"
    run = install["run"]
    assert run.index('if [ "$RUNNER_LABEL" != phy-looper ]; then') < run.index("apt-get install --yes postgresql-client-16") < run.index("fi")
    assert run.index("fi") < run.index('echo "/usr/lib/postgresql/16/bin" >> "$GITHUB_PATH"')


def test_shards_take_their_split_from_the_matrix() -> None:
    job = _workflow()["jobs"]["agent-system"]
    assert job["env"]["LOOPER_TEST_SHARD"] == "${{ matrix.shard }}/${{ matrix.total }}"
    assert "/8" not in json.dumps(job["env"]) and "/8" not in job["name"]
    default = json.loads(re.search(r"\|\| '(\{.*\})'\) \}\}", job["strategy"]["matrix"]).group(1))
    assert default == route.hosted_matrix()  # the fallback when the route job gave no matrix is the hosted split


def test_the_summary_job_follows_the_route_and_a_watchdog_covers_a_lost_pool() -> None:
    jobs = _workflow()["jobs"]
    summary = jobs["agent-system-result"]
    assert "route" in summary["needs"]
    # The summary job runs after a cancel or a failure too (always()), so it may use the pool only when the pool shards
    # SUCCEEDED; otherwise it would wait in a lost pool's queue.
    assert summary["if"] == "always()"
    assert summary["runs-on"] == ("${{ (needs.route.outputs.summary_runner == 'phy-looper' && "
                                  "needs.agent-system.result == 'success') && 'phy-looper' || 'ubuntu-24.04' }}")
    assert summary["timeout-minutes"] == 5
    dog = jobs["pool-watchdog"]
    assert dog["runs-on"] == "ubuntu-24.04"  # hosted: it must run when the pool is gone
    assert dog["needs"] == ["route", "changes"]  # starts when the shards are created, not behind slow hosted jobs
    assert "needs.route.outputs.pool == 'true'" in dog["if"] and "needs.changes.result == 'success'" in dog["if"]
    assert dog["permissions"] == {"contents": "read", "actions": "read"}
    assert dog["timeout-minutes"] >= route.WATCH_QUEUE_MIN + route.SHARD_TIMEOUT_MIN + route.WATCH_MARGIN_MIN
    assert dog["steps"][-1]["run"] == "python3 scripts/ci/phy_route.py watchdog"
    assert dog["steps"][-1]["env"]["GITHUB_TOKEN"] == "${{ github.token }}"


# --- the watchdog ---------------------------------------------------------------------------------------------------


def _pjob(name: str, status: str, created: float, started: float | None, runner: str = PHY) -> dict:
    # GitHub's real shape: a queued job's started_at is its created_at, not null.
    began = created if status == "queued" else started
    return {"name": name, "status": status, "labels": [runner], "created_at": _iso(created),
            "started_at": _iso(began) if began is not None else None}


SHARD_NAME = f"{route.SHARD_JOB_PREFIX} (shard 1/4)"


def test_watchdog_fails_when_a_pool_job_stays_queued_too_long() -> None:
    limit = route.WATCH_QUEUE_MIN
    queued = _pjob(SHARD_NAME, "queued", limit + 1, None)
    assert queued["started_at"] == queued["created_at"]  # the real shape: this is what the old logic mistook for a start
    verdict, message = route.watchdog_verdict([queued], NOW)
    assert verdict == "fail" and "runner=hosted" in message
    assert route.watchdog_verdict([_pjob(SHARD_NAME, "queued", limit - 1, None)], NOW)[0] == "wait"  # control
    # A job that finished without ever running (cancelled while queued) has no steps and no start either.
    never_ran = {**_pjob(SHARD_NAME, "completed", limit + 1, None), "steps": [], "conclusion": "cancelled"}
    assert route._started(never_ran) is None
    ran = {**_pjob(SHARD_NAME, "completed", 20, 19), "steps": [{"name": "x"}]}
    assert route._started(ran) is not None


def test_watchdog_fails_when_a_started_pool_job_outlives_its_timeout_plus_margin_and_measures_from_its_start() -> None:
    limit = route.SHARD_TIMEOUT_MIN + route.WATCH_MARGIN_MIN
    assert route.watchdog_verdict([_pjob(SHARD_NAME, "in_progress", limit + 14, limit + 1)], NOW)[0] == "fail"
    # a job that waited 14 min and has run 20 is healthy even though its age is over the limit
    assert route.watchdog_verdict([_pjob(SHARD_NAME, "in_progress", limit + 14, 20)], NOW)[0] == "wait"


def test_watchdog_watches_only_pool_shards_and_is_done_when_they_have_all_finished() -> None:
    finished = _pjob(SHARD_NAME, "completed", 20, 19)
    assert route.watchdog_verdict([finished], NOW)[0] == "done"  # no need to wait for the summary or hosted jobs
    assert route.watchdog_verdict([finished, _pjob(SHARD_NAME, "in_progress", 5, 4)], NOW)[0] == "wait"
    # The summary job (also named like the check) and hosted jobs never count, however long they sit in a queue.
    old_summary = _pjob(route.SUMMARY_JOB, "queued", 90, None)
    old_hosted = _pjob("Dashboard tests", "queued", 90, None, runner=HOSTED)
    assert route.watchdog_verdict([finished, old_summary, old_hosted], NOW)[0] == "done"
    assert route.watchdog_verdict([old_hosted], NOW)[0] == "wait"  # shards not created yet: still within the window
    assert route.watchdog_verdict([old_hosted], NOW, route.WATCH_APPEAR_MIN + 1)[0] == "done"  # skipped shards: stop


def test_watchdog_loop_reports_a_lost_pool_and_tolerates_an_api_that_fails() -> None:
    sleeps: list[float] = []
    stuck = [_pjob(SHARD_NAME, "queued", route.WATCH_QUEUE_MIN + 1, None)]
    assert route.watchdog(lambda path: {"jobs": stuck}, "o/r", "1", sleeps.append, lambda: NOW) == 1
    healthy = iter([[_pjob(SHARD_NAME, "in_progress", 5, 4)], [_pjob(SHARD_NAME, "completed", 6, 5)]])
    assert route.watchdog(lambda path: {"jobs": next(healthy)}, "o/r", "1", sleeps.append, lambda: NOW) == 0
    assert sleeps == [route.WATCH_POLL_SECONDS]
    # no shard jobs ever appear: the loop ends after the appear window instead of waiting for its own timeout
    sleeps.clear()
    assert route.watchdog(lambda path: {"jobs": []}, "o/r", "1", sleeps.append, lambda: NOW) == 0
    assert len(sleeps) * route.WATCH_POLL_SECONDS / 60 <= route.WATCH_APPEAR_MIN + 1

    def failing(path: str):
        raise OSError("api down")
    sleeps.clear()
    assert route.watchdog(failing, "o/r", "1", sleeps.append, lambda: NOW) == 0  # an API error is not a lost pool
    assert len(sleeps) == route.WATCH_ERRORS_BEFORE_GIVING_UP - 1


def test_the_route_sees_a_queued_pool_job_as_waiting_with_the_real_shape() -> None:
    # The arithmetic below is written for a cap of 8 (two runs of four), passed explicitly; the default is 6.
    # Four shards queued for 20 min on the pool (started_at == created_at, as GitHub reports it): the next run must
    # not be sent to the pool. The old logic read started_at as a start and saw a wait of 0.
    queued = Pool([("queued", 20, None)] * 4)
    assert queued("/repos/o/r/actions/runs/1/jobs?per_page=100&filter=latest")["jobs"][0]["started_at"] == _iso(20)
    matrix, reason = _decide(pod_cap=8, fetch=queued)
    assert set(_runners(matrix)) == {HOSTED} and "pool unhealthy" in reason
    assert set(_runners(_decide(pod_cap=8, fetch=Pool([("queued", 2, None)] * 4))[0])) == {PHY}  # control: a short wait is healthy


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


# --- macOS hybrid routing (mac-looper / macos-15-intel) ------------------------------------------------------------


def _pick_darwin(event="pull_request", head="o/r", base="o/r", requested="auto", fetch=None, **kwargs):
    return route.pick_darwin_runner(event, head, base, requested, fetch, NOW, **kwargs)


def _mac_job(
    status: str = "in_progress",
    *,
    minutes_ago: float = 3.0,
    started_minutes_ago: float | None = 2.9,
    conclusion: str | None = None,
    ran_minutes: float | None = None,
    labels: list[str] | None = None,
    runner_name: str = "",
) -> dict:
    began = minutes_ago if status == "queued" else started_minutes_ago
    job: dict = {
        "name": route.DARWIN_JOB_NAME,
        "status": status,
        "conclusion": conclusion,
        "labels": [route.MAC_RUNNER] if labels is None else labels,
        "runner_name": runner_name,
        "created_at": _iso(minutes_ago),
        "started_at": _iso(began) if began is not None else None,
    }
    if ran_minutes is not None and began is not None:
        job["completed_at"] = _iso(began - ran_minutes)
    return job


def test_darwin_runner_falls_back_without_api_call_when_ineligible() -> None:
    def boom(path: str):
        raise AssertionError("ineligible darwin routing must not call the API")

    # Fork PR
    runner, reason = _pick_darwin(head="fork/r", fetch=boom, mac_cap=1, mac_online="1")
    assert runner == route.DEFAULT_MAC_HOSTED and "fork" in reason

    # Bot actor
    runner, reason = _pick_darwin(actor="dependabot[bot]", fetch=boom, mac_cap=1, mac_online="1")
    assert runner == route.DEFAULT_MAC_HOSTED and "bot" in reason

    # Unsupported event
    runner, reason = _pick_darwin(event="push", fetch=boom, mac_cap=1, mac_online="1")
    assert runner == route.DEFAULT_MAC_HOSTED and "push" in reason

    # Forced hosted dispatch
    runner, reason = _pick_darwin(event="workflow_dispatch", head="", requested="hosted", fetch=boom, mac_cap=1, mac_online="1")
    assert runner == route.DEFAULT_MAC_HOSTED and "hosted" in reason

    # Cap unset / 0
    runner, reason = _pick_darwin(fetch=boom, mac_cap=0, mac_online="1")
    assert runner == route.DEFAULT_MAC_HOSTED and "cap" in reason

    # Offline flag
    for offline in ("0", "false", " FALSE "):
        runner, reason = _pick_darwin(fetch=boom, mac_cap=1, mac_online=offline)
        assert runner == route.DEFAULT_MAC_HOSTED and "offline" in reason


def test_darwin_runner_uses_mac_looper_when_idle_and_healthy() -> None:
    for event, head in (("pull_request", "o/r"), ("workflow_dispatch", "")):
        runner, reason = _pick_darwin(event, head=head, fetch=Pool([]), mac_cap=1, mac_online="1")
        assert runner == route.MAC_RUNNER and "available" in reason

    # Unset MAC_RUNNER_ONLINE with MAC_RUNNER_CAP=1 treats the runner as online.
    runner, reason = _pick_darwin(fetch=Pool([]), mac_cap=1, mac_online="")
    assert runner == route.MAC_RUNNER and "available" in reason

    # Jobs on other runners (ubuntu / phy-looper / macos-15-intel) do not consume mac-looper capacity.
    other_jobs = {
        1: [
            _mac_job("in_progress", labels=[HOSTED]),
            _mac_job("in_progress", labels=[PHY]),
            _mac_job("in_progress", labels=[route.DEFAULT_MAC_HOSTED]),
        ]
    }
    runner, reason = _pick_darwin(fetch=Pool([], runs=other_jobs), mac_cap=1, mac_online="1")
    assert runner == route.MAC_RUNNER and "available" in reason


def test_darwin_runner_falls_back_when_mac_looper_is_busy() -> None:
    busy_by_label = {1: [_mac_job("in_progress")]}
    runner, reason = _pick_darwin(fetch=Pool([], runs=busy_by_label), mac_cap=1, mac_online="1")
    assert runner == route.DEFAULT_MAC_HOSTED and "full" in reason

    # Also detects jobs by runner_name prefix even if labels omit mac-looper.
    busy_by_name = {1: [_mac_job("in_progress", labels=["self-hosted", "macOS"], runner_name="mac-looper-m4")]}
    runner, reason = _pick_darwin(fetch=Pool([], runs=busy_by_name), mac_cap=1, mac_online="1")
    assert runner == route.DEFAULT_MAC_HOSTED and "full" in reason

    # With cap=2 and 1 in flight, a second job fits.
    runner, reason = _pick_darwin(fetch=Pool([], runs=busy_by_label), mac_cap=2, mac_online="1")
    assert runner == route.MAC_RUNNER and "available" in reason


def test_darwin_runner_falls_back_when_mac_looper_is_unhealthy() -> None:
    # Queued longer than MAC_UNHEALTHY_WAIT_MIN (2 min) -> unhealthy
    slow_queued = {1: [_mac_job("queued", minutes_ago=route.MAC_UNHEALTHY_WAIT_MIN + 0.5)]}
    runner, reason = _pick_darwin(fetch=Pool([], runs=slow_queued), mac_cap=2, mac_online="1")
    assert runner == route.DEFAULT_MAC_HOSTED and "unhealthy" in reason

    # Completed job that waited > 2 min within LOOKBACK_MIN -> unhealthy
    slow_started = {1: [_mac_job("completed", minutes_ago=10, started_minutes_ago=10 - route.MAC_UNHEALTHY_WAIT_MIN - 0.5,
                                 conclusion="success", ran_minutes=1)]}
    runner, reason = _pick_darwin(fetch=Pool([], runs=slow_started), mac_cap=1, mac_online="1")
    assert runner == route.DEFAULT_MAC_HOSTED and "unhealthy" in reason

    # Timed-out job within LOOKBACK_MIN -> unhealthy
    timed_out = {1: [_mac_job("completed", minutes_ago=10, started_minutes_ago=9.9, conclusion="timed_out", ran_minutes=5)]}
    runner, reason = _pick_darwin(fetch=Pool([], runs=timed_out), mac_cap=1, mac_online="1")
    assert runner == route.DEFAULT_MAC_HOSTED and "unhealthy" in reason

    # Cancelled after running the full DARWIN_TIMEOUT_MIN -> unhealthy
    cancelled_at_limit = {1: [_mac_job("completed", minutes_ago=route.DARWIN_TIMEOUT_MIN + 2,
                                       started_minutes_ago=route.DARWIN_TIMEOUT_MIN + 1.9,
                                       conclusion="cancelled", ran_minutes=route.DARWIN_TIMEOUT_MIN)]}
    runner, reason = _pick_darwin(fetch=Pool([], runs=cancelled_at_limit), mac_cap=1, mac_online="1")
    assert runner == route.DEFAULT_MAC_HOSTED and "unhealthy" in reason

    # Controls: fast start, early cancellation, or ordinary test failure do not mark unhealthy.
    early_cancel = {1: [_mac_job("completed", minutes_ago=10, started_minutes_ago=9.5, conclusion="cancelled", ran_minutes=2)]}
    assert _pick_darwin(fetch=Pool([], runs=early_cancel), mac_cap=1, mac_online="1")[0] == route.MAC_RUNNER
    test_fail = {1: [_mac_job("completed", minutes_ago=10, started_minutes_ago=9.5, conclusion="failure", ran_minutes=3)]}
    assert _pick_darwin(fetch=Pool([], runs=test_fail), mac_cap=1, mac_online="1")[0] == route.MAC_RUNNER


def test_darwin_runner_falls_back_on_api_error_and_respects_custom_fallback() -> None:
    def failing(path: str):
        raise OSError("api down")

    runner, reason = _pick_darwin(fetch=failing, mac_cap=1, mac_online="1", hosted_fallback="macos-15-large")
    assert runner == "macos-15-large" and "unavailable" in reason
    assert _pick_darwin(fetch=None, mac_cap=1, mac_online="1")[0] == route.DEFAULT_MAC_HOSTED

    # Invalid fallback values are ignored in favour of DEFAULT_MAC_HOSTED.
    warnings: list[str] = []
    assert route.mac_hosted_fallback("macos-15-intel", warnings) == "macos-15-intel"
    assert route.mac_hosted_fallback("macos-15.1", warnings) == "macos-15.1"
    assert route.mac_hosted_fallback("", warnings) == route.DEFAULT_MAC_HOSTED
    assert warnings == []
    assert route.mac_hosted_fallback("ubuntu-24.04", warnings) == route.DEFAULT_MAC_HOSTED
    assert route.mac_hosted_fallback("macos-15 bad", warnings) == route.DEFAULT_MAC_HOSTED
    assert len(warnings) == 2


def test_route_command_outputs_darwin_runner_and_reuses_api_scan(monkeypatch, tmp_path) -> None:
    out = tmp_path / "out"
    fake = Pool([], runs={1: [_shard("completed", conclusion="success", minutes_ago=10, ran_minutes=2)]})
    monkeypatch.setattr(route, "github_fetch", lambda token: fake)
    for key, value in {
        "EVENT_NAME": "pull_request",
        "HEAD_REPO": "o/r",
        "BASE_REPO": "o/r",
        "GITHUB_TOKEN": "tok",
        "GITHUB_OUTPUT": str(out),
        "PHY_POD_CAP": "6",
        "MAC_RUNNER_CAP": "1",
        "MAC_RUNNER_ONLINE": "1",
        "MAC_HOSTED_FALLBACK": "macos-15-intel",
    }.items():
        monkeypatch.setenv(key, value)

    assert route.main(["x", "route"]) == 0
    lines = dict(line.split("=", 1) for line in out.read_text().splitlines())
    assert lines["darwin_runner"] == route.MAC_RUNNER
    assert "available" in lines["darwin_reason"]
    assert lines["pool"] == "true"
    # pool_state and mac_state share one cached fetch pass: each API path is requested once.
    assert len(fake.calls) == len(set(fake.calls))
