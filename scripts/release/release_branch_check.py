#!/usr/bin/env python3
"""Refuse a release whose history was not on main first, byte for byte.

A passing run means every commit reachable from ``refs/remotes/origin/release/<x.y.z>``
(including commits after the tag) was already on ``refs/remotes/origin/main``,
or is an exact cherry-pick of one commit that was, or changes only the two
version assignment values, or is named by an approval entry that main already
contained. A trailer is not proof. A patch id is not proof. The manifest is
read from the trusted workflow revision, never from the tag checkout.

Exit 0 is a pass. Exit 1 is a refusal. Exit 2 is history this run cannot
vouch for (a shallow clone, or a remote-tracking ref that was not fetched).
The verdict, the compared main SHA, and the manifest blob id are written to
stdout and, when set, to ``GITHUB_STEP_SUMMARY``. Nothing is written into
the repository.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass

MAIN_REF = "refs/remotes/origin/main"
_TAG = re.compile(r"^v[0-9]+\.[0-9]+\.[0-9]+$")
_SHA = re.compile(r"^[0-9a-f]{40}$")
_CHERRY = re.compile(r"^\(cherry picked from commit ([0-9a-f]{40})\)$")
_ENTRY_KEYS = frozenset({"release_commit", "source_commit", "class", "reason"})
_CLASSES = frozenset({"merge", "conflict_adjusted"})
_VERSION_PREFIX = {
    "pyproject.toml": b'version = "',
    "looper/__init__.py": b'__version__ = "',
}
EXIT_PASS = 0
EXIT_REFUSED = 1
EXIT_UNVOUCHABLE = 2


class _Replay:
    PROVEN = "proven"
    ABSENT = "absent"
    REJECTED = "rejected"


class ManifestError(Exception):
    """The approval file is present and cannot be trusted."""


@dataclass
class _Entry:
    release: str
    source: str | None
    klass: str
    reason: str
    counts: bool = False


class _GitError(Exception):
    pass


def _kind(mode: str) -> str:
    if mode == "160000":
        return "commit"
    if mode == "120000":
        return "symlink"
    if mode.startswith("100"):
        return "blob"
    if mode == "040000":
        return "tree"
    return mode


def _parse_raw(text: str) -> list[tuple[str, str, str, str, str, str]]:
    rows = []
    for line in text.splitlines():
        if not line:
            continue
        if not line.startswith(":") or "\t" not in line:
            raise _GitError(f"unexpected diff line {line!r}")
        meta, path = line.split("\t", 1)
        old_mode, new_mode, old_sha, new_sha, status = meta[1:].split(" ")
        rows.append((old_mode, new_mode, old_sha, new_sha, status, path))
    return rows


def _one_assignment(text: bytes, prefix: bytes) -> bytes | None:
    pattern = re.compile(rb"^" + re.escape(prefix) + rb'([^"\r\n]*)"\s*$', re.M)
    found = pattern.findall(text)
    if len(found) != 1:
        return None
    return found[0]


def _only_value(old: bytes, new: bytes, prefix: bytes) -> bool:
    """True when the only byte change is the quoted value of one assignment."""
    old_value = _one_assignment(old, prefix)
    new_value = _one_assignment(new, prefix)
    if old_value is None or new_value is None or old_value == new_value:
        return False
    needle = prefix + old_value + b'"'
    replacement = prefix + new_value + b'"'
    if old.count(needle) != 1:
        return False
    return old.replace(needle, replacement, 1) == new


def _parse_manifest(text: str) -> list[_Entry]:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ManifestError(f"manifest parse failure: {exc}") from exc
    if not isinstance(data, dict):
        raise ManifestError("manifest parse failure: top level is not a table")
    unknown = set(data) - {"entry"}
    if unknown:
        raise ManifestError(f"unknown field: {sorted(unknown)[0]}")
    rows = data.get("entry", [])
    if not isinstance(rows, list):
        raise ManifestError("manifest parse failure: entry is not an array of tables")
    entries: list[_Entry] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ManifestError("manifest parse failure: entry is not a table")
        extra = set(row) - _ENTRY_KEYS
        if extra:
            raise ManifestError(f"unknown field: {sorted(extra)[0]}")
        for key in ("release_commit", "class", "reason"):
            if key not in row:
                raise ManifestError(f"manifest parse failure: entry missing {key}")
        release = row["release_commit"]
        if not isinstance(release, str) or _SHA.fullmatch(release) is None:
            raise ManifestError("release_commit is not 40 hex characters")
        if release in seen:
            raise ManifestError("manifest parse failure: duplicate release_commit")
        seen.add(release)
        source = None
        if "source_commit" in row:
            source = row["source_commit"]
            if not isinstance(source, str) or _SHA.fullmatch(source) is None:
                raise ManifestError("source_commit is not 40 hex characters")
        klass = row["class"]
        if not isinstance(klass, str) or klass not in _CLASSES:
            raise ManifestError(f"class outside the enum: {klass!r}")
        reason = row["reason"]
        if not isinstance(reason, str) or reason.strip() == "" or "\n" in reason or "\r" in reason:
            raise ManifestError("manifest parse failure: reason must be one line")
        entries.append(_Entry(release, source, klass, reason))
    return entries


class Gate:
    def __init__(self, root: str, tag: str, trusted: str):
        self.root = root
        self.tag = tag
        self.trusted = trusted
        self.main_sha: str | None = None
        self.manifest_blob: str | None = None
        self.manifest_missing = True
        self.path = f"docs/releases/approvals/{tag}.toml"

    def _git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            ["git", "-C", self.root, *args],
            capture_output=True, text=True, check=False,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
        if check and result.returncode != 0:
            detail = result.stderr.strip() or result.stdout.strip()
            raise _GitError(detail or f"git {' '.join(args)} failed")
        return result

    def _bytes(self, *args: str) -> bytes:
        result = subprocess.run(
            ["git", "-C", self.root, *args],
            capture_output=True, check=False,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
        if result.returncode != 0:
            raise _GitError(result.stderr.decode(errors="replace").strip())
        return result.stdout

    def _exists(self, rev: str) -> str | None:
        result = self._git(
            "rev-parse", "--verify", "--quiet", "--end-of-options", f"{rev}^{{commit}}",
            check=False,
        )
        if result.returncode != 0:
            return None
        return result.stdout.strip()

    def _ancestor(self, ancestor: str, descendant: str) -> bool:
        return self._git(
            "merge-base", "--is-ancestor", ancestor, descendant, check=False,
        ).returncode == 0

    def _parents(self, sha: str) -> list[str]:
        parts = self._git("rev-list", "--parents", "-n", "1", sha).stdout.split()
        return parts[1:]

    def _tree(self, sha: str) -> str:
        return self._git("rev-parse", "--verify", "--end-of-options", f"{sha}^{{tree}}").stdout.strip()

    def _message(self, sha: str) -> str:
        return self._git("log", "-1", "--format=%B", sha).stdout

    def _blob_id(self, rev: str, path: str) -> str | None:
        result = self._git(
            "rev-parse", "--verify", "--quiet", "--end-of-options", f"{rev}:{path}",
            check=False,
        )
        if result.returncode != 0:
            return None
        return result.stdout.strip()

    def _file_text(self, rev: str) -> str | None:
        oid = self._blob_id(rev, self.path)
        if oid is None:
            return None
        kind = self._git("cat-file", "-t", oid).stdout.strip()
        if kind != "blob":
            raise ManifestError("manifest parse failure: manifest path is not a file")
        try:
            return self._bytes("cat-file", "blob", oid).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ManifestError("manifest parse failure: manifest is not utf-8") from exc

    def _finish(self, code: int, lines: list[str]) -> int:
        text = "\n".join(lines) + "\n"
        sys.stdout.write(text)
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a", encoding="utf-8") as handle:
                handle.write(text)
        return code

    def _header(self, extra: list[str]) -> list[str]:
        return [
            f"main: {self.main_sha or 'absent'}",
            f"manifest_blob: {self.manifest_blob or 'absent'}",
            f"trusted_revision: {self.trusted or 'absent'}",
            *extra,
        ]

    def _refuse(self, code: int, reason: str) -> int:
        verdict = "verdict: refused"
        return self._finish(code, self._header([f"reason: {reason}", verdict]))

    def run(self) -> int:
        if _TAG.fullmatch(self.tag) is None:
            return self._refuse(EXIT_REFUSED, f"{self.tag} is not vX.Y.Z")
        if _SHA.fullmatch(self.trusted) is None:
            return self._refuse(EXIT_REFUSED, "trusted revision is not 40 hex characters")
        shallow = self._git("rev-parse", "--is-shallow-repository").stdout.strip()
        if shallow == "true":
            return self._refuse(EXIT_UNVOUCHABLE, "unvouchable history: shallow clone")
        main = self._exists(MAIN_REF)
        if main is None:
            return self._refuse(
                EXIT_UNVOUCHABLE,
                f"unvouchable history: {MAIN_REF} was not fetched",
            )
        self.main_sha = main
        tag_commit = self._exists(f"refs/tags/{self.tag}")
        if tag_commit is None:
            return self._refuse(
                EXIT_UNVOUCHABLE,
                f"unvouchable history: refs/tags/{self.tag} was not fetched",
            )
        if self._exists(self.trusted) is None:
            return self._refuse(
                EXIT_UNVOUCHABLE,
                "unvouchable history: trusted revision was not fetched",
            )
        self.manifest_blob = self._blob_id(main, self.path)
        try:
            text = self._file_text(self.trusted)
            entries = [] if text is None else _parse_manifest(text)
        except ManifestError as exc:
            return self._refuse(EXIT_REFUSED, str(exc))
        self.manifest_missing = text is None
        release_ref = f"refs/remotes/origin/release/{self.tag[1:]}"
        release_tip = self._exists(release_ref)
        if release_tip is None:
            if not self._ancestor(tag_commit, main):
                return self._refuse(
                    EXIT_UNVOUCHABLE,
                    f"unvouchable history: {release_ref} was not fetched and the tag is not contained in main",
                )
            commits: list[str] = []
            baseline = main
        else:
            if not self._ancestor(tag_commit, release_tip):
                return self._refuse(EXIT_REFUSED, "tag is not contained in the release branch")
            baseline = self._baseline(main, release_tip, tag_commit)
            if baseline is None:
                return self._refuse(
                    EXIT_UNVOUCHABLE,
                    "unvouchable history: release history is contained in main only by fast-forward",
                )
            commits = [
                line for line in self._git(
                    "rev-list", "--reverse", release_tip, "--not", baseline,
                ).stdout.splitlines() if line
            ]
        by_sha = self._count(entries, baseline)
        record: list[str] = []
        reasons: list[str] = []
        for sha in commits:
            line, reason = self._classify(sha, by_sha)
            if line:
                record.append(line)
            if reason:
                reasons.append(reason)
        if reasons:
            return self._finish(
                EXIT_REFUSED, self._header([*record, *reasons, "verdict: refused"]),
            )
        return self._finish(EXIT_PASS, self._header([*record, "verdict: passed"]))

    def _count(self, entries: list[_Entry], baseline: str) -> dict[str, _Entry]:
        counted: dict[str, _Entry] = {}
        for entry in entries:
            intro = self._introducer(entry.release)
            entry.counts = bool(
                intro
                and self._ancestor(intro, MAIN_REF)
                and self._ancestor(intro, baseline)
            )
            if entry.source is not None and not self._source_on_main(entry.source):
                entry.counts = False
            counted[entry.release] = entry
        return counted

    def _introducer(self, release_sha: str) -> str | None:
        result = self._git(
            "log", "--reverse", "-S", release_sha, "--format=%H", MAIN_REF, "--", self.path,
            check=False,
        )
        if result.returncode != 0:
            return None
        lines = [line for line in result.stdout.splitlines() if line]
        return lines[0] if lines else None

    def _source_on_main(self, sha: str) -> bool:
        resolved = self._exists(sha)
        return resolved == sha and self._ancestor(sha, MAIN_REF)

    def _baseline(self, main: str, release_tip: str, tag_commit: str) -> str | None:
        # Guard: a release main does not contain is classified against main itself.
        # After a merge-back the tip is contained, and this early return must not hide it.
        if not self._ancestor(release_tip, main) and not self._ancestor(tag_commit, main):
            return main
        chain = self._git("rev-list", "--first-parent", main).stdout.splitlines()
        present = set(chain)
        tip_in = self._ancestor(release_tip, main)
        tag_in = self._ancestor(tag_commit, main)
        tip_side = tip_in and release_tip not in present
        tag_side = tag_in and tag_commit not in present
        if not tip_side and not tag_side:
            return main

        def contains(commit: str) -> bool:
            return (tip_in and self._ancestor(release_tip, commit)) or (
                tag_in and self._ancestor(tag_commit, commit)
            )

        low, high, last = 0, len(chain) - 1, None
        while low <= high:
            mid = (low + high) // 2
            if contains(chain[mid]):
                last = mid
                low = mid + 1
            else:
                high = mid - 1
        if last is None:
            return None
        parents = self._parents(chain[last])
        if len(parents) < 2:
            return None
        first, *rest = parents
        if self._ancestor(release_tip, first) or self._ancestor(tag_commit, first):
            return None
        if not any(
            self._ancestor(release_tip, parent) or self._ancestor(tag_commit, parent)
            for parent in rest
        ):
            return None
        return first

    def _exact(self, sha: str) -> str:
        sources = [
            match.group(1) for line in self._message(sha).splitlines()
            if (match := _CHERRY.match(line))
        ]
        if not sources:
            return _Replay.ABSENT
        if len(sources) != 1:
            return _Replay.REJECTED
        source = sources[0]
        if self._exists(source) != source or not self._ancestor(source, MAIN_REF):
            return _Replay.REJECTED
        source_parents = self._parents(source)
        # A merge source is not replayed. Cherry-pick of a merge needs a
        # chosen mainline parent, and picking one would certify a single
        # side's diff rather than the merge result that was on main.
        if len(source_parents) != 1:
            return _Replay.REJECTED
        onto = self._parents(sha)
        if len(onto) < 1:
            return _Replay.REJECTED
        replayed = self._replay(source_parents[0], onto[0], source)
        if replayed is None:
            # The replay does not apply. This is not an exact cherry-pick
            # and must not fall through to another automatic class.
            return _Replay.REJECTED
        # Guard: the replayed tree must be identical, modes and types included.
        if replayed != self._tree(sha):
            return _Replay.REJECTED
        return _Replay.PROVEN

    def _replay(self, source_parent: str, onto: str, source: str) -> str | None:
        result = self._git(
            "merge-tree", "--write-tree", f"--merge-base={source_parent}", onto, source,
            check=False,
        )
        if result.returncode != 0:
            return None
        tree = result.stdout.strip()
        if _SHA.fullmatch(tree) is None:
            return None
        return tree

    def _version_metadata(self, sha: str) -> bool:
        parents = self._parents(sha)
        if len(parents) != 1:
            return False
        rows = _parse_raw(self._git(
            "diff-tree", "-r", "--raw", "--no-commit-id", parents[0], sha,
        ).stdout)
        if not rows:
            return False
        changed = False
        for old_mode, new_mode, old_sha, new_sha, status, path in rows:
            # Any other path, an add or a removal, or a mode or type change.
            if path not in _VERSION_PREFIX or status != "M":
                return False
            if old_mode != new_mode or _kind(old_mode) != _kind(new_mode):
                return False
            old = self._bytes("cat-file", "blob", old_sha)
            new = self._bytes("cat-file", "blob", new_sha)
            if not _only_value(old, new, _VERSION_PREFIX[path]):
                return False
            changed = True
        return changed

    def _entries(self, sha: str) -> dict[bytes, tuple[bytes, bytes, bytes]]:
        entries: dict[bytes, tuple[bytes, bytes, bytes]] = {}
        for record in self._bytes("ls-tree", "-r", "-z", sha).split(b"\0"):
            if not record:
                continue
            meta, path = record.split(b"\t", 1)
            mode, kind, oid = meta.split(b" ")
            entries[path] = (mode, kind, oid)
        return entries

    def _novel(self, sha: str) -> bool:
        parents = self._parents(sha)
        trees = [self._entries(parent) for parent in parents]
        for path, entry in self._entries(sha).items():
            if not any(tree.get(path) == entry for tree in trees):
                return True
        return False

    def _classify(self, sha: str, entries: dict[str, _Entry]) -> tuple[str | None, str | None]:
        exact = self._exact(sha)
        if exact is _Replay.PROVEN:
            return f"commit {sha} EXACT_CHERRY_PICK", None
        if exact is _Replay.REJECTED:
            return self._approved(sha, entries, "replay is not an exact cherry-pick")
        if self._version_metadata(sha):
            return f"commit {sha} VERSION_METADATA_ONLY", None
        if len(self._parents(sha)) > 1 and not self._novel(sha):
            return f"commit {sha} clean-merge", None
        if len(self._parents(sha)) > 1:
            return self._approved(sha, entries, "merge introduces content in neither parent")
        return self._approved(sha, entries, "no counterpart on main")

    def _approved(
        self, sha: str, entries: dict[str, _Entry], why: str,
    ) -> tuple[str | None, str | None]:
        expected = "merge" if len(self._parents(sha)) > 1 else "conflict_adjusted"
        entry = entries.get(sha)
        if entry is None:
            if self.manifest_missing:
                return None, f"commit {sha} missing manifest: no approval for {sha} ({why})"
            return None, f"commit {sha} no approval entry for {sha} ({why})"
        if not entry.counts:
            return None, f"commit {sha} approval for {sha} was not introduced on main"
        if entry.klass != expected:
            return None, f"commit {sha} approval class for {sha} does not match the commit"
        return f"commit {sha} approved {entry.klass}", None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", default=".")
    parser.add_argument("--tag", required=True)
    parser.add_argument("--trusted-revision", required=True)
    args = parser.parse_args(argv)
    try:
        return Gate(args.repository, args.tag, args.trusted_revision).run()
    except _GitError as exc:
        gate = Gate(args.repository, args.tag, args.trusted_revision)
        return gate._refuse(EXIT_UNVOUCHABLE, f"unvouchable history: {exc}")


if __name__ == "__main__":
    raise SystemExit(main())
