#!/usr/bin/env python3
"""Rerun a pool shard's failed tests once and record the ones that passed the second time.

Used by the agent-system job on the self-hosted pool only (hosted shards keep their single run):

  plan    read the first run's JUnit file; exit 0 when a rerun is worth starting, 3 (with the reason) when not.
  record  compare the first run with the rerun; write the job summary and, when some test failed first and passed
          on the rerun, the `flaky-<run id>-<shard>.json` artifact. Exit 0 only when every first-run failure
          passed on the rerun; anything else (rerun failed, did not run, selected nothing) exits 1, as today.

A first run that ended without a failed test (interrupted at the deadline, collection crash) is never rerun.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

MAX_RERUN = 25  # more failures than this point at a broken change, not at flaky tests
MIN_SECONDS_LEFT = 180  # a rerun needs time to start the workers and to run the tests

EXIT_NO_RERUN = 3


def _error_line(element: ET.Element) -> str:
    text = (element.get("message") or "").strip() or (element.text or "").strip()
    line = next((part.strip() for part in text.splitlines() if part.strip()), "")
    return line[:200]


def _cases(junit: Path) -> dict[str, tuple[bool, str]]:
    """test id -> (failed, first error line). A test that both errored and failed counts as failed."""
    out: dict[str, tuple[bool, str]] = {}
    for case in ET.parse(junit).getroot().iter("testcase"):
        test_id = f"{case.get('classname', '')}::{case.get('name', '')}"
        bad = case.find("failure")
        if bad is None:
            bad = case.find("error")
        failed = bad is not None
        line = _error_line(bad) if bad is not None else ""
        previous = out.get(test_id)
        out[test_id] = (failed or (previous is not None and previous[0]), line or (previous[1] if previous else ""))
    return out


def failed_ids(junit: Path) -> dict[str, str]:
    return {test_id: line for test_id, (failed, line) in _cases(junit).items() if failed}


def _summary(text: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(text.rstrip("\n") + "\n")


def plan(junit: Path, deadline: int | None, now: float | None = None) -> str | None:
    """None when the failed tests should be rerun, else the reason they are not."""
    if not junit.is_file():
        return "the first run wrote no JUnit file"
    failed = failed_ids(junit)
    if not failed:
        return "the first run ended without a failed test (interrupted or crashed)"
    if len(failed) > MAX_RERUN:
        return f"{len(failed)} tests failed (more than {MAX_RERUN}): not treated as flaky"
    left = None if deadline is None else deadline - (time.time() if now is None else now)
    if left is not None and left < MIN_SECONDS_LEFT:
        return f"only {int(left)}s left before the test deadline"
    return None


def record(first: Path, second: Path, rerun_rc: str, out_dir: Path, run_id: str, shard: str, run_url: str) -> int:
    failed_first = failed_ids(first) if first.is_file() else {}
    if not failed_first:
        _summary("### Pool shard failed; nothing to rerun\nThe first run had no failed test to rerun.")
        return 1
    after = _cases(second) if rerun_rc == "0" or second.is_file() else {}
    recovered = {t: line for t, line in failed_first.items() if t in after and not after[t][0]}
    still_failing = [t for t in failed_first if t not in recovered]
    if recovered:
        out_dir.mkdir(parents=True, exist_ok=True)
        payload = {"run_id": run_id, "shard": shard, "run_url": run_url,
                   "tests": [{"test_id": t, "first_error": line, "run_url": run_url} for t, line in recovered.items()]}
        (out_dir / f"flaky-{run_id}-{shard}.json").write_text(json.dumps(payload, indent=1) + "\n", encoding="utf-8")
        _summary("### Failed first, passed on rerun: " + ", ".join(f"`{t}`" for t in recovered))
    if still_failing or rerun_rc != "0":
        _summary("### Rerun did not pass (rerun exit code " + rerun_rc + "), the shard fails\n"
                 + "\n".join(f"- `{t}`" for t in still_failing))
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_plan = sub.add_parser("plan")
    p_plan.add_argument("--junit", type=Path, required=True)
    p_plan.add_argument("--deadline", type=int, default=None, help="epoch second the test step is interrupted at")
    p_rec = sub.add_parser("record")
    p_rec.add_argument("--first", type=Path, required=True)
    p_rec.add_argument("--second", type=Path, required=True)
    p_rec.add_argument("--rerun-rc", default="skipped", help="exit code of the rerun, or 'skipped'")
    p_rec.add_argument("--out-dir", type=Path, required=True)
    p_rec.add_argument("--run-id", required=True)
    p_rec.add_argument("--shard", required=True)
    p_rec.add_argument("--run-url", default="")
    args = parser.parse_args(argv)
    if args.cmd == "plan":
        reason = plan(args.junit, args.deadline)
        if reason:
            print(f"not rerunning: {reason}", file=sys.stderr)
            _summary(f"### Failed tests not rerun\n{reason}")
            return EXIT_NO_RERUN
        print(len(failed_ids(args.junit)))
        return 0
    return record(args.first, args.second, args.rerun_rc, args.out_dir, args.run_id, args.shard, args.run_url)


if __name__ == "__main__":
    sys.exit(main())
