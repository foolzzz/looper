#!/usr/bin/env python3
"""Decide which runner each agent-test shard uses: the self-hosted `phy-looper` pool or a hosted runner.

Runs on a HOSTED runner (it must work when the pool is down) and prints a matrix for `strategy.matrix`.
Every failure path ends in "all hosted". Fork pull requests never reach the pool and make no API call.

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
POOL_CAP = 3  # pool jobs (queued or running, any run or workflow) allowed at once before a new run adds more
QUOTA = 3  # at most this many shards of ONE run on the pool
UNHEALTHY_WAIT_MIN = 5  # a pool job that waited longer than this marks the pool unhealthy
LOOKBACK_MIN = 30
MAX_RUNS = 60  # bound on API fan-out; more active runs than this means the pool is busy anyway

Fetch = Callable[[str], dict]


def hosted_matrix() -> dict:
    return {"include": [{"shard": n, "runner": HOSTED} for n in range(1, SHARDS + 1)]}


def _parse(ts: str | None) -> dt.datetime | None:
    return dt.datetime.fromisoformat(ts.replace("Z", "+00:00")) if ts else None


def pool_state(fetch: Fetch, repo: str, now: dt.datetime) -> tuple[int, float]:
    """(jobs queued or running on the pool, longest start wait in minutes within the lookback)."""
    since = (now - dt.timedelta(minutes=LOOKBACK_MIN)).strftime("%Y-%m-%dT%H:%M:%SZ")
    runs: dict[int, str] = {}
    for status in ("queued", "in_progress"):
        for run in fetch(f"/repos/{repo}/actions/runs?status={status}&per_page=100")["workflow_runs"]:
            runs[run["id"]] = run["id"]
    for run in fetch(f"/repos/{repo}/actions/runs?created=%3E%3D{since}&per_page=100")["workflow_runs"]:
        runs[run["id"]] = run["id"]
    if len(runs) > MAX_RUNS:
        raise RuntimeError(f"{len(runs)} active runs; not scanning them all")
    in_flight, longest = 0, 0.0
    for run_id in runs:
        for job in fetch(f"/repos/{repo}/actions/runs/{run_id}/jobs?per_page=100&filter=latest")["jobs"]:
            if PHY not in job.get("labels", []):
                continue
            created = _parse(job.get("created_at"))
            started = _parse(job.get("started_at"))
            if job["status"] in ("queued", "in_progress", "waiting", "pending"):
                in_flight += 1
            if created is None or created < now - dt.timedelta(minutes=LOOKBACK_MIN):
                continue
            end = started or now
            longest = max(longest, (end - created).total_seconds() / 60)
    return in_flight, longest


def decide(event: str, head_repo: str, base_repo: str, requested: str, fetch: Fetch | None,
           now: dt.datetime | None = None) -> tuple[dict, str]:
    """Return (matrix, reason). `fetch` is only called when the answer depends on the pool."""
    if event == "pull_request" and head_repo != base_repo:
        return hosted_matrix(), "fork pull request: hosted"
    if event not in ("pull_request", "workflow_dispatch"):
        return hosted_matrix(), f"event {event}: hosted"
    mode = requested if event == "workflow_dispatch" else "auto"
    if mode == "hosted":
        return hosted_matrix(), "dispatch runner=hosted"
    if mode == "phy":
        return {"include": [{"shard": n, "runner": PHY} for n in range(1, SHARDS + 1)]}, "dispatch runner=phy"
    if mode != "auto":
        return hosted_matrix(), f"unknown runner input {mode!r}: hosted"
    try:
        in_flight, longest = pool_state(fetch, base_repo, now or dt.datetime.now(dt.timezone.utc))
    except Exception as exc:  # any failure to learn the pool state means hosted
        return hosted_matrix(), f"pool state unavailable ({type(exc).__name__}): hosted"
    if longest > UNHEALTHY_WAIT_MIN:
        return hosted_matrix(), f"pool unhealthy (a job waited {longest:.1f} min > {UNHEALTHY_WAIT_MIN}): hosted"
    slots = max(0, min(POOL_CAP - in_flight, QUOTA, SHARDS))
    matrix = {"include": [{"shard": n, "runner": PHY if n <= slots else HOSTED} for n in range(1, SHARDS + 1)]}
    return matrix, f"pool in flight {in_flight}, longest wait {longest:.1f} min: {slots} shard(s) on the pool"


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
    """pytest -n value from a cgroup v2 `cpu.max` line; `auto` when there is no limit."""
    try:
        quota, period = (cpu_max or "").split()[:2]
        return str(max(1, min(cap, math.floor(int(quota) / int(period)))))
    except (ValueError, TypeError):
        return "auto"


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
    matrix, reason = decide(event, os.environ.get("HEAD_REPO", ""), base,
                            os.environ.get("REQUESTED_RUNNER", "auto"), fetch)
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
