#!/usr/bin/env python3
"""Decide which runner each agent-test shard uses: the self-hosted `phy-looper` pool or a hosted runner.

Runs on a HOSTED runner (it must work when the pool is down) and prints a matrix for `strategy.matrix`.
Every failure path ends in "all hosted". Fork pull requests get hosted runners from this script and make no API call.
This is a scheduling rule for our own runs, not an access boundary: a pull request runs the workflow and scripts it
carries, so who may run code on the pool is decided by the repository's approval setting for outside contributors
(see docs/ci-runner-pool.md, "Who can run code on the pool").

    phy_route.py route   -> GITHUB_OUTPUT lines (matrix=..., reason=...)
    phy_route.py workers -> pytest worker count for the current runner, from the cgroup CPU limit
"""

from __future__ import annotations

import datetime as dt
import json
import math
import os
import sys
import urllib.request
from pathlib import Path
from typing import Callable

HOSTED = "ubuntu-24.04"
PHY = "phy-looper"
SHARDS = 8
# The scale set allows 16 pods, but they share one node: the database containers run next to the pods and are not
# limited by the pod quota. Measured on one commit, one shard took 518 s of tests alone and 1358 s with 8 shards
# running at once (2.6x), with timeouts in 5 of 8. A hosted shard takes about 1.4x the lone pool time, so the pool
# only wins while it runs about 3 shards at once.
# Both limits come from the repository variables PHY_POOL_CAP and PHY_SHARD_QUOTA (integers 0..SHARDS); these are the
# defaults for an unset or invalid value. 0 sends every shard to hosted runners.
POOL_CAP = 3  # pool jobs (queued or running, any run or workflow) allowed at once before a new run adds more
QUOTA = 3  # at most this many shards of ONE run on the pool
UNHEALTHY_WAIT_MIN = 5  # a pool job that waited longer than this marks the pool unhealthy
LOOKBACK_MIN = 30
# A run whose route job finished less than this long ago, and whose shard jobs do not exist yet, still holds QUOTA
# pool slots: the shards appear only after the other prerequisite jobs finish.
RESERVE_MIN = 10
ROUTE_JOB = "Pick shard runners"  # the route job's name in python-tests.yml
SHARD_JOB_PREFIX = "Agent system tests"
# A pool shard that hit its timeout means the pool is over-committed or stuck. GitHub reports a job that exceeded
# `timeout-minutes` as "cancelled", so a cancelled job counts only when it ran for nearly the whole timeout; a shard
# cancelled early by a newer push is not a signal.
SHARD_TIMEOUT_MIN = 30  # timeout-minutes of the agent-system job
POOL_FALLBACK_WORKERS = 4  # the worker count on the pool when the cgroup limit cannot be read (hosted runners: 4)
MAX_RUNS = 60  # bound on API fan-out; more active runs than this means the pool is busy anyway

Fetch = Callable[[str], dict]


def hosted_matrix() -> dict:
    return {"include": [{"shard": n, "runner": HOSTED} for n in range(1, SHARDS + 1)]}


def _parse(ts: str | None) -> dt.datetime | None:
    return dt.datetime.fromisoformat(ts.replace("Z", "+00:00")) if ts else None


def _hit_timeout(job: dict, started: dt.datetime | None) -> bool:
    conclusion = job.get("conclusion")
    if conclusion == "timed_out":
        return True
    done = _parse(job.get("completed_at"))
    return (conclusion == "cancelled" and started is not None and done is not None
            and (done - started).total_seconds() >= (SHARD_TIMEOUT_MIN - 1) * 60)


def int_setting(raw: str | None, default: int, name: str, warnings: list[str]) -> int:
    """A repository-variable value: an integer 0..SHARDS. Unset is the default; anything else invalid warns once."""
    text = (raw or "").strip()
    if not text:
        return default
    if text.isascii() and text.isdigit() and int(text) <= SHARDS:
        return int(text)
    warnings.append(f"{name}={text[:20]!r} is not an integer 0..{SHARDS}; using the default {default}")
    return default


def pool_state(fetch: Fetch, repo: str, now: dt.datetime, own_run: str = "",
               quota: int = QUOTA) -> tuple[int, int, float, int]:
    """(pool jobs queued or running, slots reserved by runs that routed but have no shards yet,
    longest start wait in minutes within the lookback, pool shards that timed out within the lookback)."""
    since = (now - dt.timedelta(minutes=LOOKBACK_MIN)).strftime("%Y-%m-%dT%H:%M:%SZ")
    runs: dict[int, str] = {}
    for status in ("queued", "in_progress"):
        for run in fetch(f"/repos/{repo}/actions/runs?status={status}&per_page=100")["workflow_runs"]:
            runs[run["id"]] = run["id"]
    for run in fetch(f"/repos/{repo}/actions/runs?created=%3E%3D{since}&per_page=100")["workflow_runs"]:
        runs[run["id"]] = run["id"]
    if len(runs) > MAX_RUNS:
        raise RuntimeError(f"{len(runs)} active runs; not scanning them all")
    in_flight, reserved, longest, timed_out = 0, 0, 0.0, 0
    window = now - dt.timedelta(minutes=LOOKBACK_MIN)
    for run_id in runs:
        jobs = fetch(f"/repos/{repo}/actions/runs/{run_id}/jobs?per_page=100&filter=latest")["jobs"]
        shards_exist = any(str(job.get("name", "")).startswith(SHARD_JOB_PREFIX) for job in jobs)
        for job in jobs:
            if str(run_id) != str(own_run) and not shards_exist and job.get("name") == ROUTE_JOB:
                done = _parse(job.get("completed_at"))
                if job["status"] == "in_progress" or (
                        job["status"] == "completed" and done and done >= now - dt.timedelta(minutes=RESERVE_MIN)):
                    reserved += quota
            if PHY not in job.get("labels", []):
                continue
            created = _parse(job.get("created_at"))
            started = _parse(job.get("started_at"))
            if job["status"] in ("queued", "in_progress", "waiting", "pending"):
                in_flight += 1
            if created is None or created < window:
                continue
            if _hit_timeout(job, started):
                timed_out += 1
            end = started or now
            longest = max(longest, (end - created).total_seconds() / 60)
    return in_flight, reserved, longest, timed_out


def decide(event: str, head_repo: str, base_repo: str, requested: str, fetch: Fetch | None,
           now: dt.datetime | None = None, *, actor: str = "", own_run: str = "",
           quota: int = QUOTA, pool_cap: int = POOL_CAP) -> tuple[dict, str]:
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
        return {"include": [{"shard": n, "runner": PHY} for n in range(1, SHARDS + 1)]}, "dispatch runner=phy"
    if mode != "auto":
        return hosted_matrix(), f"unknown runner input {mode!r}: hosted"
    if quota == 0 or pool_cap == 0:
        return hosted_matrix(), "pool quota is 0: hosted"
    try:
        in_flight, reserved, longest, timed_out = pool_state(
            fetch, base_repo, now or dt.datetime.now(dt.timezone.utc), own_run, quota)
    except Exception as exc:  # any failure to learn the pool state means hosted
        return hosted_matrix(), f"pool state unavailable ({type(exc).__name__}): hosted"
    if longest > UNHEALTHY_WAIT_MIN:
        return hosted_matrix(), f"pool unhealthy (a job waited {longest:.1f} min > {UNHEALTHY_WAIT_MIN}): hosted"
    if timed_out:
        return hosted_matrix(), f"pool unhealthy ({timed_out} pool shard(s) timed out in the last {LOOKBACK_MIN} min): hosted"
    slots = max(0, min(pool_cap - in_flight - reserved, quota, SHARDS))
    matrix = {"include": [{"shard": n, "runner": PHY if n <= slots else HOSTED} for n in range(1, SHARDS + 1)]}
    return matrix, (f"pool in flight {in_flight}, reserved {reserved}, longest wait {longest:.1f} min: "
                    f"{slots} shard(s) on the pool")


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
    if cmd != "route":
        print(__doc__, file=sys.stderr)
        return 2
    event = os.environ.get("EVENT_NAME", "")
    token = os.environ.get("GITHUB_TOKEN", "")
    base = os.environ.get("BASE_REPO", "")
    fetch = github_fetch(token) if token and base else None
    warnings: list[str] = []
    quota = int_setting(os.environ.get("PHY_SHARD_QUOTA"), QUOTA, "PHY_SHARD_QUOTA", warnings)
    pool_cap = int_setting(os.environ.get("PHY_POOL_CAP"), POOL_CAP, "PHY_POOL_CAP", warnings)
    for line in warnings:
        print(f"route: warning: {line}", file=sys.stderr)
    matrix, reason = decide(event, os.environ.get("HEAD_REPO", ""), base,
                            os.environ.get("REQUESTED_RUNNER", "auto"), fetch,
                            actor=os.environ.get("ACTOR", ""), own_run=os.environ.get("GITHUB_RUN_ID", ""),
                            quota=quota, pool_cap=pool_cap)
    print(f"route: {reason}", file=sys.stderr)
    out = os.environ.get("GITHUB_OUTPUT")
    lines = f"matrix={json.dumps(matrix, separators=(',', ':'))}\nreason={reason}\n"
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
            line = f"matrix={json.dumps(hosted_matrix(), separators=(',', ':'))}\nreason=unexpected error: hosted\n"
            out = os.environ.get("GITHUB_OUTPUT")
            if out:
                with open(out, "a", encoding="utf-8") as fh:
                    fh.write(line)
            else:
                sys.stdout.write(line)
            sys.exit(0)
        print("auto")
        sys.exit(0)
