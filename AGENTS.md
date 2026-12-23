# Agent Instructions

This repository is the Looper agent system, published as `foolzzz/looper`.
`looper serve` runs a Manager, a Planner per task and a pool of Claude Code
Workers and Reviewers (`looper/agents`), stores everything in PostgreSQL
(`looper/db`) and serves the dashboard built from `web/`. Read these before you
start:

- [docs/architecture/agent-system.md](docs/architecture/agent-system.md): how
  the system works, its HTTP API and its configuration;
- [the development plan](docs/plans/2026-10-13-long-horizon-agent-context.zh-CN.md):
  how work is done (section 1), what is in progress and the open todos
  (section 5);
- [docs/design.md](docs/design.md): the product design, and the UI rules for
  `web/`;
- [rfc/](rfc/README.md): binding engineering standards that development and
  review must enforce. Before adding or changing any model call, read
  [RFC 0001](rfc/0001-model-uses-are-configurable.md), check every item in its
  checklist during review, and file an issue plus a Known Gaps entry in that
  RFC whenever a violation is found. Before adding or changing an ACP runtime,
  warm pool, runner prewarm, or live streaming transport, read
  [RFC 0002](rfc/0002-acp-first-and-warm-pool.md) and check every item in its
  checklist. Whenever Looper backend/server development finishes, follow
  [RFC 0003](rfc/0003-async-client-adaptation-workflow.md) to triage native
  client impact and asynchronously dispatch parallel background subagents for
  macOS (`desktop/`) and iOS (`mobile/ios/`) adaptation.

## Work Toward The Requested Outcome

- Start from the current request: the user's direction, the linked issue, the
  plan or a demonstrated bug. Check the latest `main`, the open pull requests
  and the plan's todos first, so you don't redo merged work or follow an
  outdated description.
- Pick one complete outcome that can be reviewed and reverted on its own, and
  carry it through implementation, negative cases and readback. A serializer,
  a mock or a green test alone is not the outcome.
- **Core first** (plan section 1): deliver the backend, the agent behavior and
  the smallest usable UI. Visual polish and nice-to-have helpers go into the
  plan's non-core todos.
- Identify the user entry points a change affects: the dashboard, macOS Desktop
  (`desktop/`), iOS (`mobile/ios/`), the Telegram and Lark channels, and the
  CLI. When one needs no change, say why. Missing companion work makes a
  delivery partial; say so in the pull request.
- Before you hand over, compare the result with the request. Keep passed,
  failed and untested apart, and update the plan when a stage or todo changes.

## Branches, Commits And Pull Requests

- Make every tracked change in a dedicated, clean `git worktree` on a
  `codex/` branch created from the latest `origin/main`. Never work in a dirty
  primary checkout. When it holds useful changes, copy them into the new
  worktree, and leave unrelated untracked files alone.
- Stage explicit paths only, never `git add .`, and do not commit a generated
  `uv.lock`. Split commits by what a reviewer checks: behavior, docs,
  validation or cleanup.
- Add a changelog fragment under `changes/` instead of editing
  `CHANGELOG.md`; see `changes/README.md`.
- Changes reach `main` only through a pull request. The description has
  Goal, Changes and Validation sections. It lists behavior changes
  explicitly, and contains no private context.
- The maintainer (@foolzzz) merges. Do not merge, close or force-push a pull
  request unless the maintainer asked you to.
- When you review a pull request, post the actionable findings on it, not
  only in chat. Flag silent default-behavior changes, rules expressed as
  substring lists or prose where a typed state belongs, and "guidance" that
  the code actually enforces.

## Tests And Validation

- The operation-level registry lives in [tests/operation_levels.json](tests/operation_levels.json).
- Follow the testing scheme in the plan's section 1; it says which tests a
  change needs and when they are written.
- Run tests from the worktree root with `uv run --extra test python -m pytest`.
  The PostgreSQL tests run only when `LOOPER_TEST_DATABASE_URL` points at a
  disposable database.
- `LOOPER_TEST_TIME_SCALE` (float, default 1, never below 1; helper
  `time_scale()` in `tests/time_scale_support.py`, also read by the web test that needs
  it) stretches only test bounds that measure the machine's speed (client read
  timeouts, whole-test deadlines). A bound that is the behavior under test
  never uses it. Slow runners set 1.5 to 2.
- When a change affects runtime behavior, also validate it on the real path;
  plan section 1 says which of these a change needs:
  - run `looper serve` from the worktree against a fresh database, on a port
    other than the operator's 8767, with a throwaway `--runtime-root`;
  - run a change to model-visible content (prompts, contracts, injected
    context) once with the real Claude CLI, and attach the real-mode prompt
    eval comparison ([evals/README.md](evals/README.md));
  - check a UI change in a headless browser, with screenshots.
- Never test against an active database, the operator's `~/.looper` (or
  `~/.loopx`, its name before the rename), or a live
  service. When the real environment is unavailable, report the gap. A
  skipped test is not a pass.
- Check `sys.executable` and `looper.__file__` when you are unsure which
  checkout an interpreter loads.

## Public And Private Boundary

The repository is public. Do not commit or post:

- private planning, internal team or customer context;
- local absolute paths, raw logs or transcripts;
- credentials, private links or runtime state (`~/.looper`, `.local/`, `.env`).

Keep that material in ignored local state. Only commit it after it has been
rewritten as public-safe product or developer language. This applies to
docs, fixtures, screenshots, pull request descriptions and review comments
too. If something private was pushed, stop, clean the branch heads, and tell
the maintainer what remains in cached views.

## First-Screen Preview

The first screen of `README.md` and `README.zh-CN.md` is owner-reviewed. Before
committing a change to it, show the maintainer the rendered first screen and
wait for approval. A pull request comment after the fact does not count.

## UI Work

Before changing `web/`, read the UI section of [docs/design.md](docs/design.md)
and follow it. After a merged frontend change, rebuild `web/dist` for the
local service.

- **Independent UX Evaluator gate**: any pull request that modifies navigation,
  layout, workspace chrome, settings IA, or mobile/desktop UX must pass a
  read-only user-perspective audit (L1/L2 navigation clarity, attention
  de-noising with low-frequency details collapsed by default, dismissible and
  actionable alerts, and `zh`/`en` + light/dark consistency) before merge.
- **Browser stand-in guard**: any frontend change that adds a global startup or
  shell-level `/api/v1/*` request must update and verify
  `tests/test_gate_pagination_browser.py` so `Installed runtime tests` stay
  green on release pull requests.

## Layered Delivery Workflow & Pipelined Releases

Match ceremony to risk and keep feature development pipelined without idling on CI:

- **Tier L1 (targeted fix, <= 3 files, no contract change)**: write a
  reproducing test first, apply the minimal fix, run targeted tests plus real
  endpoint/page smoke, and merge once CI is green with zero unresolved threads.
- **Tier L2 (product feature, cross-stack Web/Desktop/iOS, or UX refactor)**:
  write an implementation-grade ERD under `docs/architecture/rfcs/` first;
  split parallel worktrees along strictly disjoint file ownership; verify every
  client call against the exact registered server route, schema, and error
  codes (never guess paths); pass the Independent UX Evaluator gate for UI
  changes; and validate against the real local host or iOS Simulator.
- **Tier L3 (schema migration, scheduler/security/isolation refactor)**: full
  RFC/ERD review, multi-perspective code review, and isolated fresh-DB
  `looper serve` end-to-end validation before merge.
- **Post-server async client adaptation ([RFC 0003](rfc/0003-async-client-adaptation-workflow.md))**:
  after completing and verifying Looper server development (contract frozen),
  immediately triage native client impact and asynchronously dispatch parallel
  background subagents — one for macOS Desktop (`desktop/**`) and one for iOS
  (`mobile/ios/**`) — in isolated worktrees/branches with exact server routes,
  schemas, SSE events, error codes, and backward-compatibility requirements.
  Keep server delivery non-blocking and integrate client PRs as each subagent
  completes its validation gates.
- **Pipelined release cadence**: feature PRs merge when `CLEAN` with zero
  unresolved review threads and hot-upgrade the local service; release tags and
  desktop app bundles are cut per completed wave while subsequent feature
  worktrees continue in parallel.

## Right-Sized Changes

- Treat code volume as a cost. Use the smallest change that delivers the
  outcome, keep unrelated formatting and refactors out, and don't add
  modules, options or abstractions for a caller that does not exist yet.
- Take a small, related refactor when it shares the change's reason, makes
  the next change easier and is covered by tests. Record larger ones as a
  todo instead.
- Prefer typed states, schemas and explicit transitions to scattered
  booleans and substring heuristics. Fail fast with a clear message at input,
  configuration and permission boundaries.
- When you update a doc, replace stale statements instead of appending a
  second version of the same conclusion.

## Releases

The release procedure, the release-body gate and contributor credit are in
[docs/releases/README.md](docs/releases/README.md). `install.sh` installs and
upgrades from the latest release wheel.
