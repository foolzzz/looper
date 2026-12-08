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

From v2.15.68 the release is cut on `release/vX.Y.Z` at the freeze commit,
and `main` keeps taking merges. v2.15.67 and earlier keep the previous
procedure: the release pull request targets `main`, and the tag is on `main`
(the merge commit, or the release pull request's own head when `main` moved
after the freeze, as v2.15.25 was). The steps below are the v2.15.68
procedure. The workflow check covers both eras: when `origin/release/<tag>`
exists the tag must be on that branch, and when it does not the tag must be
on `origin/main`.

Which ref each step uses:

- **Pre-cut check.** `origin/main` must already contain the previous tag.
- **Release branch.** `release/vX.Y.Z`, created at the freeze commit on `main`.
- **A fix found during the release.** The pull request targets `main`. The
  cherry-pick targets `release/vX.Y.Z`.
- **Changelog fragments, the version bump, the release body and the surfaces.**
  Committed on `release/vX.Y.Z`. Fragments are consumed on that branch.
- **Release pull request.** Head `codex/release-*`, base `release/vX.Y.Z`.
- **Tag.** The release commit on `release/vX.Y.Z`.
- **Release workflow and release scripts.** Read from `main`. The tag only
  decides what the job checks out.
- **Merge-back.** `release/vX.Y.Z` into `main`, as a merge commit. This is the
  last step, on the same day the release is published.

`release.yml` is read from `main`; the tag only decides what the job checks
out, so a change to the release workflow or the release scripts must be on
`main` to take effect in this release — changing it only on the release branch
does nothing.

Before cutting `release/vX.Y.Z`, the previous tag must already be an ancestor
of `origin/main`:

```bash
git fetch origin
git merge-base --is-ancestor vPREVIOUS origin/main
```

Do not cut the branch when that fails. It fails when the previous release
branch was not merged back. The merge-back has to be a merge commit, because
that is what makes the tag an ancestor of `origin/main`. A squash or a rebase
drops that ancestry. The next checkout upgrade runs `git merge --ff-only`
(`looper/agents/service.py:1912`) and cannot fast-forward onto a tag that is
not an ancestor of the checkout's `origin/main`.

1. **Cut `release/vX.Y.Z` at the freeze.** `main` stays open for other merges.

   ```bash
   git fetch origin
   git branch release/vX.Y.Z <freeze sha>
   git push origin release/vX.Y.Z
   ```

2. **A fix during the release.** Land it on `main` first. Then cherry-pick it
   onto the release branch so the source commit is recorded:

   ```bash
   git checkout release/vX.Y.Z
   git cherry-pick -x <commit on main>
   git push origin release/vX.Y.Z
   ```

   `-x` records `(cherry picked from commit <sha>)`. That source commit must
   be an ancestor of `origin/main`. When the cherry-pick conflicts and
   `git patch-id --stable` no longer matches the source, keep that line and
   add a trailer on its own line:

   ```
   Conflict-Adjusted-From: <same sha>
   ```

   The release check lists every such commit for the release pull request. A
   patch-id difference on its own is neither a pass nor a failure: the trailer
   is what the check requires, and the list is what a reviewer reads. The
   release branch accepts only these cherry-picks and the single release pull
   request below. A commit on the release branch that changes anything other
   than release metadata, and that has no counterpart on `main`, fails the
   check.

3. **Release pull request.** Open it from a branch starting with
   `codex/release-` (case-insensitive) into `release/vX.Y.Z`. Before merging,
   open **Installed runtime tests** from the PR's **Checks** tab and verify
   that the `installed` job completed successfully at the current PR head
   SHA. Read the run's summary for any skipped paths. Fix a failing run before
   release and wait for a successful run at the updated head.
   - Bump `looper.__version__` (`looper/__init__.py`) and `version` in
     `pyproject.toml` together.
   - On the release branch, assemble the changelog:
     `uv run python scripts/release/assemble_changelog.py X.Y.Z YYYY-MM-DD`.
     It moves every fragment under `changes/` (one per pull request) and the
     entries still listed under `[Unreleased]` (direct edits remain accepted
     during the transition) into the new `## [X.Y.Z] - YYYY-MM-DD` section in
     sub-heading order, leaves an empty `[Unreleased]` and deletes the
     consumed fragment files. A `none-` fragment (or a fragment whose only
     text is `none`) is deleted without appearing in the section. With no
     fragments and an empty `[Unreleased]` it changes nothing, so it is safe
     to run again. The fragments are consumed on the release branch, not on
     `main`.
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

4. **Tag the release commit on the release branch**, not a `main` merge
   commit:

   ```bash
   git tag -a vX.Y.Z -m "Looper vX.Y.Z" <release commit> && git push origin vX.Y.Z
   ```

   After the push, run the fallback command from the release checkout.
   Pass the full SHA of the commit you tagged and use a GitHub token with
   Actions write access.

   ```bash
   GH_TOKEN="$(gh auth token)" python3 scripts/release/release_tag_dispatch.py vX.Y.Z RELEASE_COMMIT_SHA
   ```

   The command verifies the local and GitHub tags against that SHA, then
   takes over the run lookup, dispatch and follow-up lookup. It waits up to
   90 seconds for a Release run on the tag. If none appears, it dispatches
   once from `main`, passing the tag and expected commit to the workflow.
   The workflow file is the one on `main`; the job checks out the tag. When a
   dispatch fails, the command can be run again; the checkout receipt
   survives only a dispatch that may have reached GitHub. During the next
   90 seconds it looks for that run and requests its cancellation if a
   viable push-triggered run appears. Record the URL and trigger printed by
   the command. Run this step from one release checkout so repeated calls
   share the dispatch receipt.

   On a non-zero exit, inspect the tag and runs in the GitHub Actions tab
   before taking further action. The error identifies the tag and the
   failed step. Treat the printed run URL as confirmation that a run
   appeared. Follow that run through publication.

5. **The workflow**, once that run exists, then:
   1. checks that the tag is `vX.Y.Z`, runs
      `scripts/release/release_branch_check.py`, and checks that the tag
      matches `pyproject.toml` and `looper.__version__` and that both release
      files exist. The script requires the tag commit to be contained in
      `origin/release/<tag>` when that branch exists, and in `origin/main`
      when it does not. When the release branch exists, the tag's tree may
      differ from that branch only in release metadata: the version bump,
      `CHANGELOG.md`, `changes/*`, `docs/releases/<tag>.md` and
      `docs/releases/<tag>.surfaces`. Every commit reachable from the tag but
      not from `origin/main`, other than a merge or a metadata-only commit,
      must cherry-pick a commit that is already on `origin/main`, with the
      conflict-adjusted rule above;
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

6. **Merge `release/vX.Y.Z` back into `main`.** This is the last step of the
   release checklist, on the same day the release is published. Use a merge
   commit. Do not squash and do not rebase.

   ```bash
   git checkout main
   git pull --ff-only origin main
   git merge --no-ff origin/release/vX.Y.Z -m "Merge branch 'release/vX.Y.Z'"
   git push origin main
   ```

   The merge commit is what makes `vX.Y.Z` an ancestor of `origin/main`. The
   next release's pre-cut check is
   `git merge-base --is-ancestor vX.Y.Z origin/main`. A squash or a rebase
   would not do that, and the `--ff-only` upgrade in
   `looper/agents/service.py:1912` would fail.

The wheel-only job and the image prepare job both run this check after the
tag and file checks and before the release-body check. A tag below v2.15.66
follows this list. Image releases differ from it as described below.

A run that started and then failed can be repeated for the same tag from
the Actions tab (`workflow_dispatch` with the tag). Open the existing run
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

1. checks that the tag is `vX.Y.Z`, runs
   `scripts/release/release_branch_check.py` (the tag is contained in
   `origin/release/<tag>` when that branch exists, otherwise in `origin/main`),
   matches `pyproject.toml` and `looper.__version__`, and that both release
   files exist;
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
