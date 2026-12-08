#!/usr/bin/env python3
"""Check that a release tag matches the release-branch procedure.

Given a tag and a repository, the check answers two questions and exits
non-zero with a message a maintainer can act on:

1. The tag commit is contained in ``origin/release/<tag>`` when that branch
   exists, and in ``origin/main`` when it does not. When the release branch
   exists, the tag's tree may differ from that branch only in release
   metadata: the version bump (``looper/__init__.py`` and ``pyproject.toml``,
   and only the version assignment), ``CHANGELOG.md``, ``changes/*``,
   ``docs/releases/<tag>.md`` and ``docs/releases/<tag>.surfaces``.

2. Every commit in ``origin/main..<tag>`` that is not a merge and not
   metadata-only carries a ``(cherry picked from commit <S>)`` line whose
   ``<S>`` is an ancestor of ``origin/main``. When ``git patch-id --stable``
   of the cherry-pick differs from ``<S>``, that difference is not a pass and
   not a failure on its own: the commit must also carry
   ``Conflict-Adjusted-From: <S>``. Each such commit is printed so the release
   pull request can list it.

The repository must already have fetched ``origin/main`` and, when the
release branch exists, ``origin/release/<tag>``. Standard library only:
release tooling runs without the test environment installed.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

TAG_RE = re.compile(r"^v\d+\.\d+\.\d+$")
CHERRY_RE = re.compile(r"^\(cherry picked from commit ([0-9a-fA-F]{7,64})\)$", re.MULTILINE)
ADJUSTED_RE = re.compile(r"^Conflict-Adjusted-From:[ \t]*([0-9a-fA-F]{7,64})[ \t]*$", re.MULTILINE)
_VERSION_LINE = {
    "looper/__init__.py": re.compile(r"""__version__\s*=\s*(['"])[^'"]+\1"""),
    "pyproject.toml": re.compile(r"""version\s*=\s*(['"])[^'"]+\1"""),
}
_MAIN = "origin/main"


class CheckError(Exception):
    """The check could not be run; nothing about the tag was decided."""


class MetadataKind(Enum):
    """A path that release preparation is allowed to change."""

    VERSION_BUMP = "version_bump"
    CHANGELOG = "changelog"
    FRAGMENT = "fragment"
    RELEASE_NOTES = "release_notes"
    RELEASE_SURFACES = "release_surfaces"


class CommitClass(Enum):
    """How a commit in ``origin/main..<tag>`` participates in the release."""

    MERGE = "merge"
    METADATA_ONLY = "metadata_only"
    CHERRY_PICK = "cherry_pick"
    CONFLICT_ADJUSTED = "conflict_adjusted"
    MISSING_COUNTERPART = "missing_counterpart"
    SOURCE_NOT_ON_MAIN = "source_not_on_main"
    PATCH_DIVERGED = "patch_diverged"
    UNRESOLVED_SOURCE = "unresolved_source"
    AMBIGUOUS_TRAILER = "ambiguous_trailer"


_REPORTED = frozenset({
    CommitClass.MERGE,
    CommitClass.METADATA_ONLY,
    CommitClass.CHERRY_PICK,
    CommitClass.CONFLICT_ADJUSTED,
})


@dataclass(frozen=True)
class CommitVerdict:
    oid: str
    commit_class: CommitClass
    subject: str
    source: str = ""


@dataclass(frozen=True)
class CheckResult:
    failures: tuple[str, ...]
    conflict_adjusted: tuple[str, ...]
    verdicts: tuple[CommitVerdict, ...]


def metadata_kind(path: str, tag: str) -> MetadataKind | None:
    """Classify one path. ``None`` means the path is product content."""
    if path == "CHANGELOG.md":
        return MetadataKind.CHANGELOG
    if path in _VERSION_LINE:
        return MetadataKind.VERSION_BUMP
    if path.startswith("changes/") and path != "changes/":
        return MetadataKind.FRAGMENT
    if path == f"docs/releases/{tag}.md":
        return MetadataKind.RELEASE_NOTES
    if path == f"docs/releases/{tag}.surfaces":
        return MetadataKind.RELEASE_SURFACES
    return None


def version_only(diff: str, path: str) -> bool:
    """True when every changed line of ``path`` is its version assignment."""
    pattern = _VERSION_LINE.get(path)
    if pattern is None:
        return False
    saw = False
    for line in diff.splitlines():
        if line.startswith((
            "diff ", "index ", "--- ", "+++ ", "@@",
            "new file ", "deleted file ", "similarity ", "rename ",
            "old mode ", "new mode ", "deleted file mode ", "new file mode ",
            "\\",
        )):
            continue
        if line[:1] in {"+", "-"}:
            if pattern.fullmatch(line[1:].strip()) is None:
                return False
            saw = True
            continue
        if line.startswith(" ") or line == "":
            continue
        return False
    return saw


def _parse_name_status(text: str) -> tuple[tuple[str, tuple[str, ...]], ...]:
    rows: list[tuple[str, tuple[str, ...]]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        status, *paths = line.split("\t")
        rows.append((status, tuple(paths)))
    return tuple(rows)


class GitRepository:
    """The git operations the check needs. Tests build a real repository."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def _run(self, *args: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            ["git", "-C", str(self.root), *args],
            capture_output=True,
            check=False,
        )

    def run(self, *args: str) -> str:
        result = self._run(*args)
        if result.returncode != 0:
            detail = result.stderr.decode(errors="replace").strip()
            raise CheckError(f"git {' '.join(args)} failed: {detail}")
        return result.stdout.decode(errors="replace")

    def ok(self, *args: str) -> bool:
        result = self._run(*args)
        if result.returncode in (0, 1):
            return result.returncode == 0
        detail = result.stderr.decode(errors="replace").strip()
        raise CheckError(f"git {' '.join(args)} failed: {detail}")

    def is_repository(self) -> bool:
        result = self._run("rev-parse", "--is-inside-work-tree")
        return result.returncode == 0 and result.stdout.strip() == b"true"

    def ref_exists(self, ref: str) -> bool:
        return self._run("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}").returncode == 0

    def resolve(self, rev: str) -> str:
        return self.run("rev-parse", "--verify", f"{rev}^{{commit}}").strip()

    def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        return self.ok("merge-base", "--is-ancestor", ancestor, descendant)

    def parents(self, oid: str) -> tuple[str, ...]:
        parts = self.run("rev-list", "--parents", "-n", "1", oid).split()
        return tuple(parts[1:])

    def subject(self, oid: str) -> str:
        return self.run("log", "-1", "--format=%s", oid).strip()

    def message(self, oid: str) -> str:
        return self.run("log", "-1", "--format=%B", oid)

    def commits_between(self, base: str, head: str) -> tuple[str, ...]:
        text = self.run("rev-list", "--reverse", f"{base}..{head}")
        return tuple(line for line in text.splitlines() if line)

    def patch_id(self, oid: str) -> str:
        show = self._run("show", "--format=", "--find-renames", oid)
        if show.returncode != 0:
            detail = show.stderr.decode(errors="replace").strip()
            raise CheckError(f"git show {oid} failed: {detail}")
        result = subprocess.run(
            ["git", "-C", str(self.root), "patch-id", "--stable"],
            input=show.stdout,
            capture_output=True,
            check=False,
        )
        if result.returncode != 0:
            detail = result.stderr.decode(errors="replace").strip()
            raise CheckError(f"git patch-id --stable failed for {oid}: {detail}")
        text = result.stdout.decode().strip()
        return text.split()[0] if text else ""

    def name_status(self, *args: str) -> tuple[tuple[str, tuple[str, ...]], ...]:
        return _parse_name_status(self.run(*args))

    def metadata_only(self, oid: str, tag: str) -> bool:
        rows = self.name_status("diff-tree", "--no-commit-id", "--name-status", "-r", "-M", oid)
        if not rows:
            return False
        for _status, paths in rows:
            for path in paths:
                kind = metadata_kind(path, tag)
                if kind is None:
                    return False
                if kind is not MetadataKind.VERSION_BUMP:
                    continue
                patch = self.run("diff-tree", "-p", "--no-commit-id", oid, "--", path)
                if not version_only(patch, path):
                    return False
        return True

    def non_metadata_delta(self, left: str, right: str, tag: str) -> tuple[str, ...]:
        bad: list[str] = []
        for _status, paths in self.name_status("diff", "--name-status", "-M", left, right):
            for path in paths:
                kind = metadata_kind(path, tag)
                if kind is None:
                    bad.append(path)
                    continue
                if kind is not MetadataKind.VERSION_BUMP:
                    continue
                patch = self.run("diff", "-p", left, right, "--", path)
                if not version_only(patch, path):
                    bad.append(path)
        return tuple(dict.fromkeys(bad))

    def classify(self, oid: str, tag: str) -> CommitVerdict:
        subject = self.subject(oid)
        if len(self.parents(oid)) > 1:
            return CommitVerdict(oid, CommitClass.MERGE, subject)
        if self.metadata_only(oid, tag):
            return CommitVerdict(oid, CommitClass.METADATA_ONLY, subject)
        message = self.message(oid)
        sources = CHERRY_RE.findall(message)
        if len(sources) != 1:
            kind = CommitClass.MISSING_COUNTERPART if not sources else CommitClass.AMBIGUOUS_TRAILER
            return CommitVerdict(oid, kind, subject)
        raw_source = sources[0]
        if not self.ref_exists(raw_source):
            return CommitVerdict(oid, CommitClass.UNRESOLVED_SOURCE, subject, raw_source)
        source = self.resolve(raw_source)
        if not self.is_ancestor(source, _MAIN):
            return CommitVerdict(oid, CommitClass.SOURCE_NOT_ON_MAIN, subject, source)
        if self.patch_id(oid) == self.patch_id(source):
            return CommitVerdict(oid, CommitClass.CHERRY_PICK, subject, source)
        adjusted = ADJUSTED_RE.findall(message)
        if len(adjusted) == 1 and self.ref_exists(adjusted[0]) and self.resolve(adjusted[0]) == source:
            return CommitVerdict(oid, CommitClass.CONFLICT_ADJUSTED, subject, source)
        return CommitVerdict(oid, CommitClass.PATCH_DIVERGED, subject, source)


def _failure_line(verdict: CommitVerdict) -> str:
    oid = verdict.oid
    subject = verdict.subject
    source = verdict.source
    kind = verdict.commit_class
    if kind is CommitClass.MISSING_COUNTERPART:
        return (
            f"{oid} ({subject}) has no counterpart on origin/main. "
            "Cherry-pick the main commit with 'git cherry-pick -x', "
            "or remove this commit from the release branch."
        )
    if kind is CommitClass.SOURCE_NOT_ON_MAIN:
        return (
            f"{oid} ({subject}) cherry-picks {source}, which is not an ancestor of origin/main. "
            "Land that change on main before cherry-picking it onto the release branch."
        )
    if kind is CommitClass.PATCH_DIVERGED:
        return (
            f"{oid} ({subject}) patch-id differs from {source}. "
            "A patch-id difference alone is not a pass and is not a failure; "
            f"add a 'Conflict-Adjusted-From: {source}' trailer on its own line "
            "after resolving the conflict."
        )
    if kind is CommitClass.UNRESOLVED_SOURCE:
        return f"{oid} ({subject}) names cherry-pick source {source}, which does not resolve to a commit."
    if kind is CommitClass.AMBIGUOUS_TRAILER:
        return (
            f"{oid} ({subject}) has more than one '(cherry picked from commit ...)' line. "
            "Leave exactly one."
        )
    raise CheckError(f"internal: {kind.value} is not a release failure")


def _report_line(verdict: CommitVerdict) -> str:
    return (
        f"conflict-adjusted {verdict.oid} ({verdict.subject}) "
        f"cherry-picked from {verdict.source}; patch-id differs and "
        f"Conflict-Adjusted-From: {verdict.source} is recorded"
    )


def check(repository: Path, tag: str) -> CheckResult:
    """Run both release questions. Raises ``CheckError`` when git cannot answer."""
    if TAG_RE.fullmatch(tag) is None:
        raise CheckError(f"tag must look like vX.Y.Z, got {tag!r}")
    git = GitRepository(repository)
    if not git.is_repository():
        raise CheckError(f"{repository} is not a git repository")
    if not git.ref_exists(tag):
        raise CheckError(f"tag {tag} does not resolve to a commit")
    if not git.ref_exists(_MAIN):
        raise CheckError(f"{_MAIN} is missing; fetch main before running the release check")

    failures: list[str] = []
    release_ref = f"origin/release/{tag}"
    if git.ref_exists(release_ref):
        if not git.is_ancestor(tag, release_ref):
            failures.append(
                f"{tag} is not contained in {release_ref}. "
                "The tag commit must be an ancestor of the release branch."
            )
        else:
            delta = git.non_metadata_delta(tag, release_ref, tag)
            if delta:
                failures.append(
                    f"{tag} tree differs from {release_ref} outside release metadata: "
                    + ", ".join(delta)
                    + f". Only the version bump, CHANGELOG.md, changes/*, "
                    f"docs/releases/{tag}.md and docs/releases/{tag}.surfaces may differ."
                )
    elif not git.is_ancestor(tag, _MAIN):
        failures.append(
            f"{tag} is not contained in origin/main. "
            f"No {release_ref} branch exists, so the tag must be on main."
        )

    verdicts = tuple(git.classify(oid, tag) for oid in git.commits_between(_MAIN, tag))
    failures.extend(
        _failure_line(verdict) for verdict in verdicts if verdict.commit_class not in _REPORTED
    )
    adjusted = tuple(
        _report_line(verdict)
        for verdict in verdicts
        if verdict.commit_class is CommitClass.CONFLICT_ADJUSTED
    )
    return CheckResult(failures=tuple(failures), conflict_adjusted=adjusted, verdicts=verdicts)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", required=True, help="release tag, for example v2.15.68")
    parser.add_argument("--repository", type=Path, default=Path("."), help="repository to inspect")
    args = parser.parse_args(argv)
    try:
        result = check(args.repository, args.tag)
    except CheckError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    for line in result.conflict_adjusted:
        print(line)
    if not result.failures:
        return 0
    for line in result.failures:
        print(f"::error::{line}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
