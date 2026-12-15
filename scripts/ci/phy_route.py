#!/usr/bin/env python3
"""Decide which runner each agent-test shard uses: the self-hosted `phy-looper` pool or a hosted runner.

Runs on a HOSTED runner (it must work when the pool is down) and prints a matrix for `strategy.matrix`.
Every failure path ends in "all hosted". Fork pull requests get hosted runners from this script and make no API call.
This is a scheduling rule for our own runs, not an access boundary: a pull request runs the workflow and scripts it
carries, so who may run code on the pool is decided by the repository's approval setting for outside contributors
(see docs/ci-runner-pool.md, "Who can run code on the pool").

    phy_route.py route   -> GITHUB_OUTPUT lines (matrix=..., reason=..., darwin_runner=..., darwin_reason=...)
    phy_route.py workers -> pytest worker count for the current runner, from the cgroup CPU limit
    phy_route.py watchdog -> (hosted job of a pool run) exit 1 when a pool job is stuck queued or never finishes
"""

from __future__ import annotations

import datetime as dt
import json
import math
import os
import re
import sys
import urllib.request
from pathlib import Path
from typing import Callable

HOSTED = "ubuntu-24.04"
PHY = "phy-looper"
MAC_RUNNER = "mac-looper"
DEFAULT_MAC_HOSTED = "macos-15-intel"
MAC_HOSTED_RE = re.compile(r"^macos-[\w.-]+$")
MAX_MAC_RUNNER_CAP = 8
MAC_RUNNER_CAP_DEFAULT = 0
MAC_UNHEALTHY_WAIT_MIN = 2  # fast fallback when a local Mac runner goes offline or sleeps
DARWIN_JOB_NAME = "macOS kernel sandbox tests"
DARWIN_TIMEOUT_MIN = 45  # timeout-minutes of the darwin-kernel job
SHARDS = 8  # shards of a hosted run: split by 8, pytest -n auto
# A pool run is split by PER_RUN (default 4): fewer pods, each with -n 12. Measured on one branch head, the pool's
# node limit is the disk the databases write to, not CPU; with the database data directory in memory (the pool's
# shards do this) one run of 4 pods took about 15 min; two runs at once (about 23.5 min) do not fit under the cap of
# 6, so a second run goes hosted. A run is ALL-OR-NOTHING:
# one shard left on a hosted runner would make the hosted queue decide the run's wall clock again.
# Both limits come from the repository variables PHY_POD_CAP (0..MAX_POD_CAP) and PHY_RUN_PODS (1..SHARDS); these
# are the defaults for an unset or invalid value. PHY_POD_CAP=0 sends every run to hosted runners.
MAX_POD_CAP = 6  # the scale set's own maximum (maxRunners), sized by the node's memory, see the docs
POD_CAP = 6  # pool jobs (queued or running, any run or workflow) allowed at once: one run of four, plus review pods
PER_RUN = 4  # pool shards (and pods) of ONE run; the pool split is by this number
UNHEALTHY_WAIT_MIN = 5  # a pool job that waited longer than this marks the pool unhealthy
LOOKBACK_MIN = 30
# A run whose route job finished less than this long ago, and whose shard jobs do not exist yet, still holds QUOTA
# pool slots: the shards appear only after the other prerequisite jobs finish.
RESERVE_MIN = 10
ROUTE_JOB = "Pick shard runners"  # the route job's name in python-tests.yml
SHARD_JOB_PREFIX = "Agent system tests"
SUMMARY_JOB = "Agent system tests"  # the required check; it runs on the pool when every shard does
# A pool shard that hit its timeout means the pool is over-committed or stuck. GitHub reports a job that exceeded
# `timeout-minutes` as "cancelled", so a cancelled job counts only when it ran for nearly the whole timeout; a shard
# cancelled early by a newer push is not a signal.
SHARD_TIMEOUT_MIN = 35  # timeout-minutes of the agent-system job
POOL_FALLBACK_WORKERS = 4  # the worker count on the pool when the cgroup limit cannot be read (hosted runners: 4)
# The watchdog (a hosted job of a pool run) fails the run when a pool job does not make progress: queued longer than
# WATCH_QUEUE_MIN, or created more than SHARD_TIMEOUT_MIN + WATCH_MARGIN_MIN ago and still not finished.
WATCH_QUEUE_MIN = 15
WATCH_MARGIN_MIN = 5
# The watchdog starts when the shards are about to be created; a pool run whose shard jobs do not show up within this
# long has nothing to watch (the shards were skipped), and the watchdog ends instead of waiting out its own timeout.
WATCH_APPEAR_MIN = 5
WATCH_POLL_SECONDS = 30
WATCH_ERRORS_BEFORE_GIVING_UP = 10
MAX_RUNS = 60  # bound on API fan-out; more active runs than this means the pool is busy anyway

Fetch = Callable[[str], dict]


def hosted_matrix() -> dict:
    return {"include": [{"shard": n, "total": SHARDS, "runner": HOSTED} for n in range(1, SHARDS + 1)]}


def pool_matrix(per_run: int = PER_RUN) -> dict:
    return {"include": [{"shard": n, "total": per_run, "runner": PHY} for n in range(1, per_run + 1)]}


def summary_runner(matrix: dict) -> str:
    """The summary job (required check) goes to the pool only when every shard does."""
    return PHY if all(entry["runner"] == PHY for entry in matrix["include"]) else HOSTED


def _parse(ts: str | None) -> dt.datetime | None:
    return dt.datetime.fromisoformat(ts.replace("Z", "+00:00")) if ts else None


def _started(job: dict) -> dt.datetime | None:
    """When the job really started, or None. GitHub reports a QUEUED job's `started_at` equal to its `created_at`
    (not null), so the status decides; a job that finished without ever running has no steps and no start."""
    status = job.get("status")
    if status in ("queued", "waiting", "pending"):
        return None
    if status == "completed" and not job.get("steps", [None]):
        return None
    return _parse(job.get("started_at"))


WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "python-tests.yml"


def interrupt_margin_min(workflow: Path = WORKFLOW) -> int:
    """INTERRUPT_MARGIN_MINUTES of the "Record the job deadline" step: the single source for how long before the job
    limit the test step is interrupted. Raises when it cannot be read; the route step then falls back to hosted."""
    match = re.search(r"^\s*INTERRUPT_MARGIN_MINUTES:\s*(\d+)\s*$", workflow.read_text(encoding="utf-8"), re.M)
    if match is None:
        raise RuntimeError(f"INTERRUPT_MARGIN_MINUTES not found in {workflow.name}")
    return int(match.group(1))


def deadline_min(workflow: Path = WORKFLOW) -> int:
    """Minutes into the job at which the test step is interrupted (the job limit minus the margin)."""
    return SHARD_TIMEOUT_MIN - interrupt_margin_min(workflow)


def _hit_timeout(job: dict, started: dt.datetime | None) -> bool:
    """A pool shard that ran into its limit. Main's test step is interrupted `interrupt_margin_min` before the job
    limit and killed shortly after, so a slow shard ends as `failure` (not `timed_out`): a failure whose run time
    reached the interrupt deadline counts too. An ordinary early failure is a test result, not a pool signal."""
    conclusion = job.get("conclusion")
    if conclusion == "timed_out":
        return True
    done = _parse(job.get("completed_at"))
    if conclusion == "failure":
        return (started is not None and done is not None
                and (done - started).total_seconds() >= deadline_min() * 60)
    return (conclusion == "cancelled" and started is not None and done is not None
            and (done - started).total_seconds() >= (SHARD_TIMEOUT_MIN - 1) * 60)


def int_setting(raw: str | None, default: int, name: str, warnings: list[str], low: int, high: int) -> int:
    """A repository-variable value: an integer low..high. Unset is the default; anything else invalid warns once."""
    text = (raw or "").strip()
    if not text:
        return default
    if text.isascii() and text.isdigit() and low <= int(text) <= high:
        return int(text)
    warnings.append(f"{name}={text[:20]!r} is not an integer {low}..{high}; using the default {default}")
    return default


def _fetch_runs(fetch: Fetch, repo: str, now: dt.datetime) -> dict[int, str]:
    """Active and recent workflow runs within LOOKBACK_MIN (run id -> status)."""
    since = (now - dt.timedelta(minutes=LOOKBACK_MIN)).strftime("%Y-%m-%dT%H:%M:%SZ")
    runs: dict[int, str] = {}  # run id -> the run's status ("" when the API gave none)
    for status in ("queued", "in_progress"):
        for run in fetch(f"/repos/{repo}/actions/runs?status={status}&per_page=100")["workflow_runs"]:
            runs[run["id"]] = run.get("status") or ""
    for run in fetch(f"/repos/{repo}/actions/runs?created=%3E%3D{since}&per_page=100")["workflow_runs"]:
        runs.setdefault(run["id"], run.get("status") or "")
    if len(runs) > MAX_RUNS:
        raise RuntimeError(f"{len(runs)} active runs; not scanning them all")
    return runs


def _cached_fetch(fetch: Fetch) -> Fetch:
    """Memoize API responses (and errors) for one `route` invocation so pool and Mac checks share one scan."""
    cache: dict[str, tuple[bool, object]] = {}

    def cached(path: str) -> dict:
        if path in cache:
            ok, payload = cache[path]
            if ok:
                return payload  # type: ignore[return-value]
            raise payload  # type: ignore[misc]
        try:
            data = fetch(path)
        except Exception as exc:
            cache[path] = (False, exc)
            raise
        cache[path] = (True, data)
        return data

    return cached


def pool_state(fetch: Fetch, repo: str, now: dt.datetime, own_run: str = "",
               per_run: int = PER_RUN) -> tuple[int, int, float, int]:
    """(pool jobs queued or running, slots reserved by runs that routed but have no shards yet (per_run each) and by
    runs whose summary job is due on the pool but not created yet (1 each), longest start wait in minutes within the
    lookback, pool shards that timed out within the lookback)."""
    runs = _fetch_runs(fetch, repo, now)
    in_flight, reserved, longest, timed_out = 0, 0, 0.0, 0
    own_run_id = int(own_run) if str(own_run).isdigit() else None
    window = now - dt.timedelta(minutes=LOOKBACK_MIN)
    for run_id in runs:
        jobs = fetch(f"/repos/{repo}/actions/runs/{run_id}/jobs?per_page=100&filter=latest")["jobs"]
        shards_exist = any(str(job.get("name", "")).startswith(SHARD_JOB_PREFIX) for job in jobs)
        if str(run_id) != str(own_run) and runs[run_id] != "completed" and _summary_due_on_pool(jobs):
            reserved += 1
        # Deterministic tie-break by run_id: only an earlier run (run_id < own_run) reserves pool slots before its
        # shards exist, so concurrent pushes on an idle pool (cap=6, per_run=4) never mutually yield to hosted.
        earlier_route = own_run_id is None or int(run_id) < own_run_id
        for job in jobs:
            if str(run_id) != str(own_run) and earlier_route and not shards_exist and job.get("name") == ROUTE_JOB:
                done = _parse(job.get("completed_at"))
                # A route job that is still queued on a crowded hosted pool counts too: runs are not serialized,
                # so this is how two runs routed together see each other.
                if job["status"] in ("in_progress", "queued") or (
                        job["status"] == "completed" and done and done >= now - dt.timedelta(minutes=RESERVE_MIN)):
                    reserved += per_run
            if PHY not in job.get("labels", []):
                continue
            created = _parse(job.get("created_at"))
            started = _started(job)
            if job["status"] in ("queued", "in_progress", "waiting", "pending"):
                in_flight += 1
            # A shard that ran into its timeout was created at least SHARD_TIMEOUT_MIN ago, so a timeout counts by when
            # the job finished; a start wait counts by when the job was created.
            finished = _parse(job.get("completed_at"))
            if _hit_timeout(job, started) and ((finished is not None and finished >= window) or (
                    finished is None and created is not None and created >= window)):
                timed_out += 1
            if created is None or created < window:
                continue
            end = started or (_parse(job.get("completed_at")) if job["status"] == "completed" else None) or now
            longest = max(longest, (end - created).total_seconds() / 60)
    return in_flight, reserved, longest, timed_out


def decide(event: str, head_repo: str, base_repo: str, requested: str, fetch: Fetch | None,
           now: dt.datetime | None = None, *, actor: str = "", own_run: str = "",
           per_run: int = PER_RUN, pod_cap: int = POD_CAP) -> tuple[dict, str]:
    """Return (matrix, reason). `fetch` is only called when the answer depends on the pool."""
    if event == "pull_request" and head_repo != base_repo:
        return hosted_matrix(), "fork pull request: hosted"
    if event not in ("pull_request", "workflow_dispatch"):
        return hosted_matrix(), f"event {event}: hosted"
    if event == "pull_request" and actor.endswith("[bot]"):
        return hosted_matrix(), "pull request opened by a bot account: hosted"
    mode = requested if event == "workflow_dispatch" else "auto"
    if mode == "hosted":
        return hosted_matrix(), "dispatch runner=hosted"
    if mode == "phy":
        return pool_matrix(per_run), "dispatch runner=phy"
    if mode != "auto":
        return hosted_matrix(), f"unknown runner input {mode!r}: hosted"
    if pod_cap == 0:
        return hosted_matrix(), "pool pod cap is 0: hosted"
    try:
        in_flight, reserved, longest, timed_out = pool_state(
            fetch, base_repo, now or dt.datetime.now(dt.timezone.utc), own_run, per_run)
    except Exception as exc:  # any failure to learn the pool state means hosted
        return hosted_matrix(), f"pool state unavailable ({type(exc).__name__}): hosted"
    if longest > UNHEALTHY_WAIT_MIN:
        return hosted_matrix(), f"pool unhealthy (a job waited {longest:.1f} min > {UNHEALTHY_WAIT_MIN}): hosted"
    if timed_out:
        return hosted_matrix(), f"pool unhealthy ({timed_out} pool shard(s) timed out in the last {LOOKBACK_MIN} min): hosted"
    room = pod_cap - in_flight - reserved
    detail = f"pool in flight {in_flight}, reserved {reserved}, cap {pod_cap}, longest wait {longest:.1f} min"
    if room >= per_run:  # all or nothing: a run never mixes the two splits
        return pool_matrix(per_run), f"{detail}: whole run on the pool ({per_run} shards)"
    return hosted_matrix(), f"{detail}: room for {max(room, 0)}, run needs {per_run}: whole run hosted"


def mac_hosted_fallback(raw: str | None, warnings: list[str] | None = None) -> str:
    """Validate MAC_HOSTED_FALLBACK against `^macos-[\\w.-]+$`, falling back to DEFAULT_MAC_HOSTED."""
    text = (raw or "").strip()
    if not text:
        return DEFAULT_MAC_HOSTED
    if MAC_HOSTED_RE.fullmatch(text):
        return text
    if warnings is not None:
        warnings.append(f"MAC_HOSTED_FALLBACK={text[:30]!r} does not match ^macos-[\\w.-]+$; using {DEFAULT_MAC_HOSTED}")
    return DEFAULT_MAC_HOSTED


def _is_mac_job(job: dict) -> bool:
    """True when a job targets the self-hosted `mac-looper` runner."""
    labels = job.get("labels") or []
    if MAC_RUNNER in labels:
        return True
    runner_name = str(job.get("runner_name") or "")
    return runner_name.startswith(MAC_RUNNER)


def _mac_hit_timeout(job: dict, started: dt.datetime | None) -> bool:
    """True when a `mac-looper` job timed out (including GitHub's `cancelled` conclusion at `timeout-minutes`)."""
    conclusion = job.get("conclusion")
    if conclusion == "timed_out":
        return True
    done = _parse(job.get("completed_at"))
    return (conclusion == "cancelled" and started is not None and done is not None
            and (done - started).total_seconds() >= (DARWIN_TIMEOUT_MIN - 1) * 60)


def mac_state(fetch: Fetch, repo: str, now: dt.datetime) -> tuple[int, float, int]:
    """(mac-looper jobs queued or running, longest start wait in minutes within lookback, timed out within lookback)."""
    runs = _fetch_runs(fetch, repo, now)
    in_flight, longest, timed_out = 0, 0.0, 0
    window = now - dt.timedelta(minutes=LOOKBACK_MIN)
    for run_id in runs:
        jobs = fetch(f"/repos/{repo}/actions/runs/{run_id}/jobs?per_page=100&filter=latest")["jobs"]
        for job in jobs:
            if not _is_mac_job(job):
                continue
            status = job.get("status")
            created = _parse(job.get("created_at"))
            started = _started(job)
            finished = _parse(job.get("completed_at"))
            active = status in ("queued", "in_progress", "waiting", "pending")
            if active:
                in_flight += 1
            if _mac_hit_timeout(job, started) and ((finished is not None and finished >= window) or (
                    finished is None and created is not None and created >= window)):
                timed_out += 1
            if created is None:
                continue
            if created < window and not (active and started is None):
                continue
            end = started or (finished if status == "completed" else None) or now
            longest = max(longest, (end - created).total_seconds() / 60)
    return in_flight, longest, timed_out


def pick_darwin_runner(
    event: str,
    head_repo: str,
    base_repo: str,
    requested: str,
    fetch: Fetch | None,
    now: dt.datetime | None = None,
    *,
    actor: str = "",
    mac_cap: int = MAC_RUNNER_CAP_DEFAULT,
    mac_online: str = "",
    hosted_fallback: str | None = None,
) -> tuple[str, str]:
    """Return (darwin_runner, reason) for `darwin-kernel`. `fetch` is only called when `mac-looper` is eligible."""
    fallback = mac_hosted_fallback(hosted_fallback)
    if event == "pull_request" and head_repo != base_repo:
        return fallback, f"fork pull request: {fallback}"
    if event not in ("pull_request", "workflow_dispatch"):
        return fallback, f"event {event}: {fallback}"
    if actor.endswith("[bot]"):
        return fallback, f"bot actor: {fallback}"
    if requested == "hosted":
        return fallback, f"dispatch runner=hosted: {fallback}"
    online = (mac_online or "").strip().lower()
    if online in ("0", "false"):
        return fallback, f"{MAC_RUNNER} offline (MAC_RUNNER_ONLINE={mac_online.strip()}): {fallback}"
    if mac_cap <= 0:
        return fallback, f"{MAC_RUNNER} cap is {mac_cap}: {fallback}"
    try:
        in_flight, longest, timed_out = mac_state(
            fetch, base_repo, now or dt.datetime.now(dt.timezone.utc))
    except Exception as exc:
        return fallback, f"{MAC_RUNNER} state unavailable ({type(exc).__name__}): {fallback}"
    if longest > MAC_UNHEALTHY_WAIT_MIN:
        return fallback, f"{MAC_RUNNER} unhealthy (a job waited {longest:.1f} min > {MAC_UNHEALTHY_WAIT_MIN}): {fallback}"
    if timed_out:
        return fallback, f"{MAC_RUNNER} unhealthy ({timed_out} job(s) timed out in the last {LOOKBACK_MIN} min): {fallback}"
    if in_flight < mac_cap:
        return MAC_RUNNER, f"{MAC_RUNNER} available (in flight {in_flight}, cap {mac_cap}, longest wait {longest:.1f} min)"
    return fallback, f"{MAC_RUNNER} full (in flight {in_flight}, cap {mac_cap}): {fallback}"


def _is_shard(job: dict) -> bool:
    return PHY in job.get("labels", []) and str(job.get("name", "")).startswith(SHARD_JOB_PREFIX + " (")


def _summary_due_on_pool(jobs: list[dict]) -> bool:
    """The run's summary job will run on the pool but does not exist yet: every shard ran on the pool and succeeded
    (the workflow's condition for a pool summary), and the job that waits for the hosted prerequisites is not created.
    It is created only after all of them finish, so without this slot a run routed in between could take the last pod
    and leave the required check queued. Once created and queued, the job counts as in flight through its label."""
    shards = [job for job in jobs if str(job.get("name", "")).startswith(SHARD_JOB_PREFIX + " (")]
    if not shards or any(job.get("name") == SUMMARY_JOB for job in jobs):
        return False
    return all(PHY in job.get("labels", []) and job.get("status") == "completed" and job.get("conclusion") == "success"
               for job in shards)


def watchdog_verdict(jobs: list[dict], now: dt.datetime, waited_for_shards: float = 0.0) -> tuple[str, str]:
    """('done'|'wait'|'fail', message) from the pool SHARD jobs of one run (the `jobs` API list, filter=latest).
    Only the shards count: hosted jobs (dependencies, the other checks) and the summary job are not the pool's
    health, so a slow hosted queue neither holds the watchdog nor turns a healthy run red."""
    shards = [job for job in jobs if _is_shard(job)]
    if not shards:
        if waited_for_shards > WATCH_APPEAR_MIN:
            return "done", f"no pool shard jobs appeared within {WATCH_APPEAR_MIN} min; nothing to watch"
        return "wait", "pool shard jobs are not created yet"
    for job in shards:
        if job.get("status") == "completed":
            continue
        created = _parse(job.get("created_at"))
        if created is None:
            continue
        started = _started(job)
        if started is None:  # still queued: the wait is measured from creation
            waited = (now - created).total_seconds() / 60
            if waited > WATCH_QUEUE_MIN:
                return "fail", (f"pool job '{job.get('name')}' has waited {waited:.0f} min for a runner (limit {WATCH_QUEUE_MIN}); "
                                "the pool looks unavailable: cancel this run and re-run it with runner=hosted")
            continue
        running = (now - started).total_seconds() / 60  # the job's own timeout counts from its start, not its queueing
        if running > SHARD_TIMEOUT_MIN + WATCH_MARGIN_MIN:
            return "fail", (f"pool job '{job.get('name')}' is not finished {running:.0f} min after it started "
                            f"(limit {SHARD_TIMEOUT_MIN + WATCH_MARGIN_MIN}); the pool looks lost: "
                            "cancel this run and re-run it with runner=hosted")
    open_shards = sum(1 for job in shards if job.get("status") != "completed")
    if not open_shards:
        return "done", "every pool shard job finished"
    return "wait", f"{open_shards} pool shard job(s) still open"


def watchdog(fetch: Fetch, repo: str, run_id: str, sleep: Callable[[float], None], clock: Callable[[], dt.datetime],
             max_polls: int = 10_000) -> int:
    errors = 0
    waited = 0.0
    for _ in range(max_polls):
        try:
            jobs = fetch(f"/repos/{repo}/actions/runs/{run_id}/jobs?per_page=100&filter=latest")["jobs"]
            errors = 0
        except Exception as exc:  # a broken API is not evidence that the pool is lost
            errors += 1
            print(f"watchdog: cannot read the run's jobs ({type(exc).__name__}) {errors}/{WATCH_ERRORS_BEFORE_GIVING_UP}",
                  file=sys.stderr)
            if errors >= WATCH_ERRORS_BEFORE_GIVING_UP:
                print("watchdog: giving up; it only reports a lost pool, it does not decide anything else", file=sys.stderr)
                return 0
            sleep(WATCH_POLL_SECONDS)
            continue
        verdict, message = watchdog_verdict(jobs, clock(), waited)
        if verdict == "fail":
            print(f"::error::{message}")
            return 1
        if verdict == "done":
            print(f"watchdog: {message}")
            return 0
        waited += WATCH_POLL_SECONDS / 60
        sleep(WATCH_POLL_SECONDS)
    print("watchdog: poll limit reached", file=sys.stderr)
    return 0


def github_fetch(token: str) -> Fetch:
    def fetch(path: str) -> dict:
        req = urllib.request.Request(
            "https://api.github.com" + path,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.load(resp)
    return fetch


def cgroup_workers(cpu_max: str | None, cap: int = 64) -> str:
    """pytest -n value from a cgroup v2 `cpu.max` line. A pod reports the whole node's CPUs, so with no readable
    limit the fixed fallback is used instead of `auto`."""
    try:
        quota, period = (cpu_max or "").split()[:2]
        return str(max(1, min(cap, math.floor(int(quota) / int(period)))))
    except (ValueError, TypeError, ZeroDivisionError):
        return str(POOL_FALLBACK_WORKERS)


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "workers":
        if os.environ.get("RUNNER_LABEL") != PHY:
            print("auto")  # hosted runners keep today's behaviour
            return 0
        try:
            raw = Path("/sys/fs/cgroup/cpu.max").read_text()
        except OSError:
            raw = None
        print(cgroup_workers(raw))
        return 0
    if cmd == "watchdog":
        import time
        return watchdog(github_fetch(os.environ["GITHUB_TOKEN"]), os.environ["BASE_REPO"], os.environ["GITHUB_RUN_ID"],
                        time.sleep, lambda: dt.datetime.now(dt.timezone.utc))
    if cmd != "route":
        print(__doc__, file=sys.stderr)
        return 2
    event = os.environ.get("EVENT_NAME", "")
    token = os.environ.get("GITHUB_TOKEN", "")
    base = os.environ.get("BASE_REPO", "")
    fetch = _cached_fetch(github_fetch(token)) if token and base else None
    now = dt.datetime.now(dt.timezone.utc)
    warnings: list[str] = []
    pod_cap = int_setting(os.environ.get("PHY_POD_CAP"), POD_CAP, "PHY_POD_CAP", warnings, 0, MAX_POD_CAP)
    per_run = int_setting(os.environ.get("PHY_RUN_PODS"), PER_RUN, "PHY_RUN_PODS", warnings, 1, SHARDS)
    mac_cap = int_setting(os.environ.get("MAC_RUNNER_CAP"), MAC_RUNNER_CAP_DEFAULT, "MAC_RUNNER_CAP",
                          warnings, 0, MAX_MAC_RUNNER_CAP)
    fallback_mac = mac_hosted_fallback(os.environ.get("MAC_HOSTED_FALLBACK"), warnings)
    for line in warnings:
        print(f"route: warning: {line}", file=sys.stderr)
    head_repo = os.environ.get("HEAD_REPO", "")
    requested = os.environ.get("REQUESTED_RUNNER", "auto")
    actor = os.environ.get("ACTOR", "")
    matrix, reason = decide(event, head_repo, base, requested, fetch, now,
                            actor=actor, own_run=os.environ.get("GITHUB_RUN_ID", ""),
                            per_run=per_run, pod_cap=pod_cap)
    darwin_runner, darwin_reason = pick_darwin_runner(
        event, head_repo, base, requested, fetch, now,
        actor=actor, mac_cap=mac_cap,
        mac_online=os.environ.get("MAC_RUNNER_ONLINE", ""),
        hosted_fallback=fallback_mac,
    )
    print(f"route: {reason}", file=sys.stderr)
    print(f"route: darwin: {darwin_reason}", file=sys.stderr)
    out = os.environ.get("GITHUB_OUTPUT")
    lines = (f"matrix={json.dumps(matrix, separators=(',', ':'))}\nreason={reason}\n"
             f"summary_runner={summary_runner(matrix)}\npool={'true' if summary_runner(matrix) == PHY else 'false'}\n"
             f"darwin_runner={darwin_runner}\ndarwin_reason={darwin_reason}\n")
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(lines)
    else:
        sys.stdout.write(lines)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except Exception as exc:  # never fail the route job; hosted is always safe
        print(f"route: unexpected {type(exc).__name__}: hosted", file=sys.stderr)
        if sys.argv[1:2] == ["route"]:
            line = (f"matrix={json.dumps(hosted_matrix(), separators=(',', ':'))}\nreason=unexpected error: hosted\n"
                    f"summary_runner={HOSTED}\npool=false\n"
                    f"darwin_runner={DEFAULT_MAC_HOSTED}\ndarwin_reason=unexpected error: {DEFAULT_MAC_HOSTED}\n")
            out = os.environ.get("GITHUB_OUTPUT")
            if out:
                with open(out, "a", encoding="utf-8") as fh:
                    fh.write(line)
            else:
                sys.stdout.write(line)
            sys.exit(0)
        print("auto")
        sys.exit(0)
