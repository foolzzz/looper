#!/usr/bin/env python3
"""Pull-request check: a code change carries a changelog fragment.

A pull request that changes a file under ``looper/`` or ``web/src/`` must add
a Markdown fragment under ``changes/``. During the transition a pull request
that edits the ``## [Unreleased]`` section of ``CHANGELOG.md`` directly still
passes with a warning. A pure refactor passes with the ``skip-changelog``
label or a ``changes/none-<slug>.md`` fragment whose heading is ``Internal``
and whose text is ``none``.

The verdict logic takes the changed paths and fragment contents as plain
arguments, so the tests cover "changed paths in, verdict out" without git.
The ``main()`` wrapper only collects the inputs from the GitHub Actions
environment. Standard library only: the job runs on a bare hosted runner.
"""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

ALLOWED_HEADINGS = ("Added", "Changed", "Fixed", "Removed", "Internal")
PROTECTED_PREFIXES = ("looper/", "web/src/")
FRAGMENTS_DIR = "changes"
README_NAME = "README.md"
SKIP_LABEL = "skip-changelog"
NONE_PREFIX = "none-"
UNRELEASED_HEADER = "## [Unreleased]"
VERSION_HEADER_PREFIX = "\n## ["
HEADING_PREFIX = "### "

INSTRUCTION = (
    "This pull request changes code under looper/ or web/src/ but adds no changelog fragment.\n"
    "Add one Markdown file under changes/, named after your branch or with another unique slug "
    "(for example changes/my-change.md). Its first line is the sub-heading it belongs to "
    "('### Added', '### Changed', '### Fixed', '### Removed' or '### Internal'), followed by the "
    "entry text as it appears in CHANGELOG.md. A change with no user-visible effect adds "
    "changes/none-<slug>.md with heading '### Internal' and text 'none', or uses the "
    f"'{SKIP_LABEL}' label. See changes/README.md."
)


@dataclass(frozen=True)
class Verdict:
    ok: bool
    message: str
    warning: str | None = None


def _is_fragment(path: str) -> bool:
    return (
        path.startswith(FRAGMENTS_DIR + "/")
        and path.endswith(".md")
        and Path(path).name != README_NAME
    )


def _is_protected(path: str) -> bool:
    return any(path.startswith(prefix) for prefix in PROTECTED_PREFIXES)


def _fragment_heading(text: str) -> str | None:
    lines = text.splitlines()
    if not lines or not lines[0].startswith(HEADING_PREFIX):
        return None
    return lines[0][len(HEADING_PREFIX):].strip()


def _fragment_body(text: str) -> str:
    lines = text.splitlines()[1:]
    body = "\n".join(line.strip() for line in lines if line.strip())
    if body.startswith("- "):
        body = body[2:]
    return body.strip()


def validate_fragment(path: str, text: str) -> str | None:
    """Return an error message for a malformed fragment, else None."""
    heading = _fragment_heading(text)
    if heading is None or heading not in ALLOWED_HEADINGS:
        return (
            f"{path}: first line must be '### <heading>' with one of "
            + ", ".join(ALLOWED_HEADINGS)
        )
    if not _fragment_body(text):
        return f"{path}: fragment has no entry text under its heading"
    if Path(path).name.startswith(NONE_PREFIX):
        if heading != "Internal" or _fragment_body(text) != "none":
            return (
                f"{path}: a {NONE_PREFIX}<slug>.md fragment must use the 'Internal' heading "
                "and the text 'none'"
            )
    return None


def unreleased_body(text: str) -> str:
    marker = UNRELEASED_HEADER + "\n"
    start = text.find(marker)
    if start < 0:
        return ""
    start += len(marker)
    end = text.find(VERSION_HEADER_PREFIX, start)
    return text[start:end if end >= 0 else len(text)].strip()


def evaluate(
    changed_paths: list[str] | tuple[str, ...],
    *,
    labels: list[str] | tuple[str, ...] = (),
    fragment_contents: dict[str, str] | None = None,
    unreleased_edited: bool = False,
) -> Verdict:
    fragment_contents = fragment_contents or {}
    if not any(_is_protected(path) for path in changed_paths):
        return Verdict(True, "No changes under looper/ or web/src/; no changelog fragment required.")
    if SKIP_LABEL in labels:
        return Verdict(True, f"The '{SKIP_LABEL}' label skips the changelog fragment requirement.")
    if unreleased_edited:
        return Verdict(
            True,
            "Editing CHANGELOG.md's Unreleased section directly is accepted during the transition.",
            warning=(
                "Editing CHANGELOG.md's Unreleased section directly is allowed during the "
                "transition; new pull requests should add a fragment under changes/ instead."
            ),
        )
    fragment_paths = sorted(path for path in changed_paths if _is_fragment(path))
    if not fragment_paths:
        return Verdict(False, INSTRUCTION)
    for path in fragment_paths:
        error = validate_fragment(path, fragment_contents.get(path, ""))
        if error:
            return Verdict(False, error)
    return Verdict(True, f"Changelog fragment present: {', '.join(fragment_paths)}.")


def _git(*args: str) -> str:
    completed = subprocess.run(
        ["git", *args], check=True, capture_output=True, text=True, encoding="utf-8"
    )
    return completed.stdout


def main() -> int:
    if os.environ.get("GITHUB_EVENT_NAME") != "pull_request":
        print("Not a pull request; skipping the changelog fragment check.")
        return 0
    base = os.environ.get("BASE_SHA", "")
    head = os.environ.get("HEAD_SHA", "")
    if not base or not head:
        print("error: BASE_SHA and HEAD_SHA are required", file=sys.stderr)
        return 1

    changed = [
        path
        for path in _git("diff", "--no-renames", "--name-only", f"{base}...{head}").splitlines()
        if path
    ]
    head_changelog = ""
    base_changelog = ""
    changelog = Path("CHANGELOG.md")
    if changelog.exists():
        head_changelog = changelog.read_text(encoding="utf-8")
    try:
        base_changelog = _git("show", f"{base}:CHANGELOG.md")
    except subprocess.CalledProcessError:
        base_changelog = ""
    contents = {
        path: Path(path).read_text(encoding="utf-8")
        for path in changed
        if _is_fragment(path) and Path(path).exists()
    }
    labels = tuple(
        label.strip() for label in os.environ.get("PR_LABELS", "").split(",") if label.strip()
    )
    verdict = evaluate(
        changed,
        labels=labels,
        fragment_contents=contents,
        unreleased_edited=unreleased_body(base_changelog) != unreleased_body(head_changelog),
    )
    if verdict.warning:
        print(f"::warning::{verdict.warning}")
    print(verdict.message)
    return 0 if verdict.ok else 1


if __name__ == "__main__":
    sys.exit(main())
