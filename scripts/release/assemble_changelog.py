#!/usr/bin/env python3
"""Assemble changelog fragments and the Unreleased section into a release section.

Every pull request adds one Markdown fragment under ``changes/`` instead of
editing ``CHANGELOG.md``. At release time this script:

  1. moves the entries still listed under ``## [Unreleased]`` (kept during the
     transition) and every fragment into a new ``## [<version>] - <date>``
     section, in the existing order of sub-headings;
  2. leaves an empty ``## [Unreleased]`` behind;
  3. deletes the consumed fragment files.

A ``none-`` fragment, or any fragment whose only text is the marker ``none``,
marks a change with no user-visible effect: it is consumed and deleted like the
others but never rendered, and a sub-heading left with only such fragments is
not generated.

Fragment order inside a sub-heading is deterministic (file name). With no
fragment and an empty Unreleased section the script changes nothing, so a
second run is a no-op. The standard library only: release tooling must run
without the test environment installed.
"""

from __future__ import annotations

import argparse
import datetime as dt
import re
import sys
from dataclasses import dataclass
from pathlib import Path

ALLOWED_HEADINGS = ("Added", "Changed", "Fixed", "Removed", "Internal")
NONE_MARKER = "none"
UNRELEASED_HEADER = "## [Unreleased]"
HEADING_RE = re.compile(r"^### (.+?)\s*$")
VERSION_RE = re.compile(r"^v?\d+\.\d+\.\d+$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
README_NAME = "README.md"


class AssemblyError(Exception):
    """The changelog or a fragment cannot be assembled; nothing is written."""


@dataclass(frozen=True)
class Block:
    """One sub-heading with its entry chunks, in source order."""

    heading: str
    entries: tuple[str, ...]


@dataclass(frozen=True)
class AssemblyResult:
    changed: bool
    deleted_fragments: tuple[Path, ...]


def _split_at_unreleased(text: str) -> tuple[str, str, str]:
    """Split the changelog into (text through the Unreleased header, its body, rest)."""
    marker = UNRELEASED_HEADER + "\n"
    start = text.find(marker)
    if start < 0:
        raise AssemblyError(f"{UNRELEASED_HEADER!r} not found in CHANGELOG.md")
    header_end = start + len(marker)
    next_section = text.find("\n## [", header_end)
    if next_section < 0:
        return text[:header_end], text[header_end:], ""
    return text[:header_end], text[header_end:next_section], text[next_section + 1:]


def _parse_blocks(body: str, source: str) -> tuple[Block, ...]:
    """Parse ``### Heading`` blocks with their bullet entries."""
    blocks: list[Block] = []
    heading: str | None = None
    current: list[str] = []

    def flush() -> None:
        if heading is None:
            return
        entries = tuple(line for line in _split_entries(current) if line)
        blocks.append(Block(heading=heading, entries=entries))

    for line in body.splitlines():
        match = HEADING_RE.match(line)
        if match:
            flush()
            heading = match.group(1)
            if heading not in ALLOWED_HEADINGS:
                raise AssemblyError(
                    f"{source}: unknown sub-heading {heading!r}; expected one of "
                    + ", ".join(ALLOWED_HEADINGS)
                )
            current = []
            continue
        if heading is None:
            if line.strip():
                raise AssemblyError(f"{source}: text outside a sub-heading: {line.strip()!r}")
            continue
        current.append(line.rstrip())
    flush()
    return tuple(blocks)


def _split_entries(lines: list[str]) -> list[str]:
    """Split a block's lines into bullet entries; continuation lines stay attached."""
    entries: list[str] = []
    current: list[str] = []
    for line in lines:
        if line.startswith("- "):
            if current:
                entries.append("\n".join(current).strip())
            current = [line]
        elif line.strip() and current:
            current.append(line)
        elif not line.strip() and current:
            entries.append("\n".join(current).strip())
            current = []
    if current:
        entries.append("\n".join(current).strip())
    return entries


def _heading_of(line: str) -> str | None:
    match = HEADING_RE.match(line)
    if not match:
        return None
    heading = match.group(1)
    if heading not in ALLOWED_HEADINGS:
        raise AssemblyError(
            f"unknown sub-heading {heading!r}; expected one of " + ", ".join(ALLOWED_HEADINGS)
        )
    return heading


def parse_fragment(path: Path) -> tuple[Block, ...]:
    """Parse one fragment file.

    The first line is a sub-heading. A fragment may contain more than one
    sub-heading when a pull request has both, for example Added and Changed.
    Each sub-heading's text is one entry, as before.
    """
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    if not lines:
        raise AssemblyError(f"{path}: empty fragment")
    if _heading_of(lines[0]) is None:
        raise AssemblyError(
            f"{path}: first line must be '### <heading>' with one of "
            + ", ".join(ALLOWED_HEADINGS)
        )
    sections: list[tuple[str, list[str]]] = []
    for line in lines:
        try:
            heading = _heading_of(line)
        except AssemblyError as exc:
            raise AssemblyError(f"{path}: {exc}") from exc
        if heading is not None:
            sections.append((heading, []))
            continue
        sections[-1][1].append(line.rstrip())
    blocks: list[Block] = []
    for heading, body_lines in sections:
        body = "\n".join(body_lines).strip("\n").strip()
        if not body:
            raise AssemblyError(f"{path}: fragment has no entry text under its heading")
        blocks.append(Block(heading=heading, entries=(body,)))
    return tuple(blocks)


def load_fragments(changes_dir: Path) -> tuple[tuple[Path, Block], ...]:
    if not changes_dir.is_dir():
        return ()
    fragments: list[tuple[Path, Block]] = []
    for path in sorted(changes_dir.glob("*.md"), key=lambda item: item.name):
        if path.name == README_NAME:
            continue
        for block in parse_fragment(path):
            fragments.append((path, block))
    return tuple(fragments)


def _unique_paths(items: tuple[tuple[Path, Block], ...]) -> tuple[Path, ...]:
    seen: list[Path] = []
    for path, _block in items:
        if path not in seen:
            seen.append(path)
    return tuple(seen)


def is_none_fragment(block: Block) -> bool:
    """A fragment whose only entry is the marker ``none`` renders nothing."""
    if len(block.entries) != 1:
        return False
    entry = block.entries[0]
    if entry.startswith("- "):
        entry = entry[2:]
    return entry.strip() == NONE_MARKER


def _merge(unreleased: tuple[Block, ...], fragments: tuple[tuple[Path, Block], ...]) -> tuple[Block, ...]:
    headings: list[str] = []
    grouped: dict[str, list[str]] = {}
    for block in unreleased:
        headings.append(block.heading)
        grouped.setdefault(block.heading, []).extend(block.entries)
    for _path, block in fragments:  # fragments are already sorted by file name
        if block.heading not in grouped:
            headings.append(block.heading)
        grouped.setdefault(block.heading, []).extend(block.entries)
    return tuple(Block(heading=heading, entries=tuple(grouped[heading])) for heading in headings)


def _render_section(version: str, date: str, blocks: tuple[Block, ...]) -> str:
    section = f"## [{version}] - {date}\n"
    for block in blocks:
        section += f"\n### {block.heading}\n\n" + "\n\n".join(block.entries) + "\n"
    return section


def assemble(root: Path, version: str, date: str) -> AssemblyResult:
    version = version[1:] if version.startswith("v") else version
    if not VERSION_RE.match(version):
        raise AssemblyError(f"version must look like X.Y.Z, got {version!r}")
    if not DATE_RE.match(date):
        raise AssemblyError(f"date must look like YYYY-MM-DD, got {date!r}")
    try:
        dt.datetime.strptime(date, "%Y-%m-%d")  # refuse a calendar-impossible date
    except ValueError as exc:
        raise AssemblyError(f"date is not a real calendar date: {date!r}") from exc

    changelog_path = root / "CHANGELOG.md"
    text = changelog_path.read_text(encoding="utf-8")
    before, unreleased_body, after = _split_at_unreleased(text)
    unreleased = _parse_blocks(unreleased_body, "CHANGELOG.md")
    fragments = load_fragments(root / "changes")
    none_fragments = tuple(item for item in fragments if is_none_fragment(item[1]))
    rendered_fragments = tuple(item for item in fragments if not is_none_fragment(item[1]))

    if not rendered_fragments and not any(block.entries for block in unreleased):
        # Nothing goes into the release section; none fragments are still consumed.
        if none_fragments:
            deleted = _unique_paths(none_fragments)
            for path in deleted:
                path.unlink()
            return AssemblyResult(changed=True, deleted_fragments=deleted)
        return AssemblyResult(changed=False, deleted_fragments=())

    blocks = _merge(unreleased, rendered_fragments)
    section = _render_section(version, date, blocks)
    new_text = before + "\n" + section + "\n" + after
    changelog_path.write_text(new_text, encoding="utf-8")
    deleted = _unique_paths(fragments)
    for path in deleted:
        path.unlink()
    return AssemblyResult(changed=True, deleted_fragments=deleted)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", help="release version, for example 2.16.0")
    parser.add_argument("date", help="release date, for example 2026-12-06")
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parents[2],
        help="repository root (defaults to the repository this script lives in)",
    )
    args = parser.parse_args(argv)
    try:
        result = assemble(args.root, args.version, args.date)
    except AssemblyError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if not result.changed:
        print("No changelog fragments and an empty Unreleased section; CHANGELOG.md left unchanged.")
    else:
        names = ", ".join(path.name for path in result.deleted_fragments)
        print(f"Assembled {args.version} ({args.date}); consumed fragments: {names or 'none'}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
