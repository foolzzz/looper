#!/usr/bin/env python3
"""Print the tests that failed first and passed on a pool rerun at least N times in the last D days.

Read-only: lists the repository's workflow artifacts, downloads the `flaky-<run id>-<shard>` ones (written by
scripts/ci/flaky_rerun.py) and counts, per test id, the distinct (run, shard) pairs. No issue or comment is created;
a scheduled caller reads the output and decides what to file.

  python3 scripts/ci/flaky_report.py [--repo OWNER/NAME] [--days 7] [--min 3] [--json]

Needs the `gh` CLI with read access (it handles the artifact download redirect).
"""

from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import re
import subprocess
import sys
import zipfile
from typing import Callable

ARTIFACT = re.compile(r"^flaky-(\d+)-(\d+)$")
PAGE = 100

Fetch = Callable[[str], bytes]


def gh_fetch(path: str) -> bytes:
    return subprocess.run(["gh", "api", path], check=True, capture_output=True, timeout=120).stdout


def _parse(stamp: str) -> dt.datetime:
    return dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def flaky_artifacts(repo: str, since: dt.datetime, fetch: Fetch) -> list[dict]:
    """Unexpired `flaky-*` artifacts created at or after `since` (the API lists newest first)."""
    found: list[dict] = []
    page = 1
    while True:
        listing = json.loads(fetch(f"repos/{repo}/actions/artifacts?per_page={PAGE}&page={page}"))
        items = listing.get("artifacts", [])
        for item in items:
            if _parse(item["created_at"]) < since:
                return found
            if not item.get("expired") and ARTIFACT.match(item["name"]):
                found.append(item)
        if len(items) < PAGE:
            return found
        page += 1


def collect(repo: str, since: dt.datetime, fetch: Fetch) -> dict[str, dict]:
    """test id -> {'count': distinct (run, shard) occurrences, 'last_url', 'first_error'}."""
    seen: dict[str, dict] = {}
    pairs: dict[str, set[tuple[str, str]]] = {}
    for item in flaky_artifacts(repo, since, fetch):
        archive = zipfile.ZipFile(io.BytesIO(fetch(f"repos/{repo}/actions/artifacts/{item['id']}/zip")))
        for name in archive.namelist():
            if not name.endswith(".json"):
                continue
            data = json.loads(archive.read(name))
            key = (str(data["run_id"]), str(data["shard"]))
            for test in data.get("tests", []):
                entry = seen.setdefault(test["test_id"], {"count": 0, "last_url": "", "first_error": ""})
                if key in pairs.setdefault(test["test_id"], set()):
                    continue
                pairs[test["test_id"]].add(key)
                entry["count"] += 1
                if not entry["last_url"]:  # newest artifact first
                    entry["last_url"] = test.get("run_url", "")
                    entry["first_error"] = test.get("first_error", "")
    return seen


def main(argv: list[str] | None = None, fetch: Fetch = gh_fetch, now: dt.datetime | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", default="foolzzz/looper")
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--min", type=int, default=3, dest="minimum", help="report tests rerun-passed at least this often")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    since = (now or dt.datetime.now(dt.timezone.utc)) - dt.timedelta(days=args.days)
    flaky = {t: v for t, v in collect(args.repo, since, fetch).items() if v["count"] >= args.minimum}
    ranked = sorted(flaky.items(), key=lambda kv: (-kv[1]["count"], kv[0]))
    if args.json:
        print(json.dumps([{"test_id": t, **v} for t, v in ranked], indent=1))
    else:
        for test_id, v in ranked:
            print(f"{v['count']}\t{test_id}\t{v['last_url']}\t{v['first_error']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
