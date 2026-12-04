"""A pool shard reruns its failed tests once; hosted shards and every other failure keep today's result."""

from __future__ import annotations

import datetime as dt
import importlib.util
import io
import json
import zipfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / "ci" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rerun = _load("flaky_rerun")
report = _load("flaky_report")


def _steps() -> list[dict]:
    doc = yaml.safe_load((ROOT / ".github/workflows/python-tests.yml").read_text())
    return doc["jobs"]["agent-system"]["steps"]


def _step(name_part: str) -> dict:
    return next(step for step in _steps() if name_part in step.get("name", ""))


# --- workflow shape -------------------------------------------------------------------------------------------


def test_first_run_is_only_forgiven_on_the_pool() -> None:
    tests = _step("Run the tests")
    assert tests["id"] == "tests"
    assert tests["continue-on-error"] == "${{ matrix.runner == 'phy-looper' }}"
    assert "--last-failed" not in tests["run"]  # the hosted command line is the single plain run


def test_rerun_step_exists_only_on_the_pool_and_only_after_a_failure() -> None:
    step = _step("Rerun the failed tests once")
    condition = step["if"]
    assert "matrix.runner == 'phy-looper'" in condition
    assert "steps.tests.outcome == 'failure'" in condition
    assert "docs_only != 'true'" in condition
    assert "always()" not in condition


def test_rerun_uses_the_same_selection_and_environment_as_the_first_run() -> None:
    first = _step("Run the tests")["run"]
    second = _step("Rerun the failed tests once")["run"]
    pytest_line = next(line for line in second.splitlines() if "python -m pytest" in line)
    for fragment in ('-n "$PYTEST_WORKERS"', "--dist worksteal", "--ignore=tests/test_ci_shards.py",
                     '-m "not installed and not provenance"'):
        assert fragment in first and fragment in pytest_line
    assert "--last-failed" in pytest_line and "--last-failed-no-failures none" in pytest_line
    assert "agent-shard-rerun-junit.xml" in pytest_line  # the first run's durations file stays intact
    assert _step("Rerun the failed tests once").get("env", {}).keys() <= {"RUN_URL"}


def test_a_failed_rerun_or_a_missing_rerun_still_fails_the_job() -> None:
    script = _step("Rerun the failed tests once")["run"]
    lines = script.strip().splitlines()
    assert lines[-1].lstrip().startswith("python scripts/ci/flaky_rerun.py record")  # its exit code is the step's
    assert '--rerun-rc "$rerun_rc"' in lines[-1]
    assert "rerun_rc=skipped" in script and "set -e" in script  # a skipped rerun reaches record as a failure


def test_flaky_artifact_is_uploaded_from_the_pool_with_run_and_shard_in_its_name() -> None:
    step = next(s for s in _steps() if s.get("uses", "").startswith("actions/upload-artifact") and "flaky" in s["with"]["name"])
    assert step["with"]["name"] == "flaky-${{ github.run_id }}-${{ matrix.shard }}"
    assert "matrix.runner == 'phy-looper'" in step["if"]


def test_the_dashboard_job_is_not_rerun() -> None:
    doc = yaml.safe_load((ROOT / ".github/workflows/python-tests.yml").read_text())
    steps = doc["jobs"]["dashboard"]["steps"]
    assert "continue-on-error" not in json.dumps(steps)
    assert not any("flaky" in json.dumps(step) for step in steps)


# --- flaky_rerun.py -------------------------------------------------------------------------------------------


def _junit(path: Path, results: dict[str, str | None]) -> Path:
    """results: 'module::test' -> None (passed) or the failure message."""
    cases = []
    for test_id, message in results.items():
        module, name = test_id.split("::")
        body = "" if message is None else f'<failure message="{message}">{message}\nmore</failure>'
        cases.append(f'<testcase classname="{module}" name="{name}" time="0.1">{body}</testcase>')
    path.write_text(f'<testsuites><testsuite name="pytest">{"".join(cases)}</testsuite></testsuites>')
    return path


def test_plan_reruns_only_when_a_test_failed(tmp_path: Path) -> None:
    ok = _junit(tmp_path / "ok.xml", {"tests.a::test_x": None})
    bad = _junit(tmp_path / "bad.xml", {"tests.a::test_x": "boom", "tests.a::test_y": None})
    assert rerun.plan(bad, None) is None
    assert "without a failed test" in rerun.plan(ok, None)
    assert "no JUnit" in rerun.plan(tmp_path / "missing.xml", None)


def test_plan_refuses_a_mass_failure_and_a_late_start(tmp_path: Path) -> None:
    many = _junit(tmp_path / "many.xml", {f"tests.a::test_{i}": "boom" for i in range(rerun.MAX_RERUN + 1)})
    assert "not treated as flaky" in rerun.plan(many, None)
    few = _junit(tmp_path / "few.xml", {"tests.a::test_x": "boom"})
    assert rerun.plan(few, 10_000, now=10_000 - rerun.MIN_SECONDS_LEFT + 1) == "only 179s left before the test deadline"
    assert rerun.plan(few, 10_000, now=10_000 - rerun.MIN_SECONDS_LEFT - 1) is None


def _record(tmp_path: Path, first: dict, second: dict | None, rc: str, monkeypatch: pytest.MonkeyPatch) -> tuple[int, str]:
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    one = _junit(tmp_path / "first.xml", first)
    two = _junit(tmp_path / "second.xml", second) if second is not None else tmp_path / "second.xml"
    code = rerun.record(one, two, rc, tmp_path / "flaky", "77", "3", "https://example.test/run/77")
    return code, summary.read_text() if summary.exists() else ""


def test_failed_first_and_passed_on_rerun_passes_and_is_recorded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    code, summary = _record(tmp_path, {"tests.a::test_x[p1]": "boom here", "tests.a::test_ok": None},
                            {"tests.a::test_x[p1]": None}, "0", monkeypatch)
    assert code == 0
    assert "Failed first, passed on rerun: `tests.a::test_x[p1]`" in summary
    artifact = json.loads((tmp_path / "flaky" / "flaky-77-3.json").read_text())
    assert artifact["tests"] == [{"test_id": "tests.a::test_x[p1]", "first_error": "boom here",
                                  "run_url": "https://example.test/run/77"}]


def test_a_test_that_fails_again_fails_the_shard_and_the_recovered_one_is_still_recorded(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    code, summary = _record(tmp_path, {"tests.a::test_x": "boom", "tests.a::test_y": "bang"},
                            {"tests.a::test_x": None, "tests.a::test_y": "bang"}, "1", monkeypatch)
    assert code == 1
    assert "`tests.a::test_y`" in summary and "the shard fails" in summary
    assert [t["test_id"] for t in json.loads((tmp_path / "flaky" / "flaky-77-3.json").read_text())["tests"]] == ["tests.a::test_x"]


@pytest.mark.parametrize("rc,second", [("skipped", None), ("5", None), ("0", {"tests.a::other": None})])
def test_a_rerun_that_did_not_cover_the_failed_tests_fails_without_an_artifact(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rc: str, second: dict | None) -> None:
    code, _ = _record(tmp_path, {"tests.a::test_x": "boom"}, second, rc, monkeypatch)
    assert code == 1
    assert not (tmp_path / "flaky").exists()


def test_exit_code_zero_with_a_green_rerun_still_requires_every_failed_test_to_be_seen(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    code, _ = _record(tmp_path, {"tests.a::test_x": "boom", "tests.a::test_y": "bang"},
                      {"tests.a::test_x": None}, "0", monkeypatch)
    assert code == 1  # test_y never ran again: not proven


def test_cli_plan_exit_codes(tmp_path: Path) -> None:
    bad = _junit(tmp_path / "bad.xml", {"tests.a::test_x": "boom"})
    ok = _junit(tmp_path / "ok.xml", {"tests.a::test_x": None})
    assert rerun.main(["plan", "--junit", str(bad)]) == 0
    assert rerun.main(["plan", "--junit", str(ok)]) == rerun.EXIT_NO_RERUN


# --- flaky_report.py (fixtures, no network) -------------------------------------------------------------------

NOW = dt.datetime(2026, 12, 3, 12, 0, tzinfo=dt.timezone.utc)


def _zip(run_id: str, shard: str, ids: list[str]) -> bytes:
    payload = {"run_id": run_id, "shard": shard,
               "tests": [{"test_id": t, "first_error": f"err {t}", "run_url": f"https://example.test/{run_id}"} for t in ids]}
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(f"flaky-{run_id}-{shard}.json", json.dumps(payload))
    return buffer.getvalue()


class FakeApi:
    def __init__(self, artifacts: list[dict], zips: dict[int, bytes]) -> None:
        self.artifacts, self.zips, self.calls = artifacts, zips, []

    def __call__(self, path: str) -> bytes:
        self.calls.append(path)
        if path.endswith("/zip"):
            return self.zips[int(path.split("/")[-2])]
        page = int(path.rsplit("page=", 1)[1])
        start = (page - 1) * report.PAGE
        return json.dumps({"artifacts": self.artifacts[start:start + report.PAGE]}).encode()


def _artifact(art_id: int, name: str, days_ago: float, expired: bool = False) -> dict:
    created = (NOW - dt.timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"id": art_id, "name": name, "created_at": created, "expired": expired}


def test_report_lists_tests_rerun_passed_at_least_n_times_in_the_window(capsys: pytest.CaptureFixture[str]) -> None:
    artifacts = [
        _artifact(1, "flaky-30-1", 0.5), _artifact(2, "agent-shard-junit-1-of-4", 0.6),
        _artifact(3, "flaky-20-2", 1), _artifact(4, "flaky-10-1", 2),
        _artifact(5, "flaky-9-1", 3, expired=True), _artifact(6, "flaky-1-1", 9),  # expired / older than 7 days
    ]
    zips = {1: _zip("30", "1", ["tests.a::t_flaky", "tests.a::t_twice"]),
            3: _zip("20", "2", ["tests.a::t_flaky", "tests.a::t_twice"]),
            4: _zip("10", "1", ["tests.a::t_flaky", "tests.a::t_once"])}
    api = FakeApi(artifacts, zips)
    assert report.main(["--min", "3"], fetch=api, now=NOW) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines == ["3\ttests.a::t_flaky\thttps://example.test/30\terr tests.a::t_flaky"]
    assert not any("/5/zip" in call or "/6/zip" in call or "/2/zip" in call for call in api.calls)  # filtered before download
    assert report.main(["--min", "2", "--json"], fetch=api, now=NOW) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [(item["test_id"], item["count"]) for item in listed] == [("tests.a::t_flaky", 3), ("tests.a::t_twice", 2)]


def test_report_counts_one_run_and_shard_once_and_pages_through_the_listing() -> None:
    artifacts = [_artifact(i, f"other-{i}", 0.1) for i in range(1, report.PAGE + 1)] + [_artifact(900, "flaky-5-1", 0.2)]
    api = FakeApi(artifacts, {900: _zip("5", "1", ["tests.a::t", "tests.a::t"])})
    counted = report.collect("o/r", NOW - dt.timedelta(days=7), api)
    assert counted["tests.a::t"]["count"] == 1
    assert any("page=2" in call for call in api.calls)
