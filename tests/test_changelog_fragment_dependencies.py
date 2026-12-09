"""Prevent tests from depending on repository files consumed by a release."""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = ROOT
UNCONSUMED_FILES = {"README.md"}

# Match named fragments in a single path or in common path joins. Scan source
# text so a missing fragment is still flagged after it has been consumed.
# Dynamic paths (concatenation or joining "changes" with a variable) and scripts/
# are outside this regex; the release procedure's manual grep covers those shapes.
FRAGMENT_PATH = re.compile(
    rb"""(?:["'](?:\.?\.?/)*changes/|["']changes["']\s*(?:/|,)\s*["'])"""
    rb"""(?P<name>[^"'*\r\n]+\.md)["']"""
)

# These names are synthetic inputs or paths created in disposable repositories.
FIXTURE_PATHS = {
    "tests/test_changelog_assembly.py": {
        "aaa.md", "bad.md", "docker-release.md", "mix.md",
        "none-a.md", "none-b.md", "none-refactor.md",
    },
    "tests/test_changelog_fragment_check.py": {
        "bad.md", "feature.md", "my-change.md", "none-refactor.md", "x.md",
    },
    "tests/test_changelog_fragment_dependencies.py": {
        "default-on-manager-context.md", "docker-release.md",
    },
    "tests/test_components.py": {"changelog-fragments.md", "none-readme-typo.md"},
}


def _load_assembler():
    spec = importlib.util.spec_from_file_location(
        "assemble_changelog_for_dep_check",
        REPO_ROOT / "scripts" / "release" / "assemble_changelog.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def find_consumed_fragment_dependencies(
    root: Path,
    *,
    fixture_paths: dict[str, set[str]] = FIXTURE_PATHS,
) -> list[str]:
    violations = []
    for source in sorted((root / "tests").rglob("*")):
        if not source.is_file() or "__pycache__" in source.parts:
            continue
        contents = source.read_bytes()
        if b"changes" not in contents:
            continue
        relative = source.relative_to(root).as_posix()
        for match in FRAGMENT_PATH.finditer(contents):
            name = match["name"].decode("utf-8")
            if name in UNCONSUMED_FILES or name in fixture_paths.get(relative, ()):
                continue
            line = contents.count(b"\n", 0, match.start()) + 1
            violations.append(f"{relative}:{line}: changes/{name}")
    return violations


def test_tests_do_not_name_consumed_changelog_fragments() -> None:
    violations = find_consumed_fragment_dependencies(ROOT)
    assert not violations, (
        "Tests must use the assembled changelog or create their own fragment:\n"
        + "\n".join(violations)
    )


def test_flags_consumed_v2_15_67_self_check_fragment_dependency(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assembler = _load_assembler()
    assert assembler.README_NAME in UNCONSUMED_FILES

    (tmp_path / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [Unreleased]\n\n## [2.15.66] - 2026-12-07\n\n### Fixed\n\n- prior entry\n",
        encoding="utf-8",
    )
    changes_dir = tmp_path / "changes"
    changes_dir.mkdir()
    (changes_dir / "README.md").write_text("# Changelog fragments\n", encoding="utf-8")
    (changes_dir / "default-on-manager-context.md").write_text(
        "### Fixed\n\n- Turn-context warning detail stays accurate when disabled.\n",
        encoding="utf-8",
    )

    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    self_check_test = tests_dir / "test_self_check.py"
    self_check_test.write_text(
        "from pathlib import Path\n\n"
        "def test_turn_context_off_detail_says_code_still_refuses():\n"
        '    fragment = Path("changes/default-on-manager-context.md").read_text(encoding="utf-8")\n'
        '    assert "Turn-context warning" in fragment\n',
        encoding="utf-8",
    )
    image_release_test = tests_dir / "test_image_release.py"
    image_release_test.write_text(
        'fragment = ROOT / "changes" / "docker-release.md"\n',
        encoding="utf-8",
    )
    (tests_dir / "test_guide_reader.py").write_text(
        'from pathlib import Path\nguide = Path("changes/README.md").read_text(encoding="utf-8")\n',
        encoding="utf-8",
    )

    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)

    with pytest.raises(AssertionError) as before_release:
        test_tests_do_not_name_consumed_changelog_fragments()
    message = str(before_release.value)
    assert "tests/test_self_check.py:4: changes/default-on-manager-context.md" in message
    assert "tests/test_image_release.py:1: changes/docker-release.md" in message
    assert "changes/README.md" not in message

    result = assembler.assemble(tmp_path, "2.15.67", "2026-12-07")
    assert result.changed is True
    assert [path.name for path in result.deleted_fragments] == ["default-on-manager-context.md"]
    assert not (changes_dir / "default-on-manager-context.md").exists()
    assert (changes_dir / "README.md").exists()

    with pytest.raises(AssertionError) as after_release:
        test_tests_do_not_name_consumed_changelog_fragments()
    assert "tests/test_self_check.py:4: changes/default-on-manager-context.md" in str(after_release.value)

    self_check_test.write_text(
        "from pathlib import Path\n\n"
        "def test_turn_context_off_detail_says_code_still_refuses():\n"
        '    changelog = Path("CHANGELOG.md").read_text(encoding="utf-8")\n'
        '    assert "Turn-context warning" in changelog\n',
        encoding="utf-8",
    )
    image_release_test.unlink()

    test_tests_do_not_name_consumed_changelog_fragments()
