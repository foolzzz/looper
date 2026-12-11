"""Release-time assembly of changelog fragments into a version section."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load():
    spec = importlib.util.spec_from_file_location(
        "assemble_changelog", ROOT / "scripts" / "release" / "assemble_changelog.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve the module through sys.modules
    spec.loader.exec_module(module)
    return module


assembler = _load()

CHANGELOG_HEADER = "# Changelog\n\nPreamble.\n\n"
OLD_SECTION = "## [2.15.61] - 2026-12-05\n\n### Fixed\n\n- old entry\n"


def _make_repo(tmp_path: Path, changelog: str, fragments: dict[str, str] | None = None) -> Path:
    root = tmp_path
    root.mkdir(parents=True, exist_ok=True)
    (root / "CHANGELOG.md").write_text(changelog, encoding="utf-8")
    changes = root / "changes"
    changes.mkdir()
    (changes / "README.md").write_text("# Changelog fragments\n", encoding="utf-8")
    for name, text in (fragments or {}).items():
        (changes / name).write_text(text, encoding="utf-8")
    return root


def _empty_unreleased() -> str:
    return CHANGELOG_HEADER + "## [Unreleased]\n\n" + OLD_SECTION


def _unreleased_with_entries() -> str:
    return (
        CHANGELOG_HEADER
        + "## [Unreleased]\n\n"
        + "### Fixed\n\n- **Direct fix**: details.\n\n"
        + OLD_SECTION
    )


FRAGMENT_ADDED = "### Added\n\n- **New thing** ([#1](https://example.test/1)): details.\n"
FRAGMENT_FIXED = "### Fixed\n\n- **Fragment fix**: more details.\n"
NONE_FRAGMENT = "### Internal\n\nnone\n"


# Each happy case is byte-compared with an expected file written next to the fake repository.
HAPPY_CASES = [
    pytest.param(
        "fragments only",
        _empty_unreleased(),
        {"aaa.md": FRAGMENT_ADDED},
        CHANGELOG_HEADER
        + "## [Unreleased]\n\n"
        + "## [2.16.0] - 2026-12-06\n\n"
        + "### Added\n\n"
        + "- **New thing** ([#1](https://example.test/1)): details.\n\n"
        + OLD_SECTION,
        id="fragments-only",
    ),
    pytest.param(
        "unreleased only",
        _unreleased_with_entries(),
        {},
        CHANGELOG_HEADER
        + "## [Unreleased]\n\n"
        + "## [2.16.0] - 2026-12-06\n\n"
        + "### Fixed\n\n"
        + "- **Direct fix**: details.\n\n"
        + OLD_SECTION,
        id="unreleased-only",
    ),
    pytest.param(
        "both keep the existing sub-heading order",
        _unreleased_with_entries(),
        {"zzz.md": FRAGMENT_ADDED, "mmm.md": FRAGMENT_FIXED},
        CHANGELOG_HEADER
        + "## [Unreleased]\n\n"
        + "## [2.16.0] - 2026-12-06\n\n"
        + "### Fixed\n\n"
        + "- **Direct fix**: details.\n\n"
        + "- **Fragment fix**: more details.\n\n"
        + "### Added\n\n"
        + "- **New thing** ([#1](https://example.test/1)): details.\n\n"
        + OLD_SECTION,
        id="both",
    ),
]


@pytest.mark.parametrize("name,changelog,fragments,expected", HAPPY_CASES)
def test_assemble_scenarios_are_byte_compared_with_an_expected_file(
    tmp_path: Path, name: str, changelog: str, fragments: dict[str, str], expected: str
) -> None:
    root = _make_repo(tmp_path, changelog, fragments)
    expected_path = tmp_path / "expected.md"
    expected_path.write_text(expected, encoding="utf-8")

    result = assembler.assemble(root, "2.16.0", "2026-12-06")

    assert result.changed is True
    assert (root / "CHANGELOG.md").read_bytes() == expected_path.read_bytes()


def test_fragments_are_consumed_and_the_readme_survives(tmp_path: Path) -> None:
    root = _make_repo(tmp_path, _empty_unreleased(), {"aaa.md": FRAGMENT_ADDED})
    result = assembler.assemble(root, "2.16.0", "2026-12-06")
    assert not (root / "changes" / "aaa.md").exists()
    assert (root / "changes" / "README.md").exists()
    assert result.deleted_fragments == (root / "changes" / "aaa.md",)


def test_none_fragments_are_consumed_without_rendering(tmp_path: Path) -> None:
    fragments = {
        "aaa.md": FRAGMENT_ADDED,
        "none-refactor.md": NONE_FRAGMENT,
        "plain-name-marker.md": "### Internal\n\nnone\n",
        "bullet-marker.md": "### Internal\n\n- none\n",
    }
    root = _make_repo(tmp_path, _empty_unreleased(), fragments)
    expected = (
        CHANGELOG_HEADER
        + "## [Unreleased]\n\n"
        + "## [2.16.0] - 2026-12-06\n\n"
        + "### Added\n\n"
        + "- **New thing** ([#1](https://example.test/1)): details.\n\n"
        + OLD_SECTION
    )
    expected_path = tmp_path / "expected.md"
    expected_path.write_text(expected, encoding="utf-8")

    result = assembler.assemble(root, "2.16.0", "2026-12-06")

    assert result.changed is True
    assert (root / "CHANGELOG.md").read_bytes() == expected_path.read_bytes()
    text = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "### Internal" not in text and "none" not in text
    for name in fragments:
        assert not (root / "changes" / name).exists()
    assert (root / "changes" / "README.md").exists()


def test_only_none_fragments_leave_the_changelog_byte_identical(tmp_path: Path) -> None:
    root = _make_repo(
        tmp_path,
        _empty_unreleased(),
        {"none-a.md": NONE_FRAGMENT, "none-b.md": "### Internal\n\n- none\n"},
    )
    before = (root / "CHANGELOG.md").read_bytes()

    result = assembler.assemble(root, "2.16.0", "2026-12-06")

    assert result.changed is True
    assert (root / "CHANGELOG.md").read_bytes() == before
    assert not (root / "changes" / "none-a.md").exists()
    assert not (root / "changes" / "none-b.md").exists()

    rerun = assembler.assemble(root, "2.16.0", "2026-12-06")
    assert rerun.changed is False and rerun.deleted_fragments == ()
    assert (root / "CHANGELOG.md").read_bytes() == before


def test_a_fragment_with_a_marker_beside_another_entry_is_rendered(tmp_path: Path) -> None:
    fragment = "### Internal\n\n- none\n\n- **Real entry**: details.\n"
    root = _make_repo(tmp_path, _empty_unreleased(), {"mix.md": fragment})
    assembler.assemble(root, "2.16.0", "2026-12-06")
    section = (root / "CHANGELOG.md").read_text(encoding="utf-8").split("## [2.15.61]")[0]
    assert "### Internal\n\n- none\n\n- **Real entry**: details.\n" in section
    assert not (root / "changes" / "mix.md").exists()


def test_a_none_fragment_does_not_drop_real_entries_under_the_same_heading(tmp_path: Path) -> None:
    changelog = (
        CHANGELOG_HEADER
        + "## [Unreleased]\n\n"
        + "### Internal\n\n- **Real internal work**: details.\n\n"
        + OLD_SECTION
    )
    root = _make_repo(tmp_path, changelog, {"none-refactor.md": NONE_FRAGMENT})
    expected = (
        CHANGELOG_HEADER
        + "## [Unreleased]\n\n"
        + "## [2.16.0] - 2026-12-06\n\n"
        + "### Internal\n\n"
        + "- **Real internal work**: details.\n\n"
        + OLD_SECTION
    )
    expected_path = tmp_path / "expected.md"
    expected_path.write_text(expected, encoding="utf-8")

    result = assembler.assemble(root, "2.16.0", "2026-12-06")

    assert result.changed is True
    assert (root / "CHANGELOG.md").read_bytes() == expected_path.read_bytes()
    assert not (root / "changes" / "none-refactor.md").exists()


def test_fragment_order_is_deterministic_by_file_name(tmp_path: Path) -> None:
    fragments = {
        "zzz.md": "### Added\n\n- z entry\n",
        "aaa.md": "### Added\n\n- a entry\n",
        "mmm.md": "### Added\n\n- m entry\n",
    }
    root = _make_repo(tmp_path, _empty_unreleased(), fragments)
    assembler.assemble(root, "2.16.0", "2026-12-06")
    text = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    assert text.index("- a entry") < text.index("- m entry") < text.index("- z entry")


def test_a_second_run_with_no_fragments_is_a_noop(tmp_path: Path) -> None:
    root = _make_repo(tmp_path, _empty_unreleased(), {"aaa.md": FRAGMENT_ADDED})
    assembler.assemble(root, "2.16.0", "2026-12-06")
    once = (root / "CHANGELOG.md").read_bytes()

    result = assembler.assemble(root, "2.16.0", "2026-12-06")

    assert result.changed is False
    assert result.deleted_fragments == ()
    assert (root / "CHANGELOG.md").read_bytes() == once


def test_no_fragments_and_empty_unreleased_change_nothing_at_all(tmp_path: Path) -> None:
    root = _make_repo(tmp_path, _empty_unreleased())
    before = (root / "CHANGELOG.md").read_bytes()
    result = assembler.assemble(root, "2.16.0", "2026-12-06")
    assert result.changed is False
    assert (root / "CHANGELOG.md").read_bytes() == before


@pytest.mark.parametrize(
    "fragment",
    [
        "### Strange\n\n- nope\n",
        "### Added\n",
        "### Added\n\n\n",
        "Added\n\n- nope\n",
    ],
)
def test_bad_fragments_are_refused_and_nothing_is_written(tmp_path: Path, fragment: str) -> None:
    root = _make_repo(tmp_path, _empty_unreleased(), {"bad.md": fragment})
    changelog_before = (root / "CHANGELOG.md").read_bytes()
    with pytest.raises(assembler.AssemblyError):
        assembler.assemble(root, "2.16.0", "2026-12-06")
    assert (root / "CHANGELOG.md").read_bytes() == changelog_before
    assert (root / "changes" / "bad.md").exists()  # a refused fragment is not deleted


def test_unknown_heading_inside_unreleased_is_refused(tmp_path: Path) -> None:
    changelog = CHANGELOG_HEADER + "## [Unreleased]\n\n### Strange\n\n- nope\n\n" + OLD_SECTION
    root = _make_repo(tmp_path, changelog)
    with pytest.raises(assembler.AssemblyError, match="unknown sub-heading"):
        assembler.assemble(root, "2.16.0", "2026-12-06")


@pytest.mark.parametrize("version,date", [("2.16", "2026-12-06"), ("2.16.0", "2026-13-40")])
def test_bad_version_and_date_are_refused(tmp_path: Path, version: str, date: str) -> None:
    root = _make_repo(tmp_path, _empty_unreleased(), {"aaa.md": FRAGMENT_ADDED})
    with pytest.raises(assembler.AssemblyError):
        assembler.assemble(root, version, date)


def test_a_leading_v_on_the_version_is_accepted(tmp_path: Path) -> None:
    root = _make_repo(tmp_path, _empty_unreleased(), {"aaa.md": FRAGMENT_ADDED})
    assembler.assemble(root, "v2.16.0", "2026-12-06")
    assert "## [2.16.0] - 2026-12-06\n" in (root / "CHANGELOG.md").read_text(encoding="utf-8")


def test_missing_unreleased_header_is_refused(tmp_path: Path) -> None:
    root = _make_repo(tmp_path, OLD_SECTION, {"aaa.md": FRAGMENT_ADDED})
    with pytest.raises(assembler.AssemblyError, match="Unreleased"):
        assembler.assemble(root, "2.16.0", "2026-12-06")


def test_a_fragment_with_two_headings_keeps_both(tmp_path: Path) -> None:
    fragment = "### Added\n\n- **Image**: published.\n\n### Changed\n\n- **Updates**: weekly.\n"
    root = _make_repo(tmp_path, _empty_unreleased(), {"docker-release.md": fragment})
    assembler.assemble(root, "2.16.0", "2026-12-06")
    section = (root / "CHANGELOG.md").read_text(encoding="utf-8").split("## [2.15.61]")[0]
    assert "### Added\n\n- **Image**: published.\n" in section
    assert "### Changed\n\n- **Updates**: weekly.\n" in section
    assert not (root / "changes" / "docker-release.md").exists()


def test_multi_bullet_fragment_keeps_its_entries_together(tmp_path: Path) -> None:
    fragment = "### Added\n\n- first\n\n- second\n"
    root = _make_repo(tmp_path, _empty_unreleased(), {"aaa.md": fragment})
    assembler.assemble(root, "2.16.0", "2026-12-06")
    section = (root / "CHANGELOG.md").read_text(encoding="utf-8").split("## [2.15.61]")[0]
    assert "### Added\n\n- first\n\n- second\n" in section


def test_main_returns_1_on_error_and_0_on_success(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bad_root = _make_repo(tmp_path / "bad", _empty_unreleased(), {"bad.md": "### Added\n"})
    assert assembler.main(["2.16.0", "2026-12-06", "--root", str(bad_root)]) == 1
    assert "error:" in capsys.readouterr().err

    good_root = _make_repo(tmp_path / "good", _empty_unreleased(), {"aaa.md": FRAGMENT_ADDED})
    assert assembler.main(["2.16.0", "2026-12-06", "--root", str(good_root)]) == 0
    assert "Assembled 2.16.0" in capsys.readouterr().out
