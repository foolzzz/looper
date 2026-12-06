from pathlib import Path

import pytest
import yaml

from scripts.release import check_installed_tests as gate

ROOT = Path(__file__).resolve().parents[1]
HEAD = "a" * 40
MERGE = "b" * 40
OLD = "c" * 40
RUN_URL = "https://github.com/owner/repo/actions/runs/42"


@pytest.mark.parametrize(
    "tag_commit,run_sha,status,conclusion,expected",
    [
        (HEAD, HEAD, "completed", "success", 0),
        (MERGE, HEAD, "completed", "success", 0),
        (MERGE, OLD, "completed", "success", 1),
        (MERGE, HEAD, "completed", "failure", 1),
        (MERGE, HEAD, "completed", "cancelled", 1),
        (MERGE, None, None, None, 1),
        (MERGE, HEAD, "in_progress", None, 1),
        (MERGE, HEAD, "completed", "skipped", 1),
        (MERGE, HEAD, "completed", "skipped-job", 1),
        (MERGE, HEAD, "in_progress", "success", 1),
    ],
    ids=[
        "tag-at-head", "tag-at-merge", "stale", "failure", "cancelled",
        "missing", "running", "skipped", "skipped-job", "no-current-completion",
    ],
)
def test_release_requires_success_at_pr_head(
    monkeypatch, capsys, tag_commit, run_sha, status, conclusion, expected
):
    pr = {
        "number": 17,
        "merged_at": "2026-01-01T00:00:00Z",
        "merge_commit_sha": MERGE,
        "base": {"ref": "main"},
        "head": {"ref": "codex/release-1.2.3", "sha": HEAD},
    }
    runs = [] if run_sha is None else [
        {
            "head_sha": run_sha,
            "status": status,
            "conclusion": "success" if conclusion == "skipped-job" else conclusion,
            "html_url": RUN_URL,
            "event": "pull_request",
            "head_branch": "feature" if conclusion == "skipped-job" else pr["head"]["ref"],
        }
    ]
    responses = {
        f"repos/owner/repo/commits/{tag_commit}/pulls": [[pr]],
        f"repos/owner/repo/actions/workflows/installed-tests.yml/runs?head_sha={HEAD}": [
            {"workflow_runs": runs}
        ],
    }
    monkeypatch.setattr(gate, "api_pages", responses.__getitem__)

    assert gate.main(["owner/repo", tag_commit]) == expected
    out = capsys.readouterr()
    message = out.err if expected else out.out
    assert f"PR #17 head {HEAD}" in message
    if run_sha == HEAD and conclusion != "skipped-job":
        assert RUN_URL in message
        assert status in message
        if conclusion:
            assert conclusion in message
    else:
        assert "no run" in message


@pytest.mark.parametrize("mismatch", ["unmerged", "base", "branch", "commit", "ambiguous"])
def test_release_refuses_unresolved_pr(monkeypatch, capsys, mismatch):
    pr = {
        "number": 17,
        "merged_at": None if mismatch == "unmerged" else "2026-01-01T00:00:00Z",
        "merge_commit_sha": OLD if mismatch == "commit" else MERGE,
        "base": {"ref": "next" if mismatch == "base" else "main"},
        "head": {"ref": "feature" if mismatch == "branch" else "codex/release-1.2.3", "sha": HEAD},
    }
    responses = {f"repos/owner/repo/commits/{MERGE}/pulls": [[pr, pr] if mismatch == "ambiguous" else [pr]]}
    monkeypatch.setattr(gate, "api_pages", responses.__getitem__)

    assert gate.main(["owner/repo", MERGE]) == 1
    assert "one merged release PR" in capsys.readouterr().err


def test_release_workflows_test_the_head_before_publication():
    workflows = ROOT / ".github/workflows"
    installed = yaml.load((workflows / "installed-tests.yml").read_text(), Loader=yaml.BaseLoader)
    assert set(installed["on"]) == {"pull_request", "schedule", "workflow_dispatch"}
    job = installed["jobs"]["installed"]
    python_tests = yaml.load((workflows / "python-tests.yml").read_text(), Loader=yaml.BaseLoader)
    assert job["if"] == "github.event_name == 'schedule' || " + python_tests["jobs"]["provenance"]["if"]
    checkout = next(step for step in job["steps"] if step.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"]["ref"] == "${{ github.event.pull_request.head.sha || github.sha }}"

    release = yaml.load((workflows / "release.yml").read_text(), Loader=yaml.BaseLoader)
    assert release["permissions"]["actions"] == release["permissions"]["pull-requests"] == "read"
    steps = release["jobs"]["release"]["steps"]
    tag_check = next(index for index, step in enumerate(steps) if step.get("name") == "Check the tag")
    gate_step = steps[tag_check + 1]
    assert "if" not in gate_step and "continue-on-error" not in gate_step
    assert gate_step["run"] == 'python scripts/release/check_installed_tests.py "$GITHUB_REPOSITORY" "$(git rev-parse HEAD)"'
