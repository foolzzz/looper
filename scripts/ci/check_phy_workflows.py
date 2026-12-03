#!/usr/bin/env python3
"""Fail when a workflow could give secrets or a write token to a job that may run on the self-hosted pool.

A job is pool-capable when its `runs-on` is anything other than a plain hosted label (a literal
`ubuntu-*`, `macos-*` or `windows-*`): an expression such as `${{ matrix.runner }}` can resolve to the pool.

Checked for every pool-capable job, and for the whole workflow file it lives in:
  - no `pull_request_target` or `workflow_run` trigger anywhere in the file;
  - no `secrets` reference and no `github.token` in the job;
  - effective permissions (the job's, else the workflow's) are exactly `contents: read` and nothing else;
  - release.yml and installed-tests.yml have no pool-capable job at all.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import yaml

HOSTED_LITERAL = re.compile(r"^(ubuntu|macos|windows)-[\w.-]+$|^ubuntu-latest$|^macos-latest$|^windows-latest$")
NEVER_POOL = {"release.yml", "installed-tests.yml"}
FORBIDDEN_TRIGGERS = {"pull_request_target", "workflow_run"}
SECRET_REF = re.compile(r"\bsecrets\b|github\.token", re.IGNORECASE)


def _triggers(doc: dict) -> set[str]:
    on = doc.get("on", doc.get(True, {}))  # YAML 1.1 parses a bare `on` key as True
    if isinstance(on, str):
        return {on}
    if isinstance(on, list):
        return set(on)
    return set(on or {})


def pool_capable(job: dict) -> bool:
    runs_on = job.get("runs-on")
    if isinstance(runs_on, str) and HOSTED_LITERAL.match(runs_on):
        return False
    return True


def violations(workflows: Path) -> list[str]:
    found: list[str] = []
    for path in sorted(workflows.glob("*.y*ml")):
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        bad = _triggers(doc) & FORBIDDEN_TRIGGERS
        if bad:
            found.append(f"{path.name}: forbidden trigger {sorted(bad)}")
        for name, job in (doc.get("jobs") or {}).items():
            if not pool_capable(job):
                continue
            where = f"{path.name}:{name}"
            if path.name in NEVER_POOL:
                found.append(f"{where}: this workflow must stay on hosted runners")
            if SECRET_REF.search(json.dumps(job)):
                found.append(f"{where}: references secrets or github.token")
            perms = job.get("permissions", doc.get("permissions"))
            if perms != {"contents": "read"}:
                found.append(f"{where}: permissions must be exactly contents: read (got {perms!r})")
    return found


def main() -> int:
    root = Path(__file__).resolve().parents[2] / ".github" / "workflows"
    problems = violations(root)
    for line in problems:
        print(line, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
