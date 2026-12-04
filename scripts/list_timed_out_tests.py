#!/usr/bin/env python3
"""List test ids that tripped the per-test watchdog in a pytest JUnit report.

The shard step that uploads ``agent-shard-junit.xml`` runs even when tests fail,
so a timed-out test is named here instead of leaving only "shard failed".
Exit code stays zero: this is a reporting step; the pytest run already failed.
"""

from __future__ import annotations

import argparse
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree as ET


def _nodeid(file: str, classname: str | None, name: str | None) -> str:
    """Rebuild the collected node id; the classname's module prefix can differ from
    ``file`` when a test class is imported into another test module."""
    if not classname or not name:
        return f"{file}::{name}"
    parts = classname.split(".")
    first_class = next(
        (index for index, part in enumerate(parts) if part and part[0].isupper()), len(parts))
    module_parts, class_parts = parts[:first_class], parts[first_class:]
    module_path = PurePosixPath(*module_parts).with_suffix(".py").as_posix()
    if class_parts:
        return f"{module_path}::{'::'.join(class_parts)}::{name}"
    return f"{module_path}::{name}"


# The watchdog has two JUnit shapes. The signal method fails the test with a
# "Timeout >..." message; the thread method (the CI default, macOS-safe) hard-exits
# the xdist worker, which then records the in-flight test as a
# "worker ... crashed while running ..." error carrying the same node id.
_TIMEOUT_MARKERS = ("Timeout (>", "crashed while running")


def timed_out_ids(report: Path) -> list[str]:
    ids: list[str] = []
    for case in ET.parse(report).iter("testcase"):
        for result in (*case.findall("failure"), *case.findall("error")):
            text = f"{result.get('message', '')} {result.text or ''}"
            if any(marker in text for marker in _TIMEOUT_MARKERS):
                ids.append(_nodeid(case.get("file", ""), case.get("classname"), case.get("name")))
                break
    return ids


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reports", nargs="+", type=Path, help="JUnit XML report paths")
    args = parser.parse_args(argv)
    found: list[str] = []
    for report in args.reports:
        if not report.is_file():
            print(f"{report}: report missing (the run may have been cancelled before pytest wrote it)")
            continue
        found.extend(timed_out_ids(report))
    if not found:
        print("No per-test timeouts recorded.")
        return
    print(f"{len(found)} test(s) exceeded their per-test timeout:")
    for nodeid in found:
        print(f"  TIMED OUT: {nodeid}")


if __name__ == "__main__":
    main()
