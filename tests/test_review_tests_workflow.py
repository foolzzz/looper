"""The reviewer-dispatched test workflow stays dispatch-only, read-only and shell-injection safe."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/review-tests.yml"


def _doc() -> dict:
    return yaml.safe_load(WORKFLOW.read_text())


def _steps() -> list[dict]:
    return _doc()["jobs"]["review"]["steps"]


def _step(name: str) -> dict:
    return next(step for step in _steps() if step.get("name") == name)


def test_only_a_manual_dispatch_can_start_it() -> None:
    # YAML 1.1 reads the bare key `on` as True.
    assert list(_doc()[True]) == ["workflow_dispatch"]
    inputs = _doc()[True]["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"ref", "pytest_args", "expect"}
    assert inputs["expect"]["options"] == ["pass", "fail"] and inputs["expect"]["default"] == "pass"
    assert inputs["ref"]["required"] and inputs["pytest_args"]["required"]


def test_it_has_a_read_only_token_and_no_secrets() -> None:
    doc = _doc()
    assert doc["permissions"] == {"contents": "read"}
    assert "permissions" not in doc["jobs"]["review"]
    assert "secrets." not in WORKFLOW.read_text() and "github.token" not in WORKFLOW.read_text()


def test_it_runs_on_the_pool_with_the_same_database_service_as_the_shards() -> None:
    job = _doc()["jobs"]["review"]
    assert job["runs-on"] == "phy-looper"
    assert job["services"]["postgres"]["image"] == "${{ vars.POOL_POSTGRES_IMAGE || 'postgres:16' }}"
    # The shards' database limit, inside the pod's Docker container; no tmpfs, so the data stays on disk.
    options = job["services"]["postgres"]["options"]
    assert "--memory 13g --memory-swap 13g" in options and "tmpfs" not in options
    assert job["env"]["LOOPER_TEST_DATABASE_URL"].startswith("postgresql://postgres:postgres@localhost:5432/")


def test_python_gets_the_tool_cache_path_its_shared_library_needs() -> None:
    job = _doc()["jobs"]["review"]
    # Hosted runners already use this path; on the pool, child processes otherwise cannot load libpython (exit 127).
    assert job["env"]["AGENT_TOOLSDIRECTORY"] == "/opt/hostedtoolcache"
    # The pool's runner image owns that directory and has Python 3.11 in it; no job step creates it any more.
    names = [step.get("name") or step.get("uses") for step in job["steps"]]
    setup = names.index("actions/setup-python@v6")
    check = names.index("Check that Python starts without LD_LIBRARY_PATH")
    assert setup < check
    assert not any("hostedtoolcache" in (step.get("run") or "") for step in job["steps"])
    assert job["steps"][check]["run"].startswith("env -u LD_LIBRARY_PATH python")


def test_inputs_reach_the_shell_only_through_the_environment() -> None:
    env = _doc()["jobs"]["review"]["env"]
    assert env["REVIEW_REF"] == "${{ inputs.ref }}"
    assert env["REVIEW_PYTEST_ARGS"] == "${{ inputs.pytest_args }}"
    assert env["REVIEW_EXPECT"] == "${{ inputs.expect }}"
    for step in _steps():
        assert "inputs." not in step.get("run", ""), step["name"]
        assert "inputs." not in str(step.get("if", "")), step["name"]


def _checkouts() -> list[dict]:
    return [step for step in _steps() if str(step.get("uses", "")).startswith("actions/checkout@")]


def _code_checkout() -> dict:
    return next(step for step in _checkouts() if (step.get("with") or {}).get("ref") == "refs/heads/${{ inputs.ref }}")


def test_only_branches_of_this_repository_are_checked_out() -> None:
    checkouts = _checkouts()
    assert len(checkouts) == 2
    script_checkout, code_checkout = checkouts
    # The tuning script comes from the workflow commit, not from the branch under test.
    assert script_checkout["with"]["repository"] == "${{ github.repository }}"
    assert script_checkout["with"]["ref"] == "${{ github.sha }}"
    assert script_checkout["with"]["persist-credentials"] is False
    assert script_checkout["with"]["sparse-checkout"] == "scripts/ci/tune_test_postgres.sh"
    assert script_checkout["with"]["sparse-checkout-cone-mode"] is False
    assert script_checkout["with"]["path"] == "ci-workflow"
    assert code_checkout["with"]["repository"] == "${{ github.repository }}"
    assert code_checkout["with"]["persist-credentials"] is False
    validate = _step("Validate the inputs")["run"]
    assert 'git ls-remote --exit-code --heads "https://github.com/${GITHUB_REPOSITORY}.git"' in validate
    steps = _steps()
    assert steps.index(_step("Validate the inputs")) < steps.index(code_checkout)
    assert steps.index(script_checkout) < steps.index(_step("Increase PostgreSQL lock capacity")) < steps.index(code_checkout)


def test_artifact_carries_junit_and_logs() -> None:
    upload = next(step for step in _steps() if step.get("uses", "").startswith("actions/upload-artifact@"))
    assert upload["if"] == "always()"
    assert "review-*.xml" in upload["with"]["path"] and "review-*.log" in upload["with"]["path"]


MEMORY_STAT_LINE = (
    'echo "$1 memory.stat: anon=$(cg_field "$2" memory.stat anon) file=$(cg_field "$2" memory.stat file) '
    'shmem=$(cg_field "$2" memory.stat shmem) file_mapped=$(cg_field "$2" memory.stat file_mapped) '
    'file_dirty=$(cg_field "$2" memory.stat file_dirty) '
    'file_writeback=$(cg_field "$2" memory.stat file_writeback) events: high=$(cg_field "$2" memory.events high) '
    'max=$(cg_field "$2" memory.events max) oom=$(cg_field "$2" memory.events oom) '
    'oom_kill=$(cg_field "$2" memory.events oom_kill)"'
)


def _memory_report_run() -> str:
    return _step("Report the job's memory use")["run"]


def _mem_stat_snippet(run: str) -> str:
    # The body of the single-quoted MEM_STAT block; the YAML block scalar strips the step's indentation, so both
    # the opening line and the line that is only the closing quote start at column 0.
    match = re.search(r"MEM_STAT='\n(?P<body>.*?)\n'$", run, re.DOTALL | re.MULTILINE)
    assert match, "the MEM_STAT snippet must stay a single-quoted POSIX sh block"
    return match.group("body")


def test_the_memory_report_prints_a_memory_stat_breakdown_for_both_cgroups() -> None:
    step = _step("Report the job's memory use")
    assert step["if"] == "${{ always() }}"
    run = _memory_report_run()
    # One memory.stat line per cgroup: the job's own cgroup and the database container's.
    assert 'sh -c "$MEM_STAT" sh job /sys/fs/cgroup | tee -a "$GITHUB_STEP_SUMMARY" || true' in run
    assert 'docker exec "$PG_ID" sh -c "$MEM_STAT" sh "database container" /sys/fs/cgroup | tee -a "$GITHUB_STEP_SUMMARY" || true' in run
    assert MEMORY_STAT_LINE in run  # the exact fields, in order, numbers only
    # Every lookup degrades to n/a, and every report call (both breakdown lines included) is guarded.
    assert "value=n/a" in run
    assert run.count("|| true") >= 4
    # The breakdown reaches the job summary just like the existing report lines.
    assert run.count('tee -a "$GITHUB_STEP_SUMMARY"') >= 4


def test_the_memory_stat_snippet_prints_the_documented_line(tmp_path: Path) -> None:
    (tmp_path / "memory.stat").write_text(
        "anon 111\nfile 222\nshmem 333\nfile_mapped 444\nfile_dirty 555\nfile_writeback 666\n")
    (tmp_path / "memory.events").write_text("high 1\nmax 2\noom 3\noom_kill 4\n")
    result = subprocess.run(
        ["sh", "-c", _mem_stat_snippet(_memory_report_run()), "sh", "database container", str(tmp_path)],
        capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert re.fullmatch(
        r"database container memory\.stat: anon=111 file=222 shmem=333 file_mapped=444 "
        r"file_dirty=555 file_writeback=666 events: high=1 max=2 oom=3 oom_kill=4",
        result.stdout.strip())


def test_the_memory_stat_snippet_degrades_to_n_a_when_a_file_is_missing(tmp_path: Path) -> None:
    result = subprocess.run(
        ["sh", "-c", _mem_stat_snippet(_memory_report_run()), "sh", "job", str(tmp_path)],
        capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    line = result.stdout.strip()
    assert "anon=n/a" in line and "file_mapped=n/a" in line and line.endswith("oom_kill=n/a")


def _validator(env: dict[str, str]) -> subprocess.CompletedProcess:
    """Run the validation step's script with the git branch lookup stubbed to succeed or fail."""
    script = _step("Validate the inputs")["run"]
    stub = 'git() { return "${STUB_GIT_RC:-0}"; }\nexport -f git\n'
    return subprocess.run(["bash", "-c", stub + script], capture_output=True, text=True, timeout=20,
                          env={"PATH": "/usr/bin:/bin", "GITHUB_REPOSITORY": "o/r", **env})


GOOD = {"REVIEW_REF": "codex/some-branch", "REVIEW_PYTEST_ARGS": "tests/test_a.py -k x", "REVIEW_EXPECT": "pass"}


def test_validation_accepts_a_branch_and_a_plain_selection() -> None:
    good = {**GOOD, "REVIEW_PYTEST_ARGS": "tests/test_a.py::test_b[case-1] -k name"}
    assert _validator(good).returncode == 0


@pytest.mark.parametrize("ref", ["codex/some-branch", "main", "reviews/x", "xreview/1-m"])
def test_expect_fail_is_refused_for_a_ref_outside_the_review_prefix(ref: str) -> None:
    result = _validator({**GOOD, "REVIEW_REF": ref, "REVIEW_EXPECT": "fail"})
    assert result.returncode != 0 and "only for branches under review/" in result.stdout


def test_expect_fail_is_accepted_for_a_review_branch_and_pass_for_any_ref() -> None:
    assert _validator({**GOOD, "REVIEW_REF": "review/2047-drop-check", "REVIEW_EXPECT": "fail"}).returncode == 0
    assert _validator({**GOOD, "REVIEW_REF": "review/2047-drop-check", "REVIEW_EXPECT": "pass"}).returncode == 0
    assert _validator({**GOOD, "REVIEW_REF": "main", "REVIEW_EXPECT": "pass"}).returncode == 0


def test_the_run_summary_records_the_commit_and_the_inputs() -> None:
    steps = _steps()
    record = _step("Record what was checked out")
    assert steps.index(_code_checkout()) < steps.index(record)
    for needle in ("git rev-parse HEAD", "$REVIEW_REF", "$REVIEW_PYTEST_ARGS", "$REVIEW_EXPECT", "$GITHUB_STEP_SUMMARY"):
        assert needle in record["run"] or "${" + needle[1:] + "}" in record["run"]


@pytest.mark.parametrize("change", [
    {"REVIEW_REF": "-oProxyCommand=x"}, {"REVIEW_REF": "a/../b"}, {"REVIEW_REF": "a b"},
    {"REVIEW_REF": "a;rm"}, {"REVIEW_REF": "$(id)"}, {"REVIEW_REF": ""},
    {"REVIEW_PYTEST_ARGS": ""}, {"REVIEW_PYTEST_ARGS": "tests/a.py; id"}, {"REVIEW_PYTEST_ARGS": "$(id)"},
    {"REVIEW_PYTEST_ARGS": "`id`"}, {"REVIEW_PYTEST_ARGS": "a|b"},
    {"REVIEW_EXPECT": ""}, {"REVIEW_EXPECT": "maybe"}, {"REVIEW_EXPECT": "pass; id"},
])
def test_validation_refuses_unsafe_inputs(change: dict[str, str]) -> None:
    result = _validator({**GOOD, **change})
    assert result.returncode != 0 and "refused" in result.stdout


def test_validation_refuses_a_ref_that_is_not_a_branch_of_this_repository() -> None:
    result = _validator({**GOOD, "STUB_GIT_RC": "2"})
    assert result.returncode != 0 and "is not a branch of this repository" in result.stdout


def _judge(tmp_path: Path, expect: str, rc: str | None, junit: str | None) -> subprocess.CompletedProcess:
    """Run the judging step's script in a scratch directory with a prepared junit file."""
    if junit is not None:
        (tmp_path / "review-junit.xml").write_text(junit)
    summary = tmp_path / "summary.md"
    env = {"PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin", "GITHUB_STEP_SUMMARY": str(summary), "REVIEW_EXPECT": expect}
    if rc is not None:
        env["REVIEW_RC"] = rc
    return subprocess.run(["bash", "-c", _step("Judge the result")["run"]], capture_output=True, text=True,
                          timeout=20, cwd=tmp_path, env=env)


def _junit(failures: int = 0, errors: int = 0) -> str:
    return (f'<?xml version="1.0"?><testsuites><testsuite name="pytest" errors="{errors}" failures="{failures}" '
            'skipped="0" tests="3"></testsuite></testsuites>')


def test_review_applies_the_pool_tuning_with_alter_system_and_fails_below_400_connections() -> None:
    # No tmpfs: the data directory survives docker restart, so an init script would not run.
    options = _doc()["jobs"]["review"]["services"]["postgres"]["options"]
    assert "tmpfs" not in options
    tune = _step("Increase PostgreSQL lock capacity")["run"]
    assert '"$RUNNER_TEMP/tune_test_postgres.sh" alter-system "$PG_ID"' in tune
    assert "init-script" not in tune and "docker-entrypoint-initdb.d" not in tune
    assert tune.index("alter-system") < tune.index("docker restart")
    assert "SHOW max_locks_per_transaction" in tune and "-h 127.0.0.1" in tune
    report = _step("Report the database tuning in effect")
    steps = _steps()
    pick = _step("Pick the pytest worker count")
    tests = _step("Run the selected tests")
    assert steps.index(pick) < steps.index(report) < steps.index(tests)
    run = report["run"]
    assert run.startswith("set -o pipefail\n")
    assert '"$RUNNER_TEMP/tune_test_postgres.sh" show-line "$PG_ID" "$PYTEST_WORKERS" 400' in run
    assert 'tee -a "$GITHUB_STEP_SUMMARY"' in run
    assert report["env"]["PG_ID"] == "${{ job.services.postgres.id }}"
    # Calls use the copy taken from the workflow commit. The repo path appears only as that copy's source.
    for step in steps:
        run = step.get("run") or ""
        if "scripts/ci/tune_test_postgres.sh" not in run:
            continue
        assert 'cp ci-workflow/scripts/ci/tune_test_postgres.sh "$RUNNER_TEMP/tune_test_postgres.sh"' in run
        assert run.count("scripts/ci/tune_test_postgres.sh") == 1


def test_the_judge_step_always_runs_and_the_test_step_never_fails_on_its_own() -> None:
    assert _step("Judge the result")["if"] == "${{ always() }}"
    run = _step("Run the selected tests")["run"]
    assert "--junitxml=review-junit.xml" in run and 'echo "REVIEW_RC=${rc}" >> "$GITHUB_ENV"' in run
    assert "exit" not in run


@pytest.mark.parametrize("rc,ok", [("0", True), ("1", False), ("5", False)])
def test_expect_pass_needs_exit_code_zero(tmp_path: Path, rc: str, ok: bool) -> None:
    result = _judge(tmp_path, "pass", rc, _junit())
    assert (result.returncode == 0) is ok


def test_expect_fail_accepts_a_real_test_failure(tmp_path: Path) -> None:
    result = _judge(tmp_path, "fail", "1", _junit(failures=2))
    assert result.returncode == 0 and "the mutation was caught" in result.stdout


@pytest.mark.parametrize("name,rc,junit,message", [
    ("survived", "0", _junit(), "the mutation survived"),
    ("zero failures in junit", "1", _junit(), "shows no test failure"),
    ("collection error", "2", _junit(errors=1), "has errors"),
    ("failure plus error", "1", _junit(failures=1, errors=1), "has errors"),
    ("missing junit file", "2", None, "no readable junit file"),
    ("garbled junit file", "2", "not xml", "no readable junit file"),
    ("run never finished", None, None, "did not finish"),
])
def test_expect_fail_refuses_anything_but_a_test_failure(tmp_path: Path, name: str, rc: str | None,
                                                         junit: str | None, message: str) -> None:
    result = _judge(tmp_path, "fail", rc, junit)
    assert result.returncode != 0, name
    assert message in result.stdout + result.stderr, name
