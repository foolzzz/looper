# RFC 0003: Asynchronous Multi-Client Adaptation Workflow (macOS & iOS)

- **Status:** Accepted
- **Date:** 2026-12-22

## 1. Purpose

Looper ships a shared backend (`looper/` + `web/`) alongside two native clients:

- **macOS Desktop App** (`desktop/`): Electron + TypeScript workstation shell, Menu Bar Tray, Quick Ask, popout windows, global shortcuts, and Standalone engine.
- **iOS App** (`mobile/ios/`): `LooperKit` Swift 6 protocol package, SwiftUI `LooperApp`, `LooperWidgetsExtension`, and `LooperShareExtension`.

Developing server features and both native clients sequentially in a single agent session bottlenecks delivery, bloats context, and delays server rollout. Conversely, ignoring native clients after server changes causes drift across `/api/v1/*`, `/api/mobile/*`, SSE events, and UX capabilities.

This RFC establishes a binding **server-first, asynchronous parallel subagent fan-out** workflow so that every qualifying server delivery triggers fast, isolated, parallel adaptation on macOS and iOS without blocking the main workflow.

## 2. Core Workflow Rule

Whenever Looper backend/server development completes (contract finalized and verified on a commit or pull request):

1. **Freeze the Server Contract First:** The primary (coordinator) agent finishes server implementation, server tests, and any companion `web/` changes, ensuring all routes, schemas, SSE event types, error codes, and backward-compatibility guarantees are concrete in code.
2. **Triage Client Impact:** Immediately evaluate whether `desktop/` and/or `mobile/ios/` are affected using Section 3.
3. **Dispatch Parallel Background Subagents Asynchronously:** For every affected native client, the coordinator MUST dispatch an independent background subagent in parallel (one for macOS `desktop/`, one for iOS `mobile/ios/`) rather than doing client adaptations sequentially in the main turn.
4. **Stay Non-Blocking:** The coordinator MUST NOT busy-wait or block user interaction while client subagents run. Server PRs with backward-compatible contracts MAY merge and hot-upgrade immediately while client adaptation PRs proceed in parallel.
5. **Single-Owner Integration & Acceptance:** When each subagent finishes, the coordinator verifies its diff, test results, and contract conformance before opening/merging the client PR(s).

```text
[Main Coordinator Agent]
  1. Complete & verify Looper server (`looper/` + `web/`) -> freeze contract
  2. Server PR opened / merged (backward-compatible)
  3. Async parallel dispatch:
       ├──> [Background Subagent A: macOS Desktop]  (`desktop/**`, isolated worktree/branch)
       └──> [Background Subagent B: iOS App]        (`mobile/ios/**`, isolated worktree/branch)
  4. Coordinator reviews diffs + validation output -> opens/merges client PRs
```

## 3. Impact Triage Matrix

### 3.1 When Dispatch Is REQUIRED

Dispatch the corresponding client subagent(s) whenever a server change adds, modifies, or deprecates any of the following:

| Server Change Category | macOS Desktop (`desktop/`) | iOS App (`mobile/ios/`) |
| --- | --- | --- |
| `/api/v1/*` routes or schemas consumed by native shell/tray/Quick Ask (e.g., `system/overview`, `provider_pool`, `attention`, `user_gates`, `operator_chat`, `live_workers`, `specialists`) | Required | Required (if surfaced in `LooperKit`/`LooperApp`) |
| `/api/mobile/*` routes, pairing (`looper://pair`), device tokens, bootstrap payload, or APNs push payload / deep-link routes | Required (pairing/auth/endpoints) | Required |
| SSE stream event names, payloads, or cursor/resync semantics | Required (`sse-client.ts`) | Required (`SSEStreamClient`) |
| Local service lifecycle, `ops.toml`, `server-address.json`, `operator-token`, Seatbelt/keeper constraints, or runtime packaging | Required (`local-*`, `standalone-*`) | Not applicable (explain in PR) |
| New user-facing workflow/entity shown in native navigation, badges, widgets, or quick actions | Required | Required |

### 3.2 When Dispatch May Be SKIPPED

Skipping a client is permitted ONLY when the change has zero surface area on that client (for example: pure internal scheduler refactor, prompt wording tweak, DB index optimization, or a desktop-only local worktree capability that does not apply to iOS).

Whenever a client is skipped, the server pull request description MUST explicitly state why `desktop/` and/or `mobile/ios/` requires no change.

## 4. Isolation & Ownership Boundaries

Parallel subagents MUST NOT share a dirty working tree or edit overlapping files:

- **macOS Desktop Subagent**
  - **Workspace:** Dedicated clean branch/worktree (e.g., `codex/<feature>-desktop`) or isolated subagent workspace.
  - **Owned Paths:** `desktop/**` (and optional `changes/` fragment).
- **iOS Subagent**
  - **Workspace:** Dedicated clean branch/worktree (e.g., `codex/<feature>-ios`) or isolated subagent workspace.
  - **Owned Paths:** `mobile/ios/**` (and optional `changes/` fragment).
- **Server Contract Boundary:** Client subagents MUST NOT silently alter `looper/` server routes or schemas. If a client subagent discovers a missing server field, ambiguous error code, or contract bug, it MUST report the gap back to the coordinator agent, which remains the single owner of `looper/` contract changes.

## 5. Mandatory Handoff Brief Format

To prevent guessed routes, mismatched schemas, or wasted turns, every background subagent prompt dispatched by the coordinator MUST contain:

1. **Server Reference:** Base branch/commit SHA and server PR link (plus the list of changed server files).
2. **Frozen Contract Snapshot:** Exact registered HTTP paths and methods, request/response JSON field names and types, SSE event names and payload shapes, and status/error codes verified directly from server code.
3. **Backward Compatibility Requirement:** Explicit guidance on handling older Looper servers gracefully (e.g., optional/default decoding in Swift `Codable`, tolerating `404` or absent fields in TypeScript).
4. **Scoped Ownership & Non-Goals:** Exact directories the subagent owns and what it must leave untouched.
5. **Required Validation Commands & Deliverables:** Exact checks to run and what evidence (test output, build logs, or any remaining gap) to return.

## 6. Required Client Validation Gates

A client subagent MUST NOT report completion until it has executed and reported the applicable gates below (clearly separating passed, failed, and untested items):

### 6.1 macOS Desktop (`desktop/`)

1. `cd desktop && npm run typecheck` — zero TypeScript errors.
2. `cd desktop && npm test` — all Vitest suites green, including new unit tests covering the adapted contract, negative/error paths, and backward-compatible fallbacks.
3. `cd desktop && npm run build` — compiles cleanly.
4. When navigation, shell chrome, notifications, or UX flows change: verify `zh`/`en` localization and light/dark consistency (Independent UX Evaluator gate in `AGENTS.md`).
5. When local auth, server attachment, or Standalone engine behavior changes: run local smoke verification (`--smoke-test` or `--standalone-smoke-test`) or explicitly report why it could not run.

### 6.2 iOS (`mobile/ios/`)

1. `cd mobile/ios/LooperKit && swift build && swift test` — all Swift tests green, including new tests for updated `Codable` models, API client requests, SSE parsing, and decoding payloads from older servers.
2. When `LooperApp/`, `LooperWidgetsExtension/`, `LooperShareExtension/`, or `project.yml` change:
   - Run `cd mobile/ios && xcodegen generate` if Swift source files were added, renamed, or deleted.
   - Run `cd mobile/ios && bash scripts/ship-testflight.sh --verify-only` (or an `xcodebuild` Simulator build) when Xcode is available; if Xcode is unavailable on the host, run the Command Line Tools `swift test` invocation from `mobile/ios/README.md` and report the Xcode build gap explicitly.
3. Verify `zh`/`en` localization, light/dark appearance, and non-breaking fallback against older servers.

## 7. Coordinator Integration & PR Rules

- **Prefer Independent Client PRs:** Client adaptations land as focused, independently revertible PRs (`codex/<slug>-desktop`, `codex/<slug>-ios`) that reference the originating server PR in their `Goal` section.
- **No Unverified Merge:** The coordinator checks CI status and verifies zero unresolved review threads before merging each client PR, and cleans up completed worktrees promptly.
- **Document Gaps Explicitly:** If a client adaptation is intentionally deferred (e.g., waiting on Apple-only APIs or a later wave), record it explicitly in the server PR description and in the active development plan's open todos.

## 8. Review & Execution Checklist

- [ ] Server contract is frozen and verified before dispatching client subagents.
- [ ] Client impact triaged for both `desktop/` and `mobile/ios/`; any skipped client has an explicit reason in the server PR.
- [ ] Affected client subagents were dispatched asynchronously in parallel with isolated worktrees/branches and disjoint file ownership.
- [ ] Each subagent brief included exact server routes, schemas, SSE events, error codes, and backward-compatibility rules (zero guessed paths).
- [ ] macOS subagent passed `npm run typecheck`, `npm test`, and `npm run build` (plus UX/smoke gates when applicable).
- [ ] iOS subagent passed `LooperKit` `swift build && swift test` (plus `xcodegen` / archive/simulator build when `LooperApp` changed, or reported host gap explicitly).
- [ ] Coordinator reviewed diffs, confirmed CI green with zero unresolved threads, and cleaned up temporary worktrees after merge.
