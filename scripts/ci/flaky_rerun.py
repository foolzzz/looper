#!/usr/bin/env python3
"""Rerun a pool shard's failed tests once and record the ones that passed the second time.

Used by the agent-system job on the self-hosted pool only (hosted shards keep their single run):

  plan    read the first run's exit code, JUnit file and session report; exit 0 when a rerun is worth starting,
          3 (with the reason) when not.
  record  compare the first run with the rerun; write the job summary and, when some test failed first and passed
          on the rerun, the `flaky-<run id>-<shard>.json` artifact. Exit 0 only when every first-run failure
          passed on the rerun; anything else (rerun failed, did not run, selected nothing, skipped) exits 1, as today.

Only a first run that exited with 1 (pytest finished the session and some tests failed) is rerun. Any other exit
code (interrupted, internal error, usage or collection error, nothing collected, timeout, crash) keeps the shard red
even when its JUnit file lists a few failed tests: most of that shard's tests may never have run.

A rerun can only clear failures that the JUnit file accounts for. The test suite's runtime-root guard reports its own
failures in the session report (PYTEST_LOOPER_SESSION_REPORT, tests/runtime_root_guard): refusals charged to no test or
to another test (exit code 1 without a JUnit entry), tests it failed, workers that went down without their report. Any
entry there, or a missing or unreadable report, keeps the shard red without a rerun.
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
TESTS_FAILED = "1"  # pytest's exit code for a session that ran to the end with failed tests

PASSED, SKIPPED, FAILED = "passed", "skipped", "failed"
_RANK = {PASSED: 0, SKIPPED: 1, FAILED: 2}  # one test reported twice keeps its worst outcome


def _error_line(element: ET.Element) -> str:
    text = (element.get("message") or "").strip() or (element.text or "").strip()
    line = next((part.strip() for part in text.splitlines() if part.strip()), "")
    return line[:200]


def _cases(junit: Path) -> dict[str, tuple[str, str]]:
    """test id -> (outcome, first error line). Failed (a failure or an error) outranks skipped, skipped outranks
    passed; a test that is not in the file did not run."""
    out: dict[str, tuple[str, str]] = {}
    for case in ET.parse(junit).getroot().iter("testcase"):
        test_id = f"{case.get('classname', '')}::{case.get('name', '')}"
        bad = case.find("failure")
        if bad is None:
            bad = case.find("error")
        outcome = FAILED if bad is not None else SKIPPED if case.find("skipped") is not None else PASSED
        line = _error_line(bad) if bad is not None else ""
        previous = out.get(test_id)
        if previous is not None and _RANK[previous[0]] > _RANK[outcome]:
            outcome = previous[0]
        out[test_id] = (outcome, line or (previous[1] if previous else ""))
    return out


def _read(junit: Path) -> dict[str, tuple[str, str]] | None:
    """The cases of a JUnit file, or None when it is missing or not readable."""
    try:
        return _cases(junit) if junit.is_file() else None
    except (ET.ParseError, OSError):
        return None


def failed_ids(junit: Path) -> dict[str, str]:
    return {test_id: line for test_id, (outcome, line) in (_read(junit) or {}).items() if outcome == FAILED}


def _summary(text: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(text.rstrip("\n") + "\n")


def _session_failures(report: Path) -> list[dict] | None:
    """The session report's failures, or None when it is missing, unreadable or not in the expected shape."""
    try:
        data = json.loads(report.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    failures = data.get("session_failures") if isinstance(data, dict) else None
    if not isinstance(failures, list) or not all(isinstance(item, dict) for item in failures):
        return None
    return failures


def plan(junit: Path, session_report: Path, exit_code: str, deadline: int | None,
         now: float | None = None) -> str | None:
    """None when the failed tests should be rerun, else the reason they are not."""
    exit_code = exit_code.strip()
    if exit_code != TESTS_FAILED:
        reason = (f"the first run exited with {exit_code or 'no recorded exit code'}, not {TESTS_FAILED}: "
                "it was interrupted, crashed or did not finish, so its failures are not rerun")
        if exit_code in {"124", "130"}:
            reason += f"\nBudget timeout or interrupt exit ({exit_code}): the pool did not rerun the shard."
        return reason
    session = _session_failures(session_report)
    if session is None:
        return ("the first run left no readable session report, so failures outside its JUnit file cannot be ruled "
                "out")
    if session:
        listed = "\n".join(f"- {item.get('kind')}: {str(item.get('detail'))[:200]}" for item in session[:20])
        more = f"\n- ... {len(session) - 20} more" if len(session) > 20 else ""
        return (f"the first run reported {len(session)} test-guard failure(s) that a rerun cannot clear:\n"
                f"{listed}{more}")
    cases = _read(junit)
    if cases is None:
        return "the first run wrote no readable JUnit file"
    failed = {test_id for test_id, (outcome, _line) in cases.items() if outcome == FAILED}
    if not failed:
        return "the first run's JUnit file lists no failed test"
    if len(failed) > MAX_RERUN:
        return f"{len(failed)} tests failed (more than {MAX_RERUN}): not treated as flaky"
    left = None if deadline is None else deadline - (time.time() if now is None else now)
    if left is not None and left < MIN_SECONDS_LEFT:
        return f"only {int(left)}s left before the test deadline"
    return None


def record(first: Path, second: Path, rerun_rc: str, out_dir: Path, run_id: str, shard: str, run_url: str) -> int:
    failed_first = failed_ids(first)
    if not failed_first:
        _summary("### Pool shard failed; nothing to rerun\nThe first run had no failed test to rerun.")
        return 1
    # A rerun that did not start has no result, whatever file a former step may have left behind.
    after = (_read(second) or {}) if rerun_rc.isdigit() else {}
    # Recovered means the rerun reported the test as passed: a skip or an absent test proves nothing.
    recovered = {t: line for t, line in failed_first.items() if after.get(t, (None, ""))[0] == PASSED}
    still_failing = [t for t in failed_first if t not in recovered]
    if recovered:
        out_dir.mkdir(parents=True, exist_ok=True)
        payload = {"run_id": run_id, "shard": shard, "run_url": run_url,
                   "tests": [{"test_id": t, "first_error": line, "run_url": run_url} for t, line in recovered.items()]}
        (out_dir / f"flaky-{run_id}-{shard}.json").write_text(json.dumps(payload, indent=1) + "\n", encoding="utf-8")
        _summary("### Failed first, passed on rerun: " + ", ".join(f"`{t}`" for t in recovered))
    if still_failing or rerun_rc != "0":
        what = f"Rerun did not pass (rerun exit code {rerun_rc})" if rerun_rc.isdigit() else "Failed tests not rerun"
        _summary(f"### {what}, the shard fails\n"
                 + "\n".join(f"- `{t}`: {after[t][0] if t in after else 'not run'} on rerun" for t in still_failing))
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_plan = sub.add_parser("plan")
    p_plan.add_argument("--junit", type=Path, required=True)
    p_plan.add_argument("--session-report", type=Path, required=True,
                        help="the first run's session report (PYTEST_LOOPER_SESSION_REPORT)")
    p_plan.add_argument("--exit-code", required=True, help="the first run's exit code (empty when not recorded)")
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
        reason = plan(args.junit, args.session_report, args.exit_code, args.deadline)
        if reason:
            print(f"not rerunning: {reason}", file=sys.stderr)
            _summary(f"### Failed tests not rerun\n{reason}")
            return EXIT_NO_RERUN
        print(len(failed_ids(args.junit)))
        return 0
    return record(args.first, args.second, args.rerun_rc, args.out_dir, args.run_id, args.shard, args.run_url)


if __name__ == "__main__":
    sys.exit(main())
