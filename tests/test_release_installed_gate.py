import json
import re
import subprocess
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
    "tag_commit,run_sha,status,conclusion,job_state,expected",
    [
        (HEAD, HEAD, "completed", "success", "success", 0),
        (MERGE, HEAD, "completed", "success", "success", 0),
        (MERGE, OLD, "completed", "success", "success", 1),
        (MERGE, HEAD, "completed", "failure", "success", 1),
        (MERGE, HEAD, "completed", "cancelled", "cancelled", 1),
        (MERGE, None, None, None, None, 1),
        (MERGE, HEAD, "in_progress", None, "success", 1),
        (MERGE, HEAD, "completed", "skipped", "success", 1),
        (MERGE, HEAD, "completed", "success", "skipped", 1),
        (MERGE, HEAD, "completed", "success", "cancelled", 1),
        (MERGE, HEAD, "completed", "success", "neutral", 1),
        (MERGE, HEAD, "completed", "success", None, 1),
        (MERGE, HEAD, "completed", "success", "unrelated", 1),
        (MERGE, HEAD, "completed", "success", "in_progress", 1),
        (MERGE, HEAD, "completed", "success", "unavailable", 1),
        (MERGE, HEAD, "in_progress", "success", "success", 1),
    ],
    ids=[
        "tag-at-head", "tag-at-merge", "stale", "failure", "cancelled",
        "missing", "running", "skipped", "skipped-job", "cancelled-job",
        "neutral-job", "no-jobs", "unrelated-job", "running-job", "jobs-unavailable",
        "no-current-completion",
    ],
)
def test_release_requires_success_at_pr_head(
    monkeypatch, capsys, tag_commit, run_sha, status, conclusion, job_state, expected
):
    pr = {
        "number": 17,
        "merged_at": "2026-01-01T00:00:00Z",
        "merge_commit_sha": MERGE,
        "base": {"ref": "main"},
        "head": {"ref": "Codex/Release-1.2.3", "sha": HEAD},
    }
    runs = [] if run_sha is None else [
        {
            "head_sha": run_sha,
            "status": status,
            "conclusion": conclusion,
            "id": 42,
            "run_attempt": 2,
            "html_url": RUN_URL,
            "event": "pull_request",
            "head_branch": pr["head"]["ref"],
        }
    ]
    responses = {
        f"repos/owner/repo/commits/{tag_commit}/pulls": [[pr]],
        f"repos/owner/repo/actions/workflows/installed-tests.yml/runs?head_sha={HEAD}": [
            {"workflow_runs": runs}
        ],
        "repos/owner/repo/actions/runs/42/attempts/2/jobs": [
            {"jobs": [] if job_state is None else [{
                "name": "unrelated" if job_state == "unrelated" else "installed",
                "status": "in_progress" if job_state == "in_progress" else "completed",
                "conclusion": "success" if job_state in ("unrelated", "in_progress") else job_state,
            }]}
        ],
    }

    def api_pages(endpoint):
        if job_state == "unavailable" and endpoint.endswith("/jobs"):
            raise subprocess.CalledProcessError(1, "gh")
        return responses[endpoint]

    monkeypatch.setattr(gate, "api_pages", api_pages)

    assert gate.main(["owner/repo", tag_commit]) == expected
    out = capsys.readouterr()
    message = out.err if expected else out.out
    assert f"PR #17 head {HEAD}" in message
    if run_sha == HEAD:
        assert RUN_URL in message
        assert status in message
        if conclusion:
            assert conclusion in message
        if expected and status == "completed":
            if job_state in (None, "unrelated"):
                job_detail = "installed job missing"
            elif job_state == "unavailable":
                job_detail = "could not read installed jobs"
            elif job_state == "in_progress":
                job_detail = "installed job in_progress/success"
            else:
                job_detail = f"installed job completed/{job_state}"
            assert job_detail in message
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
    assert checkout["with"]["ref"] == "${{ github.event.pull_request.head.sha || '' }}"

    release = yaml.load((workflows / "release.yml").read_text(), Loader=yaml.BaseLoader)
    assert release["permissions"]["actions"] == release["permissions"]["pull-requests"] == "read"
    steps = release["jobs"]["release"]["steps"]
    tag_check = next(index for index, step in enumerate(steps) if step.get("name") == "Check the tag")
    gate_step = steps[tag_check + 1]
    assert "if" not in gate_step and "continue-on-error" not in gate_step
    assert gate_step["run"] == (
        'python scripts/release/check_installed_tests.py '
        '"$GITHUB_REPOSITORY" "$(git rev-parse HEAD)" "$TAG"'
    )


def _install_success(monkeypatch, tag_commit, pr):
    runs = [{
        "head_sha": HEAD,
        "status": "completed",
        "conclusion": "success",
        "id": 42,
        "run_attempt": 2,
        "html_url": RUN_URL,
        "event": "pull_request",
        "head_branch": pr["head"]["ref"],
    }]
    responses = {
        f"repos/owner/repo/commits/{tag_commit}/pulls": [[pr]],
        f"repos/owner/repo/actions/workflows/installed-tests.yml/runs?head_sha={HEAD}": [
            {"workflow_runs": runs}
        ],
        "repos/owner/repo/actions/runs/42/attempts/2/jobs": [
            {"jobs": [{"name": "installed", "status": "completed", "conclusion": "success"}]}
        ],
    }
    monkeypatch.setattr(gate, "api_pages", responses.__getitem__)


def _merged_release_pr(base):
    return {
        "number": 17,
        "merged_at": "2026-01-01T00:00:00Z",
        "merge_commit_sha": MERGE,
        "base": {"ref": base},
        "head": {"ref": "codex/release-1.2.3", "sha": HEAD},
    }


def test_release_branch_base_is_accepted_when_the_branch_exists(monkeypatch, capsys):
    _install_success(monkeypatch, HEAD, _merged_release_pr("release/v1.2.3"))
    monkeypatch.setattr(gate, "release_branch_exists", lambda tag: tag == "v1.2.3")
    assert gate.main(["owner/repo", HEAD, "v1.2.3"]) == 0
    assert f"PR #17 head {HEAD}" in capsys.readouterr().out


def test_main_base_stays_accepted_when_the_release_branch_exists(monkeypatch, capsys):
    _install_success(monkeypatch, HEAD, _merged_release_pr("main"))
    monkeypatch.setattr(gate, "release_branch_exists", lambda tag: True)
    assert gate.main(["owner/repo", HEAD, "v1.2.3"]) == 0
    assert f"PR #17 head {HEAD}" in capsys.readouterr().out


def test_release_branch_base_is_refused_when_the_branch_is_absent(monkeypatch, capsys):
    monkeypatch.setattr(
        gate, "api_pages", lambda endpoint: [[_merged_release_pr("release/v1.2.3")]]
    )
    monkeypatch.setattr(gate, "release_branch_exists", lambda tag: False)
    assert gate.main(["owner/repo", HEAD, "v1.2.3"]) == 1
    assert "one merged release PR" in capsys.readouterr().err


@pytest.mark.parametrize("branch", ["codex/release-1.2.3", "Codex/Release-1.2.3", "codex/feature"])
def test_release_branch_matches_installed_workflow(branch):
    path = ROOT / ".github/workflows/installed-tests.yml"
    workflow = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
    condition = workflow["jobs"]["installed"]["if"]
    match = re.search(r"startsWith\(github\.head_ref, '([^']+)'\)", condition)
    assert match is not None
    # GitHub Actions evaluates startsWith without regard to case.
    assert gate.is_release_branch(branch) == branch.lower().startswith(match[1].lower())


_GATE_NAME = "Require installed runtime tests at the release PR head"
_GATE_RUN = (
    'python scripts/release/check_installed_tests.py '
    '"$GITHUB_REPOSITORY" "$(git rev-parse HEAD)" "$TAG"'
)
_STATUS_CALLS = ("always()", "failure()", "cancelled()")
_SUCCESS_NEED = re.compile(r"^needs\.([A-Za-z0-9_-]+)\.result == 'success'$")


def _release_workflow():
    return yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))


def _job_needs(job):
    raw = job.get("needs")
    if raw is None:
        return []
    if isinstance(raw, str):
        return [raw]
    return list(raw)


def _split_top(expr, operator):
    parts = []
    depth = 0
    start = 0
    index = 0
    while index < len(expr):
        char = expr[index]
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif depth == 0 and expr.startswith(operator, index):
            parts.append(expr[start:index].strip())
            index += len(operator)
            start = index
            continue
        index += 1
    parts.append(expr[start:].strip())
    return [part for part in parts if part]


def _strip_parens(expr):
    text = expr.strip()
    while text.startswith("(") and text.endswith(")"):
        depth = 0
        wraps = True
        for index, char in enumerate(text):
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
            if depth == 0 and index != len(text) - 1:
                wraps = False
                break
        if not wraps or depth != 0:
            break
        text = text[1:-1].strip()
    return text


def _has_gate(job):
    for step in job.get("steps") or []:
        if (
            step.get("name") == _GATE_NAME
            and step.get("run") == _GATE_RUN
            and "if" not in step
            and "continue-on-error" not in step
        ):
            return True
    return False


def _publishes_or_pushes(job):
    rendered = json.dumps(job)
    publishes = "gh release" in rendered and "--draft=false" in rendered
    pushes = "push=true" in rendered or "publish-index" in rendered or "imagetools create" in rendered
    return publishes or pushes


def _implies_gate(doc, expr, seen):
    text = _strip_parens(expr)
    and_parts = _split_top(text, "&&")
    if len(and_parts) > 1:
        return any(_implies_gate(doc, part, seen) for part in and_parts)
    or_parts = _split_top(text, "||")
    if len(or_parts) > 1:
        return all(_implies_gate(doc, part, seen) for part in or_parts)
    match = _SUCCESS_NEED.fullmatch(text)
    if match:
        return _run_requires_gate(doc, match.group(1), seen)
    return False


def _run_requires_gate(doc, name, seen):
    if name in seen:
        return False
    job = doc["jobs"][name]
    if _has_gate(job):
        return True
    followed = seen | {name}
    condition = str(job.get("if") or "")
    if not any(token in condition for token in _STATUS_CALLS):
        return any(_run_requires_gate(doc, dep, followed) for dep in _job_needs(job))
    return _implies_gate(doc, condition, followed)


def _assert_gate_follows_the_tag_check(job):
    steps = job["steps"]
    names = [step.get("name") for step in steps]
    tag_at = names.index("Check the tag")
    gate = steps[tag_at + 1]
    assert gate["name"] == _GATE_NAME
    assert gate["run"] == _GATE_RUN
    assert "if" not in gate and "continue-on-error" not in gate
    body_at = names.index("Check the release body")
    assert tag_at + 1 < body_at
    for step in steps[: tag_at + 1]:
        rendered = json.dumps(step)
        assert "push=true" not in rendered
        assert "publish-index" not in rendered
        assert "imagetools create" not in rendered
        assert "uv build" not in rendered
        assert "gh release" not in rendered
        assert "build-push-action" not in rendered
        assert "stage-dashboard" not in rendered


def test_every_publishing_job_requires_the_installed_runtime_gate():
    doc = _release_workflow()
    publishers = [name for name, job in doc["jobs"].items() if _publishes_or_pushes(job)]
    assert set(publishers) == {"release", "image", "publish", "promote"}
    for name in publishers:
        assert _run_requires_gate(doc, name, frozenset()), name
    gate_jobs = [name for name, job in doc["jobs"].items() if _has_gate(job)]
    assert "prepare" in gate_jobs
    for name in gate_jobs:
        _assert_gate_follows_the_tag_check(doc["jobs"][name])


def test_installed_runtime_gate_jobs_grant_actions_and_pull_request_read():
    doc = _release_workflow()
    gate_jobs = [name for name, job in doc["jobs"].items() if _has_gate(job)]
    assert gate_jobs
    for name in gate_jobs:
        permissions = doc["jobs"][name]["permissions"]
        assert permissions.get("actions") == "read", name
        assert permissions.get("pull-requests") == "read", name


def test_image_release_manual_lists_the_installed_runtime_gate():
    text = (ROOT / "docs/releases/README.md").read_text(encoding="utf-8")
    image = text.split("## Image release, from v2.15.66", 1)[1].split("\n## ", 1)[0]
    assert "Installed runtime tests" in image
    assert "successful `installed` job" in image
    assert "before it builds a" in image


@pytest.mark.parametrize(
    ("workflow_name", "job_name", "test_step"),
    [
        ("installed-tests.yml", "installed", "Run installed tests against local stand-ins"),
        ("confinement-linux.yml", "bubblewrap", "Run the confinement tests"),
    ],
)
def test_bubblewrap_host_preparation_precedes_tests(workflow_name, job_name, test_step):
    path = ROOT / ".github/workflows" / workflow_name
    workflow = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
    steps = workflow["jobs"][job_name]["steps"]
    test_index = next(index for index, step in enumerate(steps) if step.get("name") == test_step)
    assert any(
        step.get("uses") == "./.github/actions/prepare-bubblewrap"
        and "if" not in step
        and "continue-on-error" not in step
        for step in steps[:test_index]
    )
