# Releases

This folder holds every release's GitHub release body (`vX.Y.Z.md`) and its
list of optional-capability surfaces (`vX.Y.Z.surfaces`). This page is the
procedure that publishes them.

## How a release is published

Looper releases are tagged in GitHub, and a tag publishes its release through
the [Release workflow](../../.github/workflows/release.yml). Nothing is built
or uploaded from a maintainer's machine, and the fork does not publish to
PyPI. `install.sh` installs the wheel attached to the latest GitHub release,
so every release carries one, built from its tag. Users upgrade by running
`install.sh` again.

1. **Release pull request.** Open it from a branch starting with
   `codex/release-` (case-insensitive). Before merging, open
   **Installed runtime tests** from the PR's **Checks** tab and verify
   that the `installed` job completed successfully at the current PR head
   SHA. Read the run's summary for any skipped
   paths. Fix a failing run before release and wait for a successful run
   at the updated head.
   - Bump `looper.__version__` (`looper/__init__.py`) and `version` in
     `pyproject.toml` together.
   - Assemble the changelog:
     `uv run python scripts/release/assemble_changelog.py X.Y.Z YYYY-MM-DD`.
     It moves every fragment under `changes/` (one per pull request) and the
     entries still listed under `[Unreleased]` (direct edits remain accepted
     during the transition) into the new `## [X.Y.Z] - YYYY-MM-DD` section in
     sub-heading order, leaves an empty `[Unreleased]` and deletes the
     consumed fragment files. A `none-` fragment (or a fragment whose only
     text is `none`) is deleted without appearing in the section. With no
     fragments and an empty `[Unreleased]` it changes nothing, so it is safe
     to run again.
     The release pull request carries the `skip-changelog` label: it bumps
     the version under `looper/` and deletes the consumed fragments, which the
     pull-request fragment check would otherwise reject. Add the label before
     pushing, because the check reads the labels of the event that started it.
   - Commit the exact release body as `docs/releases/vX.Y.Z.md` and its
     surfaces as `docs/releases/vX.Y.Z.surfaces`, one per line. An empty
     file declares that the release adds none.
   - Check the body locally before the review:

     ```bash
     surfaces=()
     while IFS= read -r arg; do surfaces+=("$arg"); done < <(scripts/release-surface-args.sh docs/releases/vX.Y.Z.surfaces)
     uv run --extra test python examples/release/release-readiness-doc-smoke.py --release-notes docs/releases/vX.Y.Z.md "${surfaces[@]}"
     ```

2. **Tag.** After the pull request merges, tag the commit this release ships
   and push the tag. When nothing merged into `main` between the scope freeze
   and that merge, tag the merge commit:

   ```bash
   git tag -a vX.Y.Z -m "Looper vX.Y.Z" <merge commit> && git push origin vX.Y.Z
   ```

   When `main` received other merges after the freeze, tag the release pull
   request's own head commit (the freeze plus the version bump and notes)
   instead, so the shipped code matches the release notes. v2.15.25 was tagged
   that way. That commit is an ancestor of `main` once the pull request
   merges, which the release workflow's
   `git merge-base --is-ancestor "$TAG" origin/main` check accepts. The
   release notes then name the pull requests merged after the freeze, which
   ship in the next release.

   ```bash
   git tag -a vX.Y.Z -m "Looper vX.Y.Z" <release head> && git push origin vX.Y.Z
   ```

3. **The workflow** then:
   1. checks that the tag is `vX.Y.Z`, is on `main`, matches
      `pyproject.toml` and `looper.__version__`, and that both release files
      exist;
   2. finds the merged release PR from the tag's commit and requires a
      completed, successful **Installed runtime tests** run at that PR's
      head SHA with a successful `installed` job in that run attempt. The
      check logs the run link and job state, or reports that no run exists
      at that head;
   3. runs `release-readiness-doc-smoke` on the committed body with its
      surfaces;
   4. builds the dashboard from `web/` into `looper/web/dashboard`
      (`scripts/stage-dashboard.sh`);
   5. runs `examples/release/agent-serve-wheel-smoke.py` against a PostgreSQL
      service: it builds the wheel from a clean copy of the tracked files,
      installs it into a fresh virtualenv and runs the installed
      `looper serve`;
   6. builds the wheel and creates the release as a draft with the body and
      the wheel, reads the body back, checks it again and only then publishes
      it as the latest release, so the latest release never lacks its wheel.

A failed run can be repeated for the same tag from the Actions tab
(`workflow_dispatch` with the tag).

## What the release body must contain

`examples/release/release-readiness-doc-smoke.py` refuses a body that lacks
any of the following. [v2.5.0](v2.5.0.md) is a complete example.

- **`## Release Decision`** with these fields:
  - `**Who should upgrade:**`;
  - `**What this release solves:**`;
  - `**Breaking changes:**`, starting with `No.` or `Yes.`;
  - `**How to verify:**`, with a `bash` code block;
  - `**Contributors:**`, naming a `@handle` or stating that there was no
    community contribution.
- **`## Optional Capability Activation & Use`**, with one `### <surface>` per
  line of the surfaces file. Each surface has these fields:
  - `**Activation:**`;
  - `**Validation:**`;
  - `**Disable / rollback:**`;
  - `**Authority boundary:**`;
  - `**Docs:**`.

  With an empty surfaces file, the section instead says "No new optional
  capability activation is introduced in this release."
- **`## 中文摘要`**, which repeats both parts in Chinese:
  - `### 升级决策`, with `谁需要升级`, `解决了什么`, `是否有破坏性变更` (starting with
    无, 有, 否 or 是), `如何验证` and `贡献者`;
  - `### 可选能力启用与使用`, with one `#### <surface>` per surface (`启用`, `验证`,
    `停用 / 回退`, `权限边界`, `文档`), or "本版本未新增可选能力启用入口。".
- **Balanced code fences**, and no local paths or credential variable names.
- **Bridge upgrade notice, from v2.14.0 on.** The file name is `vX.Y.Z.md` and the version is at least 2.14.0. The body must contain the English phrase `upgrade to v2.13.165 first`, and `## 中文摘要` must contain `先升级到 v2.13.165`. v2.13.165 is the fixed bridge: an installation older than it upgrades to v2.13.165 and starts once before a later release accepts the database. The release tooling sets the version number. `release-readiness-doc-smoke.py` enforces the notice for those file names and skips it for an earlier body. Do not rewrite an already published body to add the sentence.

Credit community contributors by handle and pull request in both languages.
When a release has none, say so; the gate requires either.
