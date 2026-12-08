"""A pool shard reruns its failed tests once; hosted shards and every other failure keep today's result."""

from __future__ import annotations

import datetime as dt
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from tests import conftest

ROOT = Path(__file__).resolve().parents[1]
POOL = "${{ matrix.runner == 'phy-looper' }}"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / "ci" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rerun = _load("flaky_rerun")
report = _load("flaky_report")


def _job() -> dict:
    return yaml.safe_load((ROOT / ".github/workflows/python-tests.yml").read_text())["jobs"]["agent-system"]


def _steps() -> list[dict]:
    return _job()["steps"]


def _step(name_part: str) -> dict:
    return next(step for step in _steps() if name_part in step.get("name", ""))


def _pytest_line(script: str) -> str:
    return next(line for line in script.splitlines() if "python -m pytest" in line)


def _rerun_unsets() -> set[str]:
    """Variables the rerun's pytest command removes from the job environment (`env -u NAME`)."""
    words = shlex.split(_pytest_line(_step("Rerun the failed tests once")["run"]))
    return {words[i + 1] for i, word in enumerate(words[:-1]) if word == "-u" and words[i + 1].startswith("LOOPER_")}


# --- workflow shape -------------------------------------------------------------------------------------------


def test_first_run_is_only_forgiven_on_the_pool() -> None:
    tests = _step("Run the tests")
    assert tests["id"] == "tests"
    assert tests["continue-on-error"] == POOL
    line = _pytest_line(tests["run"])
    assert "--last-failed" not in tests["run"]  # the hosted command line is the single plain run
    # Exit code 1 must mean "the session ran to the end": nothing may stop it early at the first failures.
    for early_stop in ("--maxfail", "--exitfirst", "--stepwise", "--sw"):
        assert early_stop not in line
    assert " -x " not in f" {line} "


def test_rerun_step_exists_only_on_the_pool_and_only_after_a_failure() -> None:
    step = _step("Rerun the failed tests once")
    condition = step["if"]
    assert "matrix.runner == 'phy-looper'" in condition
    assert "steps.tests.outcome == 'failure'" in condition
    assert "docs_only != 'true'" in condition
    assert "always()" not in condition


def test_rerun_uses_the_first_runs_selection_without_the_shard_split() -> None:
    first = _pytest_line(_step("Run the tests")["run"])
    second = _pytest_line(_step("Rerun the failed tests once")["run"])
    for fragment in ('-n "$PYTEST_WORKERS"', "--dist worksteal", "--ignore=tests/test_ci_shards.py",
                     '-m "not installed and not provenance"'):
        assert fragment in first and fragment in second
    assert "--last-failed" in second and "--last-failed-no-failures none" in second
    assert "agent-shard-rerun-junit.xml" in second  # the first run's durations file stays intact
    # The job sets the shard for both runs; only the rerun drops it (see the collection tests below).
    assert _job()["env"]["LOOPER_TEST_SHARD"] == "${{ matrix.shard }}/${{ matrix.total }}"
    assert _rerun_unsets() == {"LOOPER_TEST_SHARD", "LOOPER_TEST_SHARD_BY"}


def test_rerun_step_reads_the_first_runs_exit_code_and_gets_every_value_through_env() -> None:
    step = _step("Rerun the failed tests once")
    assert step["env"] == {
        "FIRST_EXIT_CODE": "${{ steps.tests.outputs.exit_code }}",
        "SHARD": "${{ matrix.shard }}",
        "RUN_URL": "${{ github.server_url }}/${{ github.repository }}/actions/runs/${{ github.run_id }}",
    }
    assert "${{" not in step["run"]
    assert '--exit-code "$FIRST_EXIT_CODE"' in step["run"]


def test_only_the_pools_first_run_writes_the_session_report_that_the_plan_reads() -> None:
    import real_runtime_root_guard_plugin as plugin

    name = plugin.SESSION_REPORT_ENV
    assert _step("Run the tests")["env"] == {
        name: "${{ matrix.runner == 'phy-looper' && 'agent-shard-session.json' || '' }}"}  # empty: off on hosted
    assert "--session-report agent-shard-session.json " in _step("Rerun the failed tests once")["run"]
    # Nothing else sets it, so the rerun's own session cannot replace the first run's report.
    assert name not in json.dumps(_job().get("env", {})) + json.dumps(_step("Rerun the failed tests once")["env"])


def test_a_failed_rerun_or_a_missing_rerun_still_fails_the_job() -> None:
    script = _step("Rerun the failed tests once")["run"]
    record = next(line for line in script.splitlines() if "python scripts/ci/flaky_rerun.py record" in line)
    assert '--rerun-rc "$rerun_rc"' in record
    assert script.rstrip().endswith('exit "$record_rc"')
    assert "rerun_rc=skipped" in script  # a skipped rerun reaches record as a failure


def test_flaky_artifact_is_uploaded_from_the_pool_with_run_and_shard_in_its_name() -> None:
    step = next(s for s in _steps() if s.get("uses", "").startswith("actions/upload-artifact") and "flaky" in s["with"]["name"])
    assert step["with"]["name"] == "flaky-${{ github.run_id }}-${{ matrix.shard }}"
    assert "matrix.runner == 'phy-looper'" in step["if"]


def test_the_dashboard_job_is_not_rerun() -> None:
    doc = yaml.safe_load((ROOT / ".github/workflows/python-tests.yml").read_text())
    steps = doc["jobs"]["dashboard"]["steps"]
    assert "continue-on-error" not in json.dumps(steps)
    assert not any("flaky" in json.dumps(step) for step in steps)


# --- the two steps' scripts, run by bash with stand-ins for timeout and uv -------------------------------------


def _bin(tmp_path: Path) -> Path:
    """`timeout` drops its options and duration and runs the rest; `uv` logs what it got and acts as told."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "timeout").write_text('#!/usr/bin/env bash\nwhile [[ "$1" == --* ]]; do shift; done\nshift\n'
                                     'if [[ "$1" == python ]]; then exec "$@"; fi\n'
                                     'if [[ -n "${REAL_TIMEOUT:-}" ]]; then exec "$REAL_TIMEOUT" --signal=INT 0.1s sleep 5; fi\n'
                                     'if [[ -n "${FAKE_FIRST_RC:-}" ]]; then exit "$FAKE_FIRST_RC"; fi\nexec "$@"\n')
    (bin_dir / "uv").write_text(
        '#!/usr/bin/env bash\n'
        'echo "shard=${LOOPER_TEST_SHARD-<unset>} shard_by=${LOOPER_TEST_SHARD_BY-<unset>} args=$*" >> "$FAKE_LOG"\n'
        'if [[ -n "${FORGE_MARKER:-}" ]]; then\n'
        '  for arg; do\n'
        '    if [[ "$arg" == --junitxml=* ]]; then exec python -m pytest -q -s "$arg" test_forge.py; fi\n'
        '  done\n'
        'fi\n'
        'if [[ -n "${FAKE_RERUN_JUNIT:-}" ]]; then cp "$FAKE_RERUN_JUNIT" agent-shard-rerun-junit.xml; fi\n'
        'exit "${FAKE_RERUN_RC:-0}"\n')
    (bin_dir / "python").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    for tool in ("timeout", "uv", "python"):
        (bin_dir / tool).chmod(0o755)
    return bin_dir


def _run_step(tmp_path: Path, name: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Run a step's script the way the runner does (bash -e) in a scratch directory that sees the repo's scripts."""
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    if not (work / "scripts").exists():
        (work / "scripts").symlink_to(ROOT / "scripts")
    bin_dir = tmp_path / "bin" if (tmp_path / "bin").exists() else _bin(tmp_path)
    script = tmp_path / "step.sh"
    script.write_text(_step(name)["run"])
    base = {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(tmp_path), "FAKE_LOG": str(tmp_path / "uv.log"),
            "LOOPER_TEST_SHARD": "3/4",
            "GITHUB_OUTPUT": str(tmp_path / "output"), "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
            "GITHUB_RUN_ID": "4242", "TEST_INTERRUPT_AT": str(int(dt.datetime.now().timestamp()) + 3600)}
    return subprocess.run(["bash", "-e", str(script)], cwd=work, env={**base, **env},
                          capture_output=True, text=True, timeout=60)


def test_short_budget_is_reported_before_pytest_without_failing_the_step(tmp_path: Path) -> None:
    name = "Report the remaining test budget"
    steps = [step.get("name") for step in _steps()]
    assert steps.index(name) + 1 == steps.index("Run the tests")
    result = _run_step(tmp_path, name, {
        "TEST_INTERRUPT_AT": "0",
        "TEST_BUDGET_STARTED_AT": "0",
        **{key: str(value) for key, value in _step(name)["env"].items()},
    })
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert len(lines) == 2
    assert lines[0].startswith("Test budget: remaining=") and " setup=" in lines[0]
    assert lines[1].startswith("TESTS_BUDGET_SHORT: ") and " floor=960s " in lines[1]


@pytest.mark.parametrize("code", [*range(6), *range(120, 132), 134, 137, 141, 143])
def test_first_run_step_records_its_exit_code_and_still_exits_with_it(tmp_path: Path, code: int) -> None:
    result = _run_step(tmp_path, "Run the tests", {"FAKE_FIRST_RC": str(code)})
    assert result.returncode == code, result.stderr
    assert (tmp_path / "output").read_text() == f"exit_code={code}\n"
    # Even timeout-like statuses can arrive before the deadline.
    assert "TESTS_BUDGET_EXHAUSTED" not in result.stdout
    assert not (tmp_path / "summary.md").exists()


@pytest.mark.parametrize("status", [124, 130])
def test_failing_diagnostic_preserves_timeout_status(tmp_path: Path, status: int) -> None:
    bin_dir = _bin(tmp_path)
    (bin_dir / "python").write_text("#!/bin/sh\necho 'diagnostic traceback' >&2\nexit 1\n")
    result = _run_step(tmp_path, "Run the tests", {"FAKE_FIRST_RC": str(status)})
    assert result.returncode == status
    assert (tmp_path / "output").read_text() == f"exit_code={status}\n"
    assert result.stderr.splitlines() == ["Test budget diagnostic failed"]


def test_failing_setup_diagnostic_cannot_block_pytest(tmp_path: Path) -> None:
    assert _step("Report the remaining test budget")["continue-on-error"] is True
    bin_dir = _bin(tmp_path)
    (bin_dir / "python").write_text("#!/bin/sh\nexit 1\n")
    result = _run_step(tmp_path, "Report the remaining test budget", {})
    assert result.returncode == 0
    assert result.stderr.splitlines() == ["Test budget diagnostic failed"]


def test_real_timeout_survives_a_failing_diagnostic(tmp_path: Path) -> None:
    timeout = shutil.which("timeout")
    if timeout is None:
        pytest.skip("requires GNU timeout")
    bin_dir = _bin(tmp_path)
    (bin_dir / "python").write_text("#!/bin/sh\nexit 1\n")
    result = _run_step(tmp_path, "Run the tests", {"REAL_TIMEOUT": timeout})
    assert result.returncode == 124
    assert result.stderr.splitlines() == ["Test budget diagnostic failed"]
    print(f"real timeout with failing diagnostic: exit {result.returncode}")


@pytest.mark.parametrize("pool_rerun", [False, True])
def test_pytest_output_cannot_forge_a_budget_annotation(tmp_path: Path, pool_rerun: bool) -> None:
    work = tmp_path / "work"
    work.mkdir()
    marker = "TESTS_BUDGET_EXHAUSTED: remaining=60s elapsed=60s shard=3/4"
    (work / "test_forge.py").write_text(
        "import os\n"
        "def test_forge():\n"
        "    assert not {'GITHUB_OUTPUT', 'GITHUB_STEP_SUMMARY', 'GITHUB_ENV', 'GITHUB_PATH', 'GITHUB_STATE'} & os.environ.keys()\n"
        f"    print({marker!r})\n"
        f"    print({('::error::' + marker)!r})\n    assert False, {marker!r}\n"
    )
    if pool_rerun:
        _first_run(work, failing="test_forge::test_forge")
        result = _run_step(tmp_path, "Rerun the failed tests once", {
            **_rerun_env(tmp_path, "1", None), "FORGE_MARKER": "1",
        })
        assert "Rerun did not pass (rerun exit code 1)" in (tmp_path / "summary.md").read_text()
    else:
        result = _run_step(tmp_path, "Run the tests", {"FORGE_MARKER": "1"})
        assert (tmp_path / "output").read_text() == "exit_code=1\n"
        assert not (tmp_path / "summary.md").exists()
    assert result.returncode == 1, result.stdout + result.stderr
    assert "TESTS_BUDGET_EXHAUSTED" not in result.stderr
    # Model the runner's stop-commands protocol around the actual pytest output.
    before, suspended = result.stdout.split("::stop-commands::", 1)
    token, suspended = suspended.split("\n", 1)
    pytest_output, after = suspended.split(f"::{token}::\n", 1)
    assert marker in pytest_output.splitlines()
    assert f"::error::{marker}" in pytest_output.splitlines()
    assert "TESTS_BUDGET_EXHAUSTED" not in before + after
    entry = "pool rerun" if pool_rerun else "hosted shard"
    print(f"{entry} conclusion: failure (exit {result.returncode}); budget annotations: 0")


def test_first_run_step_keeps_its_exit_code_when_the_output_cannot_be_written(tmp_path: Path) -> None:
    (tmp_path / "output").mkdir()  # writing the output fails
    result = _run_step(tmp_path, "Run the tests", {"FAKE_FIRST_RC": "124"})
    assert result.returncode == 124
    result = _run_step(tmp_path, "Run the tests", {"FAKE_FIRST_RC": "0"})
    assert result.returncode == 0


def _junit(path: Path, results: dict[str, str | None] | list[tuple[str, str | None]]) -> Path:
    """results: 'module::test' -> None (passed), 'skip:<msg>', 'error:<msg>' or a failure message."""
    cases = []
    for test_id, outcome in (results.items() if isinstance(results, dict) else results):
        module, name = test_id.split("::")
        if outcome is None:
            body = ""
        elif outcome.startswith("skip:"):
            body = f'<skipped type="pytest.skip" message="{outcome[5:]}">{outcome[5:]}</skipped>'
        elif outcome.startswith("error:"):
            body = f'<error message="{outcome[6:]}">{outcome[6:]}</error>'
        else:
            body = f'<failure message="{outcome}">{outcome}\nmore</failure>'
        cases.append(f'<testcase classname="{module}" name="{name}" time="0.1">{body}</testcase>')
    path.write_text(f'<testsuites><testsuite name="pytest">{"".join(cases)}</testsuite></testsuites>')
    return path


def _session_report(path: Path, failures: list | None = None) -> Path:
    path.write_text(json.dumps({"session_failures": failures or []}))
    return path


def _first_run(work: Path, failing: str = "tests.test_b::test_flaky", total: int = 40) -> None:
    results: dict[str, str | None] = {f"tests.test_a::test_{i}": None for i in range(total - 1)}
    results[failing] = "AssertionError: once"
    _junit(work / "agent-shard-junit.xml", results)
    _session_report(work / "agent-shard-session.json")  # the guard saw nothing


def _rerun_env(tmp_path: Path, first_rc: str, rerun: dict | None, rerun_rc: int = 0) -> dict[str, str]:
    env = {"FIRST_EXIT_CODE": first_rc, "SHARD": "3", "RUN_URL": "https://example.test/run/4242",
           "LOOPER_TEST_SHARD": "3/4", "LOOPER_TEST_SHARD_BY": "", "FAKE_RERUN_RC": str(rerun_rc)}
    if rerun is not None:
        env["FAKE_RERUN_JUNIT"] = str(_junit(tmp_path / "rerun-source.xml", rerun))
    return env


def test_rerun_step_reruns_a_finished_run_without_the_shard_split_and_passes_it(tmp_path: Path) -> None:
    (tmp_path / "work").mkdir()
    _first_run(tmp_path / "work")
    result = _run_step(tmp_path, "Rerun the failed tests once",
                       _rerun_env(tmp_path, "1", {"tests.test_b::test_flaky": None}))
    assert result.returncode == 0, result.stdout + result.stderr
    calls = (tmp_path / "uv.log").read_text().splitlines()
    assert len(calls) == 1
    assert calls[0].startswith("shard=<unset> shard_by=<unset> args=")  # the job set 3/4; the rerun drops it
    assert "--last-failed" in calls[0]
    assert "Failed first, passed on rerun: `tests.test_b::test_flaky`" in (tmp_path / "summary.md").read_text()
    artifact = json.loads((tmp_path / "work" / "flaky" / "flaky-4242-3.json").read_text())
    assert [test["test_id"] for test in artifact["tests"]] == ["tests.test_b::test_flaky"]


@pytest.mark.parametrize("first_rc", ["", "0", "2", "3", "4", "5", "124", "130", "137"])
def test_rerun_step_never_reruns_a_first_run_that_did_not_exit_with_1(tmp_path: Path, first_rc: str) -> None:
    # An interrupted run (2) still writes the JUnit file of the part that ran: here 40 tests and 1 failure.
    (tmp_path / "work").mkdir()
    _first_run(tmp_path / "work")
    result = _run_step(tmp_path, "Rerun the failed tests once",
                       _rerun_env(tmp_path, first_rc, {"tests.test_b::test_flaky": None}))
    assert result.returncode == 1
    assert not (tmp_path / "uv.log").exists()  # pytest was not started again
    assert not (tmp_path / "work" / "flaky").exists()
    assert "the first run exited with" in (tmp_path / "summary.md").read_text()


def test_pool_budget_exit_stays_red_with_visible_reason(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    _first_run(work)
    result = _run_step(tmp_path, "Rerun the failed tests once",
                       _rerun_env(tmp_path, "124", {"tests.test_b::test_flaky": None}))
    assert result.returncode == 1
    assert not (tmp_path / "uv.log").exists()
    summary = (tmp_path / "summary.md").read_text()
    assert "Budget timeout or interrupt exit (124): the pool did not rerun the shard." in summary
    print(f"pool shard conclusion: failure (exit {result.returncode})\n{summary}")


def test_failing_diagnostic_preserves_rerun_status(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    _first_run(work)
    bin_dir = _bin(tmp_path)
    (bin_dir / "python").write_text(
        f"#!/bin/sh\nif [ \"$1\" = scripts/ci/test_budget_ci.py ]; then exit 1; fi\n"
        f'exec "{sys.executable}" "$@"\n'
    )
    result = _run_step(tmp_path, "Rerun the failed tests once", _rerun_env(tmp_path, "1", None, 130))
    assert result.returncode == 1
    assert result.stderr.splitlines() == ["Test budget diagnostic failed"]
    assert "Rerun did not pass (rerun exit code 130)" in (tmp_path / "summary.md").read_text()


@pytest.mark.parametrize("rerun,rerun_rc", [
    ({"tests.test_b::test_flaky": "skip:needs a resource"}, 0),
    ({"tests.test_b::test_flaky": "AssertionError: again"}, 1),
    ({"tests.test_a::test_0": None}, 0),
    (None, 5),
    (None, 124),
    (None, 130),
])
def test_rerun_step_fails_unless_the_failed_test_passed_on_rerun(
        tmp_path: Path, rerun: dict | None, rerun_rc: int) -> None:
    (tmp_path / "work").mkdir()
    _first_run(tmp_path / "work")
    result = _run_step(tmp_path, "Rerun the failed tests once", _rerun_env(tmp_path, "1", rerun, rerun_rc))
    assert result.returncode == 1
    assert len((tmp_path / "uv.log").read_text().splitlines()) == 1
    assert not (tmp_path / "work" / "flaky").exists()
    assert f"Rerun did not pass (rerun exit code {rerun_rc})" in (tmp_path / "summary.md").read_text()
    assert result.stderr == ""
    assert "::error::TESTS_BUDGET_EXHAUSTED:" not in result.stdout  # the fake timeout returned immediately


# --- a real session with the real test guard: only failures its JUnit file accounts for are rerun ---------------

GUARD_DIR = ROOT / "tests" / "runtime_root_guard"
_NESTED_FLAKY = '''
import os

def test_ok():
    assert {env!r} not in os.environ  # nested sessions and children cannot overwrite the report

def test_flaky():
    assert False, "fails once"
'''
_NESTED_UNCHARGED = '''
try:  # at collection, under no test: the guard can only report it for the whole session
    os.listdir({root!r})
except PermissionError:
    pass
'''
_NESTED_CHARGED = '''
def test_touches_the_root():
    try:
        os.listdir({root!r})
    except PermissionError:
        pass
'''
_NESTED_CRASH = '''
def test_crashes_its_worker():
    os._exit(1)
'''


def _guarded_session(tmp_path: Path, extra: str, workers: list[str]) -> subprocess.CompletedProcess[str]:
    """Run a pytest session with the real guard plugin, writing the first run's files into tmp_path/work.

    The protected roots are the parent's plus a stand-in, so the session never touches a real root."""
    import real_runtime_root_guard as guard
    import real_runtime_root_guard_plugin as plugin

    stand_in = tmp_path / "stand-in-root"
    stand_in.mkdir()
    session_dir = tmp_path / "session"
    session_dir.mkdir()
    body = _NESTED_FLAKY.format(env=plugin.SESSION_REPORT_ENV) + extra.format(root=str(stand_in))
    (session_dir / "test_nested.py").write_text(body)
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    env = {key: value for key, value in os.environ.items()
           if not key.startswith("PYTEST_") and key not in ("LOOPER_TEST_SHARD", "LOOPER_TEST_SHARD_BY")}
    env[guard.PROTECTED_ROOTS_ENV] = os.pathsep.join([*guard.protected_roots(), str(stand_in)])
    env["PYTHONPATH"] = plugin.python_path(GUARD_DIR, ROOT, existing=os.environ.get("PYTHONPATH"))
    env[plugin.SESSION_REPORT_ENV] = str(work / "agent-shard-session.json")
    # A stale "clean" report from an earlier run must not survive a session that never writes its own.
    _session_report(work / "agent-shard-session.json")
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "real_runtime_root_guard_plugin", "-p", "no:cacheprovider",
         *workers, f"--junitxml={work / 'agent-shard-junit.xml'}", "-o", "junit_family=xunit1", "test_nested.py"],
        cwd=session_dir, env=env, capture_output=True, text=True, timeout=120)


def _rerun_after(tmp_path: Path, first: subprocess.CompletedProcess[str]) -> subprocess.CompletedProcess[str]:
    """The rerun step after `first`, with a rerun in which every failed test of the first run passes."""
    failed = rerun.failed_ids(tmp_path / "work" / "agent-shard-junit.xml")
    return _run_step(tmp_path, "Rerun the failed tests once",
                     _rerun_env(tmp_path, str(first.returncode), dict.fromkeys(failed)))


def _report_kinds(tmp_path: Path) -> list[str]:
    report_data = json.loads((tmp_path / "work" / "agent-shard-session.json").read_text())
    return sorted(item["kind"] for item in report_data["session_failures"])


@pytest.mark.parametrize("workers", [["-p", "no:xdist"], ["-n", "2"]], ids=["one-process", "xdist"])
def test_a_plain_flaky_failure_in_a_guarded_session_is_rerun_and_recovers(tmp_path: Path, workers: list[str]) -> None:
    first = _guarded_session(tmp_path, "", workers)
    assert first.returncode == 1, first.stdout + first.stderr
    assert set(rerun.failed_ids(tmp_path / "work" / "agent-shard-junit.xml")) == {"test_nested::test_flaky"}
    assert _report_kinds(tmp_path) == []
    step = _rerun_after(tmp_path, first)
    assert step.returncode == 0, step.stdout + step.stderr
    assert len((tmp_path / "uv.log").read_text().splitlines()) == 1
    assert "Failed first, passed on rerun: `test_nested::test_flaky`" in (tmp_path / "summary.md").read_text()


@pytest.mark.parametrize("workers", [["-p", "no:xdist"], ["-n", "2"]], ids=["one-process", "xdist"])
def test_a_guard_failure_outside_the_junit_file_keeps_a_flaky_shard_red(tmp_path: Path, workers: list[str]) -> None:
    first = _guarded_session(tmp_path, _NESTED_UNCHARGED, workers)
    # Exit 1 and one failed test in the JUnit file: from these two alone it looks like a plain flaky failure.
    assert first.returncode == 1, first.stdout + first.stderr
    assert "real Looper roots" in first.stdout
    assert set(rerun.failed_ids(tmp_path / "work" / "agent-shard-junit.xml")) == {"test_nested::test_flaky"}
    assert set(_report_kinds(tmp_path)) == {"refusal_not_charged_to_its_test"}
    step = _rerun_after(tmp_path, first)
    assert step.returncode == 1
    assert not (tmp_path / "uv.log").exists()  # pytest was not started again
    assert not (tmp_path / "work" / "flaky").exists()
    summary = (tmp_path / "summary.md").read_text()
    assert "test-guard failure(s)" in summary and "refusal_not_charged_to_its_test" in summary
    assert "passed on rerun" not in summary


@pytest.mark.parametrize("extra,kind", [(_NESTED_CHARGED, "test_used_a_real_root"),
                                        (_NESTED_CRASH, "worker_lost")], ids=["charged-refusal", "worker-crash"])
def test_a_guard_failed_test_or_a_lost_worker_is_not_rerun(tmp_path: Path, extra: str, kind: str) -> None:
    first = _guarded_session(tmp_path, extra, ["-n", "2"])
    assert first.returncode == 1, first.stdout + first.stderr
    assert len(rerun.failed_ids(tmp_path / "work" / "agent-shard-junit.xml")) == 2  # test_flaky and the other one
    assert _report_kinds(tmp_path) == [kind]
    step = _rerun_after(tmp_path, first)
    assert step.returncode == 1
    assert not (tmp_path / "uv.log").exists()
    assert kind in (tmp_path / "summary.md").read_text()


def test_a_session_that_ends_before_writing_its_report_leaves_none(tmp_path: Path) -> None:
    first = _guarded_session(tmp_path, _NESTED_CRASH, ["-p", "no:xdist"])  # the only process exits mid-session
    assert first.returncode == 1
    assert not (tmp_path / "work" / "agent-shard-session.json").exists()


# --- the rerun's collection keeps the failed tests of every shard ----------------------------------------------


class _Config:
    """What conftest's shard hooks read from a pytest config."""

    def __init__(self) -> None:
        self.stash = pytest.Stash()
        self.rootpath = ROOT
        self.deselected: list = []
        self.hook = SimpleNamespace(pytest_deselected=lambda items: self.deselected.extend(items))


def _collect_like_conftest(env: dict[str, str], nodeids: list[str], monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """conftest's configure + collection hooks for this environment, on the items `--last-failed` keeps."""
    with monkeypatch.context() as patch:
        for key in ("LOOPER_TEST_SHARD", "LOOPER_TEST_SHARD_BY"):
            patch.delenv(key, raising=False)
        for key, value in env.items():
            patch.setenv(key, value)
        config = _Config()
        conftest.pytest_configure(config)
        items = [SimpleNamespace(nodeid=node, path=ROOT / node.split("::", 1)[0]) for node in nodeids]
        conftest.pytest_collection_modifyitems(config, items)
    return [item.nodeid for item in items]


def _full_collection_owner_per_shard(total: int) -> dict[int, str]:
    """For each shard, one test the first run (the whole suite) assigns to it, by conftest's own allocation."""
    durations = json.loads((ROOT / "tests/shard_durations.json").read_text(encoding="utf-8"))
    per_test = json.loads((ROOT / "tests/shard_test_durations.json").read_text(encoding="utf-8"))
    nodes = {path: list(per_test[path]) for path in durations if path in per_test}
    counts = {path: len(nodes[path]) if path in nodes else 1 for path in durations}
    assigned = conftest._assign_shard_units(counts, durations, total, nodes=nodes, test_durations=per_test)
    spans = conftest._file_spans(counts, durations, nodes=nodes, test_durations=per_test)
    owners: dict[int, str] = {}
    for (path, chunk), shard in sorted(assigned.items()):
        if shard not in owners:
            start = spans[path][chunk][0]
            owners[shard] = nodes[path][start] if path in nodes else f"{path}::test_failed_once"
    assert sorted(owners) == list(range(1, total + 1))
    return owners


@pytest.mark.parametrize("total", range(1, 9))  # pool runs split by PHY_RUN_PODS (1..8, default 4), hosted by 8
def test_rerun_collection_keeps_a_failed_test_from_every_shard(total: int, monkeypatch: pytest.MonkeyPatch) -> None:
    unsets = _rerun_unsets()
    for shard, node in _full_collection_owner_per_shard(total).items():
        job_env = {"LOOPER_TEST_SHARD": f"{shard}/{total}"}
        rerun_env = {key: value for key, value in job_env.items() if key not in unsets}
        assert _collect_like_conftest(rerun_env, [node], monkeypatch) == [node], (shard, node)
        # With the job's shard setting the hook splits the one-test collection again: only shard 1 keeps it.
        kept = _collect_like_conftest(job_env, [node], monkeypatch)
        assert kept == ([node] if shard == 1 else []), (shard, node)


def test_rerun_collection_with_last_failed_selects_the_failed_test_on_a_later_shard(tmp_path: Path) -> None:
    """A real pytest collection with the rerun's selection flags and a last-failed cache naming one test."""
    node = "tests/test_pool_rerun.py::test_first_run_is_only_forgiven_on_the_pool"
    cache = tmp_path / "cache"
    (cache / "v" / "cache").mkdir(parents=True)
    (cache / "v" / "cache" / "lastfailed").write_text(json.dumps({node: True}))
    (tmp_path / "collection_ids.py").write_text(
        "import json, os\nfrom pathlib import Path\n"
        "def pytest_collection_finish(session):\n"
        "    Path(os.environ['COLLECTION_IDS']).write_text(json.dumps([item.nodeid for item in session.items]))\n")
    words = shlex.split(_pytest_line(_step("Rerun the failed tests once")["run"]))
    words = words[words.index("pytest") + 1:]  # pytest's own arguments
    selection = [w for w in words if w == "--last-failed" or w.startswith("--ignore=")]
    for option in ("-m", "--last-failed-no-failures"):
        selection += [option, words[words.index(option) + 1]]

    def collect(env_shard: dict[str, str]) -> list[str]:
        env = {key: value for key, value in os.environ.items()
               if key not in ("LOOPER_TEST_DATABASE_URL", "LOOPER_TEST_SHARD", "LOOPER_TEST_SHARD_BY", "PYTEST_ADDOPTS")
               and not key.startswith("PYTEST_XDIST")}
        out = tmp_path / "ids.json"
        out.unlink(missing_ok=True)
        env.update(env_shard, COLLECTION_IDS=str(out),
                   PYTHONPATH=os.pathsep.join([str(tmp_path), os.environ.get("PYTHONPATH", "")]))
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "collection_ids", "-o", f"cache_dir={cache}", *selection],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=180)
        assert result.returncode in (0, 5), result.stdout + result.stderr
        return json.loads(out.read_text())

    job_env = {"LOOPER_TEST_SHARD": "2/4"}
    unsets = _rerun_unsets()
    assert collect({k: v for k, v in job_env.items() if k not in unsets}) == [node]
    assert collect(job_env) == []  # control: the shard hook drops it when the rerun keeps the job's shard


# --- flaky_rerun.py -------------------------------------------------------------------------------------------


def test_plan_reruns_only_when_a_test_failed(tmp_path: Path) -> None:
    ok = _junit(tmp_path / "ok.xml", {"tests.a::test_x": None})
    bad = _junit(tmp_path / "bad.xml", {"tests.a::test_x": "boom", "tests.a::test_y": None})
    broken = tmp_path / "broken.xml"
    broken.write_text("<testsuites><testsuite")
    clean = _session_report(tmp_path / "session.json")
    assert rerun.plan(bad, clean, "1", None) is None
    assert "no failed test" in rerun.plan(ok, clean, "1", None)
    assert "no readable JUnit" in rerun.plan(tmp_path / "missing.xml", clean, "1", None)
    assert "no readable JUnit" in rerun.plan(broken, clean, "1", None)


@pytest.mark.parametrize("content", [None, "", "{", "[]", '{"session_failures": "none"}', '{"other": []}',
                                     '{"session_failures": [1]}', '{"session_failures": null}'])
def test_plan_refuses_without_a_readable_session_report(tmp_path: Path, content: str | None) -> None:
    # No report means the session may have failed outside its JUnit file: not provable, so no rerun.
    bad = _junit(tmp_path / "bad.xml", {"tests.a::test_x": "boom"})
    report_path = tmp_path / "session.json"
    if content is not None:
        report_path.write_text(content)
    assert "no readable session report" in rerun.plan(bad, report_path, "1", None)


def test_plan_refuses_when_the_session_report_lists_a_guard_failure(tmp_path: Path) -> None:
    bad = _junit(tmp_path / "bad.xml", {"tests.a::test_x": "boom"})
    failures = [{"kind": "refusal_not_charged_to_its_test", "detail": "open /home/u/.looper/x (recorded under no test)"},
                {"kind": "worker_lost", "detail": "gw3: its refusals were not reported"}]
    reason = rerun.plan(bad, _session_report(tmp_path / "session.json", failures), "1", None)
    assert reason is not None and "2 test-guard failure(s)" in reason
    assert "refusal_not_charged_to_its_test: open /home/u/.looper/x" in reason and "worker_lost: gw3" in reason


@pytest.mark.parametrize("exit_code", ["", " ", "0", "2", "3", "4", "5", "124", "130", "137", "-11", "01", "1 2"])
def test_plan_refuses_a_first_run_that_did_not_exit_with_1(tmp_path: Path, exit_code: str) -> None:
    # An interrupted run (2) or an INTERNALERROR (3) still writes the JUnit file of the part that ran.
    interrupted = _junit(tmp_path / "part.xml", {**{f"tests.a::test_{i}": None for i in range(39)},
                                                 "tests.a::test_failed": "boom"})
    clean = _session_report(tmp_path / "session.json")
    reason = rerun.plan(interrupted, clean, exit_code, None)
    assert reason is not None and "the first run exited with" in reason
    assert rerun.plan(interrupted, clean, "1", None) is None


def test_plan_refuses_a_mass_failure_and_a_late_start(tmp_path: Path) -> None:
    clean = _session_report(tmp_path / "session.json")
    many = _junit(tmp_path / "many.xml", {f"tests.a::test_{i}": "boom" for i in range(rerun.MAX_RERUN + 1)})
    assert "not treated as flaky" in rerun.plan(many, clean, "1", None)
    few = _junit(tmp_path / "few.xml", {"tests.a::test_x": "boom"})
    assert rerun.plan(few, clean, "1", 10_000, now=10_000 - rerun.MIN_SECONDS_LEFT + 1) == "only 179s left before the test deadline"
    assert rerun.plan(few, clean, "1", 10_000, now=10_000 - rerun.MIN_SECONDS_LEFT - 1) is None


def _record(tmp_path: Path, first, second, rc: str, monkeypatch: pytest.MonkeyPatch) -> tuple[int, str]:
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
    assert "`tests.a::test_y`: failed on rerun" in summary and "the shard fails" in summary
    assert [t["test_id"] for t in json.loads((tmp_path / "flaky" / "flaky-77-3.json").read_text())["tests"]] == ["tests.a::test_x"]


@pytest.mark.parametrize("second", [
    {"tests.a::test_x": "skip:skipped on rerun"},  # a skip proves nothing
    [("tests.a::test_x", None), ("tests.a::test_x", "error:teardown failed")],  # passed, then errored in teardown
    [("tests.a::test_x", "skip:xfail"), ("tests.a::test_x", None)],  # reported twice: the worse outcome counts
])
def test_a_test_skipped_or_errored_on_rerun_is_not_recovered(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, second) -> None:
    code, summary = _record(tmp_path, {"tests.a::test_x": "boom"}, second, "0", monkeypatch)
    assert code == 1
    assert not (tmp_path / "flaky").exists()
    assert "`tests.a::test_x`:" in summary and "passed on rerun" not in summary


@pytest.mark.parametrize("rc,second", [("skipped", None), ("5", None), ("0", {"tests.a::other": None}),
                                       ("skipped", {"tests.a::test_x": None})])  # a leftover file: no rerun ran
def test_a_rerun_that_did_not_cover_the_failed_tests_fails_without_an_artifact(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rc: str, second: dict | None) -> None:
    code, _ = _record(tmp_path, {"tests.a::test_x": "boom"}, second, rc, monkeypatch)
    assert code == 1
    assert not (tmp_path / "flaky").exists()


def test_exit_code_zero_with_a_green_rerun_still_requires_every_failed_test_to_be_seen(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    code, summary = _record(tmp_path, {"tests.a::test_x": "boom", "tests.a::test_y": "bang"},
                            {"tests.a::test_x": None}, "0", monkeypatch)
    assert code == 1  # test_y never ran again: not proven
    assert "`tests.a::test_y`: not run on rerun" in summary


def test_cli_plan_exit_codes(tmp_path: Path) -> None:
    bad = _junit(tmp_path / "bad.xml", {"tests.a::test_x": "boom"})
    ok = _junit(tmp_path / "ok.xml", {"tests.a::test_x": None})
    clean = str(_session_report(tmp_path / "session.json"))
    assert rerun.main(["plan", "--junit", str(bad), "--session-report", clean, "--exit-code", "1"]) == 0
    assert rerun.main(["plan", "--junit", str(bad), "--session-report", clean, "--exit-code", "2"]) == rerun.EXIT_NO_RERUN
    assert rerun.main(["plan", "--junit", str(ok), "--session-report", clean, "--exit-code", "1"]) == rerun.EXIT_NO_RERUN
    assert rerun.main(["plan", "--junit", str(bad), "--session-report", str(tmp_path / "none.json"),
                       "--exit-code", "1"]) == rerun.EXIT_NO_RERUN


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
