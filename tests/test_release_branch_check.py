"""Release-branch check: cherry-picks onto the release branch, and metadata-only trees."""

from __future__ import annotations

import subprocess
from enum import Enum
from pathlib import Path

import pytest
import yaml

from scripts.release import release_branch_check as gate

ROOT = Path(__file__).resolve().parents[1]
TAG = "v9.9.9"


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), "-c", "commit.gpgsign=false", *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _init(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True, text=True)
    _git(repo, "config", "user.email", "releaser@example.com")
    _git(repo, "config", "user.name", "Releaser")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "product.py").write_text("print('base')\n", encoding="utf-8")
    (repo / "looper").mkdir()
    (repo / "looper" / "__init__.py").write_text('__version__ = "9.9.8"\n', encoding="utf-8")
    (repo / "pyproject.toml").write_text('[project]\nname = "looper"\nversion = "9.9.8"\n', encoding="utf-8")
    (repo / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [Unreleased]\n\n## [9.9.8] - 2026-12-01\n\n### Fixed\n\n- previous\n",
        encoding="utf-8",
    )
    changes = repo / "changes"
    changes.mkdir()
    (changes / "README.md").write_text("# fragments\n", encoding="utf-8")
    (changes / "ship-note.md").write_text("### Fixed\n\n- ship this\n", encoding="utf-8")
    (repo / "docs" / "releases").mkdir(parents=True)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(repo, "tag", "v9.9.8")
    return repo


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _metadata(repo: Path, version: str = "9.9.9") -> None:
    tag = f"v{version}"
    (repo / "looper" / "__init__.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    (repo / "pyproject.toml").write_text(
        f'[project]\nname = "looper"\nversion = "{version}"\n', encoding="utf-8"
    )
    changelog = (repo / "CHANGELOG.md").read_text(encoding="utf-8")
    changelog = changelog.replace(
        "## [Unreleased]\n",
        f"## [Unreleased]\n\n## [{version}] - 2026-12-07\n\n### Fixed\n\n- shipped\n",
        1,
    )
    (repo / "CHANGELOG.md").write_text(changelog, encoding="utf-8")
    (repo / "docs" / "releases" / f"{tag}.md").write_text(f"# {tag}\n", encoding="utf-8")
    (repo / "docs" / "releases" / f"{tag}.surfaces").write_text("", encoding="utf-8")
    fragment = repo / "changes" / "ship-note.md"
    if fragment.exists():
        fragment.unlink()


def _release_ref(repo: Path, rev: str = "HEAD") -> None:
    _git(repo, "update-ref", f"refs/remotes/origin/release/{TAG}", rev)


def test_commit_without_counterpart_on_main_fails(tmp_path, capsys):
    """A release-branch commit with no main counterpart fails, and the message says so."""
    repo = _init(tmp_path)
    _git(repo, "checkout", "-b", f"release/{TAG}")
    (repo / "product.py").write_text("print('only on the release branch')\n", encoding="utf-8")
    _commit(repo, "fix only on the release branch")
    _git(repo, "tag", TAG)
    _release_ref(repo)
    code = gate.main(["--tag", TAG, "--repository", str(repo)])
    captured = capsys.readouterr()
    assert code != 0
    assert "no counterpart on origin/main" in captured.err
    assert "fix only on the release branch" in captured.err


def test_tag_tree_differs_outside_metadata_fails(tmp_path, capsys):
    """The tag and the release branch may differ only in release metadata files."""
    repo = _init(tmp_path)
    _git(repo, "checkout", "-b", f"release/{TAG}")
    _metadata(repo)
    _commit(repo, "release metadata")
    _git(repo, "tag", TAG)
    (repo / "product.py").write_text("print('after the tag')\n", encoding="utf-8")
    _commit(repo, "product change after the tag")
    _release_ref(repo)
    code = gate.main(["--tag", TAG, "--repository", str(repo)])
    captured = capsys.readouterr()
    assert code != 0
    assert "outside release metadata" in captured.err
    assert "product.py" in captured.err


def test_clean_cherry_pick_and_metadata_pass(tmp_path, capsys):
    repo = _init(tmp_path)
    (repo / "product.py").write_text("print('fixed on main')\n", encoding="utf-8")
    fix = _commit(repo, "fix the product on main")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(repo, "checkout", "-b", f"release/{TAG}", "HEAD~1")
    _git(repo, "cherry-pick", "-x", fix)
    _metadata(repo)
    _commit(repo, "release metadata")
    _git(repo, "tag", TAG)
    _release_ref(repo)
    assert gate.main(["--tag", TAG, "--repository", str(repo)]) == 0
    result = gate.check(repo, TAG)
    classes = {item.commit_class for item in result.verdicts}
    assert gate.CommitClass.CHERRY_PICK in classes
    assert gate.CommitClass.METADATA_ONLY in classes
    assert result.conflict_adjusted == ()
    assert capsys.readouterr().err == ""


def test_metadata_only_tree_difference_passes(tmp_path):
    repo = _init(tmp_path)
    _git(repo, "checkout", "-b", f"release/{TAG}")
    _metadata(repo)
    _commit(repo, "release metadata")
    _git(repo, "tag", TAG, "HEAD~1")
    _release_ref(repo)
    result = gate.check(repo, TAG)
    assert result.failures == ()


def test_conflict_adjusted_is_reported_and_does_not_fail(tmp_path, capsys):
    repo = _init(tmp_path)
    (repo / "product.py").write_text("print('fixed on main')\n", encoding="utf-8")
    fix = _commit(repo, "fix the product on main")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(repo, "checkout", "-b", f"release/{TAG}", "HEAD~1")
    _git(repo, "cherry-pick", "-x", fix)
    (repo / "product.py").write_text("print('fixed on main')\nprint('resolved')\n", encoding="utf-8")
    message = _git(repo, "log", "-1", "--format=%B")
    message = message.rstrip() + f"\n\nConflict-Adjusted-From: {fix}\n"
    _git(repo, "add", "-A")
    _git(repo, "commit", "--amend", "-m", message)
    _git(repo, "tag", TAG)
    _release_ref(repo)
    code = gate.main(["--tag", TAG, "--repository", str(repo)])
    captured = capsys.readouterr()
    assert code == 0
    assert captured.err == ""
    assert "conflict-adjusted" in captured.out
    assert fix in captured.out
    assert "Conflict-Adjusted-From" in captured.out


def test_patch_id_mismatch_without_trailer_fails(tmp_path, capsys):
    repo = _init(tmp_path)
    (repo / "product.py").write_text("print('fixed on main')\n", encoding="utf-8")
    fix = _commit(repo, "fix the product on main")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(repo, "checkout", "-b", f"release/{TAG}", "HEAD~1")
    _git(repo, "cherry-pick", "-x", fix)
    (repo / "product.py").write_text("print('fixed on main')\nprint('resolved')\n", encoding="utf-8")
    message = _git(repo, "log", "-1", "--format=%B")
    _git(repo, "add", "-A")
    _git(repo, "commit", "--amend", "-m", message)
    _git(repo, "tag", TAG)
    _release_ref(repo)
    code = gate.main(["--tag", TAG, "--repository", str(repo)])
    captured = capsys.readouterr()
    assert code != 0
    assert "patch-id differs" in captured.err
    assert "Conflict-Adjusted-From" in captured.err
    assert "not a pass and is not a failure" in captured.err


def test_cherry_pick_source_not_on_main_fails(tmp_path, capsys):
    repo = _init(tmp_path)
    _git(repo, "checkout", "-b", "side")
    (repo / "product.py").write_text("print('side only')\n", encoding="utf-8")
    side = _commit(repo, "fix that never landed on main")
    _git(repo, "checkout", "-b", f"release/{TAG}", "main")
    _git(repo, "cherry-pick", "-x", side)
    _git(repo, "tag", TAG)
    _release_ref(repo)
    code = gate.main(["--tag", TAG, "--repository", str(repo)])
    captured = capsys.readouterr()
    assert code != 0
    assert "not an ancestor of origin/main" in captured.err


def test_merge_commit_is_allowed(tmp_path):
    repo = _init(tmp_path)
    (repo / "product.py").write_text("print('fixed on main')\n", encoding="utf-8")
    _commit(repo, "fix the product on main")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(repo, "checkout", "-b", f"release/{TAG}", "HEAD~1")
    _git(repo, "merge", "--no-ff", "main", "-m", "merge main into the release branch")
    _git(repo, "tag", TAG)
    _release_ref(repo)
    result = gate.check(repo, TAG)
    assert result.failures == ()
    assert {item.commit_class for item in result.verdicts} == {gate.CommitClass.MERGE}


def test_version_file_logic_change_is_not_metadata(tmp_path, capsys):
    repo = _init(tmp_path)
    _git(repo, "checkout", "-b", f"release/{TAG}")
    text = (repo / "pyproject.toml").read_text(encoding="utf-8")
    (repo / "pyproject.toml").write_text(text + 'description = "changed"\n', encoding="utf-8")
    _commit(repo, "change pyproject beyond the version")
    _git(repo, "tag", TAG)
    _release_ref(repo)
    code = gate.main(["--tag", TAG, "--repository", str(repo)])
    assert code != 0
    assert "no counterpart on origin/main" in capsys.readouterr().err


def test_tag_on_main_passes_without_a_release_branch(tmp_path):
    repo = _init(tmp_path)
    _git(repo, "tag", TAG)
    assert gate.check(repo, TAG).failures == ()


def test_tag_off_main_fails_without_a_release_branch(tmp_path, capsys):
    repo = _init(tmp_path)
    _git(repo, "checkout", "-b", "side")
    (repo / "product.py").write_text("print('side')\n", encoding="utf-8")
    _commit(repo, "side commit")
    _git(repo, "tag", TAG)
    code = gate.main(["--tag", TAG, "--repository", str(repo)])
    captured = capsys.readouterr()
    assert code != 0
    assert "not contained in origin/main" in captured.err
    assert f"No origin/release/{TAG} branch exists" in captured.err


def test_commit_classes_are_an_enum_not_free_text():
    assert issubclass(gate.CommitClass, Enum)
    assert issubclass(gate.MetadataKind, Enum)
    assert {item.value for item in gate.CommitClass} >= {
        "merge",
        "metadata_only",
        "cherry_pick",
        "conflict_adjusted",
        "missing_counterpart",
    }
    assert {item.value for item in gate.MetadataKind} == {
        "version_bump",
        "changelog",
        "fragment",
        "release_notes",
        "release_surfaces",
    }


def test_release_workflow_runs_the_check_from_the_workflow_revision():
    text = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    assert 'git merge-base --is-ancestor "$TAG" origin/main' not in text
    document = yaml.load(text, Loader=yaml.BaseLoader)
    assert document["on"]["workflow_dispatch"]["inputs"]["tag"]["required"] == "true"
    assert "expected_commit" in document["on"]["workflow_dispatch"]["inputs"]
    release = next(step for step in document["jobs"]["release"]["steps"] if step.get("name") == "Check the tag")
    prepare = next(step for step in document["jobs"]["prepare"]["steps"] if step.get("name") == "Check the tag")
    for step in (release, prepare):
        assert step["env"]["EXPECTED_COMMIT"] == "${{ inputs.expected_commit }}"
        assert step["run"].index("expected release commit") < step["run"].index("release_branch_check.py")
        assert "--tag" in step["run"] and '"$TAG"' in step["run"]
        assert "::error::$TAG failed the release-branch check" in step["run"]
    assert "github.workflow_sha" in release["run"]
    assert 'scripts/release/release_branch_check.py' in release["run"]
    assert "release-tools/scripts/release/release_branch_check.py" in prepare["run"]
    assert document["jobs"]["release"]["steps"][0]["with"]["ref"] == "${{ env.TAG }}"
    assert document["jobs"]["prepare"]["steps"][0]["with"]["ref"] == "${{ env.TAG }}"


@pytest.mark.parametrize("job", ["release", "prepare"])
def test_installed_gate_receives_the_tag(job):
    document = yaml.load(
        (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"),
        Loader=yaml.BaseLoader,
    )
    step = next(
        item for item in document["jobs"][job]["steps"]
        if item.get("name") == "Require installed runtime tests at the release PR head"
    )
    assert step["run"] == (
        'python scripts/release/check_installed_tests.py '
        '"$GITHUB_REPOSITORY" "$(git rev-parse HEAD)" "$TAG"'
    )
