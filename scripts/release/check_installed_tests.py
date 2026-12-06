#!/usr/bin/env python3
"""Require a successful installed-runtime workflow run at a release PR's head."""

import argparse
import json
import subprocess
import sys

RELEASE_PREFIX = "codex/release-"


def api_pages(endpoint):
    return json.loads(subprocess.check_output(["gh", "api", "--paginate", "--slurp", endpoint]))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository", help="GitHub repository in owner/name form")
    parser.add_argument("tag_commit", help="commit SHA of the release tag")
    args = parser.parse_args(argv)
    repo = f"repos/{args.repository}"
    try:
        prs = [
            pr
            for page in api_pages(f"{repo}/commits/{args.tag_commit}/pulls")
            for pr in page
            if pr["merged_at"]
            and pr["base"]["ref"] == "main"
            and pr["head"]["ref"].lower().startswith(RELEASE_PREFIX)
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
            # GitHub can report success for a workflow with only skipped jobs.
            and (run["event"] != "pull_request" or run["head_branch"].lower().startswith(RELEASE_PREFIX))
        ]
    except subprocess.CalledProcessError:
        print("Could not read release PR or Installed runtime tests data from GitHub.", file=sys.stderr)
        return 1

    for run in runs:
        if run["status"] == "completed" and run["conclusion"] == "success":
            print(f"{label}: completed/success ({run['html_url']}).")
            return 0

    details = ", ".join(
        f"{run['html_url']} ({run['status']}/{run['conclusion'] or 'no conclusion'})"
        for run in runs
    )
    print(f"{label}: {details or 'no run at this head'}. A completed, successful run is required.",
          file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
