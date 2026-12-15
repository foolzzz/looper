"""Tests for the GitHub-hosted macOS kernel test job and its marker/skip guards."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "ci" / "darwin_kernel_ci.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("darwin_kernel_ci", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


ci = _load_module()


def _workflow() -> dict:
    return yaml.safe_load((ROOT / ".github" / "workflows" / "python-tests.yml").read_text(encoding="utf-8"))


def _workflow_min_tests() -> int:
    return int(_workflow()["jobs"]["darwin-kernel"]["env"]["MIN_DARWIN_KERNEL_TESTS"])


# --- Real repository checks -------------------------------------------------------------------


def test_darwin_kernel_marker_is_registered_in_pyproject() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    markers = pyproject["tool"]["pytest"]["ini_options"]["markers"]
    assert any(m.startswith("darwin_kernel:") for m in markers), markers


def test_every_darwin_guarded_test_is_marked_or_documented() -> None:
    minimum = _workflow_min_tests()
    audit = ci.audit_markers(ROOT, min_tests=minimum)
    assert audit.ok, "\n".join(audit.errors)
    assert audit.marked_count >= minimum
    assert audit.unmarked == ()
    assert audit.incompatible_marked == ()
    assert audit.stale_exclusions == ()


def test_darwin_kernel_workflow_wiring() -> None:
    doc = _workflow()
    jobs = doc["jobs"]
    job = jobs["darwin-kernel"]

    # Routed via `route` to `mac-looper` when available or `macos-15-intel` hosted fallback, never the Linux `phy-looper` pool.
    assert job["runs-on"] == "${{ needs.route.outputs.darwin_runner || 'macos-15-intel' }}"
    assert "phy" not in str(job["runs-on"])
    assert job["needs"] == ["changes", "route"]
    assert "darwin" in jobs["changes"]["outputs"]
    assert jobs["route"]["outputs"]["darwin_runner"] == "${{ steps.route.outputs.darwin_runner }}"
    assert job["if"] == (
        "${{ !cancelled() && needs.changes.result == 'success' && "
        "needs.changes.outputs.docs_only != 'true' && "
        "(needs.changes.outputs.darwin == 'true' || github.event_name == 'workflow_dispatch' || "
        "(github.event_name == 'pull_request' && startsWith(github.head_ref, 'codex/release-'))) }}"
    )
    assert "services" not in job  # no PostgreSQL service on the macOS runner
    assert not job["name"].startswith("Agent system tests")  # distinct from pool-routed shard names

    steps = job["steps"]
    setup_py = next(s for s in steps if str(s.get("uses", "")).startswith("actions/setup-python@"))
    assert setup_py["with"]["python-version"] == "3.11"
    assert setup_py["if"] == "needs.route.outputs.darwin_runner != 'mac-looper'"
    local_py = next(s for s in steps if s.get("name") == "Select preseeded Python 3.11 on mac-looper")
    assert local_py["if"] == "needs.route.outputs.darwin_runner == 'mac-looper'"
    assert local_py["env"] == {"TOOL_CACHE": "${{ runner.tool_cache }}"}
    assert 'echo "$py_bin" >> "$GITHUB_PATH"' in str(local_py["run"])
    assert any("pip install uv" in str(s.get("run", "")) for s in steps)

    marker_step = next(s for s in steps if "check-markers" in str(s.get("run", "")))
    mark_started_step = next(s for s in steps if s.get("id") == "mark-tests-started")
    upload_started_step = next(
        s for s in steps
        if str(s.get("uses", "")).startswith("actions/upload-artifact@")
        and str(s.get("with", {}).get("name", "")).startswith("darwin-kernel-tests-started-")
    )
    run_step = next(s for s in steps if "pytest" in str(s.get("run", "")) and "darwin_kernel" in str(s.get("run", "")))
    junit_step = next(s for s in steps if "check-junit" in str(s.get("run", "")))

    assert (
        steps.index(marker_step)
        < steps.index(mark_started_step)
        < steps.index(upload_started_step)
        < steps.index(run_step)
        < steps.index(junit_step)
    )
    assert job["outputs"]["tests_started"] == "${{ steps.mark-tests-started.outputs.started }}"
    assert upload_started_step["with"]["name"] == "darwin-kernel-tests-started-attempt-${{ github.run_attempt }}"
    assert upload_started_step["with"]["path"] == "darwin-kernel-tests-started.txt"
    assert int(upload_started_step["with"]["retention-days"]) <= 7
    assert "-m darwin_kernel" in run_step["run"]
    assert "-rs" in run_step["run"]
    assert "--junitxml=darwin-kernel-junit.xml" in run_step["run"]
    # The job budget includes time spent waiting for a runner. The pytest step
    # budget starts only after the tests-started marker is written, so a
    # cancellation while still queued still has no marker.
    assert job["timeout-minutes"] == 45
    assert run_step["timeout-minutes"] == 12
    assert [step for step in steps if "timeout-minutes" in step] == [run_step]
    assert junit_step["if"] == "always()"
    assert '"$MIN_DARWIN_KERNEL_TESTS"' in marker_step["run"]
    assert '"$MIN_DARWIN_KERNEL_TESTS"' in junit_step["run"]
    assert int(job["env"]["MIN_DARWIN_KERNEL_TESTS"]) > 0

    # Wired into the required aggregate check via scripts/ci/darwin_kernel_ci.py gate-result:
    # success/skipped pass, failure or post-start non-success fails as DARWIN_KERNEL_FAILED,
    # and pre-start non-success fails as DARWIN_KERNEL_NOT_EXECUTED.
    summary = jobs["agent-system-result"]
    assert "darwin-kernel" in summary["needs"]
    assert not any(
        str(s.get("uses", "")).startswith("actions/setup-python@")
        for s in summary["steps"]
    )
    assert "AGENT_TOOLSDIRECTORY" not in (summary.get("env") or {})
    checkout_step = next(
        s for s in summary["steps"]
        if str(s.get("uses", "")).startswith("actions/checkout@")
    )
    download_step = next(
        s for s in summary["steps"]
        if str(s.get("uses", "")).startswith("actions/download-artifact@")
    )
    summary_step = next(
        s for s in summary["steps"]
        if s.get("name") == "Require shards and any enabled checks to succeed"
    )
    assert (
        summary["steps"].index(checkout_step)
        < summary["steps"].index(download_step)
        < summary["steps"].index(summary_step)
    )
    assert checkout_step["with"]["sparse-checkout"] == "scripts/ci"
    assert download_step["if"] == (
        "needs.darwin-kernel.result != 'success' && needs.darwin-kernel.result != 'skipped'"
    )
    assert download_step["continue-on-error"] is True
    assert download_step["with"]["name"] == "darwin-kernel-tests-started-attempt-${{ github.run_attempt }}"
    assert download_step["with"]["path"] == "darwin-kernel-started"
    assert summary_step["env"]["DARWIN_KERNEL_RESULT"] == "${{ needs.darwin-kernel.result }}"
    assert summary_step["env"]["DARWIN_KERNEL_TESTS_STARTED"] == "${{ needs.darwin-kernel.outputs.tests_started }}"
    assert (
        'python3 scripts/ci/darwin_kernel_ci.py gate-result '
        '--result "$DARWIN_KERNEL_RESULT" '
        '--tests-started "${DARWIN_KERNEL_TESTS_STARTED:-}" '
        '--started-marker darwin-kernel-started/darwin-kernel-tests-started.txt'
    ) in summary_step["run"]


def test_workflow_summary_invokes_gate_result_without_inline_case() -> None:
    summary = _workflow()["jobs"]["agent-system-result"]
    step = next(
        s for s in summary["steps"]
        if s.get("name") == "Require shards and any enabled checks to succeed"
    )
    script = step["run"]
    assert "scripts/ci/darwin_kernel_ci.py gate-result" in script
    assert '--result "$DARWIN_KERNEL_RESULT"' in script
    assert '--tests-started "${DARWIN_KERNEL_TESTS_STARTED:-}"' in script
    assert "--started-marker darwin-kernel-started/darwin-kernel-tests-started.txt" in script
    assert 'case "$DARWIN_KERNEL_RESULT"' not in script
    # The loop over the other optional jobs remains intact.
    assert (
        'for result in "$PG18_RESULT" "$PROVENANCE_RESULT" "$DASHBOARD_RESULT" '
        '"$WHEEL_RESULT" "$PARTITION_RESULT" "$REAL_COLLECTION_RESULT"; do'
    ) in script


_GATE_RESULT_CASES = [
    pytest.param("success", "true", False, 0, "PASSED", "DARWIN_KERNEL_PASSED", id="success-started"),
    pytest.param("success", "", False, 0, "PASSED", "DARWIN_KERNEL_PASSED", id="success-unstarted"),
    pytest.param("skipped", "", False, 0, "PASSED", "DARWIN_KERNEL_PASSED", id="skipped"),
    pytest.param("failure", "true", False, 1, "FAILED", "DARWIN_KERNEL_FAILED", id="failure-started"),
    pytest.param("failure", "", False, 1, "FAILED", "DARWIN_KERNEL_FAILED", id="failure-unstarted"),
    pytest.param("cancelled", "true", False, 1, "FAILED", "DARWIN_KERNEL_FAILED", id="cancelled-started-output"),
    pytest.param("cancelled", "", True, 1, "FAILED", "DARWIN_KERNEL_FAILED", id="cancelled-started-marker-only"),
    pytest.param("cancelled", "true", True, 1, "FAILED", "DARWIN_KERNEL_FAILED", id="cancelled-started-both"),
    pytest.param("cancelled", "", False, 1, "NOT_EXECUTED", "DARWIN_KERNEL_NOT_EXECUTED", id="cancelled-not-started"),
    pytest.param("cancelled", " true ", False, 1, "NOT_EXECUTED", "DARWIN_KERNEL_NOT_EXECUTED", id="cancelled-whitespace-true-not-started"),
    pytest.param("abandoned", "true", False, 1, "FAILED", "DARWIN_KERNEL_FAILED", id="abandoned-started"),
    pytest.param("abandoned", "", True, 1, "FAILED", "DARWIN_KERNEL_FAILED", id="abandoned-started-marker-only"),
    pytest.param("abandoned", "", False, 1, "NOT_EXECUTED", "DARWIN_KERNEL_NOT_EXECUTED", id="abandoned-not-started"),
    pytest.param("", "", False, 1, "NOT_EXECUTED", "DARWIN_KERNEL_NOT_EXECUTED", id="empty-not-started"),
    pytest.param("", "true", False, 1, "FAILED", "DARWIN_KERNEL_FAILED", id="empty-started"),
    pytest.param("queued_timeout_future", "", False, 1, "NOT_EXECUTED", "DARWIN_KERNEL_NOT_EXECUTED", id="unknown-not-started"),
    pytest.param("queued_timeout_future", "true", False, 1, "FAILED", "DARWIN_KERNEL_FAILED", id="unknown-started"),
    pytest.param("success_ish", "", False, 1, "NOT_EXECUTED", "DARWIN_KERNEL_NOT_EXECUTED", id="prefix-success-not-started"),
    pytest.param("skipped_later", "true", False, 1, "FAILED", "DARWIN_KERNEL_FAILED", id="prefix-skipped-started"),
    pytest.param("success\n", "", False, 1, "NOT_EXECUTED", "DARWIN_KERNEL_NOT_EXECUTED", id="success-trailing-newline"),
    pytest.param(" success ", "", False, 1, "NOT_EXECUTED", "DARWIN_KERNEL_NOT_EXECUTED", id="success-surrounding-spaces"),
]


@pytest.mark.parametrize(
    "darwin_result,tests_started_output,has_started_artifact,expected_rc,expected_outcome,expected_marker",
    _GATE_RESULT_CASES,
)
def test_gate_result_cli_outcomes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    darwin_result: str,
    tests_started_output: str,
    has_started_artifact: bool,
    expected_rc: int,
    expected_outcome: str,
    expected_marker: str,
) -> None:
    marker_path = tmp_path / "darwin-kernel-started" / "darwin-kernel-tests-started.txt"
    if has_started_artifact:
        marker_path.parent.mkdir(parents=True)
        marker_path.write_text("started\n", encoding="utf-8")
    summary_file = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))

    decision = ci.evaluate_gate_result(
        darwin_result,
        tests_started=tests_started_output,
        started_marker=marker_path,
    )
    assert decision.outcome is ci.GateOutcome(expected_outcome)
    assert decision.exit_code == expected_rc
    assert decision.marker == expected_marker

    rc = ci.main([
        "gate-result",
        "--result", darwin_result,
        "--tests-started", tests_started_output,
        "--started-marker", str(marker_path),
    ])
    captured = capsys.readouterr()
    assert rc == expected_rc, captured.out + captured.err
    lines = captured.out.splitlines()
    assert lines, captured.out

    outcome_line = lines[0]
    expected_started = "true" if (tests_started_output == "true" or has_started_artifact) else "false"
    expected_raw = darwin_result.replace("\r", "\\r").replace("\n", "\\n") if darwin_result else "<empty>"
    assert outcome_line.startswith(f"{expected_marker}:"), outcome_line
    assert f"outcome={expected_outcome}" in outcome_line
    assert f"result={expected_raw}" in outcome_line
    assert f"tests_started={expected_started}" in outcome_line

    other_markers = {"DARWIN_KERNEL_PASSED", "DARWIN_KERNEL_FAILED", "DARWIN_KERNEL_NOT_EXECUTED"} - {expected_marker}
    for other in other_markers:
        assert other not in captured.out

    assert "::warning::" not in captured.out
    if expected_outcome == "PASSED":
        assert len(lines) == 1
        assert "::error::" not in captured.out
        assert not summary_file.exists()
    else:
        assert f"::error::{outcome_line}" in lines
        assert summary_file.read_text(encoding="utf-8").strip() == outcome_line
        if expected_outcome == "NOT_EXECUTED":
            assert "not a pass; rerun the job" in outcome_line


def test_gate_result_without_step_summary_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    rc = ci.main([
        "gate-result",
        "--result", "abandoned",
        "--tests-started", "",
        "--started-marker", str(tmp_path / "missing.txt"),
    ])
    out = capsys.readouterr().out
    assert rc == 1
    assert "DARWIN_KERNEL_NOT_EXECUTED" in out
    assert "not a pass; rerun the job" in out
    assert "::error::" in out


@pytest.mark.parametrize(
    "darwin_result,tests_started_output,has_started_artifact,expected_rc,expected_outcome,expected_marker",
    _GATE_RESULT_CASES,
)
def test_aggregate_check_enforces_darwin_kernel_result(
    tmp_path: Path,
    darwin_result: str,
    tests_started_output: str,
    has_started_artifact: bool,
    expected_rc: int,
    expected_outcome: str,
    expected_marker: str,
) -> None:
    summary = _workflow()["jobs"]["agent-system-result"]
    step = next(
        s for s in summary["steps"]
        if s.get("name") == "Require shards and any enabled checks to succeed"
    )
    (tmp_path / "scripts").symlink_to(ROOT / "scripts")
    if has_started_artifact:
        marker_dir = tmp_path / "darwin-kernel-started"
        marker_dir.mkdir()
        (marker_dir / "darwin-kernel-tests-started.txt").write_text("started\n", encoding="utf-8")
    summary_file = tmp_path / "summary.md"
    env = os.environ.copy()
    env["GITHUB_STEP_SUMMARY"] = str(summary_file)
    for name in step["env"]:
        if name == "DARWIN_KERNEL_RESULT":
            env[name] = darwin_result
        elif name == "DARWIN_KERNEL_TESTS_STARTED":
            env[name] = tests_started_output
        else:
            env[name] = "success"
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", step["run"]],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == expected_rc, result.stdout + result.stderr
    lines = result.stdout.splitlines()
    assert len(lines) >= 2, result.stdout
    outcome_line = lines[1]
    assert outcome_line.startswith(f"{expected_marker}:"), result.stdout
    assert "::warning::" not in result.stdout, result.stdout
    if expected_outcome == "PASSED":
        assert "::error::" not in result.stdout, result.stdout
        assert not summary_file.exists()
    else:
        assert f"::error::{outcome_line}" in lines, result.stdout
        summary_lines = summary_file.read_text(encoding="utf-8").splitlines()
        assert summary_lines and summary_lines[0].startswith(f"{expected_marker}:"), summary_lines
        if expected_outcome == "NOT_EXECUTED":
            assert "not a pass; rerun the job" in outcome_line


# --- Synthetic marker-audit unit tests (every guard pattern) ----------------------------------


@pytest.mark.parametrize("pattern,source,expected_missing", [
    (
        "direct_sys_platform_skipif",
        'import sys, pytest\n@pytest.mark.skipif(sys.platform != "darwin", reason="OS only")\ndef test_a(): pass\n',
        "tests/test_sample.py::test_a",
    ),
    (
        "direct_sandbox_exec_skipif",
        'import shutil, pytest\n@pytest.mark.skipif(not shutil.which("sandbox-exec"), reason="tool")\ndef test_b(): pass\n',
        "tests/test_sample.py::test_b",
    ),
    (
        "chflags_skipif",
        'import os, pytest\n@pytest.mark.skipif(not hasattr(os, "chflags"), reason="flags")\ndef test_c(): pass\n',
        "tests/test_sample.py::test_c",
    ),
    (
        "local_alias_skipif",
        'import sys, pytest\nmac = pytest.mark.skipif(sys.platform != "darwin", reason="mac")\n@mac\ndef test_d(): pass\n',
        "tests/test_sample.py::test_d",
    ),
    (
        "module_pytestmark",
        'import sys, pytest\npytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="mac")\ndef test_e(): pass\n',
        "tests/test_sample.py::test_e",
    ),
    (
        "class_skipif",
        'import sys, pytest\n@pytest.mark.skipif(sys.platform != "darwin", reason="mac")\nclass TestBox:\n    def test_f(self): pass\n',
        "tests/test_sample.py::TestBox::test_f",
    ),
    (
        "runtime_pytest_skip_in_body",
        'import sys, pytest\ndef test_g():\n    if sys.platform != "darwin":\n        pytest.skip("nope")\n',
        "tests/test_sample.py::test_g",
    ),
])
def test_marker_audit_rejects_unmarked_darwin_guards(
    tmp_path: Path, pattern: str, source: str, expected_missing: str,
) -> None:
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_sample.py").write_text(source, encoding="utf-8")

    audit = ci.audit_markers(tmp_path, tests_dir=tests_dir, excluded={})
    assert not audit.ok, pattern
    assert audit.unmarked == (expected_missing,)


def test_marker_audit_tracks_cross_module_imported_decorator(tmp_path: Path) -> None:
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "__init__.py").write_text("", encoding="utf-8")
    (tests_dir / "helper_marks.py").write_text(
        'import sys, pytest\ndarwin = pytest.mark.skipif(sys.platform != "darwin", reason="seatbelt")\n',
        encoding="utf-8",
    )
    (tests_dir / "test_imported.py").write_text(
        "from tests.helper_marks import darwin\n@darwin\ndef test_h(): pass\n",
        encoding="utf-8",
    )

    audit = ci.audit_markers(tmp_path, tests_dir=tests_dir, excluded={})
    assert not audit.ok
    assert audit.unmarked == ("tests/test_imported.py::test_h",)


def test_marker_audit_accepts_marked_and_rejects_incompatible_or_stale(tmp_path: Path) -> None:
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_ok.py").write_text(
        'import sys, pytest\n'
        '@pytest.mark.darwin_kernel\n'
        '@pytest.mark.skipif(sys.platform != "darwin", reason="seatbelt")\n'
        'def test_good(): pass\n',
        encoding="utf-8",
    )
    ok_audit = ci.audit_markers(tmp_path, tests_dir=tests_dir, excluded={}, min_tests=1)
    assert ok_audit.ok and ok_audit.marked_count == 1

    # Below minimum count fails.
    low_audit = ci.audit_markers(tmp_path, tests_dir=tests_dir, excluded={}, min_tests=2)
    assert not low_audit.ok and any("below minimum 2" in err for err in low_audit.errors)

    # Stale exclusion fails.
    stale_audit = ci.audit_markers(
        tmp_path, tests_dir=tests_dir, excluded={"tests/test_ok.py::test_gone": "old reason"},
    )
    assert not stale_audit.ok and stale_audit.stale_exclusions == ("tests/test_ok.py::test_gone",)

    # Marking a DB-dependent test fails.
    (tests_dir / "test_bad_db.py").write_text(
        'import sys, pytest\n'
        '@pytest.mark.darwin_kernel\n'
        '@pytest.mark.skipif(True, reason="LOOPER_TEST_DATABASE_URL is not set")\n'
        '@pytest.mark.skipif(sys.platform != "darwin", reason="seatbelt")\n'
        'def test_db_case(): pass\n',
        encoding="utf-8",
    )
    db_audit = ci.audit_markers(tmp_path, tests_dir=tests_dir, excluded={})
    assert not db_audit.ok
    assert any("test_db_case" in item for item in db_audit.incompatible_marked)


# --- JUnit enforcement tests ------------------------------------------------------------------


def _write_junit(path: Path, cases: list[tuple[str, str | None]]) -> Path:
    body = []
    for name, outcome in cases:
        if outcome is None:
            body.append(f'<testcase classname="tests.test_x" name="{name}" time="0.1"/>')
        elif outcome.startswith("skip:"):
            reason = outcome[5:]
            body.append(
                f'<testcase classname="tests.test_x" name="{name}" time="0.0">'
                f'<skipped message="{reason}"/></testcase>'
            )
        elif outcome == "fail":
            body.append(
                f'<testcase classname="tests.test_x" name="{name}" time="0.1">'
                f'<failure message="boom">boom</failure></testcase>'
            )
        elif outcome == "error":
            body.append(
                f'<testcase classname="tests.test_x" name="{name}" time="0.1">'
                f'<error message="crash">crash</error></testcase>'
            )
    xml = '<?xml version="1.0" encoding="utf-8"?><testsuite tests="' + str(len(cases)) + '">' + "".join(body) + "</testsuite>"
    path.write_text(xml, encoding="utf-8")
    return path


def test_junit_audit_passes_when_zero_skips_and_meets_minimum(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    junit = _write_junit(tmp_path / "ok.xml", [("test_1", None), ("test_2", None)])
    summary_file = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))

    rc = ci.main(["check-junit", "--junit", str(junit), "--min-tests", "2"])
    assert rc == 0
    assert "selected=2 ran=2 passed=2 skipped=0 failed=0 errored=0 (minimum=2)" in summary_file.read_text(encoding="utf-8")


def test_junit_audit_fails_on_any_skip_and_names_it(tmp_path: Path) -> None:
    junit = _write_junit(tmp_path / "skip.xml", [("test_1", None), ("test_2", "skip:macOS seatbelt required")])
    audit = ci.audit_junit(junit, min_tests=1)
    assert not audit.ok
    assert audit.selected == 2 and audit.ran == 1 and len(audit.skipped) == 1
    assert any("test_2" in err and "macOS seatbelt required" in err for err in audit.errors)


def test_junit_audit_fails_when_fewer_than_minimum_ran(tmp_path: Path) -> None:
    junit = _write_junit(tmp_path / "short.xml", [("test_1", None)])
    audit = ci.audit_junit(junit, min_tests=2)
    assert not audit.ok
    assert any("Only 1 darwin_kernel test(s) ran; minimum required is 2" in err for err in audit.errors)


@pytest.mark.parametrize("outcome", ["fail", "error"])
def test_junit_audit_fails_on_failure_or_error(tmp_path: Path, outcome: str) -> None:
    junit = _write_junit(tmp_path / f"{outcome}.xml", [("test_1", None), ("test_2", outcome)])
    audit = ci.audit_junit(junit, min_tests=2)
    assert not audit.ok
    assert audit.ran == 2 and audit.passed == 1


def test_junit_audit_fails_on_missing_empty_or_invalid_xml(tmp_path: Path) -> None:
    assert not ci.audit_junit(tmp_path / "missing.xml", min_tests=1).ok

    bad = tmp_path / "bad.xml"
    bad.write_text("<testsuite><broken", encoding="utf-8")
    assert not ci.audit_junit(bad, min_tests=1).ok

    empty = _write_junit(tmp_path / "empty.xml", [])
    assert not ci.audit_junit(empty, min_tests=1).ok


@pytest.mark.parametrize("operation", ["add", "modify", "delete", "rename"])
@pytest.mark.parametrize("path,expected", [
    ("web/src/App.tsx", "false"),
    ("desktop/src/main/main.ts", "false"),
    ("mobile/ios/App.swift", "false"),
    ("ios/LooperApp/App.swift", "false"),
    ("docs/design.md", "false"),
    ("changes/example.feature.md", "false"),
    ("README.md", "false"),
    (".npmrc", "false"),
    ("docker/Dockerfile", "false"),
    ("deploy/k8s.yaml", "false"),
    ("examples/demo.py", "false"),
    ("rfc/0001-model-uses-are-configurable.md", "false"),
    ("looper/db/schema.sql", "false"),
    ("looper/agents/v1_domains/tasks.py", "false"),
    ("looper/agents/process_confinement.py", "true"),
    ("looper/agents/serve.py", "true"),
    ("looper/cli.py", "true"),
    ("tests/test_process_confinement.py", "true"),
    ("scripts/ci/darwin_kernel_ci.py", "true"),
    ("pyproject.toml", "true"),
    (".github/workflows/python-tests.yml", "true"),
])
def test_workflow_darwin_filter_skips_non_python_changes(
    tmp_path: Path, path: str, expected: str, operation: str
) -> None:
    def git(*args: str) -> str:
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "-q")
    git("config", "user.name", "CI Test")
    git("config", "user.email", "ci@example.invalid")
    (tmp_path / "README.md").write_text("base\n", encoding="utf-8")
    target = tmp_path / path
    target.parent.mkdir(parents=True, exist_ok=True)
    if operation != "add":
        target.write_text("original\n", encoding="utf-8")
    git("add", "--all")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")

    if operation == "delete":
        target.unlink()
    elif operation == "rename":
        # Renaming a file to an unknown root path falls outside the skip allowlist -> fail-closed true.
        git("mv", path, "moved-input.txt")
    else:
        target.write_text("changed\n", encoding="utf-8")
    git("add", "--all")
    git("commit", "-qm", "change")

    script = _workflow()["jobs"]["changes"]["steps"][-1]["run"]
    output = tmp_path / "output"
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", script],
        cwd=tmp_path,
        env={
            **os.environ,
            "GITHUB_EVENT_NAME": "pull_request",
            "BASE_SHA": base,
            "HEAD_SHA": git("rev-parse", "HEAD"),
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_OUTPUT": str(output),
        },
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    outputs = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    effective_expected = "true" if operation == "rename" else expected
    assert outputs["darwin"] == effective_expected
