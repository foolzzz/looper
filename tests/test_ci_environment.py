"""The suite retains bridge source history and portable current launch paths."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

from model_launch_parity import above_root_normalized

ROOT = Path(__file__).resolve().parents[1]
NAMES = ("CLAUDE.md", ".claude/CLAUDE.md", ".claude/rules/**", "AGENTS.md", ".claude/AGENTS.md")


def test_python_tests_job_fetches_the_full_history() -> None:
    # The supported v2.13.165 bridge source must remain available to startup validation.
    text = (ROOT / ".github/workflows/python-tests.yml").read_text()
    job = text[text.index("  agent-system:"):text.index("  dashboard:")]
    checkout = re.search(r"uses: actions/checkout@\S+\n(?:\s+with:\n(?:\s+\S.*\n)+)?", job)
    assert checkout and re.search(r"fetch-depth:\s*0\b", checkout.group(0)), job


def test_python_tests_job_stages_dashboard_before_pytest() -> None:
    text = (ROOT / ".github/workflows/python-tests.yml").read_text()
    job = text[text.index("  agent-system:"):text.index("  agent-system-result:")]
    node = re.search(r"uses: actions/setup-node@\S+", job)
    stage = re.search(r"^\s+run: scripts/stage-dashboard\.sh\s*$", job, re.MULTILINE)
    tests = re.search(r"^\s+run: .*python -m pytest\b", job, re.MULTILINE)
    assert node and stage and tests, job
    assert node.start() < stage.start() < tests.start(), job
    steps = yaml.safe_load(text)["jobs"]["agent-system"]["steps"]
    build = next(step for step in steps if step.get("run") == "scripts/stage-dashboard.sh")
    # Docs-only and verified-tree pull requests skip the shard's test steps together (skip_tests).
    assert build["if"] == "needs.changes.outputs.skip_tests != 'true'"


@pytest.mark.parametrize("workflow,job_name", [
    ("python-tests", "agent-system"), ("python-tests", "bridge-schema-pg18"),
    ("python-tests", "provenance"), ("installed-tests", "installed"),
])
def test_parallel_database_jobs_raise_postgres_lock_capacity(workflow: str, job_name: str) -> None:
    text = (ROOT / f".github/workflows/{workflow}.yml").read_text()
    job = re.split(r"\n  (?=\S)", text.split(f"  {job_name}:\n", 1)[1], maxsplit=1)[0]
    skip = "skip_tests" if job_name == "agent-system" else "docs_only"  # the shards also skip on a verified tree
    configure = re.search(
        r"      - name: Increase PostgreSQL lock capacity\n"
        rf"(?:        if: needs.changes.outputs.{skip} != 'true'\n)?"
        r"(?:        env:\n(?:          \S.*\n)+)?"  # the agent shards pass the runner label and the service id
        r"        run: \|\n((?:          .*\n)+)", job)
    assert configure, job
    assert (f"if: needs.changes.outputs.{skip} != 'true'" in configure.group(0)) == (workflow == "python-tests")
    script = configure.group(1)
    assert "ALTER SYSTEM SET max_locks_per_transaction = 1024" in script
    assert script.index("ALTER SYSTEM") < script.index("docker restart")
    if job_name == "agent-system":
        # Pool shards keep the database on a tmpfs that a restart empties: the setting then comes from an init script,
        # and the wait is over TCP for the final server. Both paths end with the same assertion.
        assert "docker-entrypoint-initdb.d" in script and "max_locks_per_transaction = 1024" in script
        assert script.index("docker restart") < script.index("-h 127.0.0.1")
        final = script[script.index('test "$(docker exec'):].splitlines()[0]
        assert 'SHOW max_locks_per_transaction' in final and final.endswith('= 1024')
    else:
        assert script.index("docker restart") < script.index("pg_isready")
        assert 'test "$(docker exec' in script and 'SHOW max_locks_per_transaction' in script
        assert script.rstrip().endswith('= 1024')
    assert configure.start() < job.index("python -m pytest"), job


@pytest.mark.parametrize("ancestors", [("/private/tmp", "/private", ""), ("/tmp", "")])
def test_settings_comparison_ignores_the_hosts_temp_root_ancestors(ancestors: tuple[str, ...]) -> None:
    root = "/tmp/looper-x"
    excludes = [f"{root}/{n}" for n in NAMES]
    for above in ancestors:
        excludes += [f"{above}/{n}" for n in NAMES]
    excludes.append(f"{root}/home/.claude/CLAUDE.md")
    text = json.dumps({"claudeMdExcludes": excludes}, separators=(",", ":"))
    pinned = json.dumps({"claudeMdExcludes": [f"<root>/{n}" for n in NAMES] + [f"<above>/{n}" for n in NAMES]
                         + ["<root>/home/.claude/CLAUDE.md"]}, separators=(",", ":"))
    assert above_root_normalized(text, root) == above_root_normalized(pinned, root) == pinned
