"""Tests for the path-scoped 2-tier Hybrid iOS CI workflow (.github/workflows/ios-tests.yml)."""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import re
import subprocess
import sys
import textwrap
import types
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = ROOT / ".github" / "workflows" / "ios-tests.yml"
NOW = dt.datetime(2026, 12, 15, 12, 0, tzinfo=dt.timezone.utc)


def _load_checker():
    spec = importlib.util.spec_from_file_location(
        "check_phy_workflows",
        ROOT / "scripts" / "ci" / "check_phy_workflows.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _workflow() -> dict:
    return yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))


def _extract_route_script() -> str:
    route_job = _workflow()["jobs"]["route"]
    step = next(s for s in route_job["steps"] if s.get("id") == "route")
    run = step["run"]
    match = re.search(r"python3 - <<'PY'\n(?P<body>.*?)\nPY\s*$", run, re.DOTALL)
    assert match is not None, "route step must embed its inline Python script in a python3 - <<'PY' heredoc"
    return textwrap.dedent(match.group("body"))


def _load_route_module() -> types.ModuleType:
    module = types.ModuleType("ios_ci_route_inline")
    exec(compile(_extract_route_script(), str(WORKFLOW_PATH), "exec"), module.__dict__)
    return module


def _iso(minutes_ago: float) -> str:
    return (NOW - dt.timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeGitHubAPI:
    def __init__(self, runs: dict[int, list[dict]]) -> None:
        self.runs = runs
        self.calls: list[str] = []

    def __call__(self, path: str) -> dict:
        self.calls.append(path)
        if "/jobs?" in path:
            run_id = int(path.split("/runs/")[1].split("/")[0])
            return {"jobs": self.runs.get(run_id, [])}
        if "/actions/runs?" in path:
            return {"workflow_runs": [{"id": run_id} for run_id in self.runs]}
        raise AssertionError(f"Unexpected API path: {path}")


checker = _load_checker()
ios_route = _load_route_module()


# --- Workflow structure and security invariants ---------------------------------------------------------------------


def test_check_phy_workflows_passes_with_zero_violations() -> None:
    assert checker.violations(ROOT / ".github" / "workflows") == []


def test_ios_workflow_triggers_are_path_scoped_and_safe() -> None:
    doc = _workflow()
    on_block = doc.get("on", doc.get(True))
    assert set(on_block.keys()) == {"pull_request", "workflow_dispatch"}
    assert "pull_request_target" not in on_block
    assert "workflow_run" not in on_block
    assert on_block["pull_request"]["paths"] == [
        "mobile/ios/**",
        ".github/workflows/ios-tests.yml",
        "looper/agents/v1_domains/**",
        "looper/agents/api_v1.py",
        "looper/agents/http_server.py",
        "looper/agents/broadcast.py",
    ]
    runner_input = on_block["workflow_dispatch"]["inputs"]["runner"]
    assert runner_input["options"] == ["auto", "hosted", "mac-looper"]
    assert runner_input["default"] == "auto"
    assert doc["permissions"] == {"contents": "read"}
    assert "env" not in doc and "defaults" not in doc
    assert doc["concurrency"] == {
        "group": "ios-tests-${{ github.event.pull_request.number || github.ref }}-${{ inputs.runner }}",
        "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
    }


def test_route_and_pool_jobs_enforce_security_and_fallback_contracts() -> None:
    doc = _workflow()
    jobs = doc["jobs"]
    assert set(jobs.keys()) == {"route", "looperkit-tests", "ios-app-verify"}

    route_job = jobs["route"]
    assert route_job["runs-on"] == "ubuntu-24.04"
    assert route_job["permissions"] == {"contents": "read", "actions": "read"}
    assert not re.search(r"\bsecrets\b", json.dumps(route_job), re.IGNORECASE)
    route_step = next(s for s in route_job["steps"] if s.get("id") == "route")
    assert route_step["env"]["GITHUB_TOKEN"] == "${{ github.token }}"
    assert route_step["env"]["MAC_RUNNER_ONLINE"] == "${{ vars.MAC_RUNNER_ONLINE }}"
    assert route_step["env"]["MAC_RUNNER_CAP"] == "${{ vars.MAC_RUNNER_CAP }}"
    assert route_step["env"]["MAC_HOSTED_FALLBACK"] == "${{ vars.MAC_HOSTED_FALLBACK }}"
    assert "${{" not in route_step["run"] and "vars." not in route_step["run"]

    for name, fallback in (("looperkit-tests", "macos-15-intel"), ("ios-app-verify", "macos-15")):
        job = jobs[name]
        assert job["needs"] == "route"
        assert job.get("permissions", doc.get("permissions")) == {"contents": "read"}
        assert not re.search(r"\bsecrets\b|github\.token", json.dumps(job), re.IGNORECASE)
        assert fallback in job["runs-on"]

    kit_script = next(s for s in jobs["looperkit-tests"]["steps"] if "run" in s)["run"]
    assert "swift build" in kit_script
    assert "xcodebuild -version" in kit_script
    assert "--disable-xctest --enable-swift-testing" in kit_script

    app_job = jobs["ios-app-verify"]
    assert "needs.route.outputs.app_changed == 'true'" in app_job["if"]
    assert "github.event_name == 'workflow_dispatch'" in app_job["if"]
    app_scripts = "\n".join(s.get("run", "") for s in app_job["steps"])
    assert "xcodegen" in app_scripts
    assert "bash mobile/ios/scripts/ship-testflight.sh --verify-only" in app_scripts


# --- Routing decision logic -----------------------------------------------------------------------------------------


def _decide(**overrides) -> tuple[str, str, str]:
    params = {
        "event_name": "pull_request",
        "head_repo": "foolzzz/looper",
        "base_repo": "foolzzz/looper",
        "requested_runner": "auto",
        "actor": "foolzzz",
        "mac_runner_online": "1",
        "mac_runner_cap": "1",
        "mac_hosted_fallback": "",
        "fetch": FakeGitHubAPI({}),
        "now": NOW,
        "own_run_id": "999",
    }
    params.update(overrides)
    return ios_route.decide_runners(**params)


def test_fork_pr_and_bot_actor_route_to_hosted_without_api_calls() -> None:
    def boom(path: str) -> dict:
        raise AssertionError(f"must not call GitHub API: {path}")

    kit, app, reason = _decide(head_repo="external/looper", fetch=boom)
    assert (kit, app) == ("macos-15-intel", "macos-15")
    assert "fork" in reason

    kit, app, reason = _decide(actor="dependabot[bot]", fetch=boom)
    assert (kit, app) == ("macos-15-intel", "macos-15")
    assert "bot" in reason


@pytest.mark.parametrize("online,cap", [("", "1"), ("0", "1"), ("false", "1"), ("1", "0"), ("1", "-1"), ("1", "abc")])
def test_offline_or_non_positive_cap_routes_to_hosted_without_api_calls(online: str, cap: str) -> None:
    def boom(path: str) -> dict:
        raise AssertionError(f"must not call GitHub API: {path}")

    kit, app, _ = _decide(mac_runner_online=online, mac_runner_cap=cap, fetch=boom)
    assert (kit, app) == ("macos-15-intel", "macos-15")


def test_online_and_idle_routes_to_mac_looper() -> None:
    # Unrelated runners (Linux / hosted macOS / phy-looper) do not block mac-looper.
    api = FakeGitHubAPI({
        101: [
            {
                "status": "in_progress",
                "labels": ["ubuntu-24.04"],
                "created_at": _iso(10),
                "started_at": _iso(9),
            },
            {
                "status": "queued",
                "labels": ["phy-looper"],
                "created_at": _iso(10),
                "started_at": _iso(10),
            },
        ],
        999: [  # own run is ignored
            {
                "status": "queued",
                "labels": ["mac-looper"],
                "created_at": _iso(10),
                "started_at": _iso(10),
            },
        ],
    })
    kit, app, reason = _decide(mac_runner_online="1", mac_runner_cap="1", fetch=api)
    assert (kit, app) == ("mac-looper", "mac-looper")
    assert "online and idle" in reason


def test_dispatch_runner_overrides_and_fallback_validation() -> None:
    def boom(path: str) -> dict:
        raise AssertionError(f"must not call GitHub API: {path}")

    kit, app, reason = _decide(
        event_name="workflow_dispatch",
        requested_runner="hosted",
        mac_hosted_fallback="macos-14",
        fetch=boom,
    )
    assert (kit, app) == ("macos-14", "macos-14")
    assert "hosted" in reason

    # Invalid MAC_HOSTED_FALLBACK is rejected in favor of defaults.
    kit, app, _ = _decide(
        event_name="workflow_dispatch",
        requested_runner="hosted",
        mac_hosted_fallback="ubuntu-24.04",
        fetch=boom,
    )
    assert (kit, app) == ("macos-15-intel", "macos-15")

    kit, app, reason = _decide(
        event_name="workflow_dispatch",
        requested_runner="mac-looper",
        mac_runner_online="1",
        mac_runner_cap="1",
        fetch=boom,
    )
    assert (kit, app) == ("mac-looper", "mac-looper")
    assert "dispatch runner=mac-looper" in reason

    # Offline kill-switch still overrides explicit mac-looper dispatch.
    kit, app, _ = _decide(
        event_name="workflow_dispatch",
        requested_runner="mac-looper",
        mac_runner_online="0",
        mac_runner_cap="1",
        fetch=boom,
    )
    assert (kit, app) == ("macos-15-intel", "macos-15")


def test_busy_unhealthy_or_api_error_falls_back_to_hosted() -> None:
    busy_api = FakeGitHubAPI({
        10: [
            {
                "status": "in_progress",
                "labels": ["mac-looper"],
                "created_at": _iso(1.0),
                "started_at": _iso(0.9),
            },
        ],
    })
    kit, app, reason = _decide(mac_runner_cap="1", fetch=busy_api)
    assert (kit, app) == ("macos-15-intel", "macos-15")
    assert "busy" in reason

    # Same 1 in-flight job fits when cap=2.
    kit, app, _ = _decide(mac_runner_cap="2", fetch=busy_api)
    assert (kit, app) == ("mac-looper", "mac-looper")

    # Queued job waiting >2 minutes (with GitHub's started_at == created_at quirk) marks runner unhealthy.
    unhealthy_api = FakeGitHubAPI({
        11: [
            {
                "status": "queued",
                "labels": ["mac-looper"],
                "created_at": _iso(3.0),
                "started_at": _iso(3.0),
            },
        ],
    })
    kit, app, reason = _decide(mac_runner_cap="2", fetch=unhealthy_api)
    assert (kit, app) == ("macos-15-intel", "macos-15")
    assert "unhealthy" in reason

    # API exception or missing fetcher falls back cleanly to hosted.
    def failing(path: str) -> dict:
        raise OSError("network timeout")

    kit, app, reason = _decide(fetch=failing)
    assert (kit, app) == ("macos-15-intel", "macos-15")
    assert "API error" in reason

    kit, app, _ = _decide(fetch=None)
    assert (kit, app) == ("macos-15-intel", "macos-15")


# --- App scope detection --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "paths,expected",
    [
        (["mobile/ios/LooperKit/Sources/LooperStore.swift"], False),
        (["mobile/ios/LooperKit/Tests/LooperAPIClientTests.swift", "mobile/ios/README.md"], False),
        (["looper/agents/v1_domains/dashboard.py", "looper/agents/api_v1.py"], False),
        (["mobile/ios/LooperApp/LooperApp.swift"], True),
        (["mobile/ios/LooperShareExtension/ShareViewController.swift"], True),
        (["mobile/ios/LooperWidgetsExtension/LooperWidgets.swift"], True),
        (["mobile/ios/project.yml"], True),
        (["mobile/ios/scripts/ship-testflight.sh"], True),
        ([".github/workflows/ios-tests.yml"], True),
        (["mobile/ios/LooperKit/Sources/Models.swift", "mobile/ios/LooperApp/Views/MainView.swift"], True),
    ],
)
def test_detect_app_changed_for_pull_requests(paths: list[str], expected: bool) -> None:
    assert ios_route.detect_app_changed("pull_request", paths) is expected


def test_detect_app_changed_is_always_true_for_workflow_dispatch() -> None:
    assert ios_route.detect_app_changed("workflow_dispatch", []) is True
    assert ios_route.detect_app_changed("workflow_dispatch", ["mobile/ios/LooperKit/Sources/Models.swift"]) is True


def test_inline_route_script_executes_and_writes_github_output(tmp_path: Path) -> None:
    script = _extract_route_script()
    changed_file = tmp_path / "changed.txt"
    changed_file.write_text("mobile/ios/LooperKit/Sources/LooperStore.swift\n", encoding="utf-8")
    output_file = tmp_path / "github_output.txt"

    env = {
        "PATH": os.environ.get("PATH", ""),
        "EVENT_NAME": "pull_request",
        "HEAD_REPO": "external/looper",
        "BASE_REPO": "foolzzz/looper",
        "REQUESTED_RUNNER": "auto",
        "ACTOR": "contributor",
        "MAC_RUNNER_ONLINE": "1",
        "MAC_RUNNER_CAP": "1",
        "CHANGED_PATHS_FILE": str(changed_file),
        "GITHUB_OUTPUT": str(output_file),
    }
    res = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=15)
    assert res.returncode == 0, res.stderr
    outputs = dict(line.split("=", 1) for line in output_file.read_text(encoding="utf-8").splitlines())
    assert outputs["kit_runner"] == "macos-15-intel"
    assert outputs["app_runner"] == "macos-15"
    assert outputs["app_changed"] == "false"
    assert "fork" in outputs["reason"]
