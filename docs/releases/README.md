# Releases

This folder holds every release's GitHub release body (`vX.Y.Z.md`) and its
list of optional-capability surfaces (`vX.Y.Z.surfaces`). This page is the
procedure that publishes them.

## How a release is published

Looper releases are tagged in GitHub. Pushing an image release tag starts the
[Release workflow](../../.github/workflows/release.yml) for verification and
shows the publishing jobs as skipped. On a tag push, the checks run from
the tag's workflow revision. The publishing gate gets its code and approval
manifest from `main` on a `workflow_dispatch`. The wheel, the image and the
GitHub release are published only by that dispatch. Nothing is built or uploaded from a
maintainer's machine, and the fork does not publish to PyPI. `install.sh`
installs the wheel attached to the latest GitHub release, so every release
carries one, built from its tag. Users upgrade by running `install.sh` again.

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
   - Verify no test or script depends on a consumed fragment file by name:
     run `uv run --extra test python -m pytest tests/test_changelog_fragment_check.py`
     and check `git grep -l -F <fragment-name> -- tests/ scripts/` for each
     deleted fragment (running any matching test to confirm its `CHANGELOG.md`
     fallback passes).
   - Commit the exact release body as `docs/releases/vX.Y.Z.md` and its
     surfaces as `docs/releases/vX.Y.Z.surfaces`, one per line. An empty
     file declares that the release adds none.
   - Check the body locally before the review:

     ```bash
     surfaces=()
     while IFS= read -r arg; do surfaces+=("$arg"); done < <(scripts/release-surface-args.sh docs/releases/vX.Y.Z.surfaces)
     uv run --extra test python examples/release/release-readiness-doc-smoke.py --release-notes docs/releases/vX.Y.Z.md "${surfaces[@]}"
     ```

2. **Tag.** Keep a remote `release/X.Y.Z` branch at the frozen release
   history through publication and any reruns. Merge the release pull
   request into `main` with a merge commit that retains the release
   commits on a side parent, and tag the release commit on
   `release/X.Y.Z` after the pull request merges. A tag on `main`'s
   first-parent chain (including a tag on the merge commit itself) and a
   missing release branch both cause exit 2. Git cannot distinguish a
   fast-forward from a commit originally made on that chain, or a
   deleted branch from a branch this run did not fetch. The same rule
   applies when rerunning an older tag.

   A fix lands on `main` first and is brought across with
   `git cherry-pick -x`. The release gate replays the named commit
   onto the release commit's first parent and accepts it only when the
   trees are identical, including object modes and types. A commit that
   changes only the version assignment in `pyproject.toml` and
   `looper/__init__.py` is also accepted. A conflict-adjusted cherry-pick
   needs approval. Record release-only changes that need approval before
   the merge back to `main` and before pushing the tag, as one `[[entry]]` in
   `docs/releases/approvals/vX.Y.Z.toml` (`release_commit`, optional
   `source_commit`, `class` of `merge` or `conflict_adjusted`, and a
   one-line `reason`). A merge that introduces an entry found in no parent
   or removes a path present in every parent needs an entry of class
   `merge`. A merge can inherit a missing path from any parent.
   The complete approval entry must match the `main` baseline, including
   its class, reason and optional source. The baseline is the first parent
   of the merge that first brought the tag into `main`, or the fetched
   `main` tip if it does not contain the tag. Any named approval or
   cherry-pick source must already be reachable from that baseline.
   This establishes commit ancestry. The requirement to record approval
   before pushing the tag is part of the release procedure.
   The check records the compared `main` SHA and the actual blob ID of the
   manifest read from the workflow revision. A missing file approves nothing.
   The release notes then name the pull requests merged after the freeze,
   which ship in the next release.

   ```bash
   git tag -a vX.Y.Z -m "Looper vX.Y.Z" <release commit> && git push origin vX.Y.Z
   ```

   After pushing the tag, run the fallback command from the release checkout.
   Pass the full SHA of the commit you tagged and use a GitHub token with
   Actions write access.

   ```bash
   GH_TOKEN="$(gh auth token)" python3 scripts/release/release_tag_dispatch.py vX.Y.Z RELEASE_COMMIT_SHA
   ```

   The command verifies the local and GitHub tags against that SHA, then
   takes over the run lookup, dispatch and follow-up lookup. It waits up to
   90 seconds for a Release run dispatched from `main` for this tag. A run
   started by the tag push is excluded from the dispatch lookup and leaves
   the dispatch running. If no main-branch dispatch is visible, the command
   dispatches once from `main`, passing the tag and
   expected commit to the workflow. When a dispatch fails, the command can
   be run again; the checkout receipt survives only a dispatch that may have
   reached GitHub. During the next 90 seconds it looks for that dispatched
   run and leaves it running if a tag-push run appears. Record the URL and
   trigger printed by the command. Run this step from one release checkout
   so repeated calls share the dispatch receipt.

   On a non-zero exit, inspect the tag and runs in the GitHub Actions tab
   before taking further action. The error identifies the tag and the
   failed step. Treat the printed run URL as confirmation that a run
   appeared. Follow that run through publication.

3. **The workflow**, once that run exists, then:
   1. checks that the tag is `vX.Y.Z`, matches `pyproject.toml` and
      `looper.__version__`, and that both release files exist, then runs
      the release-branch gate described in step 2, including verification
      of commits after the tag;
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

The wheel-only job and the image prepare job both run this check after the
tag and file checks and before the release-body check. A tag below v2.15.66
follows this list. Image releases differ from it as described below.

A run that started and then failed can be repeated for the same tag from
the Actions tab (`workflow_dispatch` on `main` with the tag). Open the existing run
to confirm the failure first. A rerun reuses an image digest that was
already verified and refuses a version tag that would point at a different
digest. A version tag that already exists without that verified record is
refused, not reused and not overwritten. The decision is checked again
after the registry lock is held, so a tag that appeared while the attempt
was queued is not overwritten. It does not turn a published release back
into a draft.

## Image release, from v2.15.66

v2.15.66 is the first release that publishes
`ghcr.io/foolzzz/looper`. v2.15.64 and v2.15.65 ship wheel-only. A tag below
v2.15.66, including a `workflow_dispatch` rerun of v2.15.64 or v2.15.65, stays
on the wheel-only path. The workflow pushes `linux/amd64` and `linux/arm64`
as one index, with BuildKit provenance in `mode=min`, and
moves the `latest` image tag only from the promote job. `latest` is a
movable tag: a rerun of an older version does not move it backwards.

v2.15.65 and earlier skip the Docker wheel export. They build the wheel
with `uv build` and publish it from the wheel-only job. v2.15.66 and later
export the wheel with the Dockerfile `wheel` target (the same bytes the
image installs), run `agent-serve-wheel-smoke.py` on that wheel, and upload
it. v2.15.65 and earlier skip the image gate. v2.15.66 and later build each
platform once, run the upgrade acceptance on that pushed image, and assign
the version tag only after the index contains those platform digests and
their provenance attestations. For an image release the draft is not created
when the image gate fails. A wheel-only release does not wait on that gate.

The image path runs these checks in order and stops before it builds a
wheel, pushes an image, or publishes the release:

1. checks that the tag is `vX.Y.Z`, matches `pyproject.toml` and
   `looper.__version__`, and that both release files exist, then runs the
   release-branch gate described in step 2, including verification of
   commits after the tag;
2. finds the merged release PR from the tag's commit and requires a
   completed, successful **Installed runtime tests** run at that PR's
   head SHA with a successful `installed` job in that run attempt. The
   check logs the run link and job state, or reports that no run exists
   at that head;
3. runs `release-readiness-doc-smoke` on the committed body with its
   surfaces.

The release body for an image release must contain the pull command for
that version, the sentence `The latest tag is movable.`, and, for v2.15.66
only, the sentence `The package is permanently public.` The workflow
rejects the release without them. Point readers at the deployment page for
the compose setup.

The first image release does not pull a previous GHCR image. Its upgrade
acceptance installs the locked previous public wheel through the image's
runtime target. `scripts/release/first_image_baseline.json` is locked to the
public [v2.15.64](https://github.com/foolzzz/looper/releases/tag/v2.15.64) wheel.
v2.15.66 is the first image release. Once v2.15.65 is public, the job fails
until that file is re-locked to the v2.15.65 wheel's URL and SHA-256.

To verify the lock, download the public wheel at the recorded `url` and
compare its digest from `sha256sum` (or `shasum -a 256`) with `sha256`.

From v2.15.67 on, the job pulls the previous formal image by digest. A
bootstrap tag, `latest`, the candidate tag, and a release that only has a
wheel are not that previous image. If the registry query fails, or the
expected previous image is missing, the job fails instead of treating the
release as the first one.

The upgrade acceptance calls
`docker/acceptance/upgrade.sh --previous-image <ref> --candidate-image <ref>`
before the version tag is assigned. Each platform is pushed once by digest;
the candidate ref is that accepted image, tagged locally as
`looper:candidate`. The previous ref is `looper:previous` for v2.15.66 and
`ghcr.io/foolzzz/looper@sha256:…` afterwards.

Nothing in a pull request builds or pushes this image. `packages: write`
is only on the jobs that push an image or move a tag: the release `image`
job (build or reattach), the `promote` job when `latest` moves, and the
bootstrap `push` job. The release `image-reuse`, `image-plan` and
`promote-keep` jobs, and the bootstrap `reuse` job, stay on
`packages: read`. `image-plan` is the only job that emits the first
move-or-keep plan, after build, reattach or reuse. `promote` consumes
that plan and reads the registry again before it logs in. A wheel-only
publication uses a contents-only token.

## One-time bootstrap

An administrator publishes the package once, before the v2.15.66 tag,
from the default branch of `foolzzz/looper`. Forks cannot run it. The
maintainer opens Actions → Docker bootstrap image → Run workflow and sets
both inputs:

- `expected_sha`: the full commit SHA of that default-branch commit. It
  must equal the commit the run checks out.
- `confirm_bootstrap`: true. The input states that an administrator
  afterwards makes the package public, permanently.

The run builds `linux/amd64` and `linux/arm64` and pushes only
`ghcr.io/foolzzz/looper:bootstrap-<run id>`. It does not push `latest`, a
version tag, or a GitHub Release, and it does not change visibility. A
rerun of the same run reuses that digest and fails if the tag would point
somewhere else.

The job summary prints the digest and the settings path. After the push,
an administrator opens Packages → looper → Package settings → Danger Zone
→ Change visibility → Public, confirms the repository link (Connect
repository → foolzzz/looper) and Actions access, then checks the digest
from a client that is not logged in to the registry.

## When the visibility gate fails

The release job records whether the package exists before it pushes the
version tag. If the package does not exist, the job fails without creating
it and without creating a release draft. Run the bootstrap workflow first.

If the package exists but is still private after the push, the job fails
immediately. It does not wait, and it does not start the publish job. The
log names the same settings path, the repository-link check, and how to
rerun: Actions → Release → Run workflow, with the same tag. Make the
package public, then rerun. The rerun keeps the verified digest.

A failed push prints that settings path, the repository-link check, and
the Actions access check in the step log. Authentication failures, query
failures and network failures are reported separately and block the release.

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
