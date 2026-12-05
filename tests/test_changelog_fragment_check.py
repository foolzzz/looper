"""Pull-request changelog fragment check: changed paths in, verdict out."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def _load():
    spec = importlib.util.spec_from_file_location(
        "check_changelog_fragment", ROOT / "scripts" / "ci" / "check_changelog_fragment.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve the module through sys.modules
    spec.loader.exec_module(module)
    return module


checker = _load()

FRAGMENT = "### Added\n\n- **New thing**: details.\n"
NONE_FRAGMENT = "### Internal\n\nnone\n"


VERDICT_CASES = [
    pytest.param(["docs/releases/README.md"], (), {}, False, True, id="docs-only needs nothing"),
    pytest.param(["changes/README.md"], (), {}, False, True, id="fragment docs need nothing"),
    pytest.param(["looper/agents/x.py"], (), {}, False, False, id="code change without fragment fails"),
    pytest.param(["web/src/View.tsx"], (), {}, False, False, id="web source change without fragment fails"),
    pytest.param(
        ["looper/agents/x.py", "changes/my-change.md"],
        (),
        {"changes/my-change.md": FRAGMENT},
        False,
        True,
        id="code change with a fragment passes",
    ),
    pytest.param(
        ["looper/agents/x.py", "CHANGELOG.md"],
        (),
        {},
        True,
        True,
        id="direct Unreleased edit passes during the transition",
    ),
    pytest.param(
        ["looper/agents/x.py", "CHANGELOG.md"],
        (),
        {},
        False,
        False,
        id="a CHANGELOG edit outside Unreleased does not waive the fragment",
    ),
    pytest.param(
        ["looper/agents/x.py"],
        ("skip-changelog",),
        {},
        False,
        True,
        id="the skip label passes",
    ),
    pytest.param(
        ["looper/agents/x.py", "changes/none-refactor.md"],
        (),
        {"changes/none-refactor.md": NONE_FRAGMENT},
        False,
        True,
        id="a none fragment passes",
    ),
    pytest.param(
        ["looper/agents/x.py", "changes/none-refactor.md"],
        (),
        {"changes/none-refactor.md": "### Added\n\nnone\n"},
        False,
        False,
        id="a none fragment under another heading fails",
    ),
    pytest.param(
        ["looper/agents/x.py", "changes/none-refactor.md"],
        (),
        {"changes/none-refactor.md": "### Internal\n\nsomething\n"},
        False,
        False,
        id="a none fragment with other text fails",
    ),
    pytest.param(
        ["looper/agents/x.py", "changes/bad.md"],
        (),
        {"changes/bad.md": "### Strange\n\n- nope\n"},
        False,
        False,
        id="an unknown heading fails",
    ),
    pytest.param(
        ["looper/agents/x.py", "changes/bad.md"],
        (),
        {"changes/bad.md": "### Added\n"},
        False,
        False,
        id="an empty fragment fails",
    ),
    pytest.param(
        ["looper/agents/x.py", "changes/bad.md"],
        (),
        {"changes/bad.md": "Added\n\n- nope\n"},
        False,
        False,
        id="a fragment without a heading line fails",
    ),
    pytest.param(
        ["looper/agents/x.py", "changes/README.md"],
        (),
        {},
        False,
        False,
        id="the changes README is not a fragment",
    ),
]


@pytest.mark.parametrize("paths,labels,contents,unreleased_edited,ok", VERDICT_CASES)
def test_evaluate_verdicts(
    paths: list[str],
    labels: tuple[str, ...],
    contents: dict[str, str],
    unreleased_edited: bool,
    ok: bool,
) -> None:
    verdict = checker.evaluate(
        paths, labels=labels, fragment_contents=contents, unreleased_edited=unreleased_edited
    )
    assert verdict.ok is ok
    assert verdict.message


def test_the_failure_message_is_the_contributor_instruction() -> None:
    verdict = checker.evaluate(["looper/agents/x.py"])
    assert not verdict.ok
    assert verdict.message == checker.INSTRUCTION
    assert "changes/" in verdict.message and "none-<slug>.md" in verdict.message


def test_the_transition_warning_is_only_emitted_for_an_unreleased_edit() -> None:
    warning = checker.evaluate(
        ["looper/x.py", "CHANGELOG.md"], unreleased_edited=True
    )
    assert warning.ok and warning.warning and "transition" in warning.warning
    plain = checker.evaluate(["looper/x.py", "changes/x.md"], fragment_contents={"changes/x.md": FRAGMENT})
    assert plain.warning is None


def test_unreleased_body_detects_only_edits_inside_the_section() -> None:
    base = "## [Unreleased]\n\n## [2.15.61] - 2026-12-05\n\n### Fixed\n\n- old\n"
    edited = "## [Unreleased]\n\n### Added\n\n- new\n\n## [2.15.61] - 2026-12-05\n\n### Fixed\n\n- old\n"
    assert checker.unreleased_body(base) != checker.unreleased_body(edited)
    later_version = "## [Unreleased]\n\n## [2.15.62] - 2026-12-06\n\n### Fixed\n\n- new\n"
    assert checker.unreleased_body(base) == checker.unreleased_body(later_version)


def test_main_skips_outside_pull_requests(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
    assert checker.main() == 0
    assert "skipping" in capsys.readouterr().out


def test_main_fails_without_sha_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.delenv("BASE_SHA", raising=False)
    monkeypatch.delenv("HEAD_SHA", raising=False)
    assert checker.main() == 1


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True, encoding="utf-8"
    )
    return completed.stdout


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.test")
    _git(repo, "config", "user.name", "Test")
    (repo / "looper").mkdir()
    (repo / "looper" / "a.py").write_text("base\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    return repo


def _run_checker(repo: Path, base: str, head: str, monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.chdir(repo)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("BASE_SHA", base)
    monkeypatch.setenv("HEAD_SHA", head)
    monkeypatch.delenv("PR_LABELS", raising=False)
    return checker.main()


def test_a_branch_with_a_fragment_passes_after_merging_main(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path)
    _git(repo, "checkout", "-b", "feature")
    (repo / "looper" / "feature.py").write_text("feature\n", encoding="utf-8")
    (repo / "changes").mkdir()
    (repo / "changes" / "feature.md").write_text(FRAGMENT, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "feature with fragment")

    _git(repo, "checkout", "main")
    (repo / "looper" / "main_only.py").write_text("main only\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "main moves on")
    main_tip = _git(repo, "rev-parse", "HEAD").strip()

    _git(repo, "checkout", "feature")
    _git(repo, "merge", "main", "-m", "merge main into feature")
    head = _git(repo, "rev-parse", "HEAD").strip()

    # Positive control: the three-dot diff the check uses excludes main's own changes.
    changed = _git(repo, "diff", "--no-renames", "--name-only", f"{main_tip}...{head}").splitlines()
    assert "looper/main_only.py" not in changed
    assert "looper/feature.py" in changed and "changes/feature.md" in changed

    assert _run_checker(repo, main_tip, head, monkeypatch) == 0


def test_a_branch_that_only_merges_main_needs_no_fragment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path)
    _git(repo, "checkout", "-b", "sync")
    (repo / "docs").mkdir()
    (repo / "docs" / "note.md").write_text("docs only\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "docs-only branch commit")

    _git(repo, "checkout", "main")
    (repo / "looper" / "main_only.py").write_text("main only\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "main moves on")
    main_tip = _git(repo, "rev-parse", "HEAD").strip()

    _git(repo, "checkout", "sync")
    _git(repo, "merge", "main", "-m", "merge main into sync")
    head = _git(repo, "rev-parse", "HEAD").strip()

    changed = _git(repo, "diff", "--no-renames", "--name-only", f"{main_tip}...{head}").splitlines()
    assert changed == ["docs/note.md"]  # main's looper/ change is not attributed to the branch

    assert _run_checker(repo, main_tip, head, monkeypatch) == 0


def test_a_real_branch_code_change_without_a_fragment_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "checkout", "-b", "feature")
    (repo / "looper" / "feature.py").write_text("feature\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "feature without fragment")
    head = _git(repo, "rev-parse", "HEAD").strip()

    assert _run_checker(repo, base, head, monkeypatch) == 1


def test_the_workflow_runs_the_checker_on_a_hosted_runner() -> None:
    doc = yaml.safe_load((ROOT / ".github/workflows/python-tests.yml").read_text())
    job = doc["jobs"]["changelog-fragment"]
    assert str(job["runs-on"]).startswith("ubuntu-")  # never the self-hosted pool
    assert "phy" not in str(job["runs-on"])
    step = next(item for item in job["steps"] if item.get("name") == "Check the changelog fragment")
    assert step["run"] == "python3 scripts/ci/check_changelog_fragment.py"
    assert step["env"]["BASE_SHA"] == "${{ github.event.pull_request.base.sha }}"
    assert step["env"]["HEAD_SHA"] == "${{ github.event.pull_request.head.sha }}"
    assert "PR_LABELS" in step["env"]


def test_the_summary_job_waits_for_the_fragment_check_and_requires_success() -> None:
    doc = yaml.safe_load((ROOT / ".github/workflows/python-tests.yml").read_text())
    summary = doc["jobs"]["agent-system-result"]
    assert "changelog-fragment" in summary["needs"]
    step = next(
        item for item in summary["steps"] if item.get("name") == "Require shards and any enabled checks to succeed"
    )
    assert step["env"]["CHANGELOG_RESULT"] == "${{ needs.changelog-fragment.result }}"
    assert 'test "$CHANGELOG_RESULT" = success' in step["run"]
    # The aggregate only waits on the hosted check; the check itself never moves to the pool.
    assert "phy" not in str(doc["jobs"]["changelog-fragment"]["runs-on"])
