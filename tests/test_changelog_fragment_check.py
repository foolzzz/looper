"""Pull-request changelog fragment check: changed paths in, verdict out."""

from __future__ import annotations

import importlib.util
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


def test_the_workflow_runs_the_checker_on_a_hosted_runner() -> None:
    doc = yaml.safe_load((ROOT / ".github/workflows/python-tests.yml").read_text())
    job = doc["jobs"]["changelog-fragment"]
    assert str(job["runs-on"]).startswith("ubuntu-")  # never the self-hosted pool
    step = next(item for item in job["steps"] if item.get("name") == "Check the changelog fragment")
    assert step["run"] == "python3 scripts/ci/check_changelog_fragment.py"
    assert step["env"]["BASE_SHA"] == "${{ github.event.pull_request.base.sha }}"
    assert step["env"]["HEAD_SHA"] == "${{ github.event.pull_request.head.sha }}"
    assert "PR_LABELS" in step["env"]
