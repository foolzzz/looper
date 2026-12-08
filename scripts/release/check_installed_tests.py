#!/usr/bin/env python3
"""Require a successful installed-runtime workflow run at a release PR's head."""

import argparse
import json
import re
import subprocess
import sys

RELEASE_PREFIX = "codex/release-"
TAG_RE = re.compile(r"^v\d+\.\d+\.\d+$")


def is_release_branch(branch):
    # Match GitHub Actions' case-insensitive startsWith(github.head_ref, ...).
    return branch.lower().startswith(RELEASE_PREFIX)


def release_branch_exists(tag):
    """True when the fetched origin has ``release/<tag>``. Tests substitute this."""
    if TAG_RE.fullmatch(tag or "") is None:
        return False
    result = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/release/{tag}"],
        capture_output=True,
    )
    return result.returncode == 0


def accepted_base_refs(tag):
    """Bases that may hold the merged release pull request for this tag."""
    bases = {"main"}
    if tag and release_branch_exists(tag):
        bases.add(f"release/{tag}")
    return bases


def api_pages(endpoint):
    return json.loads(subprocess.check_output(["gh", "api", "--paginate", "--slurp", endpoint]))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository", help="GitHub repository in owner/name form")
    parser.add_argument("tag_commit", help="commit SHA of the release tag")
    parser.add_argument("tag", nargs="?", default="", help="release tag, for example v2.15.68")
    args = parser.parse_args(argv)
    repo = f"repos/{args.repository}"
    bases = accepted_base_refs(args.tag)
    try:
        prs = [
            pr
            for page in api_pages(f"{repo}/commits/{args.tag_commit}/pulls")
            for pr in page
            if pr["merged_at"]
            and pr["base"]["ref"] in bases
            and is_release_branch(pr["head"]["ref"])
            and args.tag_commit in (pr["head"]["sha"], pr["merge_commit_sha"])
        ]
        if len(prs) != 1:
            print(f"Expected one merged release PR for tag commit {args.tag_commit}; found {len(prs)}.",
                  file=sys.stderr)
            return 1

        pr = prs[0]
        head = pr["head"]["sha"]
        label = f"Installed runtime tests for PR #{pr['number']} head {head}"
        runs = [
            run
            for page in api_pages(f"{repo}/actions/workflows/installed-tests.yml/runs?head_sha={head}")
            for run in page["workflow_runs"]
            if run["head_sha"] == head
            and (run["event"] != "pull_request" or is_release_branch(run["head_branch"]))
        ]
    except subprocess.CalledProcessError:
        print("Could not read release PR or Installed runtime tests data from GitHub.", file=sys.stderr)
        return 1

    details = []
    for run in runs:
        state = f"{run['status']}/{run['conclusion'] or 'no conclusion'}"
        if run["status"] == "completed":
            # A successful workflow can contain skipped jobs. Check the jobs
            # from the same attempt as the workflow result.
            endpoint = f"{repo}/actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs"
            try:
                pages = api_pages(endpoint)
            except subprocess.CalledProcessError:
                details.append(f"{run['html_url']} ({state}, could not read installed jobs)")
                continue
            jobs = [
                job
                for page in pages
                for job in page["jobs"]
                if job["name"] == "installed"
            ]
            if run["conclusion"] == "success" and jobs and all(
                job["status"] == "completed" and job["conclusion"] == "success"
                for job in jobs
            ):
                print(f"{label}: {state}, installed job successful ({run['html_url']}).")
                return 0
            job_states = ", ".join(
                f"{job['name']} job {job['status']}/{job['conclusion'] or 'no conclusion'}"
                for job in jobs
            )
            state += f", {job_states or 'installed job missing'}"
        details.append(f"{run['html_url']} ({state})")

    print(f"{label}: {', '.join(details) or 'no run at this head'}. "
          "A completed, successful installed job is required.",
          file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
