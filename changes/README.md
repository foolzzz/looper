# Changelog fragments

Every pull request adds **one Markdown file here** instead of editing
`CHANGELOG.md`, so open pull requests no longer conflict on the same
`## [Unreleased]` section. At release time
`scripts/release/assemble_changelog.py` moves every fragment, together with
any entries still listed under `## [Unreleased]`, into the new version
section and deletes the consumed files.

## File name

Name the file after your branch without its `codex/` prefix, or use any other
unique slug:

- branch `codex/foo-bar` → `changes/foo-bar.md`
- `changes/none-readme-typo.md` for a change with no user-visible effect

## Format

The first line is the sub-heading the entry belongs to — exactly one of the
sub-headings `CHANGELOG.md` already uses:

```markdown
### Added

- **What changed** (with the pull request link when you have it): the detail
  a reader of the release notes needs, written as it should appear in
  CHANGELOG.md.
```

Allowed headings: `### Added`, `### Changed`, `### Fixed`, `### Removed`,
`### Internal`. A fragment with any other heading, or with no entry text
under its heading, fails the pull-request check. One fragment may hold
several bullet entries when one pull request needs them.

## Changes with no user-visible effect

A pure refactor, test-only or tooling pull request adds a `none-` fragment:

```markdown
### Internal

none
```

The file name must start with `none-`, the heading must be `Internal` and the
entry text must be `none`. Alternatively, the `skip-changelog` label on the
pull request waives the requirement. A none fragment is consumed and deleted at
release time like any other fragment, but it never appears in `CHANGELOG.md`;
a sub-heading whose fragments are all none is not generated.

## What the check covers

A pull request that changes a file under `looper/` or `web/src/` must add a
fragment under `changes/` (or carry the label / a `none-` fragment).
Documentation-only pull requests are not checked. During the transition,
editing the `## [Unreleased]` section of `CHANGELOG.md` directly still passes
with a warning; new pull requests should use a fragment instead.
