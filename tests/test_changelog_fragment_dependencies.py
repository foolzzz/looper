"""Prevent tests from depending on repository files consumed by a release."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Match named fragments in a single path or in common path joins. Scan source
# text so a missing fragment is still flagged after it has been consumed.
FRAGMENT_PATH = re.compile(
    rb"""(?:["'](?:\.?\.?/)*changes/|["']changes["']\s*(?:/|,)\s*["'])"""
    rb"""(?P<name>[^"'*\r\n]+\.md)["']"""
)

# These names are synthetic inputs or paths created in disposable repositories.
FIXTURE_PATHS = {
    "tests/test_changelog_assembly.py": {
        "README.md", "aaa.md", "bad.md", "docker-release.md", "mix.md",
        "none-a.md", "none-b.md", "none-refactor.md",
    },
    "tests/test_changelog_fragment_check.py": {
        "README.md", "bad.md", "feature.md", "my-change.md", "none-refactor.md", "x.md",
    },
    "tests/test_components.py": {"README.md", "changelog-fragments.md", "none-readme-typo.md"},
}


def test_tests_do_not_name_consumed_changelog_fragments() -> None:
    violations = []
    for source in sorted((ROOT / "tests").rglob("*")):
        if not source.is_file() or "__pycache__" in source.parts:
            continue
        relative = source.relative_to(ROOT).as_posix()
        contents = source.read_bytes()
        for match in FRAGMENT_PATH.finditer(contents):
            name = match["name"].decode("utf-8")
            if name in FIXTURE_PATHS.get(relative, ()):
                continue
            line = contents.count(b"\n", 0, match.start()) + 1
            violations.append(f"{relative}:{line}: changes/{name}")
    assert not violations, (
        "Tests must use the assembled changelog or create their own fragment:\n"
        + "\n".join(violations)
    )
