"""The per-test timeout table and its attachment to collected tests."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests import conftest


ROOT = Path(__file__).resolve().parents[1]
TIMEOUTS_PATH = ROOT / "tests" / "test_timeouts.json"


@pytest.mark.timeout(180, method="thread")
def test_committed_timeout_table_loads_and_points_at_collected_tests() -> None:
    table = conftest._load_test_timeouts(TIMEOUTS_PATH)
    assert table["default"] >= 120.0
    assert table["overrides"]
    # Every override must be a node id the suite still collects, so a rename cannot leave a silent dead entry.
    # Collect only the files that carry overrides (a handful), never the whole suite under its own watchdog.
    files = sorted({nodeid.split("::", 1)[0] for nodeid in table["overrides"]})
    env = {key: value for key, value in os.environ.items()
           if key not in ("LOOPER_TEST_DATABASE_URL", "LOOPER_TEST_SHARD", "PYTEST_ADDOPTS")}
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", *files],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=150,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    collected = {
        line.strip() for line in result.stdout.splitlines()
        if line.startswith("tests/") and "::" in line
    }
    unknown = sorted(set(table["overrides"]) - collected)
    assert not unknown, f"timeout overrides without a collected test: {unknown}"


@pytest.mark.parametrize(
    "content",
    [
        None,
        "{",
        "{}",
        "[]",
        '{"default": -1}',
        '{"default": 0}',
        '{"default": "120"}',
        '{"default": true}',
        '{"default": 120, "overrides": []}',
        '{"default": 120, "overrides": {"test_a.py::test_x": 5}}',
        '{"default": 120, "overrides": {"tests/test_a.py": 5}}',
        '{"default": 120, "overrides": {"tests/test_a.py::test_x": "5"}}',
        '{"default": 120, "overrides": {"tests/test_a.py::test_x": -5}}',
        '{"default": 120, "unexpected": 1}',
    ],
)
def test_timeout_table_fails_clearly_when_invalid(tmp_path: Path, content: str | None) -> None:
    path = tmp_path / "test_timeouts.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    with pytest.raises(pytest.UsageError, match="test_timeouts.json"):
        conftest._load_test_timeouts(path)


class _FakeItem:
    def __init__(self, nodeid: str) -> None:
        self.nodeid = nodeid
        self._markers: list[pytest.Mark] = []

    def get_closest_marker(self, name: str) -> pytest.Mark | None:
        return next((marker for marker in self._markers if marker.name == name), None)

    def add_marker(self, marker: pytest.Mark) -> None:
        self._markers.append(marker)


def _config_with(table: dict) -> SimpleNamespace:
    stash = pytest.Stash()
    stash[conftest._TEST_TIMEOUTS] = table
    return SimpleNamespace(stash=stash)


def test_default_and_override_timeouts_are_attached_with_thread_method() -> None:
    config = _config_with({
        "default": 120.0,
        "overrides": {"tests/test_slow.py::test_slow_case": 600.0},
    })
    plain = _FakeItem("tests/test_plain.py::test_case")
    slow = _FakeItem("tests/test_slow.py::test_slow_case")
    explicit = _FakeItem("tests/test_timeout_probe.py::test_probe")
    explicit.add_marker(pytest.mark.timeout(2, method="thread"))
    installed = _FakeItem("tests/test_browser.py::test_real_cli_case")
    installed.add_marker(pytest.mark.installed)

    conftest.pytest_collection_modifyitems(config, [plain, slow, explicit, installed])

    plain_mark = plain.get_closest_marker("timeout")
    slow_mark = slow.get_closest_marker("timeout")
    explicit_mark = explicit.get_closest_marker("timeout")
    assert plain_mark.args == (120.0,) and plain_mark.kwargs == {"method": "thread"}
    assert slow_mark.args == (600.0,) and slow_mark.kwargs == {"method": "thread"}
    # An explicit marker on the test itself always wins over the table.
    assert explicit_mark.args == (2,) and len(explicit._markers) == 1
    # No JUnit history exists outside the eight shards: installed/provenance runs stay unlimited.
    assert installed.get_closest_marker("timeout") is None and len(installed._markers) == 1


@pytest.mark.timeout(180, method="thread")
def test_timeout_probe_fails_and_is_named(tmp_path: Path) -> None:
    # End-to-end under xdist, the same shape as a CI shard: the thread watchdog hard-exits the
    # worker, xdist records the in-flight node id as a crash, and the summary step names it from JUnit.
    junit = tmp_path / "probe-junit.xml"
    env = {**os.environ, "LOOPER_RUN_TIMEOUT_PROBE": "1"}
    env.pop("LOOPER_TEST_DATABASE_URL", None)
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-n", "1", "-p", "no:cacheprovider",
         "--junitxml", str(junit), "-o", "junit_family=xunit1", "tests/test_timeout_probe.py"],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode != 0
    assert "test_timeout_watchdog_names_the_overrunning_test" in result.stdout
    assert "crashed while running" in result.stdout

    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import list_timed_out_tests
    finally:
        sys.path.remove(str(ROOT / "scripts"))
    assert list_timed_out_tests.timed_out_ids(junit) == [
        "tests/test_timeout_probe.py::test_timeout_watchdog_names_the_overrunning_test",
    ]


def test_timeout_probe_is_skipped_by_default() -> None:
    env = {key: value for key, value in os.environ.items() if key != "LOOPER_RUN_TIMEOUT_PROBE"}
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/test_timeout_probe.py"],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 skipped" in result.stdout


_JUNIT_WITH_TIMEOUT = """<?xml version="1.0" encoding="utf-8"?>
<testsuites name="pytest tests"><testsuite name="pytest" errors="1" failures="1" skipped="0" tests="3">
<testcase classname="tests.test_ok" name="test_passes" file="tests/test_ok.py" line="3" time="0.1" />
<testcase classname="tests.test_hung" name="test_never_returns" file="tests/test_hung.py" line="8" time="120.0">
<error message='failed on setup with "worker &apos;gw0&apos; crashed while running &apos;tests/test_hung.py::test_never_returns&apos;"'>worker 'gw0' crashed while running 'tests/test_hung.py::test_never_returns'</error>
</testcase>
<testcase classname="tests.test_signal" name="test_signal_timeout" file="tests/test_signal.py" line="2" time="5.0">
<failure message="Timeout (>5.0s) from pytest-timeout.">Failed: Timeout (&gt;5.0s) from pytest-timeout.</failure>
</testcase>
</testsuite></testsuites>"""


def test_summary_step_names_every_timed_out_test(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import list_timed_out_tests
    finally:
        sys.path.remove(str(ROOT / "scripts"))
    report = tmp_path / "agent-shard-junit.xml"
    report.write_text(_JUNIT_WITH_TIMEOUT, encoding="utf-8")

    list_timed_out_tests.main([str(report)])

    output = capsys.readouterr().out
    assert "2 test(s) exceeded their per-test timeout" in output
    assert "TIMED OUT: tests/test_hung.py::test_never_returns" in output
    assert "TIMED OUT: tests/test_signal.py::test_signal_timeout" in output
    assert "test_passes" not in output


def test_summary_step_reports_no_timeouts_and_tolerates_missing_report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import list_timed_out_tests
    finally:
        sys.path.remove(str(ROOT / "scripts"))
    report = tmp_path / "agent-shard-junit.xml"
    report.write_text(_JUNIT_WITH_TIMEOUT.split('<testcase classname="tests.test_hung"')[0]
                      + "</testsuite></testsuites>", encoding="utf-8")

    list_timed_out_tests.main([str(report), str(tmp_path / "missing.xml")])

    output = capsys.readouterr().out
    assert "No per-test timeouts recorded." in output
    assert "report missing" in output


def test_workflow_names_timed_out_tests_in_each_shard() -> None:
    workflow = (ROOT / ".github/workflows/python-tests.yml").read_text(encoding="utf-8")
    shards = workflow.split("  agent-system:\n", 1)[1].split("\n  bridge-schema-pg18:", 1)[0]
    assert "Name timed-out tests" in shards
    assert "if: always()" in shards.split("Name timed-out tests", 1)[1].split("\n      - name:", 1)[0]
    assert "python scripts/list_timed_out_tests.py agent-shard-junit.xml" in shards
