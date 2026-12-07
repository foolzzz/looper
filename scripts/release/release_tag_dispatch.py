"""Ensure a just-pushed Looper release tag has a Release workflow run."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Literal

if __package__:
    from .image_release import ReleaseFailure, Transport, UrllibTransport
else:
    from image_release import ReleaseFailure, Transport, UrllibTransport

REPOSITORY = "foolzzz/looper"
REMOTE = f"https://github.com/{REPOSITORY}.git"
ACTIONS = f"https://api.github.com/repos/{REPOSITORY}/actions"
WORKFLOW = f"{ACTIONS}/workflows/release.yml"
DEFAULT_BRANCH = "main"
RUNS_WEB = f"https://github.com/{REPOSITORY}/actions/runs"
WAIT_SECONDS = 90
POLL_SECONDS = 5
REQUEST_TIMEOUT = 15
PAGE_SIZE = 100
ACTIVE_STATES: frozenset[Literal["queued", "in_progress", "requested", "pending", "waiting"]] = (
    frozenset({"queued", "in_progress", "requested", "pending", "waiting"})
)


def git_output(*args: str) -> str | None:
    result = subprocess.run(
        ["git", *args], capture_output=True, text=True, timeout=REQUEST_TIMEOUT,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    return result.stdout.strip() if result.returncode == 0 else None


def validate_tag(tag: str, sha: str) -> None:
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
        raise ValueError("supply a release tag in the form vX.Y.Z")
    if not re.fullmatch(r"[0-9a-fA-F]{40}", sha):
        raise ValueError("supply the full commit SHA")
    ref = f"refs/tags/{tag}"
    local = git_output("rev-parse", "--verify", f"{ref}^{{commit}}")
    if local != sha:
        raise ValueError(f"local tag is missing or resolves to {local}, expected {sha}. Check your release commit and tags")
    raw = git_output("ls-remote", REMOTE, ref, f"{ref}^{{}}")
    if raw is None:
        raise ValueError(f"cannot read the remote tag from {REMOTE}. Check GitHub connectivity and Git access")
    refs = {name: oid for oid, name in (line.split() for line in raw.splitlines())}
    remote = refs.get(f"{ref}^{{}}", refs.get(ref))
    if remote != sha:
        raise ValueError(f"remote tag is missing or resolves to {remote}, expected {sha}. Verify the tag push on GitHub")


def polls(wait: float, interval: float, clock: Callable[[], float], sleep: Callable[[float], None]) -> Iterator[None]:
    deadline = clock() + wait
    while True:
        yield
        remaining = deadline - clock()
        if remaining <= 0:
            return
        sleep(min(interval, remaining))


def workflow_runs(transport: Transport, headers: dict[str, str], filters: str) -> Iterator[dict]:
    url = f"{WORKFLOW}/runs?{filters}&per_page={PAGE_SIZE}"
    # GitHub caps filtered results at 1,000. Fail closed if it truncates history.
    for page in range(1, 11):
        result = transport.send("GET", url if page == 1 else f"{url}&page={page}", headers)
        if result.status != 200:
            raise ValueError(f"cannot list Release runs (HTTP {result.status}). Check your GitHub Actions access")
        payload = json.loads(result.body)
        rows = payload["workflow_runs"]
        if not isinstance(rows, list):
            raise ValueError("expected a list of Release runs from GitHub")
        yield from rows
        if len(rows) < PAGE_SIZE or payload["total_count"] <= page * PAGE_SIZE:
            return
    raise ValueError("Release history exceeded GitHub's search limit. Check the Actions tab")


def release_runs(transport: Transport, headers: dict[str, str], tag: str, sha: str) -> Iterator[dict]:
    for run in workflow_runs(transport, headers, f"branch={tag}&head_sha={sha}"):
        if (run["head_branch"] == tag and run["head_sha"] == sha
                and run["event"] in {"push", "workflow_dispatch"}):
            yield run
    for run in workflow_runs(transport, headers, f"branch={DEFAULT_BRANCH}&event=workflow_dispatch"):
        # The default-branch run's head SHA describes the workflow revision.
        # Its exact display title binds it to the separately checked release commit.
        if (run["head_branch"] == DEFAULT_BRANCH and run["event"] == "workflow_dispatch"
                and run["display_title"] in {f"Release {tag} {sha}", f"Release {tag}"}):
            yield run


def viable(run: dict) -> bool:
    return run["status"] in ACTIVE_STATES or run["conclusion"] == "success"


def report_run(run: dict) -> None:
    source = "triggered by the tag push" if run["event"] == "push" else "dispatched"
    url = f"{RUNS_WEB}/{run['id']}"
    if not viable(run):
        raise ValueError(f"run {url} ended with {run['conclusion'] or run['status']}. Inspect it in Actions")
    print(f"Release run {source}: {url}")


def claim_dispatch(tag: str) -> Path:
    # Claim before the POST so an ambiguous response or interrupted poll
    # cannot result in a second dispatch from this repository's worktrees.
    git_dir = git_output("rev-parse", "--git-common-dir")
    if git_dir is None:
        raise ValueError("cannot locate the common Git directory for the dispatch receipt")
    receipt = Path(git_dir) / f"looper-release-dispatch-{tag}"
    if not receipt.is_absolute():
        receipt = Path.cwd() / receipt
    try:
        with receipt.open("x"):
            pass
    except FileExistsError as exc:
        raise ValueError(
            f"dispatch was already attempted in this checkout ({receipt}). "
            "Removing it allows another attempt. Inspect the Actions tab"
        ) from exc
    return receipt


def ensure_run(
    transport: Transport,
    headers: dict[str, str],
    tag: str,
    sha: str,
    wait: float,
    interval: float,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> None:
    for _ in polls(wait, interval, clock, sleep):
        runs = list(release_runs(transport, headers, tag, sha))
        existing = next((run for run in runs if viable(run)), None)
        if existing is None and runs:
            existing = runs[0]
        if existing is not None:
            report_run(existing)
            return

    body = json.dumps({
        "ref": DEFAULT_BRANCH, "inputs": {"tag": tag, "expected_commit": sha},
    }).encode()
    receipt = claim_dispatch(tag)
    # A request that raises may have reached GitHub, so the receipt stays.
    result = transport.send("POST", f"{WORKFLOW}/dispatches", headers, body)
    if result.status != 200:
        receipt.unlink(missing_ok=True)
        raise ValueError(f"dispatch failed (HTTP {result.status}). Check the Actions tab and token permissions")
    try:
        dispatch_id = json.loads(result.body)["workflow_run_id"]
        if type(dispatch_id) is not int or dispatch_id <= 0:
            raise ValueError("invalid workflow_run_id")
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(
            "dispatch returned no valid run ID and the dispatch may already have been accepted. "
            f"Check Actions before removing the receipt at {receipt}"
        ) from exc

    # Prefer the native push run and cancel only the ID returned by our POST.
    # Keep watching after the dispatch becomes visible so a late push can win.
    dispatched = None
    for _ in polls(wait, interval, clock, sleep):
        for run in list(release_runs(transport, headers, tag, sha)):
            if run["event"] == "push" and viable(run):
                result = transport.send("POST", f"{ACTIONS}/runs/{dispatch_id}/cancel", headers)
                if result.status != 202:
                    raise ValueError(
                        f"cannot cancel dispatched run {RUNS_WEB}/{dispatch_id} "
                        f"(HTTP {result.status}). Inspect both runs in Actions"
                    )
                print(f"Requested cancellation of dispatched run {RUNS_WEB}/{dispatch_id}")
                report_run(run)
                return
            if run["id"] == dispatch_id and run["event"] == "workflow_dispatch":
                dispatched = run
    if dispatched is None:
        raise ValueError(
            f"no Release run appeared after dispatch. Inspect {RUNS_WEB}/{dispatch_id} "
            "and check the Actions tab before taking further action"
        )
    report_run(dispatched)


def main(
    argv: list[str] | None = None,
    *,
    transport: Transport | None = None,
    wait_seconds: float = WAIT_SECONDS,
    poll_seconds: float = POLL_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag")
    parser.add_argument("commit", help="full SHA of the release commit")
    args = parser.parse_args(argv)
    sha = args.commit.lower()
    try:
        validate_tag(args.tag, sha)
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        if not token:
            raise ValueError("set GH_TOKEN to a GitHub token with Actions write access")
        ensure_run(
            transport if transport is not None else UrllibTransport(timeout=REQUEST_TIMEOUT),
            {
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "X-GitHub-Api-Version": "2026-03-10",
            },
            args.tag, sha, wait_seconds, poll_seconds, clock, sleep,
        )
    except (KeyError, TypeError, OSError, ValueError, subprocess.TimeoutExpired, ReleaseFailure) as exc:
        print(f"{args.tag}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
