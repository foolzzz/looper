#!/usr/bin/env python3
"""Require a successful installed-runtime workflow run at a release PR's head."""

from __future__ import annotations

import argparse
import io
import json
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable

RELEASE_PREFIX = "codex/release-"
ARTIFACT_NAME = "installed-test-results"
JUNIT_FILENAME = "installed-results.xml"
MANIFEST_FILENAME = "installed-verification.json"
REQUIRED_BROWSER_TEST_MODULE = "test_gate_pagination_browser"
REQUIRED_BROWSER_TESTS = (
    "test_closed_loaded_window_retains_unread_gates_and_later_draft",
    "test_badge_and_initial_page_read_only_the_requested_window",
    "test_empty_more_preserves_boundary_and_draft_then_refresh_restores_more",
    "test_cross_page_refresh_keeps_surviving_loaded_draft",
    "test_inconsistent_snapshot_keeps_rows_and_draft_until_retry",
    "test_failed_retry_retains_saved_pagination_boundary",
    "test_failed_retry_keeps_loaded_pages_then_success_replaces_boundary",
    "test_retry_replaces_expired_boundary_and_ignores_older_refresh",
)


def is_release_branch(branch: str) -> bool:
    # Match GitHub Actions' case-insensitive startsWith(github.head_ref, ...).
    return branch.lower().startswith(RELEASE_PREFIX)


def api_pages(endpoint: str) -> list[Any]:
    return json.loads(subprocess.check_output(["gh", "api", "--paginate", "--slurp", endpoint]))


def api_json(endpoint: str) -> dict[str, Any]:
    return json.loads(subprocess.check_output(["gh", "api", endpoint]))


def api_bytes(endpoint: str) -> bytes:
    return subprocess.check_output(["gh", "api", endpoint])


def commit_tree_sha(repo: str, commit_sha: str) -> str:
    payload = api_json(f"{repo}/commits/{commit_sha}")
    tree_sha = ((payload.get("commit") or {}).get("tree") or {}).get("sha")
    if not isinstance(tree_sha, str) or len(tree_sha) != 40:
        raise ValueError(f"commit {commit_sha} returned an invalid tree SHA: {tree_sha!r}")
    return tree_sha


def verify_junit_xml(
    xml_bytes: bytes,
    required_browser_tests: Iterable[str] = REQUIRED_BROWSER_TESTS,
) -> dict[str, Any]:
    """Verify JUnit XML contains all required browser tests with zero skips, failures, or errors."""
    if not xml_bytes or not xml_bytes.strip():
        raise ValueError(f"{JUNIT_FILENAME} is empty")
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise ValueError(f"{JUNIT_FILENAME} is not valid XML: {exc}") from exc

    required = tuple(required_browser_tests)
    total = failures = errors = skipped = 0
    browser_counts: dict[str, dict[str, int]] = defaultdict(
        lambda: {"passed": 0, "skipped": 0, "failed": 0, "error": 0}
    )

    for case in root.iter("testcase"):
        total += 1
        has_failure = case.find("failure") is not None
        has_error = case.find("error") is not None
        has_skip = case.find("skipped") is not None
        if has_failure:
            failures += 1
        if has_error:
            errors += 1
        if has_skip:
            skipped += 1

        classname = case.get("classname") or ""
        if REQUIRED_BROWSER_TEST_MODULE not in classname.split(".") and not classname.endswith(
            REQUIRED_BROWSER_TEST_MODULE
        ):
            continue
        raw_name = case.get("name") or ""
        base_name = raw_name.split("[", 1)[0]
        if has_failure:
            browser_counts[base_name]["failed"] += 1
        elif has_error:
            browser_counts[base_name]["error"] += 1
        elif has_skip:
            browser_counts[base_name]["skipped"] += 1
        else:
            browser_counts[base_name]["passed"] += 1

    if total == 0:
        raise ValueError(f"{JUNIT_FILENAME} recorded 0 test cases")
    if failures or errors:
        raise ValueError(f"{JUNIT_FILENAME} recorded {failures} failures and {errors} errors")

    missing = [name for name in required if browser_counts[name]["passed"] == 0 and browser_counts[name]["skipped"] == 0 and browser_counts[name]["failed"] == 0 and browser_counts[name]["error"] == 0]
    browser_skipped = [
        name for name, counts in sorted(browser_counts.items()) if counts["skipped"] > 0
    ]
    browser_failed = [
        name for name, counts in sorted(browser_counts.items()) if counts["failed"] > 0 or counts["error"] > 0
    ]
    problems: list[str] = []
    if missing:
        problems.append(f"missing required browser tests: {', '.join(missing)}")
    if browser_skipped:
        problems.append(f"required browser tests were skipped: {', '.join(browser_skipped)}")
    if browser_failed:
        problems.append(f"required browser tests failed: {', '.join(browser_failed)}")
    if problems:
        raise ValueError("; ".join(problems))

    return {
        "total": total,
        "failures": failures,
        "errors": errors,
        "skipped": skipped,
        "browser_tests_verified": True,
        "required_browser_tests": {name: dict(browser_counts[name]) for name in required},
    }


def verify_artifact_archive(
    zip_bytes: bytes,
    *,
    expected_head_sha: str,
    expected_tree_sha: str | None = None,
    required_browser_tests: Iterable[str] = REQUIRED_BROWSER_TESTS,
) -> dict[str, Any]:
    """Validate the uploaded installed-test-results zip artifact."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except zipfile.BadZipFile as exc:
        raise ValueError(f"{ARTIFACT_NAME} artifact is not a valid zip archive: {exc}") from exc

    with archive:
        names = set(archive.namelist())
        if JUNIT_FILENAME not in names:
            raise ValueError(f"{ARTIFACT_NAME} artifact is missing {JUNIT_FILENAME}")
        summary = verify_junit_xml(
            archive.read(JUNIT_FILENAME),
            required_browser_tests=required_browser_tests,
        )
        if MANIFEST_FILENAME in names:
            try:
                manifest = json.loads(archive.read(MANIFEST_FILENAME).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError(f"{MANIFEST_FILENAME} is not valid JSON: {exc}") from exc
            if manifest.get("head_sha") != expected_head_sha:
                raise ValueError(
                    f"{MANIFEST_FILENAME} head_sha {manifest.get('head_sha')!r} "
                    f"does not match tested commit {expected_head_sha!r}"
                )
            if expected_tree_sha is not None and manifest.get("tree_sha") != expected_tree_sha:
                raise ValueError(
                    f"{MANIFEST_FILENAME} tree_sha {manifest.get('tree_sha')!r} "
                    f"does not match release tree {expected_tree_sha!r}"
                )
            if manifest.get("browser_tests_verified") is not True:
                raise ValueError(f"{MANIFEST_FILENAME} did not confirm browser_tests_verified=true")
    return summary


def _run_sort_key(run: dict[str, Any]) -> tuple[str, int, int]:
    return (
        str(run.get("created_at") or ""),
        int(run.get("run_number") or 0),
        int(run.get("id") or 0),
    )


def _artifact_sort_key(artifact: dict[str, Any]) -> tuple[str, int]:
    return (
        str(artifact.get("updated_at") or artifact.get("created_at") or ""),
        int(artifact.get("id") or 0),
    )


def _evaluate_latest_run(
    repo: str,
    runs: list[dict[str, Any]],
    *,
    tested_sha: str,
    expected_tree_sha: str | None,
) -> tuple[bool, str]:
    if not runs:
        return False, "no run at this head"

    latest = max(runs, key=_run_sort_key)
    state = f"{latest['status']}/{latest['conclusion'] or 'no conclusion'}"
    run_url = latest["html_url"]
    if latest["status"] != "completed":
        return False, f"{run_url} ({state})"

    endpoint = f"{repo}/actions/runs/{latest['id']}/attempts/{latest['run_attempt']}/jobs"
    try:
        pages = api_pages(endpoint)
    except subprocess.CalledProcessError:
        return False, f"{run_url} ({state}, could not read installed jobs)"

    jobs = [job for page in pages for job in page["jobs"] if job["name"] == "installed"]
    if not (
        latest["conclusion"] == "success"
        and jobs
        and all(job["status"] == "completed" and job["conclusion"] == "success" for job in jobs)
    ):
        job_states = ", ".join(
            f"{job['name']} job {job['status']}/{job['conclusion'] or 'no conclusion'}"
            for job in jobs
        )
        return False, f"{run_url} ({state}, {job_states or 'installed job missing'})"

    try:
        artifact_pages = api_pages(f"{repo}/actions/runs/{latest['id']}/artifacts")
    except subprocess.CalledProcessError:
        return False, f"{run_url} ({state}, could not read installed artifacts)"

    artifacts = [
        item
        for page in artifact_pages
        for item in page.get("artifacts", [])
        if item.get("name") == ARTIFACT_NAME and not item.get("expired")
    ]
    if not artifacts:
        return False, f"{run_url} ({state}, {ARTIFACT_NAME} artifact missing or expired)"

    artifact = max(artifacts, key=_artifact_sort_key)
    try:
        zip_bytes = api_bytes(f"{repo}/actions/artifacts/{artifact['id']}/zip")
    except subprocess.CalledProcessError:
        return False, f"{run_url} ({state}, could not download {ARTIFACT_NAME} artifact)"

    try:
        verify_artifact_archive(
            zip_bytes,
            expected_head_sha=tested_sha,
            expected_tree_sha=expected_tree_sha,
        )
    except ValueError as exc:
        return False, f"{run_url} ({state}, {exc})"

    return True, f"{state}, installed job and required browser tests verified ({run_url})"


def _matching_runs(repo: str, commit_sha: str, *, require_release_branch: bool) -> list[dict[str, Any]]:
    return [
        run
        for page in api_pages(f"{repo}/actions/workflows/installed-tests.yml/runs?head_sha={commit_sha}")
        for run in page["workflow_runs"]
        if run["head_sha"] == commit_sha
        and (not require_release_branch or run["event"] != "pull_request" or is_release_branch(run["head_branch"]))
    ]


def _verify_report_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Verify installed-tests JUnit report and emit manifest.")
    parser.add_argument("--junit", type=Path, required=True, help="Path to installed-results.xml")
    parser.add_argument("--manifest-out", type=Path, help="Optional path to write verification manifest JSON")
    parser.add_argument("--head-sha", required=True, help="Checked-out commit SHA")
    parser.add_argument("--tree-sha", required=True, help="Checked-out git tree SHA")
    args = parser.parse_args(argv)

    if not args.junit.is_file():
        print(f"Missing JUnit report: {args.junit}", file=sys.stderr)
        return 1
    try:
        summary = verify_junit_xml(args.junit.read_bytes())
    except ValueError as exc:
        print(f"Installed browser verification failed: {exc}", file=sys.stderr)
        return 1

    manifest = {
        "head_sha": args.head_sha,
        "tree_sha": args.tree_sha,
        **summary,
    }
    if args.manifest_out is not None:
        args.manifest_out.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(
        f"Verified {len(summary['required_browser_tests'])} required browser tests "
        f"(total={summary['total']}, skipped={summary['skipped']}, tree={args.tree_sha})."
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    if args_list and args_list[0] == "verify-report":
        return _verify_report_cli(args_list[1:])

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository", help="GitHub repository in owner/name form")
    parser.add_argument("tag_commit", help="commit SHA of the release tag")
    parser.add_argument("--expected-tree", help="optional git tree SHA of the checked-out release tag")
    args = parser.parse_args(args_list)
    repo = f"repos/{args.repository}"
    try:
        prs = [
            pr
            for page in api_pages(f"{repo}/commits/{args.tag_commit}/pulls")
            for pr in page
            if pr["merged_at"]
            and pr["base"]["ref"] == "main"
            and is_release_branch(pr["head"]["ref"])
            and args.tag_commit in (pr["head"]["sha"], pr["merge_commit_sha"])
        ]
        if len(prs) != 1:
            print(
                f"Expected one merged release PR for tag commit {args.tag_commit}; found {len(prs)}.",
                file=sys.stderr,
            )
            return 1

        pr = prs[0]
        head = pr["head"]["sha"]
        label = f"Installed runtime tests for PR #{pr['number']} head {head}"

        tag_tree_sha = commit_tree_sha(repo, args.tag_commit)
        if args.expected_tree and args.expected_tree != tag_tree_sha:
            print(
                f"{label}: checked-out release tree {args.expected_tree} does not match "
                f"GitHub tag commit tree {tag_tree_sha}.",
                file=sys.stderr,
            )
            return 1

        head_tree_sha = tag_tree_sha if args.tag_commit == head else commit_tree_sha(repo, head)
        tested_sha = head
        require_release_branch = True
        if tag_tree_sha != head_tree_sha:
            # The merged commit's tree diverged from the tested PR head tree;
            # only accept a latest green run executed directly on the merged tag commit.
            tag_runs = _matching_runs(repo, args.tag_commit, require_release_branch=False)
            if not tag_runs:
                print(
                    f"{label}: merged commit {args.tag_commit} tree {tag_tree_sha} does not match "
                    f"PR head {head} tree {head_tree_sha}, and no Installed runtime tests run exists "
                    f"for merged commit {args.tag_commit}.",
                    file=sys.stderr,
                )
                return 1
            tested_sha = args.tag_commit
            require_release_branch = False
            runs = tag_runs
        else:
            runs = _matching_runs(repo, head, require_release_branch=True)
    except (subprocess.CalledProcessError, ValueError) as exc:
        print(f"Could not read release PR or Installed runtime tests data from GitHub: {exc}", file=sys.stderr)
        return 1

    ok, detail = _evaluate_latest_run(
        repo,
        runs,
        tested_sha=tested_sha,
        expected_tree_sha=tag_tree_sha,
    )
    if ok:
        print(f"{label}: {detail}.")
        return 0

    print(
        f"{label}: {detail}. A latest completed, successful installed job with verified browser tests is required.",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
