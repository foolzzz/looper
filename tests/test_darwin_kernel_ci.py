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

    # Runs on GitHub-hosted macOS in parallel with Linux shards, never on the self-hosted pool.
    assert job["runs-on"] == "macos-latest"
    assert "phy" not in str(job["runs-on"])
    assert job["needs"] == "changes"
    assert job["if"] == "needs.changes.outputs.docs_only != 'true'"
    assert "services" not in job  # no PostgreSQL service on the hosted macOS runner
    assert not job["name"].startswith("Agent system tests")  # distinct from pool-routed shard names

    steps = job["steps"]
    setup_py = next(s for s in steps if str(s.get("uses", "")).startswith("actions/setup-python@"))
    assert setup_py["with"]["python-version"] == "3.11"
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
    assert junit_step["if"] == "always()"
    assert '"$MIN_DARWIN_KERNEL_TESTS"' in marker_step["run"]
    assert '"$MIN_DARWIN_KERNEL_TESTS"' in junit_step["run"]
    assert int(job["env"]["MIN_DARWIN_KERNEL_TESTS"]) > 0

    # Wired into the required aggregate check so a macOS kernel failure or post-start cancel fails CI,
    # while a pre-test cancel warns without failing.
    summary = jobs["agent-system-result"]
    assert "darwin-kernel" in summary["needs"]
    download_step = next(
        s for s in summary["steps"]
        if str(s.get("uses", "")).startswith("actions/download-artifact@")
    )
    summary_step = next(
        s for s in summary["steps"]
        if s.get("name") == "Require shards and any enabled checks to succeed"
    )
    assert summary["steps"].index(download_step) < summary["steps"].index(summary_step)
    assert download_step["if"] == "needs.darwin-kernel.result == 'cancelled'"
    assert download_step["continue-on-error"] is True
    assert download_step["with"]["name"] == "darwin-kernel-tests-started-attempt-${{ github.run_attempt }}"
    assert download_step["with"]["path"] == "darwin-kernel-started"
    assert summary_step["env"]["DARWIN_KERNEL_RESULT"] == "${{ needs.darwin-kernel.result }}"
    assert summary_step["env"]["DARWIN_KERNEL_TESTS_STARTED"] == "${{ needs.darwin-kernel.outputs.tests_started }}"
    assert '"$DARWIN_KERNEL_RESULT"' in summary_step["run"]


_PRETEST_CANCEL_LINE = "darwin-kernel: cancelled before tests ran — not a pass; rerun the job"


@pytest.mark.parametrize(
    "darwin_result,tests_started_output,has_started_artifact,expected_ok,expect_warning",
    [
        ("success", "true", False, True, False),
        ("skipped", "", False, True, False),
        ("failure", "true", True, False, False),
        ("failure", "", False, False, False),
        ("cancelled", "", False, True, True),
        ("cancelled", "true", False, False, False),
        ("cancelled", "", True, False, False),
        ("cancelled", "true", True, False, False),
    ],
)
def test_aggregate_check_enforces_darwin_kernel_result(
    tmp_path: Path,
    darwin_result: str,
    tests_started_output: str,
    has_started_artifact: bool,
    expected_ok: bool,
    expect_warning: bool,
) -> None:
    summary = _workflow()["jobs"]["agent-system-result"]
    step = next(
        s for s in summary["steps"]
        if s.get("name") == "Require shards and any enabled checks to succeed"
    )
    if has_started_artifact:
        marker_dir = tmp_path / "darwin-kernel-started"
        marker_dir.mkdir()
        (marker_dir / "darwin-kernel-tests-started.txt").write_text("started\n", encoding="utf-8")
    env = os.environ.copy()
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
    assert (result.returncode == 0) is expected_ok, result.stdout + result.stderr
    lines = result.stdout.splitlines()
    if expect_warning:
        assert _PRETEST_CANCEL_LINE in lines, result.stdout
        assert f"::warning::{_PRETEST_CANCEL_LINE}" in lines, result.stdout
    else:
        assert f"::warning::{_PRETEST_CANCEL_LINE}" not in lines, result.stdout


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
