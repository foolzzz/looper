"""Regression tests for release gates, cross-client CI triggers, Desktop CI, and wheel domain completeness."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from scripts.ci import check_phy_workflows
from scripts.release import check_installed_tests as gate
from tests import test_gate_pagination_browser as browser_tests

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"

HEAD = "1" * 40
MERGE = "2" * 40
TREE_A = "a" * 40
TREE_B = "b" * 40
RUN_OLD_URL = "https://github.com/owner/repo/actions/runs/100"
RUN_NEW_URL = "https://github.com/owner/repo/actions/runs/200"


def _load_wheel_smoke():
    path = ROOT / "examples" / "release" / "agent-serve-wheel-smoke.py"
    spec = importlib.util.spec_from_file_location("agent_serve_wheel_smoke", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _build_junit(
    *,
    skip_tests: set[str] | None = None,
    fail_tests: set[str] | None = None,
    omit_tests: set[str] | None = None,
) -> bytes:
    skip_tests = skip_tests or set()
    fail_tests = fail_tests or set()
    omit_tests = omit_tests or set()
    items: list[str] = []
    for name in gate.REQUIRED_BROWSER_TESTS:
        if name in omit_tests:
            continue
        if name in skip_tests:
            items.append(
                f'<testcase classname="tests.test_gate_pagination_browser" name="{name}[case]" time="0.01">'
                '<skipped message="UNTESTED: Chromium missing"/></testcase>'
            )
        elif name in fail_tests:
            items.append(
                f'<testcase classname="tests.test_gate_pagination_browser" name="{name}" time="0.01">'
                '<failure message="assertion failed"/></testcase>'
            )
        else:
            items.append(
                f'<testcase classname="tests.test_gate_pagination_browser" name="{name}" time="0.1"/>'
            )
    xml = f'<?xml version="1.0" encoding="utf-8"?><testsuite tests="{len(items)}">{"".join(items)}</testsuite>'
    return xml.encode("utf-8")


def _build_artifact_zip(
    junit_bytes: bytes | None,
    manifest: dict | None = None,
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        if junit_bytes is not None:
            zf.writestr(gate.JUNIT_FILENAME, junit_bytes)
        if manifest is not None:
            zf.writestr(gate.MANIFEST_FILENAME, json.dumps(manifest))
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 1. Browser test skip detection & JUnit verification
# ---------------------------------------------------------------------------


def test_required_browser_test_list_matches_browser_module() -> None:
    assert gate.REQUIRED_BROWSER_TESTS == browser_tests.REQUIRED_BROWSER_TESTS
    for name in gate.REQUIRED_BROWSER_TESTS:
        assert callable(getattr(browser_tests, name, None)), name


def test_browser_require_flag_toggles_strict_mode(monkeypatch) -> None:
    monkeypatch.delenv("LOOPER_REQUIRE_BROWSER_TESTS", raising=False)
    assert browser_tests._require_browser_tests() is False
    for truthy in ("1", "true", "TRUE", "yes"):
        monkeypatch.setenv("LOOPER_REQUIRE_BROWSER_TESTS", truthy)
        assert browser_tests._require_browser_tests() is True


def test_verify_junit_xml_accepts_all_required_browser_tests_passing() -> None:
    summary = gate.verify_junit_xml(_build_junit())
    assert summary["browser_tests_verified"] is True
    assert summary["skipped"] == 0
    assert set(summary["required_browser_tests"]) == set(gate.REQUIRED_BROWSER_TESTS)


def test_verify_junit_xml_rejects_skipped_required_browser_test() -> None:
    target = gate.REQUIRED_BROWSER_TESTS[0]
    with pytest.raises(ValueError, match=f"skipped.*{target}"):
        gate.verify_junit_xml(_build_junit(skip_tests={target}))


def test_verify_junit_xml_rejects_missing_required_browser_test() -> None:
    target = gate.REQUIRED_BROWSER_TESTS[-1]
    with pytest.raises(ValueError, match=f"missing required browser tests.*{target}"):
        gate.verify_junit_xml(_build_junit(omit_tests={target}))


def test_verify_junit_xml_rejects_failed_required_browser_test() -> None:
    target = gate.REQUIRED_BROWSER_TESTS[1]
    with pytest.raises(ValueError, match="failures"):
        gate.verify_junit_xml(_build_junit(fail_tests={target}))


def test_verify_report_cli_writes_manifest_and_rejects_skips(tmp_path: Path, capsys) -> None:
    good_junit = tmp_path / "good.xml"
    good_junit.write_bytes(_build_junit())
    manifest_out = tmp_path / "manifest.json"
    rc = gate.main([
        "verify-report",
        "--junit", str(good_junit),
        "--manifest-out", str(manifest_out),
        "--head-sha", HEAD,
        "--tree-sha", TREE_A,
    ])
    assert rc == 0
    manifest = json.loads(manifest_out.read_text(encoding="utf-8"))
    assert manifest["head_sha"] == HEAD
    assert manifest["tree_sha"] == TREE_A
    assert manifest["browser_tests_verified"] is True

    bad_junit = tmp_path / "skipped.xml"
    bad_junit.write_bytes(_build_junit(skip_tests={gate.REQUIRED_BROWSER_TESTS[0]}))
    rc_bad = gate.main([
        "verify-report",
        "--junit", str(bad_junit),
        "--head-sha", HEAD,
        "--tree-sha", TREE_A,
    ])
    assert rc_bad == 1
    assert "skipped" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# 2. Release gate: latest run only, merged tree SHA match, and artifact check
# ---------------------------------------------------------------------------


def _mock_release_pr(tag_commit: str = MERGE, head_sha: str = HEAD) -> dict:
    return {
        "number": 42,
        "merged_at": "2026-10-01T00:00:00Z",
        "merge_commit_sha": tag_commit,
        "base": {"ref": "main"},
        "head": {"ref": "codex/release-2.0.0", "sha": head_sha},
    }


def test_release_gate_rejects_older_green_run_when_newer_run_failed(monkeypatch, capsys) -> None:
    pr = _mock_release_pr()
    runs = [
        {
            "id": 100,
            "run_number": 10,
            "run_attempt": 1,
            "head_sha": HEAD,
            "head_branch": pr["head"]["ref"],
            "event": "pull_request",
            "status": "completed",
            "conclusion": "success",
            "created_at": "2026-10-01T00:00:00Z",
            "html_url": RUN_OLD_URL,
        },
        {
            "id": 200,
            "run_number": 11,
            "run_attempt": 1,
            "head_sha": HEAD,
            "head_branch": pr["head"]["ref"],
            "event": "pull_request",
            "status": "completed",
            "conclusion": "failure",
            "created_at": "2026-10-01T01:00:00Z",
            "html_url": RUN_NEW_URL,
        },
    ]
    responses = {
        f"repos/owner/repo/commits/{MERGE}/pulls": [[pr]],
        f"repos/owner/repo/actions/workflows/installed-tests.yml/runs?head_sha={HEAD}": [{"workflow_runs": runs}],
        "repos/owner/repo/actions/runs/200/attempts/1/jobs": [
            {"jobs": [{"name": "installed", "status": "completed", "conclusion": "failure"}]}
        ],
    }
    commits = {
        f"repos/owner/repo/commits/{MERGE}": {"sha": MERGE, "commit": {"tree": {"sha": TREE_A}}},
        f"repos/owner/repo/commits/{HEAD}": {"sha": HEAD, "commit": {"tree": {"sha": TREE_A}}},
    }
    monkeypatch.setattr(gate, "api_pages", responses.__getitem__)
    monkeypatch.setattr(gate, "api_json", commits.__getitem__)

    assert gate.main(["owner/repo", MERGE]) == 1
    err = capsys.readouterr().err
    assert RUN_NEW_URL in err
    assert "failure" in err


def test_release_gate_rejects_diverged_merge_tree_without_merged_commit_run(monkeypatch, capsys) -> None:
    pr = _mock_release_pr()
    responses = {
        f"repos/owner/repo/commits/{MERGE}/pulls": [[pr]],
        f"repos/owner/repo/actions/workflows/installed-tests.yml/runs?head_sha={MERGE}": [{"workflow_runs": []}],
    }
    commits = {
        f"repos/owner/repo/commits/{MERGE}": {"sha": MERGE, "commit": {"tree": {"sha": TREE_B}}},
        f"repos/owner/repo/commits/{HEAD}": {"sha": HEAD, "commit": {"tree": {"sha": TREE_A}}},
    }
    monkeypatch.setattr(gate, "api_pages", responses.__getitem__)
    monkeypatch.setattr(gate, "api_json", commits.__getitem__)

    assert gate.main(["owner/repo", MERGE]) == 1
    err = capsys.readouterr().err
    assert TREE_B in err and TREE_A in err


def test_release_gate_accepts_merged_commit_direct_run_when_tree_diverged(monkeypatch, capsys) -> None:
    pr = _mock_release_pr()
    direct_run = {
        "id": 300,
        "run_number": 15,
        "run_attempt": 1,
        "head_sha": MERGE,
        "head_branch": "main",
        "event": "workflow_dispatch",
        "status": "completed",
        "conclusion": "success",
        "created_at": "2026-10-01T02:00:00Z",
        "html_url": RUN_NEW_URL,
    }
    responses = {
        f"repos/owner/repo/commits/{MERGE}/pulls": [[pr]],
        f"repos/owner/repo/actions/workflows/installed-tests.yml/runs?head_sha={MERGE}": [{"workflow_runs": [direct_run]}],
        "repos/owner/repo/actions/runs/300/attempts/1/jobs": [
            {"jobs": [{"name": "installed", "status": "completed", "conclusion": "success"}]}
        ],
        "repos/owner/repo/actions/runs/300/artifacts": [
            {"artifacts": [{"id": 77, "name": gate.ARTIFACT_NAME, "expired": False, "updated_at": "2026-10-01T02:10:00Z"}]}
        ],
    }
    commits = {
        f"repos/owner/repo/commits/{MERGE}": {"sha": MERGE, "commit": {"tree": {"sha": TREE_B}}},
        f"repos/owner/repo/commits/{HEAD}": {"sha": HEAD, "commit": {"tree": {"sha": TREE_A}}},
    }
    artifact = _build_artifact_zip(
        _build_junit(),
        manifest={"head_sha": MERGE, "tree_sha": TREE_B, "browser_tests_verified": True},
    )
    monkeypatch.setattr(gate, "api_pages", responses.__getitem__)
    monkeypatch.setattr(gate, "api_json", commits.__getitem__)
    monkeypatch.setattr(gate, "api_bytes", lambda _ep: artifact)

    assert gate.main(["owner/repo", MERGE, "--expected-tree", TREE_B]) == 0
    assert "verified" in capsys.readouterr().out


def test_release_gate_rejects_skipped_browser_test_inside_artifact(monkeypatch, capsys) -> None:
    pr = _mock_release_pr()
    green_run = {
        "id": 201,
        "run_number": 12,
        "run_attempt": 1,
        "head_sha": HEAD,
        "head_branch": pr["head"]["ref"],
        "event": "pull_request",
        "status": "completed",
        "conclusion": "success",
        "created_at": "2026-10-01T01:00:00Z",
        "html_url": RUN_NEW_URL,
    }
    responses = {
        f"repos/owner/repo/commits/{MERGE}/pulls": [[pr]],
        f"repos/owner/repo/actions/workflows/installed-tests.yml/runs?head_sha={HEAD}": [{"workflow_runs": [green_run]}],
        "repos/owner/repo/actions/runs/201/attempts/1/jobs": [
            {"jobs": [{"name": "installed", "status": "completed", "conclusion": "success"}]}
        ],
        "repos/owner/repo/actions/runs/201/artifacts": [
            {"artifacts": [{"id": 88, "name": gate.ARTIFACT_NAME, "expired": False, "updated_at": "2026-10-01T01:10:00Z"}]}
        ],
    }
    commits = {
        f"repos/owner/repo/commits/{MERGE}": {"sha": MERGE, "commit": {"tree": {"sha": TREE_A}}},
        f"repos/owner/repo/commits/{HEAD}": {"sha": HEAD, "commit": {"tree": {"sha": TREE_A}}},
    }
    artifact = _build_artifact_zip(
        _build_junit(skip_tests={gate.REQUIRED_BROWSER_TESTS[0]}),
        manifest={"head_sha": HEAD, "tree_sha": TREE_A, "browser_tests_verified": True},
    )
    monkeypatch.setattr(gate, "api_pages", responses.__getitem__)
    monkeypatch.setattr(gate, "api_json", commits.__getitem__)
    monkeypatch.setattr(gate, "api_bytes", lambda _ep: artifact)

    assert gate.main(["owner/repo", MERGE]) == 1
    assert "skipped" in capsys.readouterr().err


def test_release_gate_rejects_mismatched_expected_tree_flag(monkeypatch, capsys) -> None:
    pr = _mock_release_pr()
    monkeypatch.setattr(gate, "api_pages", lambda _ep: [[pr]])
    monkeypatch.setattr(
        gate,
        "api_json",
        lambda _ep: {"sha": MERGE, "commit": {"tree": {"sha": TREE_A}}},
    )

    assert gate.main(["owner/repo", MERGE, "--expected-tree", TREE_B]) == 1
    assert "does not match" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# 3 & 4. Cross-client server contract triggers and Desktop CI job
# ---------------------------------------------------------------------------


def _run_changes_filter(tmp_path: Path, changed_relpath: str) -> dict[str, str]:
    def git(*args: str) -> str:
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "-q")
    git("config", "user.name", "CI Test")
    git("config", "user.email", "ci@example.invalid")
    (tmp_path / "base.txt").write_text("base", encoding="utf-8")
    git("add", "--all")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")

    target = tmp_path / changed_relpath
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("changed", encoding="utf-8")
    git("add", "--all")
    git("commit", "-qm", "change")
    head = git("rev-parse", "HEAD")

    wf = yaml.load((WORKFLOWS / "python-tests.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    script = wf["jobs"]["changes"]["steps"][-1]["run"]
    output = tmp_path / "github_output.txt"
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", script],
        cwd=tmp_path,
        env={
            **os.environ,
            "GITHUB_EVENT_NAME": "pull_request",
            "BASE_SHA": base,
            "HEAD_SHA": head,
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_OUTPUT": str(output),
        },
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())


@pytest.mark.parametrize(
    "path,expect_web,expect_desktop",
    [
        ("looper/agents/v1_domains/dashboard.py", "true", "true"),
        ("looper/agents/api_v1.py", "true", "true"),
        ("looper/agents/http_server.py", "true", "true"),
        ("looper/agents/broadcast.py", "true", "true"),
        ("desktop/src/main/sse-client.ts", "false", "true"),
        ("web/src/pages/task-board.tsx", "true", "false"),
        ("looper/agents/serve.py", "false", "false"),
        ("docs/README.md", "false", "false"),
    ],
)
def test_changes_filter_routes_server_contracts_to_web_and_desktop(
    tmp_path: Path, path: str, expect_web: str, expect_desktop: str
) -> None:
    outputs = _run_changes_filter(tmp_path, path)
    assert outputs["web"] == expect_web
    assert outputs["desktop"] == expect_desktop


def test_desktop_job_is_configured_and_gated_by_changes() -> None:
    wf = yaml.load((WORKFLOWS / "python-tests.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    jobs = wf["jobs"]
    assert "desktop" in jobs
    desktop = jobs["desktop"]
    assert desktop["runs-on"] == "ubuntu-latest"
    assert desktop["needs"] == "changes"

    run_script = "\n".join(str(step.get("run") or "") for step in desktop["steps"])
    assert "tsc -p tsconfig.json --noEmit" in run_script
    assert "npm test" in run_script
    assert "npm run build" in run_script

    # Evaluate desktop job condition across representative PR/dispatch events.
    expr = desktop["if"].replace("&&", " and ").replace("||", " or ")
    for event, head, desktop_flag, docs_only, expected in (
        ("pull_request", "codex/backend", "false", "false", False),
        ("pull_request", "codex/desktop", "true", "false", True),
        ("pull_request", "codex/docs", "true", "true", False),
        ("pull_request", "codex/release-2.0", "false", "false", True),
        ("workflow_dispatch", "", "false", "false", True),
    ):
        ctx = {
            "github": SimpleNamespace(event_name=event, head_ref=head),
            "needs": SimpleNamespace(
                changes=SimpleNamespace(outputs=SimpleNamespace(desktop=desktop_flag, docs_only=docs_only))
            ),
            "startsWith": str.startswith,
        }
        assert eval(expr, {"__builtins__": {}}, ctx) is expected


def test_workflow_files_parse_cleanly_and_pass_pool_security_checks() -> None:
    for name in ("installed-tests.yml", "release.yml", "python-tests.yml", "ios-tests.yml"):
        doc = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
        assert isinstance(doc, dict) and doc.get("jobs"), name
    assert check_phy_workflows.violations(WORKFLOWS) == []


# ---------------------------------------------------------------------------
# 5. Wheel smoke dynamic v1 domain completeness checks
# ---------------------------------------------------------------------------


def test_wheel_smoke_accepts_complete_source_domains_and_rejects_missing_domain() -> None:
    smoke = _load_wheel_smoke()
    expected_domains = smoke.expected_source_domains(ROOT)
    assert len(expected_domains) >= len(smoke.CRITICAL_V1_DOMAINS)

    full_names = {f"looper/agents/v1_domains/{mod}.py" for mod in expected_domains}
    smoke.verify_wheel_domain_files(full_names, expected_domains)

    missing_one = set(full_names) - {"looper/agents/v1_domains/dashboard.py"}
    with pytest.raises(AssertionError, match="dashboard"):
        smoke.verify_wheel_domain_files(missing_one, expected_domains)


def test_wheel_smoke_rejects_missing_registered_domain_or_openapi_operation() -> None:
    smoke = _load_wheel_smoke()
    sample_doc = {
        "openapi": "3.1.0",
        "paths": {
            "/system/status": {"post": {"operationId": "system.status"}},
            "/project_admin/list": {"post": {"operationId": "project_admin.list"}},
            "/dashboard/task_board": {"post": {"operationId": "dashboard.task_board"}},
            "/dashboard/task_workspace": {"post": {"operationId": "dashboard.task_workspace"}},
            "/work_items/list": {"post": {"operationId": "work_items.list"}},
            "/live_workers/list": {"post": {"operationId": "live_workers.list"}},
            "/worktree_diff/files": {"post": {"operationId": "worktree_diff.files"}},
            "/execution_hosts/list": {"post": {"operationId": "execution_hosts.list"}},
        },
    }
    expected_ops = smoke.extract_openapi_operations(sample_doc)
    smoke.verify_registered_domains_and_operations(
        smoke.CRITICAL_V1_DOMAINS,
        sample_doc,
        expected_domains=smoke.CRITICAL_V1_DOMAINS,
        expected_operations=expected_ops,
    )

    with pytest.raises(AssertionError, match="worktree_diff"):
        smoke.verify_registered_domains_and_operations(
            [m for m in smoke.CRITICAL_V1_DOMAINS if m != "worktree_diff"],
            sample_doc,
            expected_domains=smoke.CRITICAL_V1_DOMAINS,
            expected_operations=expected_ops,
        )

    incomplete_doc = {
        "openapi": "3.1.0",
        "paths": {k: v for k, v in sample_doc["paths"].items() if k != "/dashboard/task_board"},
    }
    with pytest.raises(AssertionError, match="dashboard.task_board"):
        smoke.verify_registered_domains_and_operations(
            smoke.CRITICAL_V1_DOMAINS,
            incomplete_doc,
            expected_domains=smoke.CRITICAL_V1_DOMAINS,
            expected_operations=expected_ops,
        )

    drifted_ops = {**expected_ops, "system.status": ("GET", "/system/status")}
    with pytest.raises(AssertionError, match="drifted"):
        smoke.verify_registered_domains_and_operations(
            smoke.CRITICAL_V1_DOMAINS,
            sample_doc,
            expected_domains=smoke.CRITICAL_V1_DOMAINS,
            expected_operations=drifted_ops,
        )
