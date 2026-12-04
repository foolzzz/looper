#!/usr/bin/env python3
# Refresh from green main runs: python scripts/refresh_test_timeouts.py RUN_ID [RUN_ID ...]
"""Build per-test wall-clock limits from the JUnit reports of recent green runs.

The default limit is ``max(10 x the p99 of every test's p99 duration, 120 s)``:
the 120 s floor dominates with the current suite, and no green-run test has ever
reached it without also receiving an explicit override. A test whose triple
historical maximum would exceed the default gets its own limit, rounded up to
the next 10 s, never below 3 x its observed maximum, so a slow-but-normal run
never fails while a hung test fails inside the shard's 30-minute budget.
"""

from __future__ import annotations

import argparse
import json
import math
import subprocess
import tempfile
from pathlib import Path, PurePosixPath
from statistics import quantiles
from xml.etree import ElementTree as ET


REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_FLOOR_SECONDS = 120.0
HEADROOM_FACTOR = 3.0
ROUND_TO_SECONDS = 10


def _nodeid(file: str, classname: str | None, name: str | None) -> str:
    """Invert pytest's xunit1 classname/name split back into a collected node id.

    The classname follows the node id: its dotted prefix is the collecting
    module (which can differ from ``file`` when a test class is imported into
    another test module) and the remaining parts are nested classes. Module
    parts are snake_case path components, class parts start with an uppercase
    letter; a module-level function leaves no class part.
    """
    if not classname or not name:
        raise ValueError(f"Missing classname or name for {file}")
    parts = classname.split(".")
    first_class = next(
        (index for index, part in enumerate(parts) if part and part[0].isupper()), len(parts))
    module_parts, class_parts = parts[:first_class], parts[first_class:]
    if not module_parts or module_parts[0] != "tests":
        raise ValueError(f"classname {classname} does not resolve to a tests/ module for {file}")
    module_path = PurePosixPath(*module_parts).with_suffix(".py").as_posix()
    if class_parts:
        return f"{module_path}::{'::'.join(class_parts)}::{name}"
    return f"{module_path}::{name}"


def collect_samples(run_dirs: list[Path]) -> dict[str, list[float]]:
    """Per-node seconds across every shard report of every run."""
    samples: dict[str, list[float]] = {}
    for run_dir in run_dirs:
        for report in sorted(run_dir.glob("agent-shard-junit-*/agent-shard-junit.xml")):
            for case in ET.parse(report).iter("testcase"):
                path = PurePosixPath(case.get("file", ""))
                if path.is_absolute() or ".." in path.parts or not str(path).startswith("tests/") \
                        or path.suffix != ".py":
                    raise ValueError(f"Missing or invalid test file in {report}; use junit_family=xunit1")
                seconds = float(case.attrib["time"])
                if not math.isfinite(seconds) or seconds < 0:
                    raise ValueError(f"Invalid test duration for {path}")
                samples.setdefault(
                    _nodeid(path.as_posix(), case.get("classname"), case.get("name")), []).append(seconds)
    if not samples:
        raise ValueError("no test cases found in the given reports")
    return samples


def _p99(samples: list[float]) -> float:
    if len(samples) == 1:
        return samples[0]
    return quantiles(sorted(samples), n=100, method="inclusive")[-1]


def build_timeouts(samples: dict[str, list[float]]) -> dict:
    per_test_p99 = sorted(_p99(values) for values in samples.values())
    default = max(10.0 * _p99(per_test_p99), DEFAULT_FLOOR_SECONDS)
    overrides: dict[str, int] = {}
    for nodeid, values in sorted(samples.items()):
        required = HEADROOM_FACTOR * max(values)
        if required > default:
            overrides[nodeid] = int(math.ceil(required / ROUND_TO_SECONDS) * ROUND_TO_SECONDS)
    return {"default": int(default), "overrides": overrides}


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_ids", nargs="+", type=int, help="completed green Python Tests workflow run IDs")
    args = parser.parse_args(argv)
    try:
        with tempfile.TemporaryDirectory(prefix="looper-test-timeouts-") as directory:
            run_dirs: list[Path] = []
            for run_id in args.run_ids:
                run_dir = Path(directory) / str(run_id)
                subprocess.run(
                    ["gh", "run", "download", str(run_id), "--repo", "foolzzz/looper",
                     "--pattern", "agent-shard-junit-*", "--dir", str(run_dir)], check=True,
                )
                run_dirs.append(run_dir)
            timeouts = build_timeouts(collect_samples(run_dirs))
        target = REPO_ROOT / "tests" / "test_timeouts.json"
        target.write_text(json.dumps(timeouts, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    except (OSError, ValueError, KeyError, ET.ParseError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"Cannot refresh test timeouts: {exc}\n")
    print(
        f"Default timeout {timeouts['default']} s with {len(timeouts['overrides'])} explicit overrides "
        f"from {len(args.run_ids)} runs -> {target}"
    )


if __name__ == "__main__":
    main()
