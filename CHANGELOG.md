# Changelog

This file records the changes of Looper, a fork of LoopX that kept the LoopX
name up to v2.5.0. The fork branched from
upstream [`loopx-project/loopx`](https://github.com/loopx-project/loopx) at
`71dbfd5e6` (2026-09-26) and no longer tracks upstream
([design-v0](https://github.com/foolzzz/looper/blob/a93a851d61530f9feb7e8c262d6a16e07ebe547d/docs/fork/design-v0.md)). For upstream history before that
point, see the upstream releases and [docs/update-notes](https://github.com/foolzzz/looper/blob/a93a851d61530f9feb7e8c262d6a16e07ebe547d/docs/update-notes/README.md).

The fork's first release is `2.0.0` (tag `v2.0.0`). It moves past the upstream
`1.2.0` it branched from, because the role-based orchestration model changes
how a goal runs. Changes after a release are listed under **Unreleased** until
the next tag. Pull request numbers in the 2.0.0 entry refer to
[michaelx1993/loopx](https://github.com/michaelx1993/loopx/pulls).

How the agent system works today is described in
[docs/architecture/agent-system.md](docs/architecture/agent-system.md).

## [Unreleased]

## [2.15.88] - 2026-12-16

### Added

- **Bidirectional local CLI session relay**: added operator-only `/api/v1/session_import/get_session_link`, `/api/v1/session_import/sync_session`, and `/api/v1/session_import/prepare_cli_handoff` operations along with a Manager conversation relay bar and inline sync button in the session import dialog to inspect upstream CLI updates, incrementally append new turns, and generate confined Markdown handoff briefs with ready-to-copy CLI continuation commands.
- **Project-scope workspace file explorer and enhanced `⌘S` code editor**: added operator-only `/api/v1/projects/files_list`, `/api/v1/projects/file_read`, and `/api/v1/projects/file_write` endpoints sharing confined optimistic-lock file I/O with task workspaces, mounted a collapsible Workspace Files section on the project overview page, and upgraded the inline editor with a synchronized line-number gutter, `Tab`/`Shift+Tab` indentation, unsaved tab dirty dots and discard guards, inline diff preview before saving, and one-click post-save chat path referencing.

- **Work Computer Use Live Inspector tab (`画面实况` / `Computer Use`)**: added a lazily mounted Computer Use inspector panel inside `#work` showing Mode A/B session state, Mode C macOS desktop service trust indicators (`Accessibility` / `Screen Recording`) with a 1-click emergency stop button, inline browser/desktop approval cards with digest and binding-hash verification, an audited action timeline with screenshot preview modal, and a graceful `#settings/browser` enablement guide when disabled.
- **Mode M iOS Simulator loopback verification harness (`scripts/ios/sim_mode_m.py`)**: added Simulator-only (`#if targetEnvironment(simulator)`) loopback auto-pair and initial-tab launch arguments (`SimulatorLaunchConfig`) in `LooperKit` / `LooperApp`, alongside a stdlib Python CLI that builds unsigned `LooperApp`, captures per-tab Simulator screenshots, checks process state, and writes `manifest.json`.
- **Native speech dictation in iOS ManagerChat (`SpeechDictationController`)**: added tap-to-dictate / stop-to-insert speech-to-text powered by `SFSpeechRecognizer` and `AVAudioEngine` with graceful Simulator and permission-denial handling.

- **Warm standby ACP session pool & instant turn-stage feedback**: added a
  bounded, spec-fingerprinted `WarmAcpPool` (`looper/agents/runtimes/warm_pool.py`)
  that keeps at most one pre-initialized ACP v1 standby process
  (`initialize` + `session/new` + optional `session/set_model`) per spec
  fingerprint (global LRU cap `max_total=2`, `idle_ttl_seconds=600.0`,
  deduplicated background priming with exponential failure backoff, and clean
  `proc_tree.end` eviction on expiry/death/invalidation/shutdown). Wired fresh
  session adoption into `AcpResidentSession` and `AgyChannel`, and emitted an
  immediate `system/turn_stage` (`prompt_dispatched`) event when
  `session/prompt` is dispatched so streaming listeners get instant turn-ack
  feedback before the first model token arrives.

- **Interactive Artifacts Canvas (`#work`)**: Added a dedicated `Artifacts` (`画布产物`) split-pane tab and inline `"Open in Canvas (vN)"` pills on structured assistant code blocks (`html`, `svg`, `mermaid`, `table`/`csv`/large Markdown tables, and `.canvas` JSON Canvas). Includes strict CSP-hardened `<iframe sandbox="allow-scripts" srcDoc>` isolation, interactive Mermaid/table/JSON Canvas renderers with zoom/pan and filtering/sorting, cross-message version chains (`v1..vN`) with unified line diffs, Point-and-Revise scoped annotations back to the chat composer, local file downloads, and workspace `docs/` saving via `tasks.file_write`.

- **Multi-Repo Workspace Groups (W14-B)**: Projects can now link up to 8 local companion Git repositories (persisted in `system_settings["projects.workspace_groups"]`) with strict symlink/repo-root/alias validation, atomic aligned task worktree provisioning with automatic rollback on partial failure, concurrent cross-repo status & diff aggregation, and dirty-protected cleanup via `/api/v1/workspace_groups/*`. Added a Project Settings Companion Repositories configuration card and a lazy-loaded cross-repo switcher bar inside the Workbench Git & PR panel.

- **RFC 0001-compliant smart tiered model routing, deterministic no-progress Advisor escalation, and 1-click failure-to-eval regression flywheel**:
  - Added deterministic zero-LLM turn complexity classification (`fast` / `standard` / `deep`) and operator-configured Agent Profile resolution backed by `system_settings["routing.smart_tiers"]`, defaulting to `enabled = false` and validating all configured profile IDs against `agent_profiles` (`/api/v1/smart_routing/{get,update,preview}`).
  - Added deterministic no-progress spin-loop detection for repeated normalized error signatures and repeated empty/identical diffs, generating a redacted read-only Advisor consultation brief when tripped (`/api/v1/no_progress/evaluate`).
  - Added local failure-to-eval regression case capture with secret/path redaction and `0600` atomic storage under `<runtime_root>/.local/eval_flywheel/`, plus zero-LLM deterministic contract smoke evaluation (`/api/v1/eval_flywheel/{capture,list,run_smoke}`).

- **Desktop Quick Ask on-demand foreground context snap**: added an opt-in `+ Context` / `+ 附带上下文` chip bar to Quick Ask that captures the previous foreground app (macOS, non-blocking with an 800ms timeout and graceful permission fallback), clipboard text (with automatic secret redaction and 4,000-character truncation), and clipboard image dimensions on demand, attaching only explicitly toggled chips as a structured `[Context Snapshot]` block when sending.

- **Oncall 30s Three-Diagnostics War-Room, Pre-Meeting 5-Min Context Brief & Portable Digital Employee Blueprint**:
  - Added `digital_employees.generate_warroom` (`looper/agents/warroom_and_brief.py`) to concurrently aggregate active System Incidents, EntityWatches, failed/blocked tasks, and inbound events under a strict `<= 30s` `asyncio.timeout` budget with graceful partial degradation into a 4-section stop-loss card (Authenticity, Blast Radius, Root Cause Hypotheses, Stop-Loss Actions) plus copyable Markdown.
  - Added `digital_employees.generate_meeting_brief` to correlate recent tasks, watches, incidents, and open ledger items into a `<= 200`-character TL;DR headline, structured progress/risks/decisions/questions lists, and copyable Markdown.
  - Added `digital_employees.blueprint_export`, `digital_employees.blueprint_import`, and `digital_employees.blueprint_rollback` (`looper/agents/employee_blueprint.py`) for portable `looper-employee-blueprint/v1` (`.looper-employee.json`) bundles with strict redaction of secrets, local paths, personal emails, and private URLs, canonical SHA-256 verification, safe `dry_run=true` default diff preview, and persisted pre-import rollback snapshots.
  - Added lazy-triggered Oncall War-Room, Pre-Meeting Brief, and Portable Blueprint tabs (with mandatory Dry-Run before Apply and dismissible banners) to Digital Employee Studio (`web/src/components/digital-employee-studio.tsx`).

### Changed

- **Bilingual Computer Use settings & approval banner**: wired `useWorkLocale()` across `browser-settings.tsx` and `desktop-approval-banner.tsx` for `中文 / EN` switching, and added a 1-Click Localhost Visual Smoke Preset (`localhost`, `127.0.0.1`, `confirm_each`) plus a macOS Mode C Readiness Checklist in Settings → Browser.

- **Sidebar Settings consolidation & Settings quick search**: collapsed the expanded L1 sidebar Settings list from 22 flat pages into the 5 logical groups (`Models & Providers`, `Roles & Workflows`, `Chat & Channels`, `Knowledge & Guardrails`, `System & Access`), while preserving the collapsed 48px icon rail; added an instant quick-filter search bar in the Settings header matching all 22 pages by id, bilingual title, and description.
- **Digital Employee Hub Learning Diff Banner & Watch Guardrails**: surfaced pending learning proposals in a prominent collapsible Diff banner above Digital Employee Studio with syntax-tinted unified diff rendering and 1-click Approve/Reject actions; added Quick-Start Watch presets (`GitHub PR Watch`, `Command CLI Watch`), an on-demand `Poll Now` action wired to `/api/v1/digital_employees/watches_poll`, and fingerprint-guarded gate approval that verifies watch fingerprints before transitioning and blocks stale approvals on HTTP `409 fingerprint_drifted`.

### Fixed

- **Unused-profile advisory incident de-noising**: ignored non-actionable advisory `warn` status checks (explicit `advisory: true` or unused saved profile warnings) in `incident_recorder.build_incident_payload`, allowing previously opened advisory incidents to auto-resolve on reconciliation while keeping genuine active `warn` and `fail` checks recorded normally.

## [2.15.87] - 2026-12-16

### Added

- **Local CLI Session Importer**: Added `/api/v1/session_import/list` and `/api/v1/session_import/import_session` plus a Work sidebar icon button and `⌘K` Command Palette action to discover and import local `Claude Code`, `Codex`, `Agy`, `Pi`, and `Grok` transcripts into named Looper Manager sessions with full chat history, provenance deduplication, deleted-worktree resilience, and cross-model handoff context.

- **Hybrid iOS CI workflow**: added `.github/workflows/ios-tests.yml` running `LooperKit` Swift 6 unit tests and unsigned `LooperApp` Release archive verification only when `mobile/ios/**` changes, routing to `mac-looper` when online with automatic GitHub Hosted macOS fallback.

- Public zero-login mobile help page at `/ios/udid` (with Apple OTA `Profile Service` `.mobileconfig` one-tap UDID enrollment, `HTTP 301` redirect back to Safari, WebView detection, UDID validator/normalizer, and live phone-to-desktop sync) plus an integrated **iOS UDID Helper** card with QR code generation and macOS USB device detection in **Settings → Mobile Devices**.

- **Desktop global Quick Ask shortcut customization**: allow `Looper.app` users to customize or disable the global Quick Ask shortcut (default `Alt+Space`) via a persistent `ShortcutStore`, live OS re-registration with automatic rollback on conflict (`GlobalShortcutManager`), a dynamic platform-aware shortcut badge in the shell titlebar, and a lightweight shortcut settings popover with presets, key recording, and bilingual conflict feedback.

- **Built-in System Incidents Ledger**: Added the `system_incidents` PostgreSQL table (migration `2750`), deduplicated lifecycle repository (`open` -> `acknowledged` -> `resolved`), non-blocking health-check reconciler, `/api/v1/incidents/{list,summary,acknowledge,resolve}` endpoints, and the Work workbench **Incidents** tab (`#work/view/incidents`) with active count badge.
- **Single-line compact alert bar**: Slimmed `ClaudeCheckBanner` into a single-line compact alert bar showing the primary headline, active incident count, dismiss/restore controls, and a direct link to `#work/view/incidents`.

- **Task multimodal attachments UI**: Connected `tasks.attachments_list`, `tasks.attachment_upload`, and `tasks.attachment_delete` into `WorkFileExplorer` and task `WorkConversation` panes, supporting file picker, clipboard image paste, drag-and-drop upload, image thumbnails, metadata badges, inline preview, download, `@path` chat references, and deletion with zh/en copy.
- **Wide-screen 3-column split preset**: Added a toggleable 1-column / 2-column / 3-column layout preset selector to `WorkSplitPane` (`>=1280px` secondary inspector column with independent tabs and keyboard/pointer resizing), persisted cleanly in `localStorage` with viewport overflow containment.
- **Queued message recall-to-edit**: Added per-item recall buttons to queued messages in `ChatComposer` so an individual staged item can be pulled back into the textarea for editing without losing remaining queued items or the current draft.
- **Subtle account rotation pill**: Added low-profile active/rotated pooled account pills with detailed hover tooltips to `WorkAccountSwitcher` and `WorkStatusBar`, plus an active-in-pool indicator inside the status bar quota popover.

- **Generic `CommandEntityWatchAdapter`**: add a pluggable `EntityWatchAdapter` protocol, normalized `EntityWatchSnapshot`, and operator-configurable `CommandEntityWatchAdapter` (using `asyncio.create_subprocess_exec` and `asyncio.timeout`, with allowlisted environment passthrough, template/stdin target context, typed error handling, `LOOPER_ENTITY_WATCH_ADAPTERS` factory wiring, and automatic 3-strike circuit-breaker integration in `EntityWatchPoller`).
- **ACP `call_mcp_tool` turn-binding & late `rawInput` support**: unwrap lazy-loaded `call_mcp_tool` calls targeting the `looper` MCP server (PascalCase/snake_case keys, dict or JSON-stringified arguments, `mcp__looper__` / `looper__` prefixes, ignoring non-Looper servers) in the Manager turn-binding ledger, and defer `tool_use` emission in `AcpResidentTurn` until `rawInput` arrives in `tool_call_update` (or completion) without double-emitting.

- **Lark single-card in-place replies, >4,000-char folding, and operator DM gate shortcut**: added `looper/agents/channels/lark_single_card.py` and wired it into `LarkChannelAdapter` for 1.5s throttled/coalesced in-place card updates with automatic fallback to normal replies, balanced-fence folding for cards over 4,000 characters, and unambiguous operator DM approval/rejection phrases resolving a single active pending `UserGate` directly.
- **Graceful runtime interrupt RPC (`1.5s` timeout)**: added bounded `asyncio.timeout(1.5)` graceful `turn/interrupt` JSON-RPC handling for Codex app-server sessions and `abort` / `session/cancel` RPC handling for Pi/DSH runner sessions before falling back to force-kill/invalidation.

- **Global 中文 / EN locale switcher and bilingual Work shell**: Added `web/src/lib/i18n.ts` and a compact `中文 | EN` segmented switcher in the Sidebar (with a single `中` / `EN` toggle in the 48px icon rail) plus quick language commands in `Cmd+K`. Unified Sidebar, Sign Out, Work top tabs, Command Palette, and Work workspace panels (Work list, project task tree, User Gates, task rows, task header, and task controls) across pure Chinese and pure English while preserving existing default-locale compatibility.
- **Manager session and stopped-task archiving in Work**: Added a one-click `Archive session` action in the Manager conversation center header (routing `op-<32hex>` operator sessions to `/api/v1/manager_sessions/archive` and other sessions to `/api/v1/operator_chat/update_session`), expanded task center header Archive/Delete controls and project task tree hover Archive buttons to all archivable non-running statuses (`draft`, `init`, `stopped`, `failed`, `cancelled`) via `/api/v1/tasks/archive` (with `/api/v1/tasks/done` 404 fallback), and added a collapsible `Archived tasks` section in `WorkList` with one-click Restore via `/api/v1/tasks/unarchive`.

- **Desktop Super Quick Ask (`Option+Space`)**: target active Digital Employee sessions or create a fresh session inline (`+ New Session`), cycle targets with `Tab`/`Shift+Tab` (when empty) or `Ctrl+Tab`/`Ctrl+Shift+Tab` (anytime), switch across multiple pending gates (`1/N`) with `Approve` (`⌘Y`) and `Reject` (`⌘⇧N`), watch replies live inside the floating HUD (`⌥↵` / Watch mode, up to 30s), and localize all Quick Ask controls in Chinese and English.
- **Actionable macOS Menu Bar Tray**: inspect up to 8 active running tasks in a `Running Tasks` submenu with direct `#work` navigation and nested `Stop Task` actions, and reject pending gates directly from the tray menu alongside `Approve` and `Open Gate`.
- **Presence-Aware Idle & Burst-Coalescing DND**: combine Looper window focus with system idle time (`powerMonitor.getSystemIdleTime()`) to eliminate non-urgent `chat`/`task`/`attention` banner noise while actively working in Looper (`< 60s` idle) while delivering urgent `gate` and `task` alerts promptly when away (`>= 180s` idle) or unfocused, and coalesce burst events per kind over a 15-second window via `NotificationCoalescer`.

- **Prompt Diet & Playbook Decomposer**: Added deterministic Markdown analysis (`looper/agents/prompt_diet.py`), operator-only `/api/v1/prompt_diet/{preview,apply,snapshots,rollback}` endpoints with dry-run defaults and 5-snapshot atomic rollback storage, and a bilingual Prompt Diet & Playbook Decomposer wizard in Settings → Managers (`web/src/components/prompt-diet-wizard.tsx`).

- **All-role mid-turn steer with priority-front queue fallback**: enabled `delivery="steer"` across custom Manager sessions, specialist Managers, Planners, and task conversations, with automatic priority-front queueing (`staged[0]`) and bilingual notice when live mid-turn steer is unavailable or refused.
- **1-click batch PR/CI & review autofix**: added `formatBatchPrAutofixPrompt` and a header `Auto-Fix All (N)` action in `WorkGitPrPanel` that consolidates deduplicated failing CI checks (with truncated log tails) and unresolved review comments into one steer-aware dispatch, with full zh/en localization.
- **Per-context split layout and open file tab persistence**: upgraded `WorkSplitPane` to persist `{ open, ratio, tab }` per context key (`task:*`, `project:*`, `manager:*`) in a bounded 30-entry LRU, and added a closeable open file tab strip to `WorkFileExplorer` with per-context 30-entry LRU persistence and zh/en localization.

- **In-place Digital Employee Hub inside Work (`#work/view/employee`)**: Added a unified Digital Employee Command Center accessible directly from the Sidebar (`数字员工` / `Digital Employee`) without leaving the Work shell. Includes a Digital Employee roster selector, live status summary strip (active Playbooks, active Entity Watches, pending Learning Proposals, Proactive DND status, and Event Triage status), and a 3-tab layout covering Playbooks & Watches, Governance & Noise (with inline Event Triage controls), and Intent Rules.
- **Bilingual Digital Employee governance & 1-click noise/backlog presets**: Localized `DigitalEmployeeStudio`, `ProactiveGovernanceCard`, and `IntentRulesSettings` across `中文` and `EN` via `useWorkLocale()`, and added 3 quick proactive governance profiles (`Quiet`, `Balanced`, `High-Alert`) plus 1-click stale attention backlog horizon preview/confirm controls (`24h+`, `72h+`, `All (1h+)`).

- **Expanded bilingual composer slash commands, fuzzy matching, and categorized `@` mention icons**: extended `ComposerAutocomplete` with full Manager (`/brainstorm`, `/squad`, `/fork`, `/archive`, `/playbook`, `/gates`) and Task (`/steer`, `/autofix`, `/diff`, `/room`) slash commands, Chinese/English fuzzy keyword matching that preserves exact-command Enter submission, automatic mention category inference (`role`, `playbook`, `file`, `project`, `task`), category-specific icons, and a keyboard shortcut hint header.
- **Per-file diff viewed progress tracking and batched `Send & Steer` review dispatch**: added deterministic file-signature viewed tracking persisted in `sessionStorage` with automatic invalidation on patch changes, a `Viewed X / Y` progress badge with `Next unviewed` navigation, a per-file `Viewed` checkbox that auto-advances, and a `Send & Steer` action on `WorkDiffViewer` that steers running tasks with graceful fallback to standard chat delivery.

- **Desktop multi-window pop-out registry and Web pop-out triggers**: added a keyed `PopoutRegistry` and LRU-32 `PopoutBoundsStore` in Looper Desktop with same-origin `?popout=1` interception, shared server session partitions, and notification focus suppression across popped-out windows, paired with a reusable `<PopoutButton />` trigger mounted in the User Gates header and Live Preview toolbar (with browser `window.open` fallback).

- **Autonomous EntityWatch exponential-backoff poller & PR auto-enroll**: added `EntityWatchPoller` with bounded exponential backoff (`180s` to `3600s` cap, resetting on actionable change), automatic `RESOLVED` transitions for merged/closed PRs, human-commit takeover auto-pause, CI/review `InboundEvent` dispatch with bot allowlist filtering, the operator-only `POST /api/v1/digital_employees/watches_poll` endpoint, and best-effort `watch=true` PR auto-enrollment in `tasks.pr_create`.

- **Global quota and live pulse status bar**: Added `<WorkStatusBar />` at the bottom of the workspace shell to display live per-runtime OAuth login pool headroom pills (`AGY`, `Claude`, `Codex`, `Grok`) with color-coded health dots, an upward quota details popover supporting 1-click per-account usage refresh, 1-click cooldown clearing, and navigation to `#settings/providers`, plus right-side waiting User Gates pulse navigation (`#work/view/gates`), global quota refresh, and quick `中文 / EN` locale toggle.
- **Pop-out focus chrome (`?popout=1`)**: Opening any workspace URL with `?popout=1` now hides the outer `<Sidebar />` and `<WorkTopTabs />` chrome so focused pop-out task, gates, and preview windows maximize usable viewport space while keeping the compact bottom status bar.

- **NAT-friendly GitHub pull sync & deterministic human correction capture**: added read-only incremental cursor-based GitHub issue/PR synchronization (`looper/agents/github_pull_sync.py`) routing normalized events through `inbound_bus` without requiring public webhooks, and deterministic human correction capture (`looper/agents/correction_capture.py`) that strips volatile task tokens and credentials, attaches mandatory provenance, persists strictly `PENDING` learning proposals, and runs Rule-of-Three repeat-correction detection.

- **Autonomous Digital Employee maintenance daemon**: Added `DigitalEmployeeMaintenanceDaemon` wired into `LedgerReconciler`'s background loop to run zero-LLM Work-Ledger SLA patrol (`HEARTBEAT_OK` silent fast-path, audit recording on overdue items) every 15 minutes and deterministic, undoable working-scratchpad Tidy-up every 24 hours, independent of `ledger.enabled`.

- **Workstation Super Command Palette 2.0 (`⌘K` / `Ctrl+K`)**: upgraded `CommandPalette` with full Chinese/English (`zh` / `en`) copy via `useWorkLocale()`, a top high-priority Waiting Gates group when user approvals are pending, a Quick Actions group (one-click language toggle, refresh all pooled OAuth account quotas, and fast jumps to User Gates, Work Ledger, Schedules, and Provider Login Pool), an Account Pool group displaying runtime badges, remaining quota percentages, and direct cooldown clearing, plus fuzzy-searchable Digital Employee Playbooks with graceful fallback when optional endpoints are empty or unavailable.

- **Workspace terminal error-to-agent bridge, Grok CLI resume, and worktree app launcher**: `WorkTerminalDrawer` now extracts recent ANSI-stripped error blocks (`extractTerminalErrorSnippet`) or active selections to send directly to the task agent (via `onSendToAgent`, mid-turn steer with queued `sendChat` fallback, or clipboard fallback), adds `grok --continue` support to `buildCliResumeCommand`, and provides one-click **Copy Path** and installed local app launching (`listApps` / `openPath`) with bilingual `zh-CN` / `en` labels.

### Fixed

- **Mobile pairing & remote connectivity hardening**:
  - Allow tunnel and custom reverse-proxy `public_url` override hostnames through `request_guard` when configured via `mobile_devices.pair_create`, `mobile_devices.udid_watch_create`, or saved at server startup so iPhone connections over Cloudflare Tunnel or Tailscale Serve are no longer rejected with HTTP 403.
  - Surface `loopback_only` in `remote_access.status` and `mobile_devices.pair_create`, label loopback endpoints `Local Simulator Only` with an actionable warning in Settings -> Mobile Devices, warn when Bonjour is paused on `127.0.0.1`, and add clickable endpoint pills in the iOS UDID QR helper when multiple non-loopback endpoints exist.
  - Return a distinct HTTP 403 `private_lan_http_disabled` error with remediation guidance for plaintext private LAN mobile requests while preserving `https_required` for public plaintext HTTP; publish `"tls": true` in `server-address.json`, support `[server] tls_self_signed = true` in `ops/server.toml`, and probe TLS listeners over `https://` in `looper service`.
  - Add fast authenticated `GET /api/mobile/ping` for mobile endpoint probing, include explicit `ek=` endpoint kinds and self-signed host pinning in `looper://pair` URIs, emit `port`, clean `host`, and full 64-hex `fp` in Bonjour TXT records, prioritize physical LAN interfaces over VPN tunnels in `discover_lan_ipv4_addresses()`, and automatically regenerate self-signed certificates when the host's LAN subnet changes.

- **iOS LAN-only endpoint probe timeout**: `ConnectionManager.resolveReachableEndpoint` now uses the full remote probe timeout budget (`remoteProbeTimeoutSeconds`, `10 s` default) instead of the `800 ms` fast-failover ceiling when a server profile has only `.directLAN` endpoints (such as local Wi-Fi or Tailscale CGNAT without a remote/relay fallback), preventing legitimate DB-backed `/api/mobile/bootstrap` responses from failing with `Probe timed out after 800ms`. Profiles with remote or relay fallbacks retain the `800 ms` fast-failover LAN probe budget.

- **iOS native client connectivity, protocol & state machine reliability**:
  - Added smart scheme-less URL normalization (`192.168.x.x:8767`, `*.local:8767`, Tailscale `100.64/10`, and public domains), physical-iOS loopback protection (`127.0.0.1` / `localhost` / `::1`) with actionable LAN/Tunnel guidance, and automatic reconnect on active server endpoint mutations.
  - Enabled `NSAllowsArbitraryLoads` alongside `NSAllowsLocalNetworking` for `LooperApp` and `LooperShareExtension` so Tailscale CGNAT `100.64.0.0/10` LAN HTTP is not blocked by CFNetwork ATS while application-layer validation still strictly rejects public plaintext HTTP, and mapped `private_lan_http_disabled` to a dedicated actionable message.
  - Implemented real mDNS SRV resolution (`DNSServiceResolve`) in `NetworkBonjourBrowser`, eliminated `.local.local` hostname duplication, and preserved full 64-hex TLS certificate fingerprints when selecting a Bonjour host.
  - Switched multi-endpoint reachability probing to lightweight `GET /api/mobile/ping` (with automatic `404` fallback to `/api/mobile/bootstrap`), raised the default LAN probe timeout from `0.8s` to `3.5s`, and fixed relay hysteresis so foreground resolves stay on Relay without stalling on unreachable LAN probes until background promotion probes succeed or Relay fails.
  - Fixed `controlTask` to call `/api/v1/ops/task_control/<action>` and `listSchedules` to call `/api/v1/schedule_admin/list` directly.
  - Fixed lock-screen Gate approvals to pass `option` only when `agenda_item` is present (preventing HTTP 400) and surface lock-screen decision failures via an immediate local notification.
  - Fixed `LooperStore` SSE lifecycle tracking (`isEventStreamActive` + generation counter), auto-started inactive SSE on `refreshBootstrap()`, and avoided `.active -> .inactive -> .active` foreground churn from transient system sheets.
  - Added `ek=` endpoint-kind parsing in `PairingURI` while preserving self-signed TLS pins on `.directPublic` custom domains / MagicDNS endpoints, routed `looper://task/<taskId>` and `looper://gates` deep links without pairing errors, fixed Manager chat forced/resume history refresh and session switcher filtering, and surfaced `system.event` / `task.event` refusal and error replies visibly.

- **L1/L2 navigation hierarchy for Digital Employee and Settings**: Promoted `Digital Employee` (`#employee`, `#employee/governance`, `#employee/intents`) to a standalone top-level L1 page with its own matching top L2 tab bar (`Playbooks & Watches`, `Governance & Noise`, `Intent Rules`) and removed `WorkTopTabs`, `WorkList`, and redundant Studio collapse chrome when viewing Digital Employee or Settings; unified `⌘,` and `⌘K` Settings navigation to top-level `#settings/*` with automatic redirects from legacy `#work/view/employee` and `#work/view/settings/*` hashes; eliminated sidebar width jumps across L1 transitions, made the collapsed 48px rail Settings icon open Settings directly, and localized sidebar Settings labels across `zh`/`en`.

- **Nested session pooled OAuth credential resolution**: normalize nested Manager (`manager-sessions/<digest>`), Task Manager (`task-managers/<task_id>`), and Explorer (`explorer-homes/<agent_id>`) session roots back to the top-level `<runtime_root>/.local/accounts` vault during pooled credential staging and CAS refresh write-back across Agy, Codex, and Grok runtimes.

- **>97% quota usage new-session dispatch guard & resident session affinity**: refuse dispatching new sessions (and failover sessions) to pooled or unpooled OAuth accounts whose active unreset quota window exceeds 97% utilization, prefer lower-utilization pooled accounts within equal priority, block silent fallback to unpooled host credentials when all pooled accounts are unavailable, preserve sticky pooled-account affinity for already-started Manager/Planner/Task Manager sessions, and mirror the healthiest active pooled account's window into legacy `provider_limit_windows`.
- **Pooled Codex/Grok session home fork false positives & banner clamping**: tag pooled Codex/Grok staging and synced session homes with `.looper-pooled-account` so `linked_login.inspect_homes` never deletes pooled credentials or reports false host-login forks on restart, summarize >3 linked-login problems concisely, and report `OK (managed by account pool)` in `self_check` when OAuth providers are backed by active pooled accounts.

- **Channel outage monitor false positives on journal replay**: Mark short-circuited replays of already-recorded terminal answer delivery failures (`attempted=False`) and pending outbox receipts so `ChannelAdapter.record_envelope_delivery` does not report a fresh channel outage after a server restart.

- **Desktop and web viewport scroll lock**: Lock `html`, `body`, and `#root` to the viewport with `overflow: hidden` and `overscroll-behavior: none`, establish `position: relative` containment across the shell, sidebar, and route scroll panes so screen-reader-only (`position: absolute`) nodes cannot stretch root document height, and re-layout Electron `WebContentsView` bounds across maximize and full-screen transitions.

- Provider login pool quota bars now preserve the `Claude` segment in `agy_claude_and_gpt_models_*` labels (`Claude and GPT Models 5h / Weekly` instead of `And Gpt Models`), sort primary `Gemini Models` windows ahead of secondary 3P pools, default to intuitive remaining-quota percentages alongside used percentages with a persisted Remaining/Used toggle, auto-refresh stale snapshots on mount, show remaining quota hints in the Work composer account switcher, and expand the Antigravity Accounts panel by default in Settings → Providers.
- Fixed Grok multi-account pool hosting to parse issuer-keyed `auth.json` entries (`https://auth.x.ai::*`) and run isolated `grok login --oauth` / `--device-auth --leader-socket` flows (without Codex's `-c` flag) while avoiding PATH wrapper shims; added SSRF-checked loopback OAuth callback URL replay and callback-free device-code login for Codex and Grok in the provider pool UI; added model-free live quota polling for Codex (`wham/usage`) and Grok (`billing?format=credits`).

### Changed

- **Dashboard and User Gates bilingual i18n**: localized the Dashboard (`DashboardPage`, `DashboardGates`, `StatusCard`, `CostGuardSummary`, `TaskQualitySection`, `MetricsAlertsControl`) and User Gates (`GatesPage`, `GateReply`) pages with full Simplified Chinese and English parity via `web/src/lib/i18n.ts`, defaulting to English in non-Chinese locales so existing browser and unit tests remain green.

## [2.15.86] - 2026-12-15

### Added

- **Process-isolated multi-account credential staging & zero-kill live hot-switch**:
  - Isolated per-account `0700`/`0600` credential staging directories and Compare-And-Swap (CAS) token refresh write-back across all four OAuth login pool runtimes (`agy`, `claude-code`, `codex`, and `grok`), ensuring concurrent processes never clobber sibling accounts or host global credentials.
  - Durable per-Agent-Profile account bindings (`provider_pool.bind_profile_account`, `provider_pool.profile_bindings`) and durable per-session account pins persisted via `system_settings` with strict `session_pin > profile_binding > quota_pool` precedence.
  - Zero-kill targeted resident session hot-switch when pinning a session's OAuth account (recycling only idle target handles or deferring busy sessions to the next turn boundary without interrupting unrelated sessions or tasks).
  - Compact inline `<WorkAccountSwitcher />` pill in the chat composer toolbar and per-Profile default account binding plus one-click host login snapshot controls in Settings → LLM Providers.

- **Multi-Model Brainstorm Room (`多模型脑暴圆桌`)**: added database migration `2740` (`brainstorm_rooms`, `brainstorm_messages`), RFC 0001-compliant brainstorm engine (`looper/agents/brainstorm.py`), operator-only `/api/v1/brainstorm/*` endpoints, and the Work header `<WorkBrainstormModal />` workspace supporting 2–4 configured Agent Profile seats, blind parallel Round 1 proposals, Round 2 cross-critique, `@seat` / `@all` follow-ups bounded by hop and USD budget caps, Moderator consensus synthesis, confined ERD file export under `<work_dir>/docs/`, and 1-click governed task conversion.

- **Unified Digital Employee consolidation engine & legacy session continuity**: Added the operator-only `digital_employees.consolidate_managers` API (`dry_run=true` by default) to idempotently compile scenario Managers into on-demand Playbooks on the primary Digital Employee, migrate task templates, routing rules, chat bindings, owned triggers, routing aliases and active Work Ledger items, normalize legacy default names, and non-destructively retire consolidated instances without deleting chat or task history. Updated the Work sessions sidebar to seamlessly aggregate non-empty legacy scenario sessions alongside unified sessions while creating new sessions on `manager`, and added a one-click preview-and-apply consolidation panel in Settings → Managers.

- **Workbench session rename, archive, and restore across all session types**: added `POST /api/v1/operator_chat/update_session` (backed by `system_settings["chat.session_prefs"]` with transactional read-modify-write) and optional `title`/`state` fields on `operator_chat.sessions`, plus unified inline rename, hover archive controls, and a collapsible archived-sessions drawer in the Work sidebar covering named `op-*` operator sessions, legacy `session-*` web threads, external channel threads, and historical `manager-*` sessions.

- **Isolated multi-AGY OAuth login & switcher flow**: `provider_pool.oauth_start` now accepts `mode: "browser" | "code"` (defaulting to isolated browser loopback login `agy login` without `--no-browser`), adds `provider_pool.oauth_submit_code` with piped stdin for headless `--no-browser` authorization-code login, auto-extracts account email/name from local JWT `id_token` claims (falling back to `AGY Account #N`), exposes a 3-way AGY enrollment bar with code submission and newly added account highlighting in Settings → Providers, and adds `+ 登录新账号` / `+ 导入本机登录` quick actions directly inside the composer `WorkAccountSwitcher` dropdown.

- **Bilingual i18n foundation & Looper Desktop native shell localization**: added the shared `web/src/lib/i18n.ts` locale hook/storage/event foundation (`looper.locale` / `looper:locale-change` / desktop bridge sync) and full Chinese/English bilingual support across `Looper.app` (persisted in `appearance.json`, synchronized via `looper-desktop:set-locale`, with `语言 / Language` switching in the macOS application menu, service dropdown, and tray menu, plus dynamic localization of `shell.html`, `quick-ask.html`, `pair.html`, and `offline.html`).

- **First-class archival for non-active tasks and Settings Manager session archival**:
  - Added `tasks.archive`, `tasks.unarchive`, and `tasks.archived_list` operator-only `/api/v1` endpoints backed by `system_settings` (`tasks.archived`), allowing `stopped`, `draft`, `init`, `failed`, `cancelled`, and `completed` tasks to be archived while preserving their real status, git history, logs, and lessons (active tasks or tasks with a live Planner are rejected with `409 conflict`).
  - Excluded archived tasks from `overview` (`attention`, `ready`, and `draft` counts) and from `work_list` open/ended sections so archived stopped/draft/ready tasks no longer clutter active work lists or attention counts.
  - Added `Archive` / `Unarchive` actions and an `Archived` badge to the `TaskDetail` header for non-active tasks, and added session archive/restore controls plus a collapsible `Archived sessions` section to the Settings `ManagerSessions` panel.

### Changed

- **Agent communication flow and front-desk/back-office boundary documentation**: added the comprehensive Chinese architecture guide (`docs/architecture/agent-communication-flow.zh-CN.md`) covering front-desk vs. back-office responsibilities, end-to-end sequence and data-flow diagrams, the six-stage message lifecycle verified against source modules and PostgreSQL tables, and a communication primitives reference, linked from `docs/architecture/agent-system.md`.

- **Workstation project task tree & self-contained in-place shell**: clicking a project in the Work left sidebar now expands a lazy-loaded, paginated task tree directly beneath that project (with independent chevron toggle and persisted expanded state) while rendering the project page in-place inside the Work center pane (`#work/project/<id>`). Top tabs (`会话 | 概览 | 任务 | 账本 | 定时 | 消息流 | 记忆 | 意图`), Command Palette (`⌘K`) navigation, and internal links across Work (`#projects/...`, `#tasks/...`, `#schedules...`, `#ledger...`, `#gates...`, `#history...`, `#settings...`, `#dashboard`, `#messages...`, `#memory...`, `#intents`) now route in-place under `#work/...` with mobile-safe horizontal scrolling (`overflow-x-auto`) while preserving direct top-level hash deep links.
- **Unified Work left sidebar hierarchy, User Gates module & draft task management**:
  - Unified `WorkList` typography (`11.5px` section headers, `12.5px` row titles, `11px` metadata), soft neutral active highlight (`bg-muted/85`), and explicit `前台协同` (`会话`, `待确认门禁`) vs `后台执行` (`项目`, `后台任务`, `最近完成`) visual grouping.
  - Moved `User Gates` into the Work left sidebar as `待确认门禁` (`WorkUserGates`) and slimmed the global `Sidebar` primary navigation to `Work 工作台` only (plus `⌘K` search, attention pill, Settings, theme switcher, and Sign out).
  - Fixed unstarted draft/init tasks being misclassified as active (`workAttention` now classifies them as `"unstarted"` in a dedicated collapsible `未启动草稿` group) and added hover/focus-accessible archive (`/api/v1/tasks/done`) and delete (`deleteTask`, 1-click for `draft`, inline confirm for non-draft) actions in `WorkList`, task center headers, and `WorkControls`.
- **Stable Work left sidebar**: `fitWorkColumns` protects `WORK_LEFT_COLUMN.min` whenever the left pane is open (even when the right detail column is closed), `LIST_IN_FLOW` drops to `640px` for split-screen desktop windows, and the `收起左栏` button moves into `WorkList`'s own top-right header bar to prevent accidental collapses next to center titles.
- **Unified warm low-glare Light default across web and desktop**: defaulted unset theme preferences to `"light"` across `web/` and `desktop/`, replacing stark white/black surfaces with warm paper ivory (`#f1f0ec` / `#f9f8f5`) in light mode and soft graphite (`#151518` / `#19191d`) in dark mode.

- **Real-time ACP streaming and workspace hook scan caching**: resident ACP sessions now stream `text_delta` and `thinking_delta` `stream_event` updates per chunk instead of buffering until turn completion, and Agy's `workspace_hooks_refusal` caches clean descendant scans with stat-based immediate invalidation to eliminate multi-second per-turn preflight stalls.

- **Bilingual Settings hub & core settings panels (zh/en)**: Added the standard `web/src/lib/i18n.ts` locale runtime (`looper.locale`, cross-tab storage sync, and desktop bridge propagation), bilingual labels and descriptions for every Settings page (`SETTINGS_PAGES` + `SETTINGS_GROUPS`), a top-bar `界面语言 / Interface Language` (`中文 (简体)` / `English`) segmented switcher and grouped section navigation in `SettingsPage`, and complete zh/en localization across the Engine failure handling, Workbench Keyboard Shortcuts, Chat settings, and Role Editor panels.

- **Bilingual (zh/en) localization for Message Stream, Memory, Intents, Ledger, and Agent History**: added `web/src/lib/i18n.ts` and localized all user-visible labels, filters, actions, dialogs, status badges, and empty/error states across `MessageStreamPage`, `MemoryPage`, `IntentsPage`, `LedgerPage`, and `AgentHistoryPage` with reactive locale switching and test coverage.

- **Bilingual (zh/en) localization for Schedules, Tasks, and Project pages**: Added the shared `looper.locale` i18n helper and localized all visible labels, filters, status badges, run history details, and dialogs across `SchedulesPage`, `TasksPage`, and `ProjectPage` (plus their schedule, workspace, and project settings subcomponents), defaulting to `"zh"` for Chinese browser locales and `"en"` otherwise.
- **Archive and restore for stopped tasks**: Added one-click `Archive` / `归档` and `Restore` / `恢复` actions with an `Archived` / `已归档` toggle view on `TasksPage` and the `ProjectPage` task overview card for `stopped`, `draft`, `init`, `failed`, `cancelled`, and `completed` tasks, with graceful fallback to `/api/v1/tasks/done` on 404.

## [2.15.85] - 2026-12-15

### Added

- **All-employee scoped Work Ledger**: extended ledger storage, service (`looper/agents/ledger.py`), Manager tool scoping (`looper_ledger_add` / `looper_ledger_update`), and `POST /api/v1/ledger/summary` to accept an optional `manager_id` (defaulting to `"default"` for full backward compatibility) so specialist Digital Employees (`manager-*`) each maintain an isolated Work Ledger (`open / blocked / waiting_external / done`).
- **One-click proactive governance preset & audited stale attention bulk-ack**: added `POST /api/v1/proactive_delivery/apply_preset` (`digital_employee_balanced` / `quiet_only` with configurable quiet hours, daily DM cap, morning brief, event triage, session routing, inbound coalescing, mid-turn input, and `dry_run` preview) and `POST /api/v1/attention/acknowledge_stale` (audited bulk acknowledgement of stale ackable attention items without deleting underlying tasks or gates), with read-only mobile scope denials and `operation_levels.json` entries.
- **Governance CLI subcommands (`loopercli`)**: added `loopercli intent-rules list|add|update|delete`, `loopercli triage-settings get|set`, `loopercli proactive-preset apply`, and `loopercli attention ack-stale`.
- **Dashboard governance UI**: added `ProactiveGovernanceCard` and `IntentRulesSettings` to **Settings → Chat**, and replaced the stale event-triage notice in subscription scheduling with live `triage_settings` controls.

- **Digital Employee Core Engine (migration 2710)**: added on-demand Playbooks with budgeted turn matching and safe built-in role templates (`read_only_investigator`, `pr_review_guardian`), exclusive Manager-owned schedule/webhook trigger bindings, durable `EntityWatch` state machines with 3-strike circuit breakers, human-takeover auto-pause, bot allowlist filtering, and fingerprint-guarded action gates (`409 fingerprint_drifted`), L0-L3 trust graduation policies with high/critical stakes clamping and auto-demotion, bounded zero-tool working-scratchpad Tidy-up/Undo, the `/api/v1/digital_employees/*` API domain, and the Digital Employee Studio panel in Manager settings.

- **Unified InboundEvent Bus, GitHub Connector & Diff-Gated Self-Learning Flywheel (migration 2720)**: added `inbound_event_log` and `learning_proposals` tables, the Global Routing Phase 3 `InboundEvent` bus with idempotent deduplication, anti-self-loop guards, monotonic capability ceiling intersection, and `EntityWatch` bot-allowlist/human-takeover enforcement; a native GitHub Issues/PR bidirectional connector with constant-time HMAC-SHA256 signature verification and deterministic PR action fingerprints; a Diff-gated self-learning flywheel with `base_sha256` drift protection (`409 conflict`) and atomic Playbook version bumps; the `/api/v1/inbound_bus/*` and `/api/v1/learning_proposals/*` API endpoints; and lazy-loaded Event Bus and Learning Proposal Diff review tabs in Digital Employee Studio.

- **Desktop native macOS window management and menu bar**: persist and clamp main window bounds across display configurations, add tear-off multi-window pop-out (`window.looperDesktop.popOutWindow` and `Cmd+Shift+N`) sharing server auth and TLS pinning, and install a standard macOS application menu (`Looper`, `Edit`, `View`, `Window`).
- **Actionable Menu Bar Tray and presence-aware quiet notifications**: show an amber attention badge when items need the operator, list top pending user gates with direct `Approve` / `Open in Looper` actions, running task count, and server switcher in the Tray menu, and suppress OS notification popups when a focused Looper window is already viewing the matching `#work`, `#gates`, or `#tasks/<id>` route.
- **Upgraded `Option+Space` Quick Ask floating command bar**: support selecting default Manager, specialist Managers, or active task Planners, pasting clipboard images or dragging local files as attachment chips, previewing the target's recent 3 messages, acting on the top pending gate inline (`Open` / `Approve` / `Quick Reply`), and launching direct tasks via `Cmd+Shift+Enter`.

- **iOS Mobile M3 Workspace, Manager Sessions & Mode M Simulator Driver**:
  - Enriched direct APNs push payloads (`looper/agents/mobile_push.py`) with Mode C `desktop_approval` builder, `task_id` / `step_key` / `apns-collapse-id` metadata on `gate_opened`, silent cross-device dismissal payloads (`content-available: 1` + `dismiss_entity_id`) on Gate/Cost Hold/Desktop approval resolution, and `mobile_devices.test_push` (`/api/v1/mobile_devices/test_push`) plus explicit read-only device denials for desktop approvals and manager session mutations.
  - Extended `LooperKit` (`MobileModels`, `LooperAPIClient`, `LooperStore`) with typed `/api/v1/*` APIs for Managers, Manager Sessions, session forking, mid-turn `steer` delivery, task Diff / Files / Git & PR inspection, Mode C desktop approvals, cost hold release, test push, unified `202 needs_confirmation` handling (`ConfirmationChallenge` + `confirmAction`), and periodic 20s direct-promotion probing via `EndpointHysteresisTracker`.
  - Upgraded `LooperApp` SwiftUI views with a Manager & Session switcher sheet, session Fork and live Steer toggle chip in `ManagerChatView`, a 4-tab `TaskWorkspaceDetailView` (Control / collapsible Diff / Files preview / Git & PR with 1-click CI fix), Mode C Desktop Approval & Cost Hold cards plus unified `202 needs_confirmation` sheet in `InboxView`, and hysteresis status + test push trigger in `ServersView`.
  - Added `mobile/ios/scripts/simulator-driver.py` (`build`, `boot`, `launch`, `screenshot`, `smoke`) for reproducible Mode M iOS Simulator verification.

- **iOS M4 Lock-Screen Approvals, Voice Dictation, App Intents & Ops Monitor**: Face ID-authenticated lock-screen interactive APNs approvals (`GATE_DECISION` / `DESKTOP_APPROVAL`) with background HTTP decision routing and cross-device notification/badge clearing, native `SFSpeechRecognizer` voice dictation pill in Manager Chat and Task Workspace composers, Siri/Shortcuts `AppIntents` (`AskLooperIntent` & `CheckPendingGatesIntent`) plus `LooperShareExtension` (`looper://share?...` handoff), and a Provider Pool / Schedules / Webhooks Ops Monitor in `ServersView`.

- **Full-role mid-turn `delivery=steer`**: lifted the `DEFAULT_MANAGER_ID` restriction in `looper/agents/mid_turn_input.py`, `operator_chat.send`, and `#work` manager conversation hooks so specialist Managers (`manager-*`) and task roles inherit mid-turn `steer` and `queue` when enabled while preserving default-off behavior.
- **Quick Squad & 3-field custom Agent launch (`/api/v1/quick_squad/*`, `/api/v1/profiles/list`)**: added backend domain endpoints (`quick_squad.launch`, `quick_squad.presets_list`, `quick_squad.presets_save`, `quick_squad.presets_delete`, and dynamic `profiles.list`) plus a `#work` Quick Squad modal supporting 3-field single custom Agent creation, starter templates, saved custom presets, and RFC 0001 dynamic Agent Profile selection.
- **`#work` live `AgentRoom` topology and operator directive panel (`/api/v1/tasks/room_post`)**: added a live `AgentRoom` tab and split-pane inspector in `#work` showing active role topology pills (`Planner`, `Worker`, `Reviewer`, custom squad roles), filtered room messages, and an `@role` / `@all` operator directive composer.

- **Multi-tab xterm.js PTY terminal drawer**: replaced the plain-text terminal output pane with `@xterm/xterm` and `@xterm/addon-fit` supporting multiple shell tabs, one-click `Resume Agent CLI` tabs, clear/copy toolbar actions, `ResizeObserver` fit, and desktop PTY `resize` propagation in `DesktopTerminalManager`.
- **Optimistic-lock workspace file editing (`tasks.file_write`)**: added `POST /api/v1/tasks/file_write` with strict worktree confinement, symlink/traversal and binary rejection, 1 MiB UTF-8 size cap, SHA-256 optimistic concurrency checks (`409 conflict` with `current_sha256`), atomic temp-file replacement, and inline `Edit` / `Save (⌘S)` / conflict reload controls in the file explorer.
- **Persisted split-pane workbench and pop-out action**: persisted `WorkSplitPane` open state, split ratio, and active inspector tab per task in `localStorage`, and added a header pop-out action using `looperDesktop.popOutWindow` with a browser `window.open` fallback.

- **Task multimodal workspace attachments**: Added operator-only `tasks.attachments_list`, `tasks.attachment_upload`, and `tasks.attachment_delete` endpoints (`/api/v1/tasks/attachments_list`, `/api/v1/tasks/attachment_upload`, `/api/v1/tasks/attachment_delete`) that materialize base64 images, PDFs, and log/text bundles (up to 10 MiB decoded) as read-only (`0o444`) files with SHA-256 metadata under a confined `.looper-attachments/` workspace directory (`Path.resolve()` confinement and `O_NOFOLLOW`) so Planner, Worker, and Reviewer CLIs can read them directly.
- **Mode A controlled domain cookie import**: Added operator-only `browser.cookie_import_validate`, `browser.cookie_import_save`, `browser.cookie_import_list`, and `browser.cookie_import_clear` endpoints with explicit non-wildcard domain allowlist validation, `0o600` per-domain storage under the runtime data directory, and redacted metadata-only responses that never echo raw cookie values.
- **Customizable keyboard shortcut center**: Added a central Workbench shortcut registry (`web/src/lib/shortcuts-registry.ts`), `localStorage` override persistence, conflict detection, reset-to-defaults, and the Settings → Shortcuts panel (`#settings/shortcuts`).
- **Opt-in Web Speech composer dictation**: Added a self-contained `VoiceDictationButton` (`web/src/components/voice-dictation-button.tsx`) with `SpeechRecognition` / `webkitSpeechRecognition` support, graceful unavailable fallback, and opt-in wiring on `ChatComposer`.

- **Inter-Employee Collaboration Protocol, Quiet Work-Ledger Heartbeat, Host Connector Credential Vault & Rule-of-Three Detector (migration 2730)**: added `employee_collab_requests`, `host_connector_credentials`, and `ledger_heartbeat_runs` tables; typed cross-employee collaboration (`question` with `hop_depth <= 2` and self-loop guard, `handoff` refusing `worker` tier with 403 `forbidden`, `status` logged without target LLM wakeups, and monotonic capability intersection); quiet `HEARTBEAT_OK` / `ESCALATED` Work-Ledger SLA patrol; host-managed encrypted connector credential vault with redacted hints and fail-closed per-manager authorization (`allow` / `ask` / `deny`) without exposing raw secrets or ciphertext; Cursor "Rule of Three" repeat-correction detector flagging candidates with `promote_to_deterministic_rule`; operator-only `/api/v1/employee_collab/*`, `/api/v1/connector_vault/*`, `/api/v1/ledger_heartbeat/*`, and `/api/v1/learning_proposals/rule_of_three` endpoints; and lazy-loaded collaboration/heartbeat and host credential vault tabs in Digital Employee Studio.

- **iOS Live Activities, Dynamic Island & APNs `liveactivity` Builder**: Added `build_live_activity_payload`, `liveactivity_headers`, and `send_live_activity_update` in `looper/agents/mobile_push.py` targeting registered `live_activity_tokens`, paired with shared `LooperTaskActivityAttributes` and the embedded `LooperWidgetsExtension` target rendering Lock Screen and Dynamic Island task progress with amber `Needs You` badges.
- **iPad Adaptive Split View, Mobile File Quick-Edit & Diff Line Comments**: Upgraded `LooperApp` with an adaptive `NavigationSplitView` sidebar on regular-width iPad screens, extended `LooperKit` with optimistic-lock `writeTaskFile` (`POST /api/v1/tasks/file_write` with typed 409 SHA-256 conflict handling) and `sendTaskDiffComment` (`POST /api/v1/ops/task_instruct`), and added `Edit / Save` + 409 reload conflict alerts and tap-on-diff-line comment sheets in `TaskWorkspaceDetailView`.
- **Fast-Boot `/api/mobile/bootstrap` Enrichment**: Backward-compatibly added `pending_desktop_approvals_count`, compact `managers` summaries, and per-task `has_pr` / `changed_files_count` metadata to `/api/mobile/bootstrap` and `MobileBootstrapResponse`.
- **Mode M iOS Simulator Normalized AX-Tree & Incremental Delta Driver**: Extended `mobile/ios/scripts/simulator-driver.py` with `normalize_ax_tree` (deterministic `@e1..@eN` refs capped at `<=500` nodes), `diff_ax_snapshots` (`--delta` mode), and `ax-tree`, `open-url`, `tap`, `type`, and `walkthrough` subcommands.

- **Native Multi-Profile Cross-Review & Arbiter Orchestrator**: added the deterministic finding deduplication and consensus synthesis engine (`looper/agents/cross_review.py`) with normalized path/line-range (±3) clustering, typed verdicts (`approved`, `changes_requested`, `needs_human`) bound to `head_sha` with fingerprint drift guards, and settings-backed preset CRUD strictly referencing configured Agent Profile IDs (RFC 0001 compliant); exposed operator-only `/api/v1/cross_review/{presets_list,presets_save,presets_delete,evaluate_findings}` endpoints with mobile read-only write denial; and added the reusable Workbench `WorkCrossReviewCard` component (`web/src/components/work-cross-review-card.tsx`) with dynamic profile selectors, grouped consensus badges, and one-click blocking fix dispatch.

### Fixed

- **Dismissible self-check banner and TTADK severity/fix formatting**:
  - Split TTADK self-check `detail` and `fix` cleanly so actionable fix instructions are reported in `fix` instead of leaving `fix` empty, and downgraded TTADK auth/launcher failures on saved profiles with no active role, manager, or task references from `fail` to `warn`.
  - Fixed empty `fix` rendering (`To fix: .`) and duplicate trailing periods in the dashboard self-check banner, and added per-alert and bulk dismiss controls persisted in `localStorage` by alert fingerprint (`id:status:detail`) with a compact one-click restore bar.

### Changed

- **Workstation V3 — Attention-First UI, Full Module Collapsibility & Unified Digital Employee Sessions**:
  - Retired the legacy "管家" label and multi-manager roster in Work in favor of a single unified **数字员工** session list (`会话`), with an icon-only `+` button and `N` shortcut for starting a new session and the full-width "新建任务" button removed from the Work list.
  - Merged `Tasks`, `Ledger 账本`, and `Schedules` into compact top Work tabs (`会话 | 任务 | 账本 | 定时`) while preserving `#tasks`, `#ledger`, `#schedules`, and `#projects/<id>` hash deep links, and moved `项目` (with its `+` project dialog) into the Work left pane.
  - Added drag-resizable global sidebar width (`168px`–`300px`, persisted in `looper.sidebar.width`) and a `48px` single-column icon-only rail (`⌘B` / `Ctrl+B` or drag `< 112px`), defaulting to the `48px` rail on Work pages unless explicitly expanded.
  - Made every Work module independently collapsible with `localStorage` persistence (`looper.work.leftCollapsed` with `⌘\`, left pane sections `会话`/`项目`/`进行中`/`最近完成`, right `WorkAttention` and `任务详情` hidden by default, and all task detail cards wrapped in collapsible summary sections).
  - Streamlined Work conversation toolbars to crisp icon-only buttons, refined the chat canvas to centered editorial prose with a soft neutral user pill and floating `rounded-2xl` composer card, and updated the desktop shell to land directly on `#work` with a quiet titlebar pill gated on waiting user gates.

## [2.15.84] - 2026-12-15

### Added

- **Event-Driven Webhook Gateway**: Added inbound HMAC-SHA256 webhook routing (`POST /api/webhooks/<webhook_id>`) with file-isolated signing secrets, declarative `where` filtering, `pick` payload capping, `subject_from` folding into active tasks or manager threads, untrusted content fencing, and operator `/api/v1/webhooks/*` management APIs and Settings UI.
- **Global Attention Pill**: Added a compact sidebar attention pill outside the primary `<nav>` that surfaces pending operator attention counts and jumps directly to `#work`.

- **Awake-only clock and sleep-aware deadlines**: added `looper/agents/awake_clock.py` using macOS `CLOCK_UPTIME_RAW` via `clock_gettime_nsec_np(8)` (with clean fallback to `time.monotonic()`) and wired `SleepAwareDeadline` into Worker run and waiting timers so host sleep/lid-close does not trigger false timeouts.
- **Worker rework warm session continuation**: added `resolve_rework_resume_session` and rework-delta prompt continuation for matching same-workspace, same-runtime, same-profile step retries (`attempt > 1`), with automatic same-attempt cold-launch fallback and `metadata.rework_resume` (`"resumed"` / `"fallback_fresh"`) recording.
- **Keeper zero-gap atomic socket publish**: hardened `KeeperServer.start()` to bind a private `0600` sibling socket (`<sock_path>.tmp.<pid>`), probe for a live listener before replacement, and atomically publish via `os.replace` while cleaning up temporary paths on failure.
- **Subprocess storm circuit breaker**: added `count_descendants` and `ProcessStormGuard` (`max_descendants=256` default) in `looper/agents/proc_tree.py` and wired a non-blocking Worker monitor that terminates runaway process trees via `proc_tree` with the `process_storm` failure reason.

- Added Mode A incremental browser snapshot delta support (`compute_snapshot_delta` and optional `delta` parameter on `browser_snapshot`, defaulting to `False`), returning compact line diffs preserving `[ref=eN]` identifiers when the URL is unchanged and churn is <= 60%.
- Added fail-closed Mode C dangerous shortcut blocking (`is_blocked_key_combo`) rejecting OS-destructive key combinations (`cmd+q`, `command+q`, `meta+q`, `ctrl+cmd+q`, `cmd+alt+esc`, `cmd+option+esc`, `cmd+shift+q`, `alt+f4`) with error code `dangerous_shortcut` before reaching any desktop driver.
- Upgraded `BrowserSettingsSection` with Mode A / Mode B / Mode C controls, `Looper.app` `looper desktop-service` status and 1-click start/stop controls, and pending Mode C desktop approval actions, plus mounted a compact `DesktopApprovalBanner` in the Work view for inline approval without leaving chat.
- Added `DesktopServiceManager` in `Looper.app` (using `execFile` / `spawn(..., { shell: false })`), exposed `window.looperDesktop.desktopService` strictly for local server views, and added a macOS Menu Bar Tray toggle for the Computer Use daemon.
- Added `EndpointHysteresisPolicy` and `EndpointHysteresisTracker` to iOS `LooperKit`'s `ConnectionManager` requiring 3 consecutive `<400ms` direct probes spaced `>=10s` apart before promoting from relay and enforcing a `60s` dwell cooldown after direct-to-relay fallback.

- **Declarative worktree lifecycle hooks and pluggable remote environment provider**: added opt-in per-project worktree setup/teardown hooks (`copy_files`, `setup_command`, `teardown_command`, optional `.looper/workspace.yaml` fallback), pluggable `local` / `ssh_devbox` / `recipe` environment provider drivers backed by a write-ahead `workspace_env_instances` ledger (migration `2690`), `/api/v1/workspace_env/*` operator endpoints, and the project settings configuration card.

- **Work workbench dual-column split pane, workspace file preview, and embedded live web preview**: added read-only operator-only endpoints (`POST /api/v1/tasks/files_list`, `POST /api/v1/tasks/file_read`, and `POST /api/v1/tasks/ports_list`) with strict workspace/symlink confinement and bounded responses; added a resizable `WorkSplitPane` inspector (`代码改动` / `文件与产物` / `实时预览`), a collapsible `WorkFileExplorer` with Markdown/image/code preview and 1-click or drag-and-drop `@path` composer referencing, and a `WorkLivePreview` with local port discovery pills, viewport switcher, and Design Mode element capture (with safe cross-origin fallback).

- **Manager session forking**: added `POST /api/v1/operator_chat/fork_session` to branch a Manager conversation from any message (up to 200 messages in chronological order) into a new operator or fleet thread, along with a hover **分叉会话** button on Manager messages that forks and navigates directly to the new session.
- **UI 1-click isolated OAuth account login & per-session pinning**: added `provider_pool.oauth_start`, `provider_pool.oauth_poll`, `provider_pool.pin_session_account`, and `provider_pool.get_session_account` backed by isolated temporary homes (never touching host Keychain), an inline **+ OAuth 登录新账号** flow in `ProviderLoginPool`, and a compact session account selector (`自动轮转` / pinned account) in `ComposerProfilePill` with automatic fallback when a pinned account is cooling down or signed out.
- **Native CLI terminal handoff**: added a 1-click **接管原生 CLI** action in `WorkTerminalDrawer` that launches or reuses the workspace PTY and writes the derived runtime resume command (`claude --resume <sid>`, `codex resume <sid>`, or `agy`).

- **Workbench Git & PR / CI closed-loop panel**: Added operator-only `tasks.git_status`, `tasks.git_commit_push`, `tasks.pr_status`, and `tasks.pr_create` v1 endpoints (strict explicit-path staging, secret/lock file and protected-branch refusal, bounded `gh` PR/CI log inspection) and a third **Git & PR** center-pane tab in the Workbench with 1-click commit/push/PR creation and 1-click dispatch of failing CI checks or PR review comments to the task agent.

- Add Worker no-progress loop circuit breaker (`NoProgressDetector`) to terminate deterministic repeated tool-call and repeated tool-error loops with `failure="no_progress_loop"` and structured `metadata.no_progress` diagnostics without wasting profile fallback retries.
- Add durable bounded outbound alert retry queue (migration `2700`, `outbound_alert_retries`, `ReliableAlertQueue`) with deduplication, 500-row active pending cap, exponential backoff (`15s`–`1800s`), and recovery summary attachment/superseding, wired into channel outage alerts and scheduler retries.

- **macOS & iOS Production Release Pipelines and Brand Icons**: Added a pure-stdlib geometric brand icon generator (`desktop/scripts/generate-icons.py`) producing macOS `icon.png`/`icon.icns` and a strictly opaque RGB 1024×1024 iOS `AppIcon`, hardened-runtime macOS DMG/ZIP packaging with optional Apple Developer ID signing and `notarytool`/`stapler` notarization (`desktop/scripts/release-macos.sh`, `desktop/scripts/notarize.mjs`, `desktop/build/entitlements.mac.plist`), an in-app GitHub Releases update checker wired into the macOS Menu Bar Tray, and a turnkey iOS TestFlight archive/export/upload pipeline (`mobile/ios/scripts/ship-testflight.sh`, `mobile/ios/ExportOptions-AppStore.plist.template`, `Assets.xcassets`, and `ITSAppUsesNonExemptEncryption: false`).

## [2.15.83] - 2026-12-15

### Added

- Added a multi-agent and multi-session navigator in the Work sidebar (`WorkAgentSessions`) so operators can switch between any enabled fleet Manager, browse and open any session's conversation transcript (Web, named operator sessions, Lark, Telegram), restore archived sessions, create new sessions in one click, and send messages directly into the selected session.
- Added a task sub-agent session tab bar (`WorkAgentTranscript`) in the Work task header to view step Worker and Reviewer run transcripts in the center pane and send contextual follow-up instructions to the task Planner.
- Added a collapsible Attention panel toggle in Manager view and a global `Cmd+K` / `Ctrl+K` command palette (`CommandPalette`) plus `Cmd+,` settings shortcut to jump across agents, sessions, tasks, themes, and settings from any page.

- Added an inline session Model/Agent Profile switcher pill (`ComposerProfilePill`) inside the Manager composer bar so operators can inspect and switch profiles without leaving the conversation.
- Added clipboard image paste (`Cmd+V`), drag-and-drop, and file picker attachments in `ChatComposer` wired directly to `operator_chat.send` (`attachments`), complete with thumbnail chips and size limits.
- Added `/` slash command and `@` project mention autocomplete (`ComposerAutocomplete`) plus a floating text-selection `引用追问` button (`SelectionQuoteButton`) to quote prior transcript lines directly into the draft.

- Added a read-only `POST /api/v1/tasks/diff` (`tasks.diff`, `ActionLevel.MACHINE`) endpoint reusing `task_changes`'s repository and branch boundaries to return bounded unified diffs (including untracked text files, binary detection, and size caps).
- Added a built-in interactive Diff viewer (`WorkDiffViewer`) with `对话 | 代码改动` tab toggle in the Work task header, Unified and Split views, file click-through from `WorkChanges`, and line-level review comments that format and dispatch directly back to the task's Planner or Task Manager in one click.

- Enriched `WorkActivityFeed` tool call cards with compact semantic badges for file paths (`+N -M` line stats) and shell commands (command preview + compact output snippet).
- Added keyboard-first shortcuts to waiting User Gate cards (`Cmd+Enter` / `Ctrl+Enter` to submit the reply textarea, and `1`–`9` option quick-selection when focused on the gate card).
- Added a zero-native-addon PTY terminal manager (`DesktopTerminalManager`) and IPC bridge (`window.looperDesktop.terminal`) in `Looper.app`, paired with a progressive `终端 ⌘J` bottom worktree terminal drawer (`WorkTerminalDrawer`) in the Work task view.

## [2.15.82] - 2026-12-14

### Added

- **Looper Desktop workstation client (`desktop/`)**: Added an Electron + TypeScript native desktop shell (`Looper.app`) with zero-password local `/api/sign_in_link` cookie sign-in, isolated per-server `persist:looper-<id>` partitions, `looper://pair` Direct-First/Relay pairing with fail-closed DER SHA-256 self-signed certificate pinning, macOS Menu Bar `Tray` live task/attention & provider login pool quota summary, Dock badges and native notifications, `Cmd+Shift+L` / `Option+Space` Quick-Ask global hotkeys, and progressive `Open in Cursor / VS Code / Zed / Terminal / Finder` worktree actions in `web/src/components/task-workspaces.tsx`.
- **Desktop paired device platforms**: Expanded `mobile_devices.platform` (migration `2670`) to accept `macos`, `windows`, and `linux` alongside `ios` and `android` so paired desktop clients are recorded accurately in Settings → Paired Devices.
- **Provider multi-account login pool, real-time quota observability, and two-tier auto-failover**: OAuth CLI providers (`agy`, `claude-code`, `codex`, `grok`) now support isolated per-account credential vaults under `<runtime_root>/.local/accounts/` (migration `2660`), non-destructive host login import and isolated `looper provider-pool login`, model-free quota polling for `agy >= 1.5.29` (including `1.5.30+` unified slots) and Claude OAuth usage, per-`(account, quota_group)` cooldowns with thundering-herd-safe intra-pool failover across Workers, Reviewers, Planners, and Managers, operator-only `/api/v1/provider_pool/*` APIs, `looper provider-pool` CLI commands, and the `Settings → LLM Providers → Accounts` panel.

### Changed

- **Orca-inspired soft desktop visual system & Light/Dark/System themes (`web/`, `desktop/`)**: Softened the workbench and `Looper.app` palette into low-glare matte warm dark (default) and warm paper light themes with translucent hairline borders, unified the Electron top bar and desktop sidebar onto one borderless `--surface-shell` frame around a floating rounded workspace sheet, added a sidebar theme switcher synchronized with `Looper.app` (`window.looperDesktop.setTheme` + Electron `nativeTheme`), and calmed conversation bubbles, collapsed activity/tool rows, and the message composer.

### Fixed

- **Lark live `ambient` group monitoring, bound-chat routing rules, and silent `[NO_REPLY]` handling**: fix `_prepare_locked_lark_event` dropping non-`@mentioned` group messages before `admit_mode=ambient` is evaluated; evaluate `routing_rules` (`ignore` and chat-scoped `route_to`) plus `ambient` thread-affinity/rate-limit/relevance checks on explicitly bound chats (and mirror them in `routing.simulate`); allow explicitly allowlisted bots in `ambient` chats while keeping unlisted bots blocked; include `ambient` chats in the 30-second Lark history poll and catch-up list; and support silent `[NO_REPLY]` turns on Lark by retracting the temporary status message without posting a reply.

## [2.15.81] - 2026-12-14

### Fixed

- **iOS client & `/api/mobile/bootstrap` runtime reliability**:
  - Decoded integer `gate_id` values in `GateItem`, buffered SSE frames as raw UTF-8 `Data` before decoding so multi-byte characters never corrupt across 1024-byte chunks, aligned flat `/api/mobile/*` and nested `/api/v1/*` (`details.reason`) error mapping (including distinct `invalid_pairing_code` handling), stopped infinite SSE reconnect loops on HTTP 403, and exposed nested envelope decoding errors directly.
  - Wired SSE `activity` debounced refresh, automatic stream restart with the updated `lastEventId` after `resync_required`, cross-server session reset and Keychain cleanup on re-pairing/switching, `refreshBootstrap()` concurrency deduplication, and stale writeback/rollback guards.
  - Completed `/api/mobile/bootstrap` with `device_scope`, user-waiting gate filtering and metadata (`task_name`, `findings`, `agenda`, `waiting_on`), rendered client request summaries (`shown`), task `project_name`/`phase`/`has_cost_hold` (`awaiting_budget`), and real `attention.collect()` totals; aligned iOS Workbench/Inbox error states, on-demand task detail loading, Manager chat history/stop gating/JPEG attachment validation, server health fetching, biometric lock gating, notification categories, and camera permission checks.

### Added

- **iOS direct-first transport, TLS certificate pinning, multi-endpoint routing, and host-offline resilience**:
  - Extended `ServerProfile` and `ServerEndpoint` with `EndpointKind` (`.directLAN`, `.directPublic`, `.relay`), optional normalized 64-char SHA-256 `pinnedCertSHA256`, and private-LAN plaintext HTTP support (RFC1918, RFC6598 CGNAT `100.64.0.0/10`, IPv6 ULA `fc00::/7`, link-local `fe80::/10`, and `.local` Bonjour hosts) while continuing to reject public plaintext `http://` and preserving backward-compatible JSON decoding.
  - Upgraded `PairingURI` to support `looper://pair` v1.1 repeatable `alt=` endpoints, `fp=` SHA-256 certificate fingerprints (bound strictly to direct `https://` endpoints without overriding Relay CA verification), and JSON payloads carrying `endpoints`/`alt`/`cert_sha256`/`fp`.
  - Added zero-dependency `Security` + `CryptoKit` TLS certificate SHA-256 pinning (`PinnedCertSessionDelegate` & `PinnedCertSessionPool`) wired into `LooperAPIClient` and `URLSessionSSETransport` with leaf DER SHA-256 primary matching and SPKI SHA-256 compatibility.
  - Added `ConnectionManager` and `NWPathMonitorAdapter` for direct-first endpoint probing (800 ms fast/parallel LAN probes on Wi-Fi, skipping `.directLAN` on Cellular 5G, and automatic re-probing on network interface switches while preserving `deviceId`, Keychain token, and SSE `lastEventId`).
  - Added `LooperAPIError.tunnelOffline(slug:)` and `ConnectionState.hostOffline` handling for Relay `503 tunnel_offline` responses (preserving Keychain tokens, failing over when alternate endpoints exist, and displaying a non-destructive Host Offline banner with one-tap Retry) plus transport status badges, TLS pin summary, and endpoint management/reordering in `ServersView`.

- **Optional zero-config Docker Relay (`looper/relay/`, `deploy/relay/`)**: added the `looper-relay/v1` multiplexed reverse-tunnel protocol, zero-config Docker volume and static YAML state stores, single-port HTTP/1.1 + WebSocket relay server with On-Demand TLS admission (`/_relay/tls-allow`), self-enrollment (`POST /v1/enroll`), zero-buffered SSE streaming and disconnect cancellation, outbound `RelayClient`, `looper relay` CLI subcommands, and a stock Caddy + Looper Docker Compose deployment template.

- **Direct-first remote access, native TLS, Bonjour LAN discovery, optional Relay integration, and Dashboard Remote Access UI**:
  - Extended `looper/agents/mobile_auth.py` with strict RFC1918/CGNAT/ULA/link-local `is_private_lan_ip()` and `is_mobile_transport_allowed(..., is_tls=..., allow_private_lan_http=...)` while keeping `operator-token` strictly loopback-only (`NOT_LOCAL`).
  - Added native TLS support to `looper serve` (`--tls-cert`, `--tls-key`, `--tls-self-signed`) in `looper/agents/direct_tls.py` with auto-generated `0600` ECDSA P-256 certificates and leaf DER SHA-256 fingerprint pinning.
  - Added optional zero-dependency Bonjour `_looper._tcp` LAN advertiser (`looper/agents/bonjour.py`) via `dns-sd` / `avahi-publish-service` with silent degradation.
  - Added `RemoteAccessController` (`looper/agents/remote_access.py`) and operator-only `/api/v1/remote_access/{status,configure_direct,configure_relay,relay_join}` endpoints (plus `loopercli remote-access` commands) integrating optional `looper.relay.client.RelayClient` hot start/stop and multi-endpoint `looper://pair` QR generation (`mode: both | direct | relay`, `alt=`, `fp=`).
  - Added the **Remote Access (Direct-First & Optional Relay)** management card and endpoint-mode QR selector to Dashboard **Settings → Mobile Devices**.

## [2.15.80] - 2026-12-12

### Fixed

- Republish the `v2.15.79` release set (`#2442`, `#2443`, `#2444`, `#2445`) with the required `docs/releases/v2.15.80.surfaces` manifest (`v2.15.79` was never published to GitHub Releases or GHCR).

## [2.15.79] - 2026-12-12

### Added

- **Global Message Routing Phase 2 — Deterministic R2 Rules, Unified Bot Controls, Simulator & Observability:** Added the `routing_rules` table, ReDoS-safe regex validation, operator-only v1 CRUD operations (`routing_rules.{list,create,update,delete}` + generated `loopercli routing-rules` commands), and atomic live rule cache invalidation in the R0–R4 Global Message Router pipeline (strictly after R1 explicit tags and before R3 thread affinity, never bypassing R0 security pruning). Added per-channel unified bot controls on `channel_configs`: `reply_attribution` (`prefix` default, `explicit_only`, `hidden`) and `handoff_context_turns` (`0` default, `0–4`) with strict same-trust-boundary cross-Manager handoff isolation. Added `chat_routing_events` structured routing observability aggregated into `manager_metrics.get` under `routing` (with R4 error-rate alerting), **Settings → Routing** (R2 rule CRUD, interactive `routing.simulate` dry-run simulator, and routing metrics summary), and **Settings → Channels** attribution/handoff controls.
- **Mobile backend foundation (Phase M1):** Added PostgreSQL tables (`mobile_devices`, `mobile_pairing_codes`, `mobile_push_deliveries`), single-device `looper_dev_` bearer authentication with remote HTTPS enforcement and `full`/`read_only` scope separation, `/api/mobile/*` endpoints (`pair/exchange`, `bootstrap`, `push_token`, `disconnect`, `events`), bounded SSE `Last-Event-ID` replay with `resync_required` signaling, direct Apple APNs HTTP/2 ES256 push support, operator-only `/api/v1/mobile_devices/*` and `/api/v1/mobile_push/*` operations, and the **Settings → Mobile Devices** dashboard page with local SVG QR pairing codes.
- **Native iOS App v1 and `LooperKit` Swift Package (`mobile/ios/`):** Added a Swift 6 / iOS 17+ native client (`LooperApp`) and standalone `LooperKit` Swift Package supporting 5 pairing and connection modes (QR scan, `looper://pair` deep link / JSON clipboard paste, Bonjour `_looper._tcp` discovery, direct `looper_dev_` token connection, and multi-endpoint auto-failover), Keychain device token storage, HTTPS enforcement, `/api/mobile/*` and `/api/v1/*` typed API clients, `Last-Event-ID` / `resync_required` SSE recovery, cross-instance APNs deep-link routing, Face ID lock, and XcodeGen / TestFlight build configuration.

## [2.15.78] - 2026-12-11

### Added

- **Operator-confirmed API client requests (P2):** Mark the 19 eligible in-Looper `AWAIT_REQUEST` operations across the eight prompt and configuration areas (`project_admin.{create,update}` on `background`, `profiles.update` and `agent_profiles.update` on `custom_prompt`, `project_skills.{add,update,delete}`, `managers.{create,update}`, `manager_templates.put`, `tasks.requirement_update`, `tasks.configure` and `task_update` on `requirement`, `project_knowledge.{add,update,confirm_draft}`, `roles.reset_prompt`, `roles.update` on `system_prompt`, and `agent_settings.update_role` on `harness_prompt`) with `ClientConfirmRule` / `x-looper-client-confirm` while keeping strictly `operator_only`, `NEVER`, and `NEVER`-field calls refused 403. Surface pending API client confirm requests in `attention.summary` (`client_requests` section, omitted when empty and non-ackable), `/todo`, the status card, and Work workbench's `WorkAttention` sidebar, and render `202 pending_operator` cleanly in `loopercli`.

- **Global Message Routing & Digital Employee Model (Phase 1):** decouple chat admission from Manager bindings, add self-declared Manager routing profiles (`routing_mode`, `access_scope`, `default_scope_id`, `routing_priority`), channel-level `global_router` mode with `channel_chat_admissions` (`off` / `mention_only` / `ambient`), pure capability intersection (`intersect_capabilities`) for non-operator global-routed sessions, upgraded tool-less `chat_router` with first-class `ignore` verdicts and D4 differentiated fallback, read-only `routing.simulate` dry-run API/CLI, and minimal Dashboard controls in Settings → Managers and Settings → Channels while preserving full backwards compatibility with `legacy_bot` and `manager_chat_bindings`.

- **Long task result file delivery**: when a completed task's full result exceeds 1,000 characters, Telegram (`send_document`), Lark Bot (`im/v1/files` + `msg_type=file` using bot tenant tokens), and Lark CLI (`im files create --as bot` + `im +messages-send --as bot --msg-type file`) now deliver a concise inline summary together with the unmodified UTF-8 Markdown report as a `.md` file attachment (capped at 10 MiB, written atomically to a temp directory cleaned up in `finally`). Short results (`<= 1,000` characters) remain byte-identical. Missing bot upload permissions (such as Lark `im:resource` / `99991672`), oversized files, and transport errors degrade gracefully while keeping the inline summary delivered, recording typed `file_delivery_status` (`sent`, `permission_missing`, `failed`, `skipped_too_large`) on `tasks.delivery`, deduplicating retries, and surfacing failures in Needs You.
- **Dashboard one-click `.md` download**: Task Detail and Work now include a `下载完整结果 (.md)` button for completed tasks and display channel file-delivery degradation notes when present.

## [2.15.77] - 2026-12-11

### Fixed

- Republish the `v2.15.76` release set (`#2431`, `#2432`, `#2194`, `#2121`, `#2125`/`#2433`, `#2434`) after fixing angle-bracket placeholder validation in the `v2.15.76` release notes (`v2.15.76` was never published to GitHub Releases or GHCR).

## [2.15.76] - 2026-12-11

### Added

- **Agy platform-tools launch mode (`LaunchMode.PLATFORM_TOOLS`):** Routed and restricted Manager sessions can now run on the Agy runtime (`agy acp`). Restricted Agy Manager launches omit `additionalDirectories`, pass `--include-default-customizations=false`, write a strict `antigravity-cli/settings.json` (`0o600`) in the private `--gemini-dir`, enforce a fail-closed ACP permission allowlist permitting only the session's configured MCP servers (and their lazy schema files under `<gemini-dir>/antigravity-cli/mcp/<server>/`), and fail closed if any unapproved tool call completes.

- **Model-free Agy quota window collection (`agy 1.5.29`)**: `agy_usage` now collects real quota windows via `agy usage --json` for verified CLI version `1.5.29`, parses the `command.data.groups[].buckets[]` shape (`5h` and `weekly` buckets with optional `reset_time`) with fail-closed model-free assertions (`status == "SUCCESS"`, `num_turns == 0`, zero token usage), debounces collection per provider (`MIN_OBSERVE_INTERVAL_SEC = 60.0`), schedules observations non-blocking from `AgyRuntime.after_run` across both single-shot runs and resident turns, and registers `agy-login` in `limit_signals.SIGNAL_VENDORS` for quota self-checks.

- **A granted task capability now gives a scoped chat session its tools** ([#2121](https://github.com/foolzzz/looper/pull/2121)): two built-in capability sets, `task_reader` (read) and `task_entry` (read, create, instruct, start, stop, restart), list the matching chat task tools in a scoped session and are enforced on every call (capability per action, project limits, chat visibility, a speaker's own turn). Cancel and start over are never granted. Tasks record the chat and sender they came from (`tasks.origin_chat`, `tasks.origin_sender`; one migration, order 2350, backfilled from the existing session column). Existing groups are not changed: no binding is rewritten, `legacy` groups keep today's effective capability, `chat_only` stays the default for everyone else, and scoped routing is not selectable yet, so an installation sees no difference until a later release lets a Manager use it.

- **Operator-confirmed API client requests (storage and management endpoints)**: added the `client_confirm_requests` table, `ClientConfirmRule` / `x-looper-client-confirm` declaration, single-function untrusted-input renderer, operator-only `client_requests.list`, `client_requests.confirm` (two-step confirmation, applied at most once as the client with re-admission checks), and `client_requests.decline` endpoints, plus the client-scoped `client_requests.status` endpoint. No existing operation is marked yet.

### Fixed

- On a verification workflow, a later successful verification can cover an older unclassified failure on a skipped step. On an escalation workflow, exhausted retries open an operator gate when a required acceptance check fails even if the Worker reports success.

- **Workflow review and verification rules are now enforced by the system instead of relying on Planner judgement** ([#2194](https://github.com/foolzzz/looper/pull/2194)): on a workflow with a review panel, a reviewed step cannot be retried or accepted until every panel member has reviewed its current attempt — a verdict only counts for the attempt it reviewed, and acceptance evaluates the latest attempt only. A retry commits the panel seats and the work attempt together, and a restart repairs a seat left ahead of that attempt. Invalidating a review keeps the re-review on the current attempt. A seat that did not run cannot be turned into a pass. On a verification workflow, a content failure stays unresolved until the reviewed repair has been accepted and a later verification that depends on that repair succeeds; an earlier or parallel verification does not clear it. An infrastructure failure stays retryable. A verification round that does not say whether it was infrastructure or content does not open that repair rule and does not count as success; the task waits for a classified round. With `escalate_on_exhaustion`, the Planner cannot fail the task while retries remain or once they are exhausted: exhaustion requires a replan that opens a user gate, and the gate question stays bound to the failing step and its typed error. The operator's stop, cancel, and start-over controls are unchanged. Workflows that do not use these features keep their previous behaviour unchanged.

### Changed

- **Always-on Work workbench and retired `#chat` / `#todo` pages**: `Work 工作台` (`#work`) is now always listed in the dashboard sidebar right after `Dashboard` and renders directly without waiting for `tasks.conversations.enabled` (which continues to control whether started task panes use `task-chat:<task_id>` vs. the Planner thread). The standalone `#chat` and `#todo` pages have been removed; legacy `#chat` and `#todo` links redirect to `#work/manager` (and `#chat?target=planner-<task_id>` redirects to `#work/task/<task_id>`), while `#settings/chat`, `attention.*` APIs, `/todo`, and `loopercli attention` remain unchanged.

## [2.15.75] - 2026-12-10

### Fixed

- **Agy OAuth system-account reuse across all sessions and platforms**: `ManagerAgent._session_environment` now preserves the operator's `HOME` for `agy` sessions (so macOS keychain login works in routed group chats), `agy._base_env` prevents launch `env` overrides from replacing the inherited `HOME`, every private `--gemini-dir` symlinks `~/.gemini/antigravity-cli/antigravity-oauth-token` when present (never copying refresh tokens or linking any other `~/.gemini` files), and process confinement grants a literal read exception for that token file on both Seatbelt and Bubblewrap while keeping `~/.gemini` MCP servers, rules, skills, settings, and conversations isolated.
- **Read-only ACP resident empty replies after permission denial**: `AcpResidentSession` now sends one bounded in-turn continuation prompt (and sums billable token usage across both prompts, including when the second prompt fails) when a read-only ACP session ends with an empty reply immediately after a non-read/search tool permission denial.
- **ACP resident session setup timeout diagnostics**: `AcpResidentSession` now logs the exception class when `TimeoutError` has an empty message and emits a descriptive setup timeout error result event instead of an unlabelled exit.

## [2.15.74] - 2026-12-10

### Changed

- **ACP-first resident transport with automatic per-turn fallback for OMP, Cursor Agent, and Coco**: upgraded `OmpRuntime`, `CursorAgentRuntime`, and `CocoRuntime` to serve Manager and Planner sessions ACP-first (`omp acp`, `cursor-agent acp`, and `coco acp serve`) via `FallbackAcpResidentSession` (`looper/agents/runtimes/acp_resident.py`), with persistent process reuse, `session/load` resumption, `session/cancel` interruption (`can_interrupt=True`), and `READ_ONLY_KINDS` permission gating on OMP and Coco read-only sessions (Cursor Agent keeps `ReadOnly.CHECK` workspace diff verification). When ACP is unavailable at startup or before turn output is emitted (older binary, unsupported protocol version or `loadSession`, unsupported flags, or TTADK wrapper), each runtime falls back cleanly to its existing `PerTurnSession` (`ResidentOmp`, `ResidentCursor`, `ResidentCodex`) and emits `{"type": "system", "subtype": "transport", "transport": "per-turn"}` without losing the turn.

- **Tasks without a selected advisor Agent Profile no longer consult the advisor** ([#2179](https://github.com/foolzzz/looper/pull/2179)): in projects with `advisor` enabled, new tasks whose Planner saves a plan without selecting an advisor profile now stay `off` (`not_chosen`, or `incompatible` when the Planner's last choice was rejected) and do not open advisor consults or checkpoints. To enable advisor consultation on a task, pick a compatible advisor profile in the **Task Create** modal (`advisor_profile_id`), select one on the task's **Agents** tab, call `POST /api/v1/tasks/advisor_profile` (or `loopercli tasks advisor-profile`), or let the Planner choose one during planning with `looper_task_advisor_init`. Pre-upgrade tasks (`advisor_profile_state IS NULL`) and projects with `advisor` off are unchanged.
- **未选定顾问 Agent Profile 的新任务不再发起顾问咨询**（[#2179](https://github.com/foolzzz/looper/pull/2179)）：在开启顾问（`advisor`）功能的项目中，若规划者（Planner）保存计划时未为新任务选定顾问 Profile，该任务将转为关闭状态（`off` / `not_chosen`，或当最后一次选择被拒时记为 `incompatible`）且不再发起顾问咨询或关键步骤检查点。如需启用，可在新建任务弹窗中选择顾问 Profile（`advisor_profile_id`）、在任务页 **Agents** 标签页中选择、调用 `POST /api/v1/tasks/advisor_profile`（或 `loopercli tasks advisor-profile`）指定，或由规划者在规划阶段通过 `looper_task_advisor_init` 选定；升级前已有任务与关闭顾问的项目行为不变。

- **Offloaded hot-path synchronous file I/O from the asyncio event loop**: migrated 77 blocking filesystem calls across HTTP static serving, v1 API domains, agent turn/spawn lifecycle, Lark attachment downloads, runtime launch and runner supervision, knowledge/library/vault/room/consult/subagent helpers, and ops modules onto `looper.agents.file_io` and worker-thread helpers, lowering the async file-I/O ratchet allowlist from 240 to 163 entries.

- **Faster parallel startup for Node runners, settings, and filesystem sweeps**: `looper serve` now probes `node --version` once off the event loop, enables the Pi and DSH runners concurrently, and reports runner setup under its own `runner_supervisors` startup step instead of counting it under `imports`. Independent database-backed settings loaders now run concurrently during startup, and startup filesystem sweeps (`proc_tree.sweep`, `kept_dirs.scan_at_start`, `step_workspaces.sweep`, and `task_workspaces.sweep`) run their directory walks and file metadata checks off the asyncio event loop.

### Added

- **Task-layer advisor profile initialization and configuration** ([#2179](https://github.com/foolzzz/looper/pull/2179)):
  - Added `looper_task_advisor_init` for Planners on new tasks in projects with `advisor` enabled, allowing the Planner to inspect compatible profiles (filtered by `no_tools`, non-gateway-translated, `price_blocks_cap`, non-ACP, and project allow-list), budgets, judge pricing, and the suggested default before initializing the task's advisor profile (`planner`) or explicitly declining (`off`/`declined`).
  - Added `POST /api/v1/tasks/advisor_profile` (and generated CLI), optional `advisor_profile_id` on `tasks.create`, and Task Create / Task Agents UI controls so users can configure or override `advisor` and `advice_check` profiles per task with user choices taking precedence over the Planner.
  - Added operator-only `advisor_project_default.get` / `advisor_project_default.update` (with `looper-config/v5` export/import), per-consult profile snapshotting on `agent_spawns`, and a dedicated **Platform features** (`platform_feature`) group in Settings → Model Uses for `advisor` and `advice_check`.
  - Pre-upgrade tasks (`advisor_profile_state IS NULL`) and projects with `advisor` off keep their existing behavior and byte-identical Planner prompts/contracts unchanged.

- **Shared ACP v1 resident session engine and Agy Manager/Planner support**: added a reusable vendor-neutral ACP v1 stdio resident session engine (`looper/agents/runtimes/acp_resident.py`) with an ACP-first `PerTurnSession` fallback wrapper (`FallbackAcpResidentSession`), `session/load` resumption, `session/cancel` interruption (`StopMethod.CANCEL` with bounded kill fallback), and `READ_ONLY_KINDS` permission gating. Upgraded `AgyRuntime` to serve multi-turn Manager and Planner sessions over `agy acp` with persistent per-owner private `--gemini-dir` isolation, workspace-hook refusal, and suggested models for `agy-login`.

- **Managed browser automation (Mode A)**: added default-off managed Chromium browser support (`browser.enabled`, per-project `projects.browser`) with URL safety and post-redirect checks, login-expiry detection, code-computed `ActionEffect` classification, write-policy enforcement with mandatory operator confirmation for `submit`/`activate` via `/api/v1/browser/confirm` (bound to parameter SHA-256 digests and exact page state, never self-approvable by models), per-snapshot nonce ref verification, structured snapshots with password redaction and untrusted web content fencing, fail-closed PostgreSQL auditing with `0o600` before/after write screenshots and 7-day / 2 GiB retention cleanup, Claude Code profile-directory path-deny isolation, strict entry-point gating across Manager and task agents (read-only for Planner and Reviewer, vision-gated screenshot payloads), switch-gated `/api/v1/browser/*` operations, and a Dashboard Settings → Browser page.

- **Mode C machine-wide resident desktop service and typed tools**: added `looper/agents/browser/desktop/` modules for the cross-process exclusive machine lease (`lease.py`), desktop policy with immutable browser-app three-way exclusion, sensitive app denylist, per-session `read` and per-turn `control` grants, server-bound `observation_id`, and code-computed AX `ActionEffect` (`policy.py`), the resident `DesktopService` with priority out-of-band `stop`, operator takeover pause, post-action AX re-read verification, and fail-closed redacted audit/screenshot storage (`service.py`), the native macOS Swift AX/CG helper and resident driver (`native/macos_ax_helper.swift`, `macos_driver.py`), typed `desktop_*` tools with RFC presence gating and `direct`-to-background revocation (`tools.py`), and the standalone `looper desktop-service` LaunchAgent CLI (`serve`, `status`, `stop`, `print-launchd-plist`). Default-off switches (`browser.enabled` and `browser.desktop`) leave all existing prompts, tools, argv, and OpenAPI surfaces unchanged.

- **Built-in `gemini` model mode and full Agy role coverage**: added the
  read-only built-in `gemini` model mode (`agy/gemini-4-neon-high`,
  `agy/gemini-4-carbon-high`, `agy/gemini-4-hydrogen-medium`) alongside
  `claude` and `deepseek`, with atomic materialization of missing Gemini 4
  models (with complete four-field `0.0` pricing), Agent Profiles, and `rt-agy`
  capability refresh on switch. Unlocked `NO_TOOLS`, `ReadOnly.PERMISSIONS`,
  read-only `consult` session fork/load, `explorer`, side runs, and
  `task_manager` ACP resident sessions on `AgyRuntime`.

- **Read-only research tasks and message-lead research**: Added immutable read-only research tasks (`tasks.research`, Planner `Access.RESEARCH`, Workers/Reviewers `Access.EXPLORE`, no project settings/hooks or web tools, no room/vault/advisor/subagents/step worktrees, no group-chat end notices or gates, result written to `<runtime_root>/research/<task_id>.md`) and operator-only `intents.research` / `intents.research_settings_get` / `intents.research_settings_put` to research a message lead or intent with default-off gating, spend caps (`$3` default, `$0.50–$20`), concurrency cap (`2`), and 24-hour cap (`10`).
- **Per-session rapid inbound message coalescing**: Added operator-only `inbound_coalesce.get` and `inbound_coalesce.update` (`manager.inbound_coalesce.enabled`, default off; `manager.inbound_coalesce.window_ms`, `100..5000`, default `1500`) to combine consecutive rapid plain user messages from the same sender and chat into one Manager turn (capped at 5 messages or `3 * window_ms`), with immediate wake-up on `/stop`, `/status`, `steer`, other senders/chats, completions, retirement, or shutdown, linked `TurnToken` stop handling, per-message chat persistence, and post-turn durable bus settlement.

- **Mode C desktop runtime wiring and operator approval endpoints**: wired the
  switch-gated Mode C `desktop_*` tools into the Default Manager (operator-present
  web/DM turns only) and direct-mode operator-initiated `TaskManager` sessions
  through `optional_capabilities` and `DesktopRuntimeManager`, with off-loop
  Unix socket execution (`asyncio.to_thread` + per-owner lock on
  `<runtime_root>/desktop-service/desktop.sock`), `turn.outside`
  tainting on window-list/snapshot/vision-screenshot reads, `desktop_type`
  argument redaction before audit and outbound review, per-turn `control` grant
  revocation at turn end, immediate `revoke_on_background` when leaving `direct`
  mode, starting/restarting into background, or revoking a task, shutdown cleanup,
  and operator-only `/api/v1/browser/desktop_pending_list`,
  `/api/v1/browser/desktop_grant_decide`, and `/api/v1/browser/desktop_confirm`
  endpoints gated behind `browser.enabled` and `browser.desktop`.

### Fixed

- Adopting a kept run reads whether the task is research when the database is open, and otherwise keeps the launch it already had; database errors other than a closed pool still stop that launch.

- Long task results send an in-progress notice followed by up to 10 confirmed body parts. Larger results include a pointer to the full result on the task page. The task's usual completion notice follows confirmed delivery and includes the recorded delivery facts.
- Explicitly rejected parts may be retried. An operator re-send continues from the missing parts and wakes the Planner to finish the same task. An unconfirmed or replaced part keeps completion blocked. Tasks without a notification target still complete with delivery marked as not applicable.
- A task restart prevents its previous Planner from claiming the new run's body. Starting over clears the old steps and resets the task's delivery in the same transaction.
- Queued body messages now carry their task run. A restart retires older queued messages while letting an already-started platform call finish. An upgrade adds two nullable outbox columns without backfilling old messages.
- Long-result notices report the stored length and the delivery outcome of the run that produced the result. Results of up to 1,000 characters keep their existing notice text.
- Operator alerts can recover an interrupted send claim using its durable outbox receipt, so a lost confirmation write does not repeat a confirmed alert.
- A Planner refuses to start with a run number that is not a positive integer: the start raises instead of running a task whose stored run cannot own its body. A row written by an older version with a zero run is refused at start rather than blocked later at delivery.
- A task whose stored run number cannot own its body now ends as failed with a reason, instead of waiting for ever.
- A task whose Planner fails to start for any reason now ends as failed with a reason instead of staying stuck.
- An empty last verified summary continues to mean there is no body to send, matching existing behavior.
- Long-result delivery now has an explicit overall wall-clock time budget with a tail wind-down margin: no new parts or retries start once delivery enters wind-down, receipt waits stay within the remaining budget, and the task detail API, CLI, and chat channels share the same remaining-seconds calculation.
- Stopping or cancelling a task immediately revokes outbound send authorization for that run, retiring unsent queued and pre-transport outbox rows while leaving confirmed, uncertain, and already-in-flight platform calls untouched.
- Upgrading a database with pre-existing plans backfills `task_plans.run_no` from `tasks.run_no`, and recovery ignores any still-untagged plan row instead of misattributing its run.

- **Write-through bus settlement on channel delivery and Manager stop** (#2258): `MessageBus.settle_soon` now registers a bus-owned write-through batch without yielding and returns an awaitable `Settlement` that updates the in-memory delivered set only after `delivered.txt` is flushed (using a kept `O_APPEND` descriptor to avoid per-batch `open`/`close` overhead). Lark, Telegram, and Web outbound loops await settlement before post-processing or taking the next envelope; Manager single- and multi-target stop paths stop every target and enqueue `Stopping…` before awaiting marker confirmation, share in-flight writes on duplicate stops, and report an explicit unconfirmed error (`StopResult.UNCONFIRMED` / HTTP 503) if persistence fails or times out while leaving the write owned by the bus for graceful shutdown retry.

## [2.15.73] - 2026-12-09

### Added

- **Step-boundary upgrade drain (`looper service upgrade --drain-runs`)**: Wait for all active Worker and Reviewer runs (including keepable runs) to reach a clean step boundary (`scope="runs"`) before stopping the control plane, instead of detaching keepable runs under the default `turns` scope. Deploy reports include `drain_scope`, `--dry-run` previews the runs drain and active runs, and the dashboard `DrainBanner` shows live counts of active runs and turns finishing before restart.

- **Multi-Manager chat capability pools and L1–L4 hybrid routing**: Bind up to 7 additional Managers (`chat_binding_managers`) to any bound Lark or Telegram chat with per-member `access_scope` (`all_admitted` or `operator_only`) and `priority`, configure globally unique `routing_aliases` and `routing_hint` on Managers, and route messages through explicit `#alias` / `/as` directives (L2), restart-safe reply/thread affinity via `chat_message_routes` (L1), 0 ms single-pool fast-path (L3), and the configurable tool-less `chat_router` model use (L4) with automatic fail-open to the primary Manager and `【Manager Name】` reply attribution in multi-manager chats.

### Fixed

- **In-turn child admission deadlock during drain**: Allow synchronous in-turn children (such as Explorer subagents and Advisor calls) whose parent turn already holds a running admission slot, as well as parents reclaiming a lent slot, to acquire admission while a service drain is active, while continuing to hold brand-new top-level turns and runs until after restart.

- **Lark inbound ordering, `/stop`, user-id activity tracking, and sent-thread cleanup**:
  prefetch same-chat attachments concurrently under the download limit while serializing
  publish/finalize per chat, restore bounded consumer backpressure, parse typed resources
  instead of substring matching, log `chat_queue_wait_ms`, cancel pre-`/stop` queued events
  so they finalize without starting a new turn, track user-addressed (`ou_...`) outbound
  notices/posts/notifications against in-place status replacement, and prune
  `pending_sent_threads` by age (7 days) with its count exposed in `healthcheck()`.
- **User gate short ids and spend-hold auto-limit authorization**: disambiguate
  `/gate <answer>` starting with digits against active list snapshots, avoid burning
  `task_user_gates.gate_id` sequence numbers on conflict updates, include `gate_id` in
  `gate_opened` progress payloads, route `G-<n>` only to waiting gates, and require an
  explicit `allow_auto_limit` flag on `cost_holds.decide`.
- **Telegram outbox notice recovery, plain-text persistence, and direct send safety**: add a
  persisted bounded reopen counter (`channel_outbox.reopen_count`) for provably unsent
  transient Telegram notice parts, preserve plain-text mode across restarts from sent outbox
  receipts, mark all tracked Telegram direct chunks in-flight so interrupted or timed-out
  chunks become uncertain rather than replaying, and fall back to plain text only on definite
  rejections for the current and remaining chunks.

- **MessageBus shutdown journal drain**: wait unconditionally for all pending off-loop journal writes and cleanly join the journal executor before `MessageBus.shutdown()` returns, preventing temporary-directory cleanup races against late `delivered.txt` writes.
- **RunnerBridge shielded future cleanup**: consume exceptions on cancelled `asyncio.shield()` wrappers and attach a done callback on `SessionEntry.settled` so runner-exit `ConnectionLost` errors are never logged as unretrieved futures.
- **Eval scoring, observability, and model configurability**: persist parsed `final_summary_fields` alongside `final_summary` in prompt eval run files, require both create and update replies plus value-level leak checks in `evals/lark_group.py`, remove hardcoded model restrictions from `evals/processor/memory_retro.py` and `evals/dsh_density.py`, and add `--agent` / `--register-agent` (and `--model` where missing) flags across eval entry points.
- **Test isolation and release fragment guard**: isolate `dsh` process-table credential probes with per-test synthetic keys passed only as SHA-256 digests (`--key-sha256`), stabilize timing-sensitive tests with proper settlement waits and `LOOPER_TEST_TIME_SCALE`, and add a static guard preventing tests from reading consumable `changes/` fragments without a `CHANGELOG.md` fallback.

- **Planner context rotation and DSH output ceiling** (#2400, #2408): gate the
  25-turn unmeasured-context rotation on runtimes with
  `reports_request_context = True` so runtimes without request-context
  reporting keep session resume intact; scope proactive 85% rotation to
  non-self-compacting runtimes, announce proactive rotations in task activity,
  and attempt a handoff turn when live; centralize context-overflow text
  matching in `looper/agents/failures.py` and inspect only typed error fields
  and error envelopes (never model output text or stale `context_full` state on
  transient errors); preserve the full 256k DSH output ceiling on 1M-window
  models while keeping positive compaction headroom on smaller windows.
- **Escalation ladder classic limits, missed messages and handoff cleanup**
  (#2403): settle advisor advice before the escalation ladder runs; respect
  `DecisionContext.allowed()` (`max_step_retries`, verification round limits,
  `escalate_on_exhaustion`, check-budget exhaustion, and `RECHECK` on errored
  checks); carry and clear `step.missed_messages` through ladder retry, advisor
  and handoff paths; clean up step workspaces and reviews when a ladder handoff
  skips a step; return `float | None` from `attempts.last_attempt_cost` and fail
  closed on strong-profile budget checks when the read fails.
- **Checkpoint review-skipped visibility** (#2185): persist a bounded
  `review_skipped` reason on `step.result` (preserved across later step result
  updates) and emit an explicit warning activity when a critical step proceeds
  without its checkpoint review after repair fails.
- **Task lifecycle, delete guard and stop race handling** (#2337, #2407, #2297):
  unregister and stop a `PlannerAgent` and mark the task failed when
  `PlannerAgent.start()` raises; return typed `ErrorCode.TASK_ACTIVE`
  (`task_active`) from task deletion when a task is active or still has a
  registered Planner and match on `err.code === "task_active"` in the Tasks
  page; accept optional `expected_run_no` on `task_control.stop` and return
  `409 Conflict` (`task_run_changed`) instead of `200 stopped: true` whenever a
  stop targets a stale run or loses a concurrent `run_no` race.
- **Service upgrade timing breakdown and kept-run reconciliation** (#2306, #2277):
  record `stop_seconds`, `install_seconds`, `relaunch_seconds`, and
  `startup_total` alongside `gap_seconds` in `service_upgrade` reports and
  document the breakdown; reconcile `kept_before` against actual `detach_kept`
  handoff outcomes and clean pre-start completions so runs that finished cleanly
  before or during restart do not trigger false shortfall alerts.

### Changed

- **Built-in default profile for `memory_retro` (#2289)**: `memory_retro` now defaults to `claude-code/sonnet-5-5` (`agent-claude-code-sonnet-5-5`) instead of refusing to run on the built-in layer until configured explicitly. Operators can still override or clear its profile on the role layer or through model modes.
- **Independent per-use profiles for `processor.*` (#2288)**: `processor.subscription`, `processor.extraction`, `processor.intent_recognition`, and `processor.leads_backfill` now support independent per-use profile overrides while falling back to the `processor` role layer when unset, and custom model modes can assign distinct profiles across the four processor uses.
- **Visible `background_model` model use (#2295)**: Registered `background_model` in `model_uses.REGISTRY` as a catalog-bound exception (`follows: active_profile_catalog`, `edit_reason: catalog_bound`) surfacing the active profile's `CatalogModel.background_model` in `model_uses.list` and **Settings → Model uses**.
- **Explicit `AgentType.TASK_MANAGER` role on non-hosted `task_manager` launches (#2292)**: Non-hosted Claude Code `task_manager` launches now pass `role=AgentType.TASK_MANAGER` and `LAUNCH_ROLES` no longer permits `role=None`.
- **Resident cap and per-turn budget enforcement for pinned side runs (#2253)**: Pinned `manager.background` and `gate` side runs now acquire bounded resident slots against the resident process cap (evicting idle non-main residents when needed without deadlocking behind `main`), and `manager.background` side runs enforce `manager_budget` per-turn spend caps consistently across runtimes.
- **Phone layout readability and coarse-pointer touch targets (#1421)**: Upgraded sub-12px metadata and diagram labels on Task Detail, Project Overview, and Model Uses to `text-xs`, and added `pointer-coarse:min-h-11` tap areas to compact controls on Tasks and Project Overview.

- **Clarified bound vs. unbound default-Manager group member access in Chat bindings settings** (#2348): the Chat bindings settings panel now states before binding that binding a group to the default Manager applies the bound chat-only default for non-operator members (no Looper tools unless a legacy scope is selected), whereas unbound default-Manager groups retain legacy any-audience tool access.
- **Uniform group confirmation binding, private-tool denial, and stored-state restatement** (#2352, #2351, #2350, #2308): typed and button confirmations now both require an active chat binding for any-audience tools in groups (preserving legacy pre-session button card replay); the operator-group tool deny list now blocks `looper_config_export` regardless of audience; `_run_confirmed` keeps its defense-in-depth operator identity re-check under test; and group confirmations restate the stored target and action in both the prompt and post-confirmation receipt without trusting quoted or forwarded message text.
- **Uniform cross-chat boundary for explicit intent IDs and revokes** (#2349): in group chats, explicit intent commands (`建 I-...`, `驳回 I-...`) and task revokes (`撤销 task-...`) now require the record to belong to the current group and return the shared cross-chat refusal sentence otherwise; direct chats and the dashboard continue to accept explicit IDs.
- **Recording proxy `skipped` counter** (#2191): intentionally unrecorded requests (such as body-less non-model probes like `GET /api/hello`) are now counted in `skipped` across `/llmrec/health`, `llmrec_settings.get`, and the dashboard settings card so `requests == recorded + gaps + dropped + skipped`.
- **Confirmation lifecycle, bounded task scope, memory write safety, and intent extraction fixes** (#2406, #2402, #2342, #2173):
  - Memory write Git-phase `still_writing()` database checks now time out after 10 seconds (cancelling the future and retrying cleanly), and commits that land after a candidate is concurrently deleted record an operator-visible attention notice naming the commit SHA.
  - Same-turn `looper_confirm(action="hold")` now returns a conflict without lapsing the pending confirmation or leaving a dead card; same-turn `action="cancel"` removes the confirmation block and card from the turn; `_leads_seq` is scoped per session; and confirmation prompt regression dialogs check that refusal turns do not hold confirmations.
  - Bounded scenario Manager task-scope authorization now fails closed with `not_found` for nonexistent task IDs before invoking any tool handler.
  - Intent extraction instructions now explicitly exclude self-claimed work statements authored by the operator themselves (e.g. claiming an alert or saying "I'll take this").

## [2.15.72] - 2026-12-09

### Internal

- **Dead-code and historical-fixture cleanup**: remove the orphaned `looper/agents/layer_effort.py` module, its test and six unused historical parity/seed fixtures, along with zero-caller Python helpers/constants/imports, a duplicate `ManagerAgent.name` property and unused `web/src/` exports. No runtime behavior changes.

### Fixed

- **DB lock ordering, retention re-read, and runtime hardening**:
  - `step_check_runs.create_run` now locks the owning `tasks` row (`FOR KEY SHARE`) before `task_steps` (`FOR UPDATE`) to match `tasks.reset_task_for_restart` and `tasks.delete_task`, preventing `DeadlockDetectedError` under concurrent task restarts or deletions.
  - `message_stream.retain_bodies` now re-reads `app_body_retention_days` and `body_retention_days` under `FOR UPDATE` inside each batch transaction so retention extensions take effect immediately on the next batch.
  - `MemoryWriteService` now checks candidate existence and identity before creating a worktree and again immediately before Git fast-forward (cleanly discarding the temporary worktree and branch if deleted mid-write), and clears repo reconciliation state on post-Git DB writeback timeouts/failures so the next pass reconciles instead of stranding a candidate in `writing`.
  - `llmrec.capture` now preserves `error` payloads from Chat Completions SSE frames (marking them `upstream_error`), guards Anthropic `message_start`/`message_delta` `usage` against `null` or non-dict values while filtering `null` fields, and `RunnerTurn.call_tool` requires `wait_seconds` to be finite before extending tool timeouts.
  - `SpawnService` now coordinates in-process `CANCELLING` transitions with `_clear_active` so queued explorers wake promptly when cancellation completes instead of exiting early to wait for the polling scan.

- **Default-lapse confirmation safety and typed hold/cancel actions**: Pending high-risk confirmations now lapse at the end of the answering turn by default instead of relying on a prefix rejection regex. `looper_confirm` now accepts an optional `action` (`"confirm"` default, `"hold"` to retain a pending confirmation across a read-only clarification turn within the 10-minute TTL, or `"cancel"` to clear it immediately), and `end_turn` symmetrically checks `turn.client_id is None` alongside operator identity.
- **Unquoted prompt/project confirmation baseline after leads**: Pending confirmations without `prompt_fields.QUOTES` (such as project deletion) now record the baseline outside-content marks and leads sequence at ask time (persisted across card restoration) and lapse as `expired` only when new outside content enters after asking, so sessions that already searched leads before asking can still confirm cleanly.

- **Escalation ladder `llm_record` isolation and diagnostics** (#2392, #2380):
  - Pass `record_id=None` on deterministic ladder retries and handoff gates (`_ladder_retry`, `_ladder_handoff_gate`), and guard `step_attempts.decide_attempt` with `attempt_id IS NULL` so an `llm_record` already attached to another step's attempt can never be reassigned.
  - Log warnings with tracebacks when escalation ladder consult lookups fail instead of silently swallowing errors.
  - Record `ladder_strong` profile source provenance (`Layer.LADDER_STRONG`) on Worker settings and Planner dispatch activity when a step escalates to `ladder_strong_profile`.
  - Fail the step cleanly at ladder handoff when `user_gates` is disabled (`GatePolicy.OFF` / `UNATTENDED`) instead of opening an unactionable gate that stalls the task.
  - Recover an `ANSWERED` ladder consult whose retry was cut off by a restart directly into an advisor-guided retry carrying the stored advice, and map `cancelled` consults to `ConsultState.FAILED` so restarts neither drop advisor guidance nor loop advisor consults.

- **Lark per-chat FIFO ingress ordering**: serialize inbound Lark event handling per `chat_id` so text messages or follow-up attachments sent after a slow attachment download publish in arrival order, while keeping other chats and `/stop` commands non-blocking.
- **Lark short-turn status bubble replacement**: limit in-place status bubble replacement to short normal single-bubble replies (`< 15s`) with no intervening chat messages, and finish the status message in place without recalling/deleting it for longer turns, intervening chat activity, cards, or multi-part replies.
- **Lark reconnect catch-up coalescing**: coalesce overlapping reconnect catch-up triggers into at most one running pass plus one pending follow-up pass at the earliest boundary instead of stacking unbounded tasks.

- **Private-chat cost hold bare `继续` auto-raises spend limits**: In private operator chats, replying `继续` (when one hold is pending) or `继续 C-<id>` without an explicit dollar amount now routes pending spend holds, auto-computes a higher cap covering spent + launch estimate in the same transaction, persists it to `tasks.budget_usd` or `system_settings`, and reports the newly set limit in the receipt. Group chats and API callers still require an explicit new limit.
- **Stable `G-<gate_id>` gate addressing and single-gate private `/gate <answer>` shorthand**: Added a database-backed `task_user_gates.gate_id` short ID so `G-<id> <answer>`, `G-<id>: <answer>`, `G-<id> end`, and `/gate G-<id> <answer>` resolve directly across restarts without running `/gates` or quote-replying. When a private operator chat has exactly one waiting gate originating in that chat, `/gate <answer>` and `/gate end` answer it directly without an index while unprefixed chat text continues to route normally to the Manager.

- **Review follow-up hardening** (#2362, #2375, #2379, #2381, #2382, #2384):
  - Move `schedules.reset_cursor()` source-lock polling outside the database transaction and always wrap `subscriptions.reset_cursor_after()` updates in a transaction/savepoint so SQL errors never break advisory unlock.
  - Close the shared `vault_obs_srv` HTTP client during server shutdown and failed-startup cleanup.
  - Exclude expired scheduled tasks that still have active `task_worktrees` or unremoved `step_workspaces` from housekeeping deletion so on-disk git worktrees are never orphaned.
  - Prevent transient database `TimeoutError`/`ConnectionError` inside `MemoryWriteService._attempt()` (`still_writing()`) from being misclassified as `blocked/vault_problem`; let them defer for reconciliation on the next pass.
  - Guard `SpawnService.cancel()` so `_clear_active()` is not called when the `ASKING -> CANCELLING` transition fails or misses.
  - Decouple the Needs You network-pause stop-wait-restart flow from per-item unmount so a 15-second background poll cannot abort `startTask`, and disable continuing a spend hold at its current cap with a hint when `spent_usd >= limit_usd`.
  - Attach `field="effort"` consistently on all `profile_registry._effort()` validation errors.
  - Re-check existing profiles under `lock_model` and handle `UniqueViolationError` defensively during `switch_mode("deepseek")` profile auto-materialization.
  - Add direct unit test coverage for `WebChannelAdapter.close_sse_stream()` active-consumer refcounting and eviction protection.

- **Command schedule runs during startup**: Prepare the standalone command runner before `looper serve` starts accepting HTTP requests (and ensure `Scheduler._start_runner` prepares idempotently) so manual command runs triggered during startup never fail with `"prepare must be called before starting a command runner"`.
- **Group gate button card claiming**: Claim the gate action card inside the same PostgreSQL transaction as `add_user_message` so a write failure rolls back the card claim instead of leaving a spent button with an unanswered gate, and verify the group gate database path (`from_operator=false`) end to end.
- **Needs-you acknowledgement undo**: Filter out rows with `missing_since IS NOT NULL` in `attention_acks.latest_batch` and `attention_acks.undo` so undoing never acts on already-disappeared items or reports a false restore.
- **Release tag dispatch fallback**: Require the commit-bound title `Release <tag> <sha>` for `workflow_dispatch` runs so manual dispatches titled only `Release <tag>` cannot suppress a verified release dispatch.
- **Step-workspace test isolation**: Guard `step_workspaces.inspect` and `tree_state` against empty `work_dir` resolving to the current working directory, isolate test runs from the enclosing repository checkout, and add a suite-level guard against leaked `refs/heads/looper/*` refs or `looper@localhost` commits.
- **Recording proxy process-identity diagnostics**: Distinguish unchecked process identity (for example when `ps` cannot be executed under a sandbox) as proxy state `unknown` with a warning log and explicit reason in `llmrec_settings.get` and startup self-checks instead of reporting the proxy as silently unavailable.
- **Code-fence message splitting and dashboard gate group flag**: Account for the reopened fence prefix and exact delimiter length (including 4+ backtick and tilde fences, plus closing unterminated fences) in `split_message` so parts never exceed the character limit, and preserve `group=True` for group targets in `gate_service._dashboard_chat` and `gate_chat`.
- **DSH output reservation and Planner context-overflow rotation**: Set a bounded per-model `maxTokens` ceiling for multi-turn DSH sessions so DSH pressure compaction keeps a positive message budget, feed DSH runner `request_end` usage into `request_context`, classify DSH context-overflow refusals, and rotate task Planner sessions cleanly on context overflow or over-budget/unmeasured sessions.

- **Web SSE queue protection and immediate turn capabilities**: Active connected reply streams in `WebChannelAdapter` are now tracked per queue and never evicted when `_sse_queues` exceeds capacity (unattached queues are evicted first); `turn.started` SSE events now emit `can_stop` and `can_steer` immediately so Chat and Work do not wait for the 3-second turn poll; `ChatPage`'s `mergeChatMessagesById` preserves chronological order for out-of-window (>200) messages, mid-thread ephemerals, and unsaved optimistic bubbles; and `useWorkTaskConversation` restores staged drafts across all stop-recovery paths (#2365).
- **Work page Now bar and 1-step Draft send**: The Work `现在` block now renders Markdown cleanly in a compact collapsible bar across all viewports (keeping open user gates visible and uncapped), and `WorkDraft` now provides immediate optimistic feedback on send and starts the task in one step by default (with an option to save as draft only).

### Changed

- **Default `chat.stop_enabled` to `true`**: stopping a Manager reply (Esc, the Stop button, and `/stop` on Telegram and Lark) is now enabled by default on interruptible runtimes. An explicit stored `false` continues to disable it across upgrades. Per-turn runtimes keep `can_interrupt = false` and still refuse user stops without killing the turn process.
- **DSH effort validation and Agent Profile UX**: DSH effort validation now returns `field: "effort"` on `RegistryError` while preserving the `"DSH effort must be off, low, high or max, or empty for high"` prefix and clarifying that `max` is the highest tier (`medium` and `xhigh` are not supported). In Settings → Agent Profiles, switching to a runtime that resets an unsupported effort now shows an inline note listing supported tiers, and server `field: "effort"` errors render inline under the Effort selector.
- **Mid-turn input control in Settings → Chat**: added an operator-only **Mid-turn input** selector (`off` / `on_demand` / `all`) wired to `mid_turn_input.get/update` and `mid_turn_steer.get/update`.

- **Lark ingress concurrency and durable `lark_bot` inbox**: moved inbound Lark attachment downloads outside `_ingress_lock` (and dispatched attachment-bearing stream events concurrently) so large downloads never block concurrent operator messages; wired `lark_bot` to SQLite `LarkInbox` persistence (persisting accepted stream events before `200` ACK) plus startup and reconnect history catch-up; and updated Lark `notify()` to always split oversized messages via `split_message` even without `idempotency_key`.
- **Single-bubble Lark reply finalization, status-line shutdown, and Telegram `/stop` status**: replaced open Lark status messages in place with the final Markdown answer when a turn fits in a single message (or retracted transient status messages for card-only/fallback replies with graceful fallback on API errors); wired `StatusLines.stop()` into both `LarkChannelAdapter.stop()` and `TelegramChannelAdapter.stop()` to cancel trailing-edit tasks on shutdown; and passed `stopped=True` when finalizing stopped Telegram turns so they display `已停止` instead of `✅ 完成`.

- **Manager confirmation TTL tolerant of intervening read-only turns**: pending
  high-risk confirmations (`CONFIRMATION_TTL_SECONDS = 600`) now stay valid with
  their stable short `confirmation_id` across intervening read-only
  clarification/question turns within the 10-minute window instead of lapsing on
  the very next non-confirming message. Confirmations still clear immediately on
  confirmation, explicit cancellation/rejection, a stopped turn, a mutating
  turn, outside content entering the turn, replacement by a newer confirmation,
  session reset, or expiry after 600s, preserving sender/chat identity binding,
  outside-content re-checks, and typed vs button confirmation parity.
- **One-turn task creation when unambiguous**: when the operator gives a clear
  execution, build, or fix request for an unambiguous existing project and
  directory without destructive or external side effects, the Manager now
  creates and starts the task immediately in one turn
  (`looper_task_create(..., start=True)`) and replies with a clear receipt
  (task ID, title, project, and stop/modify reminder). Explicit 1-step
  confirmation is still required when creating a new project or directory, when
  the target project/directory or requirement is ambiguous, or when the request
  carries destructive or external side effects.

- **Planner escalation ladder wiring**: Wire `looper.agents.ladder.next_level` into the Planner's step failure/retry path when a project enables `ladder`, computing durable failure signatures from `step_check_runs`, recording `step_attempts.ladder_level`, and deterministically escalating repeated identical required-check failures (`evidence_retry` -> `Advisor(Source.LADDER)` -> configured strong profile -> handoff user gate) while keeping behavior unchanged when the switch is off.
- **Cross-component manifest hashing with `.source-fingerprint`**: Restrict the `web/dist/.source-fingerprint` read-skip optimization in `looper.components.manifest_from_directory` so only `web/`-only source files covered by the recorded web fingerprint are skipped and cross-component files (including files under `web/` matched by other components, aliases, or non-dist verify patterns) are always hashed.
- **Startup login inspection and Lark identity hardening**: Ensure cancellation during Codex/Grok/coco startup login inspection never drops a fork record after disk repair (waiting for `record_problems` before closing the DB pool or preserving disk state if cancelled before inspection begins), and ensure Lark bot startup registration validates that a cached boot identity still matches the row's probed config and cache entry instead of admitting a stale 30s cached app identity.

- **Default behaviour changes (`attention.enabled`):** The Needs you summary (`#todo`, `attention.summary`, and `/todo`) is enabled by default after installation or upgrade when `attention.enabled` has never been set. Existing explicit `false` settings stay off, and `attention.manager_ack.enabled` remains off by default. To turn Needs you off, submit `{"enabled": false}` to the operator-only `attention.settings_update` operation (`loopercli attention settings-update --enabled false`) and confirm the change.
- **默认行为变更（`attention.enabled`）：** 安装或升级后，未设置 `attention.enabled` 的实例默认开启「需要你处理」（`#todo`、`attention.summary` 与 `/todo`）。已显式设为 `false` 的实例继续保持关闭，`attention.manager_ack.enabled` 仍默认关闭。如需关闭，请通过仅限操作者的 `attention.settings_update` 提交 `{"enabled": false}`（`loopercli attention settings-update --enabled false`）并确认变更。
- **Needs you inline actions & active-task delete guard:** Needs you cards now also support ending user gate discussions inline (`结束讨论`), continuing spend holds at the current cap (`按原上限继续`), and resolving network-pause failure holds inline (`重启` / `停止`) with accurate reason display; deleting an active task on the Tasks page now polls task status on an in-transition stop error instead of relying on a fixed sleep, and shows loading feedback on confirmation controls.

### Added

- **Confirmed memory writing through `obs-srv`** (#2012): when the knowledge vault uses the `obs-srv` backend, confirmed memory proposals are drafted, previewed, written in one atomic `/v1/apply` with `sha256` preconditions, and recovered from note history on unknown outcomes (timeouts, dropped connections, 5xx) without double-writing. Definite refusals (400/401/403/409) fail immediately with typed detail, unreachable or 429 responses retry up to three claims before blocking, every `obs-srv` request passes through a single root-confined egress with per-route field allowlists, and blocked-commit notices remain listed as `no_local_repository` without running git. `memory_write.enabled` stays off by default until enabled and confirmed via `memory.settings_put`.
- **中文。** 知识库使用 `obs-srv` 后端时，已确认记忆支持草拟、预览、单次原子 `/v1/apply`（带 `sha256` 前置校验）写入以及基于历史记录的未知结果恢复，不会重复写入；所有 `obs-srv` 请求经单一路径受限出口发送。`memory_write.enabled` 默认关闭；操作者通过 `memory.settings_put` 将 `enabled` 设为 `true` 并确认后才打开；关闭期间写入循环直接返回，不检查文件系统、不运行 git、不向 obs-srv 发请求，也不推进候选状态。

- Mark model runs that use a Profile outside the active mode and show who chose it.
- Add an optional per-mode strict switch, off by default, that records and refuses explicit agent choices outside the mode.

- Operators can manage and switch built-in and custom model modes from Settings, the API, or the CLI. Switching validates all assignments together and preserves existing scoped overrides.
- Configuration export v5 carries custom model modes without credentials. Import continues to accept v4.

## [2.15.71] - 2026-12-08

### Fixed

- **Database transaction isolation, pool bounds, and hot-path indexes**: move memory-write git subprocesses outside PostgreSQL transactions and isolate post-write activity logging in a `SAVEPOINT`; wrap `delete_task` and `reset_task_for_restart` in single `FOR UPDATE` transactions; move subscription cursor reset lock polling outside transactions and add configurable pool sizing (`LOOPER_DB_POOL_MAX_SIZE`, default 20) with bounded acquire timeouts (`LOOPER_DB_ACQUIRE_TIMEOUT`); add online hot-path indexes for `schedule_notifications`, `llm_records`, `tasks`, `proactive_deliveries`, and `source_events`.
- **Cost guard startup queries and reservation rollback**: rewrite `cost_guard.history` into indexed `UNION` branches with minimal JSONB metadata projection, scope `cost_guard.limits` to active or recent tasks, remove duplicate `settings.load` in `initialize`, bind `dispatch_task_id` inside the guard lock, and roll back pending/queued reservations on `BaseException` during lock-outer I/O.
- **Batched housekeeping and obs-srv HTTP pooling**: add batched cleanup for `llm_record_events` and expired scheduled `tasks`, batch `source_events` body retention in `retain_bodies`, and reuse a shared `httpx.AsyncClient(trust_env=False)` with lifecycle cleanup in `vault_obs_srv`.

- **Lark stream pre-filtering and enqueue-before-ACK**: pre-filter non-`@bot` group chatter, own-bot echoes, and unsupported chat types before the in-memory stream queue, and enqueue before recording `seen` or sending `code: 200` ACK so `QueueFull` returns `code: 500` for platform redelivery instead of silently dropping operator messages.
- **Channel memory and local SQLite bounds**: clean up finished edit tasks and closures in `Gateway._edits` while retaining bounded edit-interval timestamps, prune processed `TelegramInbox` rows to the most recent 20,000 entries, and add `StatusLines.stop()` to cancel trailing edit tasks on shutdown.
- **Proactive delivery, subscriptions, morning brief, and mid-turn notices**: resolve Lark DM `ou_` targets to their native `oc_` sessions when checking recent user activity in triage, intent push, and intent rule delivery; prevent `StopIteration` in `SubscriptionRuns._finish_push` for `sending` segments and persist deferred digest bodies on `Outcome.DIGEST`; add a Chinese label for `triage` in morning briefs; and send Web `MERGED_REPLY` notices with `persist=False, ephemeral=True` so synthetic merge notices do not pollute chat history.
- **Remote task completion delivery**: wake single-task completions immediately (`due_at = now()`) while keeping the 60s batching window when concurrent tasks are still running for the same chat; raise inline Markdown delivery threshold to 4,000 characters for DM task notices; and suppress unusable loopback (`127.0.0.1` / `localhost` / `::1`) task links on remote chat channels.

- **Manager turn lock release on same-tick cancellation**: Bind the session's `lock_owner` atomically inside `turn_lock` acquisition for both user and background turns, so a cancellation on the same event-loop tick as lock acquisition always releases `turn_lock` instead of deadlocking subsequent turns.
- **Resident restore cancellation consistency**: Remove the outer `token.step("claude_start", ...)` wrapper around `_restore_resident` in Manager turn preparation and align `TurnStopped` handling with `_start_turn`, preventing secondary cancellation of stop cleanup and keeping `_process` and tool hooks consistent with `self._claude.started`.
- **Stale terminal goals in Manager prompts**: Remove terminal (`completed`, `failed`, `cancelled`, `stopped`) tasks from `_goal_snapshots` on `GOAL_STATUS` updates and filter terminal snapshots out when rendering active-goal sections for main, scoped, and background side-run prompts.

- **Responses API usage accounting and Pi chat streaming**: treat omitted `cache_write_tokens` on `/v1/responses` usage details (when `cached_tokens` is reported) as `0` instead of `None` in both the API runtime and `llmrec` capture while continuing to reject explicit `null` or invalid values; extract Pi runner `openai-chat` `terminalUsage` when the final usage chunk has `choices: null` or omits `choices`, without letting trailing empty chunks clear it.
- **`llmrec` SSE assembly and route cache**: ignore explicit `null` top-level, choice, delta, tool-call, and usage fields during `/chat/completions` and `/v1/messages` stream assembly so recording no longer drops content or fails with `unparsable_stream`; key the proxy's route cache by `(mtime_ns, ino, size)` and bound it as a 1024-entry LRU.
- **Pi runner compatibility, subagent waiting timeouts, and DSH SDK upstream normalization**: mark `PiRunnerRuntime.tool_run_command = False` so `explorer` rejects runner-mode Pi at configuration time (`runtime_lacks_cli_command`); extend `RunnerTurn.call_tool` timeouts for `looper_agent_spawn` and `looper_agent_wait` and exclude platform tools from `looper-dsh-timeouts` so `looper-dsh-platform` manages their `wait_seconds + 20s` deadline; normalize trailing `/v1` on DSH SDK Worker gateway upstream URLs with `anthropic_root` to avoid `/v1/v1/messages` 404s.

- **Subprocess pipe EOF deadlocks and Keeper descendant leaks**: bounded post-result and post-exit pipe draining in `single_run.run_once` and `PerTurnSession._run_turn` so inherited grandchild pipes no longer hang or drop a completed result; wired `proc_tree.TurnTree` tracking into `Keeper` so descendants spawned in separate process groups are cleaned up when a kept run exits.
- **Explorer concurrency slot storm, relative symlinks, and kept checkout cleanup**: pre-checked task concurrency slots before creating isolated explorer checkouts and added event-driven slot wakeups in `SpawnService`; allowed internal relative symlinks staying strictly inside the repository root in `explorer_checkout.prepare` while continuing to reject escaping, absolute, or cyclic symlinks; removed `.local/explorers/<id>` checkouts after collecting a kept explorer run.
- **Task Manager refusal lock release and prepare/verify stop responsiveness**: stopped idle resident sessions when a turn is refused or cancelled so `dir_lock` is released immediately instead of waiting for the idle reclaim timeout, and added cancellation checkpoints across prepare and readback verification.

- **Task cancellation run guards and orphan cleanup**: Include `STOP_RUN_NO` on `TASK_CANCEL` control requests, ignore stale or terminal cancellations so completed tasks and newer runs are not overwritten or killed, and persist `cancelled` status cleanly even when the task has no live Planner or router entry.
- **Serialized startup resume and DB re-verification**: Serialize `TaskRouter.resume_tasks` and `TaskRouter.start_tasks` through the router message loop (with lock fallback when stopped), re-verify task DB status before resuming or starting, and guard task assignment updates with `keep_ended=True` so stopped, cancelled, or completed tasks are never resurrected during deferred recovery.
- **Resumable planning task selection**: Preserve `planning` tasks on server restart when they are `awaiting_budget`, attached to a pending `cost_holds` entry, or waiting on an open pre-plan `agent_spawns` row instead of marking them `stopped`.
- **KeptRun fallback state cleanup and bounded detach wait**: Reset `_launching_kept`, `keepable`, and `_input_ready` cleanly when a `KeptRun` launch fails or falls back to a non-keepable run so `DrainScope.TURNS` waits for active fallback runs and `detach_kept` cannot hang indefinitely; bound the launch wait in `detach_kept` with `KEPT_DETACH_BUDGET_SEC`.
- **Planner replan cleanup for failure holds and advisor consults**: Clear `failure_hold` state during `_chat_replan`, ignore `skipped` steps in `_reported_status`, and cancel active advisor `consulting` checkpoints on replan so dropped or replaced steps cannot dispatch after consult completion.
- **Task-scoped room consult cancellation**: Index `ConsultService` tasks by `task_id`, add `ConsultService.cancel_task(task_id)`, and cancel queued and in-flight consults before worker slots are released during task stop, cancellation, and spend-cap teardown.

- **Work activity feed, Needs You inline actions, and task mutation safety**:
  critical task events (`refused`, `sandbox_denial`, `queued`, `error`,
  `ref_report`, and gate/approval events) and failed tool calls now stay visible
  at the top level of the Work activity feed while routine tool calls stay
  collapsed; disabled/unsupported Attention panes collapse to a compact bar
  instead of occupying half the viewport; Needs You cards now support in-place
  resolution for user gates, web confirmations, cost holds, and failure holds;
  Tasks and Task Detail disable Start/Stop/Delete actions while pending, await
  stop/delete cleanly with visible error alerts (removing the 500 ms sleep and
  swallowed error), and remove the stale mount-only Agent Timeline in favor of
  `LiveActivityFeed`.
- **Settings roles, persona address, and morning brief delivery readiness**:
  Settings → Roles now exposes `explorer` and `memory_draft` with accurate
  access/permission descriptions (no longer labeling read-only/no-tools roles as
  `--dangerously-skip-permissions`), and saving a non-Claude Shared defaults
  profile succeeds with a typed warning for inheriting no-tools uses instead of
  hard-blocking; Manager persona context now passes the configured operator
  `address` in operator sessions (while omitting it from group/other-DM
  name-only scopes) and removes the stale unused-prompt disclaimer; Morning
  Brief settings now display resolved delivery target readiness and warn when
  enabled bots are missing an operator ID.
- **Configuration backup upgrade/roundtrip and `loopercli` operator token discovery**:
  configuration export/import now preserves portable non-secret chat and system
  settings (timezone, reply language, morning brief, attention, session routing,
  and task conversation switches) and upgrades valid v1–v3 backups to v4 in
  memory; `loopercli` now auto-discovers `$LOOPER_OPERATOR_TOKEN_FILE` and
  `0600` `~/.looper/operator-token` on localhost, rejects stdin conflicts when
  both `--operator-token-file -` and `--body -` are passed, and aligns `--help`
  text with actual behavior.

- **Wait scheduling and GitHub PR baseline handling**: Restrict first-poll baseline suppression in `WaitService` to delta-based PR checks (`head_changed` and `new_comments`) so already-finished checks and merged/closed PRs become ready immediately instead of deferring into timeouts, and anchor `next_check_at` to `due_at` when a check runs before `due_at`.
- **Planner replan final summary preservation**: Compute task completion on the post-replan `PlanView` in `planner_protocol` so replans that drop remaining pending steps keep and require `final` instead of silently stripping it.
- **Acceptance runner per-attempt budget and error feedback**: Scope acceptance checking budgets per attempt with a 1800 s budget matching `MAX_TIMEOUT_SECONDS`, stop offering doomed retries once the attempt budget is exhausted, and include repairable required check errors (`timeout`, `changed_code`, `output_limit`, `artifact_invalid`) in retry feedback.
- **Advice lint HTTP route false positives**: Exempt URI routes preceded by HTTP methods (such as `POST /api/v1/...` and `GET /v1/...`) while continuing to block host filesystem paths, and report line and column locations in lint diagnostics.
- **Grok ACP abnormal exit usage preservation**: Preserve accumulated prior-turn token counts and mark `usage_complete` false when a Grok ACP steering run exits abnormally without final meta usage.
- **Runtime neutrality in network pause and task Manager context maintenance**: Resolve connectivity probe URLs through `RuntimeAdapter.probe_url` across all runtimes instead of hardcoding Claude/Codex only, and persist `launch.runtime.type` instead of hardcoded `"claude-code"` in `task_manager_context`.

- **Web SSE stream durability**: Evict the oldest non-terminal event instead of dropping terminal events (`answer.final`, `turn.completed`, `turn.failed`) when a reply SSE queue is full, bound `_sse_queues` to `AWAITING_MAX` to prevent leaks from unconnected replies, and reset the `iter_sse_events` idle deadline on every delivered event so active multi-minute turns are not cut off at 5 minutes.
- **Work conversation scrolling, task switching, and disconnect recovery**: Update scroll view state without triggering React re-renders, debounce scroll persistence to `sessionStorage` with synchronous flush on `pagehide` and unmount, use passive scroll listeners without `characterData` mutations or unbounded layout effects, cache the global `task_conversations/get` switch across task switches, wire the running task manager profile picker when task mode is enabled, reconnect `streamChatThread` with exponential backoff plus history catch-up, and verify server `turn_state` via history polling before clearing `replying` on reply stream disconnect.
- **Chat page storage safety, scroll behavior, background polling, and history merge**: Guard `localStorage` message caching against quota errors with oldest-cache eviction and skip intermediate writes during streaming, keep auto-scroll anchored only when near the bottom or after sending (using direct `scrollTop` jumps while streaming), pause idle polling and `watchChat` SSE while the Chat page is inactive, and merge late `fetchChatMessages` responses by ID instead of overwriting newly sent messages.

### Changed

- **Group actions**: the bot's configured operator, when verified as a person in an explicitly bound group, can confirm operator operations, submit trusted gate text, handle intents, and decide chat-owned spend holds. A group operator confirmation requires the chat to remain bound to the Manager that asked for it. In a group with no explicit binding, and whenever the sender's kind is missing, unknown or not a person, the configured operator is not treated as the operator: a typed confirmation there is refused, where it was accepted on the sender's id alone before. Group receipts only identify records that belong to the current chat.
- **Default Manager group bindings**: non-operator members admitted through a non-legacy binding can chat without Looper tools. The Legacy scope grants members Looper tools. Built-in runtime tools remain available while group turns share the main session. Opening a binding to everyone lets more members speak.
- **Configuration export**: `looper_config_export` remains available in group turns that use the shared tool list and allow Looper tools.
- **Cross-chat actions**: a quoted reply cannot act on an intent from another chat. When an intent or spend hold belongs elsewhere, the reply does not identify the record. A group can decide a spend hold owned solely by that chat.
- **Group spend shortcuts**: a bound group operator's bare `继续` or `停` considers only pending holds owned by that chat. When none qualifies, the shortcut uses the same reply as for an unavailable hold, and a member's explicit `继续 C-n` or `停 C-n` in a bound group gets that same reply. Continuing a budget hold requires a new limit. An unanswered question can still be continued without an amount.
- **Lark sender identity**: a private Lark chat records a sender as a person when the sender type is missing or unknown; a group message that carries no sender type leaves the sender's kind unset. Group operator actions require a verified person sender.
- **Manager daily cap**: group turns again follow the Manager's daily spending cap without the direct-chat operator exception, matching the main branch.

- **Faster server startup and upgrade restarts** (Refs #2306):
  - Skip reading `web/` source files during `manifest_from_directory` when `web/dist/.source-fingerprint` is present (while still verifying built assets under `web/dist/` byte-for-byte), read manifest files concurrently, and hash each canonical file path once.
  - Begin warming `code_manifest` concurrently at the start of `looper serve`, run Codex/Grok/coco login home inspections concurrently off the event loop (before `reclaim_unused`), probe enabled Lark bot profiles concurrently while deduplicating shared profiles and reusing the fresh startup identity cache on the first registration pass, and defer already-registered coco model catalog warming until after HTTP starts listening.

## [2.15.70] - 2026-12-08

### Fixed

- CI now reports the time left for pytest after setup and flags timeouts or interrupts once the shard's test budget has elapsed. Diagnostic failures leave the test result unchanged, and pytest output is logged as plain text without creating workflow annotations. The self-hosted pool keeps budget-exhausted shards failed and explains why it skipped the retry.

- **Lark catch-up accounting and reason-graded self-checks.** Every message counted in `messages_found` lands in an explicit bucket: `handled`, `duplicates`, `too_old`, `failures`, `interrupted` on cancellation, or `ignored` with a breakdown by reason. An accounting mismatch is logged as `unaccounted`. The `dropped` count keeps its existing definition. Intentional skips (`too_old`, `stale`, and `boundary_expired`) are status warnings outside Needs you, including rows previously acknowledged as failures. `looper service status` displays warnings separately, and only failures mark the checks as degraded. A failed message fetch records its reason and tells eligible senders the message could not be read. The size warning is reserved for messages confirmed over the limit.

## [2.15.69] - 2026-12-08

### Changed

- **Darwin kernel CI gate (#2323)**: A Python Tests run whose darwin-kernel job never executed now ends **red** with `DARWIN_KERNEL_NOT_EXECUTED` instead of green with a warning, and a dropped job is no longer reported as a test failure.

### Fixed

- Lark channel status returns partial results at its time budget while CLI cleanup finishes separately (#2301).
- Lark propagates thread lookup cancellation to notification callers while preserving accepted sends in the outbox. It stores unresolved thread associations across restarts and bounds parent lookups by the original read deadline (#2309).
- A Lark message read's deadline now includes reaping its sibling call, so a read that finishes within the last 2 seconds before that deadline can be treated as a timeout and its items are dropped.

## [2.15.68] - 2026-12-08

### Fixed

- The end notice states the length of a long result and where to read it ([#2318](https://github.com/foolzzz/looper/pull/2318)). When the last verified step's own stored summary is longer than 1,000 characters, the notice adds how many characters that result is, that it was not sent with the message, and the task page: an absolute address when the chat can open one, otherwise the Looper task page named with the task id. The line is added after the notice is built, so it does not shorten the planner's text, including when that text has no Delivered heading. The dashboard end text gets the same line, and so does a successful completion turn's reply — in a chat and in the dashboard conversation alike. The read gives up after two seconds, and a miss leaves the notice unchanged. One completion turn's reads share a five-second bound: fact lines already added stay, and a task the bound does not reach is sent as if it had no stored result. That expiry is not a failed turn. At or below 1,000 characters the notice is unchanged. Segmented delivery of a long result comes in a later version.

### Changed

- A GitHub release, its wheel and its image are published only by a `workflow_dispatch` of the Release workflow on `main`. For image releases, a tag push runs verification and shows the publishing jobs as skipped. The installed-runtime gate is read from that workflow revision. [#2314](https://github.com/foolzzz/looper/issues/2314)

## [2.15.67] - 2026-12-07

### Changed

- **Default behaviour changes — Schedule alert repeat limits and gate reminder backoff (#2026):** Existing installations get these limits automatically on upgrade (no feature switch is added). For any schedule with a chat target (both direct messages and group chats; there is no separate group-chat pacing interval), at most **1 alert per alert kind per 24 hours** and at most **1 failed-run message per 24 hours** reach the chat (previously: unlimited, every alert episode, recovery, and failed run pushed to the chat); later episodes and their recoveries stay on the dashboard, and the first alert after the window is prefixed with `24 小时内第 N 次告警：`. While a `failures` alert is open, `stale` alerts and their recoveries stay on the dashboard (previously: sent alongside `failures`). User-gate reminders now fire at most **3 times** per gate at **1x, 2x, and 4x** the project's `gate_reminder_hours` (default **24 h, 48 h, 96 h**), anchored to when the gate opened rather than the latest message or reminder, then stop while the gate remains in Needs you and the morning brief (previously: unlimited repeats every 1x `gate_reminder_hours` after the latest activity). When `delivery.enabled` is on, only the opening notice and the 1st reminder stay `blocking`; from the 2nd reminder on they become `normal` proactive traffic and follow quiet hours (default 22:00–08:00 for both direct and group chats) and the direct-chat daily cap (default 5/day) (previously: every reminder stayed `blocking`). There is no switch to turn these limits off; per-project reminder intervals remain configurable via `projects.gate_reminder_hours` (default 24 hours, `0` disables), and quiet-hours/cap enforcement remains governed by `delivery.enabled`.
- **默认行为变更（Default behaviour changes）——定时任务告警重复上限与关卡提醒退避（#2026）：** 已有安装升级后直接生效，**未新增开关**。定时任务告警上限：同一任务同一告警类型对聊天（私聊与群聊统一规则，本变更不另设群聊专属投递节奏间隔）**每 24 小时最多 1 次**，失败运行消息同样**每 24 小时最多 1 次**（旧值：无上限，每次告警发作、恢复及失败运行均推送到聊天）；窗口内后续发作及恢复仅记在控制台，窗口过后首次推送加前缀 `24 小时内第 N 次告警：`；`failures` 告警未恢复期间，`stale` 告警及其恢复留在控制台（旧值：照常推送）。关卡提醒次数：每个关卡最多提醒 **3 次**，按项目 `gate_reminder_hours`（默认 24 小时）的 **1 倍、2 倍、4 倍**（默认打开后 **24 小时、48 小时、96 小时**）触发，全部锚定关卡打开时间且不再因用户或 Planner 发言后移，3 次后停止推送，关卡仍保留在「需要你处理」和晨报中（旧值：无次数上限，按打开/最近发言/上次提醒中最晚者每 1 倍间隔持续提醒）。开启 `delivery.enabled` 时，仅开场通知和第 1 次提醒保持 `blocking`，第 2、3 次提醒改为普通主动消息，遵守免打扰时段（默认 22:00–08:00，私聊与群聊均适用）及私聊每日上限（默认每日 5 条）（旧值：全部提醒均为 `blocking`）。上述上限没有关闭开关；项目级关卡提醒间隔仍可通过已有配置 `projects.gate_reminder_hours` 调整（默认 24 小时，`0` 为关闭），免打扰与日上限仍由已有开关 `delivery.enabled` 控制。

- **Default behaviour changes — Failure typing defaults to `record` when unset** ([#2037](https://github.com/foolzzz/looper/pull/2037)): With no `engine.failure_typing` row in `system_settings`, failed runs are now classified and stored locally (`record`, zero model calls); `act` (retries, holds, recovery) and account admission stay off until explicitly enabled, and any installation with an explicit stored value keeps it. Unknown stored values and failed reads still count as `off`. To switch back to `off`, run `engine_settings.update` with `{"failure_typing": "off"}` (followed by `confirm`), run `loopercli engine-settings update --failure-typing '"off"'` followed by `loopercli confirm <confirmation_id>`, or open Dashboard Settings → LLM Providers → 引擎失败处理, select `off · 关闭`, save and confirm.

- **默认行为变更——未配置失败分类时默认启用 `record`**（[#2037](https://github.com/foolzzz/looper/pull/2037)）：当 `system_settings` 中未配置 `engine.failure_typing` 时，失败运行将默认按本地确定性规则分类并记录（`record`，不调用模型，不改变重试、汇报、挂起与默认准入控制流）；`act` 与账号准入仍默认关闭，已有显式配置值的安装保留原值，未知配置值与读取失败仍按 `off` 处理。如需关闭回到 `off`：通过 `engine_settings.update` 传入 `{"failure_typing": "off"}` 并确认，或执行 `loopercli engine-settings update --failure-typing '"off"'` 后按提示执行 `loopercli confirm <confirmation_id>`，或在 Dashboard「设置 → LLM Providers → 引擎失败处理」中选择 `off · 关闭` 并确认保存。

- **Stable Manager context is on unless an install stored it off** (`manager.stable_context`). A missing row is on; a stored `true` is on; any other stored value, including `false`, stays off after an upgrade. Nothing migrates the key. Turn it off with `loopercli stable-context-settings update --enabled false` (`POST /api/v1/stable_context_settings/update`). There is no dashboard switch. Read it back with `POST /api/v1/stable_context_settings/get` (`enabled`, plus `enabled_is_default`, true when no row is stored). 默认行为变化：没有存过 `manager.stable_context` 时稳定上下文为开；已经存成 `false` 的安装升级后仍是关。关掉：`loopercli stable-context-settings update --enabled false`（`POST /api/v1/stable_context_settings/update`）。仪表盘没有这个开关。读回：`POST /api/v1/stable_context_settings/get`。
- **Turn context is on unless an install stored it off** (`manager.turn_context.enabled`). A missing row is on; an explicit `false` stays off after an upgrade and is not rewritten on load. The model then does not see the turn-context block. High-risk confirmation still refuses a non-operator, because speaker classification does not follow this switch. Turn it off with `loopercli turn-context-settings update --turn-context-enabled false` (`POST /api/v1/turn_context_settings/update`) or Settings → Chat, uncheck 「每轮上下文」. Read it back with `POST /api/v1/turn_context_settings/get` (`turn_context_enabled`, plus `turn_context_enabled_is_default`, true when no row is stored). 默认行为变化：没有存过 `manager.turn_context.enabled` 时每轮上下文为开；显式关掉的安装升级后仍是关，模型看不到这段，但高风险确认仍拒绝非操作者。关掉：`loopercli turn-context-settings update --turn-context-enabled false`，或仪表盘「设置 → 聊天」取消「每轮上下文」。读回：`POST /api/v1/turn_context_settings/get`。
- **Research order is on unless an install stored it off** (`manager.research_order`). A missing row adds the lookup section to the default Manager's instructions; a stored `false` leaves that section out, including after an upgrade. Turn it off with `loopercli chat-settings update --research-order false` (`POST /api/v1/chat_settings/update`). There is no dashboard checkbox. Read `research_order` from `POST /api/v1/chat_settings/get`, plus `research_order_is_default` (true when no row is stored). 默认行为变化：没有存过 `manager.research_order` 时，默认管家的说明里有查阅顺序；已经存成 `false` 的安装升级后仍没有这段。关掉：`loopercli chat-settings update --research-order false`（`POST /api/v1/chat_settings/update`）。仪表盘没有这个勾选。读回：`POST /api/v1/chat_settings/get` 的 `research_order`。
- **The delivery guard is on unless an install stored it off** (`manager.delivery_guard.enabled`). A missing row is on. A successful empty reply to a user turn continues the same Manager session, at most twice; a reply that already has text is unchanged. A stored `false` keeps the old path, including after an upgrade. Turn it off with `loopercli delivery-guard update --enabled false` (`POST /api/v1/delivery_guard/update`). There is no dashboard switch. Read it back with `POST /api/v1/delivery_guard/get` (`enabled`, plus `enabled_is_default`, true when no row is stored). 默认行为变化：没有存过 `manager.delivery_guard.enabled` 时投递守卫为开；用户回合成功但回复为空时，同一管家会话最多再继续两次。已经存成 `false` 的安装升级后仍走原来的路径。关掉：`loopercli delivery-guard update --enabled false`。仪表盘没有这个开关。读回：`POST /api/v1/delivery_guard/get`。
- **The ledger is on unless an install stored it off** (`ledger.enabled`). A missing row records waiting items, decisions and who does what, and the default Manager gains the ledger tools. A stored `false` stays off after an upgrade. Turn it off with `loopercli chat-settings update --ledger-enabled false` (`POST /api/v1/chat_settings/update`) or Settings → Chat, uncheck 「账本」. Read `ledger_enabled` from `POST /api/v1/chat_settings/get`, plus `ledger_enabled_is_default` (true when no row is stored). 默认行为变化：没有存过 `ledger.enabled` 时账本为开，默认管家得到账本工具；显式关掉的安装升级后仍是关，不再登记新的。关掉：`loopercli chat-settings update --ledger-enabled false`，或仪表盘「设置 → 聊天」取消「账本」。读回：`POST /api/v1/chat_settings/get` 的 `ledger_enabled`。
- **A stored-off turn context is one health warning** (`manager.turn_context.enabled`). When that key is stored as any value other than `true` (including `false` and `0`), the existing system status checks (the same list and warning status as a provider quota problem) include one item: the model no longer sees the per-turn context and the prompt-level authorisation and privacy rules; code-level speaker identification and the refusal of high-risk confirmations from non-operators stay in force. Turn it on with `loopercli turn-context-settings update --turn-context-enabled true`, or Settings → Chat, enable 「每轮上下文」. A missing row, a stored `true`, and a failed read add nothing. The default stays on, and startup is not blocked. 已经把 `manager.turn_context.enabled` 存成不是 `true` 的值（包括 `false` 和 `0`）时，系统状态检查里多一条警告，与提供商配额问题同一列表、同一警告级别：模型不再看到每轮上下文，以及提示里的授权和隐私规则；代码层的说话人识别，以及对非操作者的高风险确认拒绝，仍然生效。打开：`loopercli turn-context-settings update --turn-context-enabled true`，或设置 → 聊天勾选「每轮上下文」。没有这一行、存成 `true`、或读失败时不出现。默认仍是开，不拦启动。
- **Manager metrics are on unless an install stored them off** (`manager.metrics.enabled`). A missing row records turn and proactive-delivery observations and does not change the Manager's prompt. A stored `false` stays off after an upgrade. Turn it off with `loopercli manager-metrics-settings update --enabled false` (`POST /api/v1/manager_metrics_settings/update`) or Settings → Chat, uncheck 「记录管家体验指标」. Read it back with `POST /api/v1/manager_metrics_settings/get` (`enabled`, plus `enabled_is_default`, true when no row is stored). 默认行为变化：没有存过 `manager.metrics.enabled` 时体验指标为开，只记录，不改变管家看到的内容；显式关掉的安装升级后仍是关。关掉：`loopercli manager-metrics-settings update --enabled false`，或仪表盘「设置 → 聊天」取消「记录管家体验指标」。读回：`POST /api/v1/manager_metrics_settings/get`。

- **Default behaviour changes:** Task conversations and the Work page are enabled after installation or upgrade when `tasks.conversations.enabled` has never been set. Existing explicit off settings stay off. To turn off both task conversations and the Work page, submit `{"enabled": false}` to the operator-only `task_conversations.update` operation and confirm the change. [#2040](https://github.com/foolzzz/looper/pull/2040)
- **默认行为变更：** 安装或升级后，未设置 `tasks.conversations.enabled` 的实例默认开启任务会话和工作台。已显式关闭的实例继续关闭。要同时关闭任务会话和工作台，请通过仅限操作者的 `task_conversations.update` 提交 `{"enabled": false}` 并确认变更。 [#2040](https://github.com/foolzzz/looper/pull/2040)

- Claude Code run records list every distinct model reported by the root agent in first-seen order.

- The maintainer command `scripts/release/release_tag_dispatch.py` verifies the tagged commit and looks for a Release run. If the push starts no run within 90 seconds, the command dispatches once and waits for it to appear. It asks GitHub to cancel that dispatch if a push-triggered run appears during the second wait, and exits with an actionable error if neither run appears. When a dispatch fails, the command can be run again; the receipt survives only a dispatch that may have reached GitHub.

- Task memory retrospectives write a single replacement when new evidence corrects an existing lesson, preserving details that still hold. [#2117](https://github.com/foolzzz/looper/pull/2117)

- **Default behaviour changes** (#2116): This change takes effect only when event triage (`subscriptions.triage.enabled`, off by default) is enabled; installations that keep event triage off see no change. When event triage is enabled, the triage classifier puts the operator's own progress or status notes (what they finished or plan to do next on their own work, anchored to the operator participant marker) into `digest` for the morning brief instead of `ignore`, while keeping replies/acknowledgements to others and other people's progress notes excluded. On a weekday where the operator's own progress notes are the only brief content (with no other section, including non-empty task sections, and no non-operator triage event), the morning brief still sends nothing (`skipped`) and carries those notes into the next non-empty brief so the number of briefs sent does not increase; only triage entries rendered into a sent or uncertain brief are marked consumed. Carried notes are bounded to the last 7 local days in the operator's time zone (starting at local midnight 6 days before the brief's local date); older notes are not shown and never widen the read window. To turn this off, disable event triage via `triage_settings.update` (`{"enabled": false}`), disable the morning brief via `morning_brief.update` (`{"enabled": false}`), or override the triage subscription's criteria.
- **Default behaviour changes（中文）**（#2116）：本改动仅在事件分流总开关（`subscriptions.triage.enabled`，默认关闭）开启时生效；未开启事件分流的安装无任何效果。开启事件分流后，分流分类器会将操作者本人（带有参与者本人标记）记录自身进展或下一步工作计划的消息归入 `digest`（进入晨报摘要）而非 `ignore`，对他人的回复/确认及其他人的进展消息仍排除在外；若某工作日只有操作者本人的进展摘要、没有其他晨报分段（含非空任务分段）或非本人分流事件，当日晨报照旧跳过不发送，并将这些进展留待下一份非空晨报一并带上（不增加晨报发送次数）；仅实际渲染进已发送或结果待定晨报的分流条目会被标记为已消费。留存窗口以操作者所在时区的近 7 个本地日为上限（最早到晨报本地日期前 6 天的本地 00:00）；更早的笔记不会展示，也不会继续拉宽读取窗口。如需关闭，可通过 `triage_settings.update` 将 `enabled` 设为 `false` 关闭事件分流、通过 `morning_brief.update` 将 `enabled` 设为 `false` 关闭晨报，或在对应分流订阅的标准中单独覆写。

- **Default behaviour changes**: A checkout upgrade (`looper service upgrade`) leaves `uv sync` out of the stopped interval when the target's lock and the live environment match. Force that sync with `looper service upgrade --full-sync` (default off). `--dry-run` prints `dependency sync would skip` or `dependency sync would run` and the reason; an uncertain or failed comparison prints `would run`. After the upgrade the command prints the deploy readback line `dependency sync skipped: …` or `dependency sync full: …`, and the same text is the `dependency_sync` field of the `service_upgrade` JSON line in the service log. If the new version does not start after a skipped sync, the upgrade restores the previous checkout and restarts the previous version, and the error names `--full-sync`. ([#2072](https://github.com/foolzzz/looper/pull/2072))
- **默认行为变化**：checkout 升级在目标锁与当前环境一致时，停机窗口内不再执行 `uv sync`。强制在停机窗口内完整同步用 `looper service upgrade --full-sync`（默认关闭）。`--dry-run` 打印 `dependency sync would skip` 或 `dependency sync would run` 以及原因；比对不确定或失败时打印 `would run`。升级结束后，命令打印部署读回行 `dependency sync skipped: …` 或 `dependency sync full: …`，同一段文字也是服务日志里 `service_upgrade` JSON 的 `dependency_sync` 字段。跳过同步之后如果新版本没有启动，升级会恢复升级前的 checkout 并重新启动旧版本，错误信息里写明 `--full-sync`。

- **Default behaviour changes:** When the knowledge vault holds and names at least one writable folder but no registered generated folder, unattended vault writes stop. A Planner, Worker or room seat is not offered `looper_vault_write`, and a task's vault closeout does not run. Register a folder with `generated_folders` on `knowledge_vault.update` (each path inside a writable folder) to resume them. A write the operator confirmed in the turn still follows only the writable-folder rule. `knowledge_vault.get` reports `unattended_writes` as enabled or disabled with one of five typed reasons, and `looper claude-code status` prints that line, or `unknown` for any other reason. ([#2025](https://github.com/foolzzz/looper/pull/2025))
- **默认行为变更：** 知识库已可用、至少有一个可写目录、且没有登记生成目录时，无人值守写入停止。Planner、Worker 和房间席位不再获得 `looper_vault_write`，任务的知识库收尾也不再运行。在 `knowledge_vault.update` 上用 `generated_folders` 登记一个位于可写目录之内的文件夹即可恢复。操作者在当次回合确认的写入仍只受可写目录规则约束。`knowledge_vault.get` 用 `unattended_writes` 报告启用或停用以及五种有类型的原因之一，`looper claude-code status` 会打出这一行；其他原因显示为 `unknown`。([#2025](https://github.com/foolzzz/looper/pull/2025))

### Fixed

- A tool-less DSH launch that stops before the child receives its provider key now drops that key immediately. The key no longer stays in memory until the handoff timer expires. A handoff whose expiry timer does not start is not kept, and an error while preparing the launch environment is still recorded as a start failure.

- Follow a GitHub pagination link only when it is the same releases or artifact collection, or the same container package. Before a numeric repository page is read, the release asks the repository endpoint for that owner and name's id. The page is read only when its id is the same, which is one extra request, and only when a numeric page would be read. If that lookup errors or returns no id, the numeric page is not read. When the ids differ, the error names both. Later pages must keep that id. Container package version pages are followed. A link with another host, userinfo, a non-canonical path, or a different repository or package is refused, and the error names the link and the reason.

- Release publishing now uses the Actions actor and token to request a GHCR push token before assigning the version tag. Token exchange failures and denied manifest writes show guidance for their respective errors.

- A pinned gate or background Manager side run waits for its provider's lease and for a frozen quota window before it starts, the same way the main-session turn it replaces does. The wait shows on the planner activity line for a gate, and on the Manager turn log for background work. A gate model's time limit starts after the account is free; a background turn's existing deadline still includes the wait. A pinned background side run that is still waiting does not keep a service drain waiting, and a stop during that wait ends the turn before the side session starts. With no pin, behavior is unchanged.

### Added

- **Optional morning brief task sections** ([#2126](https://github.com/foolzzz/looper/pull/2126)). Enable `morning_brief.task_sections` in dashboard chat settings or with the operator's `morning-brief update` command to include anomalies and recently completed manual tasks in Telegram and Lark operator DMs. Monday's sections run from Friday 00:00 through Monday 00:00 in the brief's timezone, so Friday is not dropped over the weekend. Any other workday covers only the previous local day. A weekday holiday still sends and does not widen that window; there is no holiday calendar. The switch stays off until the operator turns it on.
- **晨报可选任务摘要**。在仪表盘聊天设置或操作者的 `morning-brief update` 命令中打开 `morning_brief.task_sections`，Telegram 和飞书私聊晨报即可包含异常和最近完成的手动任务。周一的这两节从当地周五 00:00 覆盖到周一 00:00，避免周五的失败和完成在周末被漏掉；其它工作日只覆盖上一个本地日。工作日假日仍会发送，且不会把窗口拉长；没有节假日表。开关在操作者打开之前保持关闭。

## [2.15.66] - 2026-12-07

### Fixed

- When enforcement is on, Cost Guard retries failed terminal run writes after database recovery so finished runs release their budget reservations without a service restart.

- When enforcement is on, Cost Guard caps its failed terminal write queue. A database outage pauses retries briefly. Any other failure that is not a permanent data error waits behind the other queued writes and uses that same pause, so one stuck write cannot block the queue or be retried on every admission. A new failure is logged again after a write is reconciled or the queue drains; repeats during the same incident stay on the hourly warning, with a debug line in between. Scheduler ticks refresh history after reconciliation or a day rollover. The operator API reports the number of queued writes.

- **Image publication provenance**: a recorded image is accepted only for one full git ref, so a branch and a tag that share a short name are different sources. The publication record stores the run's full execution ref, event, workflow and commit, and a later move of the default branch does not drop that record. A dispatch from the default branch may reuse a tag only while that tag still points at the recorded commit. An existing record is refused when the target ref does not exist. The first move-or-keep plan comes from a packages-read job. The mutable tag is left in place when the candidate is already the newest image it names, and the job that can move it logs in only after a fresh read still says to move.
- **Installed runtime gate on image releases**: an image release requires the same successful Installed runtime tests run as a wheel release, after the tag checks and before the release body, the image build, and publication.

- **Stop gracefully during start-up** ([#2190](https://github.com/foolzzz/looper/pull/2190)). `looper serve` handles SIGINT and SIGTERM before it starts channels or opens the normal HTTP listener, and the outbound startup gate opens at that same installation, before the bus, channel adapters, the HTTP listener, and cost-confirmation notices. Nothing in a healthy start waits on a closed gate, so that start does not use the gate's fallback. A degraded start does not wait on the gate either: the healthy continuation opens it, and the fallback stays for a waiter that outlasts its deadline. Unanswered cost questions are recovered in the scheduler's first background round, after the listener is up. A signal interrupts start-up and runs the regular bounded shutdown, including keeper handover in turns-drain mode. After a graceful stop during startup or normal operation, Lark and Telegram keep the transport receipts for interrupted replies and task notices. On restart they skip accepted parts and resume unsent parts. An in-flight text fallback interrupted before its receipt is treated as uncertain. An uninterrupted start retains its existing service and replay order.

- **Suppress false model-mismatch INFO log for Claude Code aliases**: closing a run record now checks the account's alias map before logging a difference between the requested launch model and the runtime's reported init model, so aliases such as `opus` resolving to `claude-opus-5-5` are not logged as mismatches.

- **Outbox claim release**: Lark and Telegram retry releasing a claim after a send is cancelled before calling the platform if the database is temporarily unavailable. If the release is saved before shutdown, the next start can deliver the queued message. Otherwise, the existing restart recovery rules apply.

- Settlement records and by-model cost views use a model reported later in the run when the init event omits it. If the runtime reports no model, runs with evidence of a model call or spend use the launch model. Runs that fail before calling a model, including those that emit an error result without usage, rebuild in the cost guard ledger as known zero spend.

- A Stop sent immediately after Start follows it through the task queue, even while the task still shows as Ready. Repeated requests stop that run only once.

### Added

- **GHCR release image**: release jobs publish a multi-arch Docker image to GHCR after an anonymous-pull gate, starting with v2.15.66. v2.15.64 stayed wheel-only; v2.15.66 is the first image release. A one-time bootstrap workflow publishes only `ghcr.io/foolzzz/looper:bootstrap-<run id>`.

### Changed

- **Docker base image updates**: Dependabot opens at most one weekly pull request for the Docker base image.

- **Prompt eval default real-mode model**: pinned the default `--model` of `evals.prompt_regression` (`run` and `dialogs`) from the moving `haiku` alias to `claude-haiku-4-5-20251001` (#2232), renamed the matching committed baselines to `real-claude-haiku-4-5-20251001.json` and `dialogs-real-claude-haiku-4-5-20251001.json`, and flagged per-case resolved-model differences on the comparison table's first line while suppressing regression markers for differing cases and suite-level regression markers when any shared case differs.

- Document how to interpret an `uncertain` Telegram outbox receipt after graceful shutdown, including when the message may already be in the chat, and clarify that Lark retries with the original key only while both the delivery deadline and deduplication window are open.

- Default behaviour change: Graceful shutdown waits up to five seconds for in-flight Telegram outbox sends to be recorded as sent with their message IDs. The shutdown wait never resends a message.

- The graceful stop now logs when it waits for Telegram sends in flight, how long, and whether they settled. Default behaviour is unchanged apart from the two log lines.

- **`looper service upgrade --dry-run` lists the runs a FULL upgrade would end** ([#2242](https://github.com/foolzzz/looper/pull/2242)). When the plan is FULL and runs are in progress, the dry run prints one line per run that would be ended if it is still active at the drain deadline, keepable and non-keepable, with its task, step, role and how long it has been running, then the total. It also says that runs still active at the deadline are ended and dispatched again as the same attempt after the restart. A FULL dry run with nothing in progress, and every other plan, prints the same text as before.

- **obs-srv knowledge vault settings view and read-only connection check** ([#2009](https://github.com/foolzzz/looper/pull/2009)): the Manager's compact settings view now reports `backend`, `obs_srv_url`, `obs_srv_scope` and `obs_srv_root` for an obs-srv vault instead of `path: null` while excluding tokens, token file paths, admin URLs and probe data; Settings → Knowledge vault displays the saved obs-srv backend address and runs a read-only Test connection probe (`knowledge_vault.get` with `probe: true`) without saving edits or sending credentials, with server-side token redaction on probe errors.

## [2.15.64] - 2026-12-06

### Added

- **Agy Worker and Reviewer profiles.** The built-in `agy-login` provider shows
  sign-in status based on runs. Agy quota is unavailable. Add an exact model ID under the
  provider's Models list, then select an Agy profile for Worker or Reviewer in
  Model uses. Other uses report the capabilities they require.
- **Default registration.** Agy now appears in Agent Runtimes on every installation.
  A missing executable is shown as uninstalled.
- **Task Manager sandbox.** Its protected workspace configuration includes the
  Agy `.agents` directory.
- **Agy launch checks.** Looper refuses workspace hooks and agent definitions in
  the work directory, added directories, and their subdirectories, and names the
  configuration path in the refusal.

- **Agy diagnostics.** ACP output, stderr and the CLI log stay in the private
  run directory until it is cleaned up. Version detection uses an isolated
  probe directory.

- **Independent Agent Profile overrides for `manager.background` and `gate`**: operators can pin a dedicated read-only-enforcing Agent Profile for background Manager turns (completion, idle check, triage) and Planner user-gate turns via `model_uses.set` / `model_uses.clear` and `loopercli model-uses`, stored in `model_use_profile_overrides` and carried by configuration export/import (`model_use_overrides`). When set, those turns execute in a short-lived read-only side session without changing the main session's resident process or binding, and main flows validate scope/generation/snapshots before committing results and injecting provenance-tagged summaries into the next main turn. When unset, default behavior is unchanged.

- Worker and Reviewer subprocesses use OS process confinement when enabled by an operator. The run record shows the confinement decision, including project exemptions and launch refusals.
- Enforced confinement refuses hosted Pi and DSH runs unless the project has an explicit exemption.

- Operators can pin an Agent Profile for read-only consults through the model-use API and CLI. A consult checks the chosen Profile against the source session's runtime and provider. Clearing the pin restores seat inheritance.
- The model-use API reports that Manager handoffs require the previous session to author them.

- Add a Docker example for building a Looper image with a pinned Claude Code CLI
  and a dedicated login volume.

- Docker Compose deployment with PostgreSQL 16, persistent volumes, and English and Chinese deployment guides. Build the image locally from the repository.

### Changed

- `looper service` in the Looper image directs operators to Docker Compose for lifecycle management.

- **Docker image build definition**: added a multi-stage `Dockerfile`, `.dockerignore`, and PR build verification workflow for building the Looper wheel and non-root base image (no published image yet).

- Open named sessions in the default Manager's dashboard chat. Switch between separate histories, rename or archive a session, and return to the existing main conversation.
- Task completions, gates and task budget questions follow the named session that started the task.
- When named sessions are in use, briefs and global budget questions without a configured destination can reach the main dashboard conversation.

- Operators can read and store a global process-confinement mode and a per-project exemption with a reason. The mode defaults to off, so current runs are unchanged. The engine can build a macOS Seatbelt or Linux bubblewrap policy that would refuse reads of the runtime root and outbound connections to the configured database port. A read grant whose resolved path is the runtime root, an ancestor of it, or anything inside it is refused, including built-in auth directories, login files and Keychain exceptions. A directory is not accepted as a prompt, Claude settings, or mcp file grant. A prompt, Claude settings, or mcp path that exists but whose type cannot be determined is refused. A path that is not there yet is unchanged. macOS Seatbelt denies that database TCP port on every address. Linux bubblewrap does not kernel-block the TCP port; it confines the filesystem and unix sockets only. The Seatbelt policy lets setuid `ps` run outside the sandbox so a confined process can still identify processes. Nothing launches under that policy yet. When enforced mode is stored and the host cannot apply it, the dashboard start-up checks include that failure.

### Changed

- A source install without built dashboard assets explains the missing build at start-up and on the dashboard URL.

### Fixed

- **DSH tool-less roles keep the provider key out of the child environment** (`looper/agents/runtimes/dsh.py`, `looper/agents/runtimes/dsh_runner.py`, `looper/agents/runtimes/dsh_bootstrap.mjs`): `[runtimes] dsh = "runner"` and `[runtimes] dsh = "cli"` both omit it. The child reads the key from an inherited descriptor at process start, before its packages load, and supplies it through the credentials service.
- **The first upstream error is scrubbed before it is stored or emitted** (`looper/agents/runtimes/dsh.py`, `looper/agents/single_run.py`, `runners/dsh/src/failure.ts`, `runners/dsh/src/provider.ts`, `runners/dsh/src/turn.ts`): the raw key and the encodings an error can echo are removed from the message and from every other error field, on the CLI path and the runner path, including an attempt that is not retried.
- **The DSH session and its bash command each drop provider-key variable names** (`runners/dsh/src/session.ts`, `runners/dsh/src/exec.ts`, `runners/dsh/src/key-env.ts`).
- **The inherited descriptor is readable only by that child.** The key is not kept for a later launch. A launch that never starts drops its key 30 seconds after it was armed, even while the process is otherwise idle. A key that does not fit in one bounded write is refused.
- **Encoded forms are registered for DSH only.** Other runners keep the previous diagnostic text for a secret registered as itself.

- Settings → Model uses marks DSH runner profiles as incompatible with Explorer. Explorer requires a CLI launch command, and the spawn tool now reports that requirement before reserving a run.

- Failed Lark and Telegram answers now retry when safe, including with the outbound outbox disabled. Failed answers, including failed card text fallbacks, stay unsettled. Terminal failures stop replay before sending again and appear in Needs you and on the chat status line. Telegram sends with an unknown outcome are shown as uncertain and are never resent.

- **Retrying a send the platform explicitly refused starts a new delivery deadline** ([#2203](https://github.com/foolzzz/looper/pull/2203)): The same outbox row is used again, with the same idempotency key. A new body and the same body both leave the refused state in one update, and that update sets the deadline. A scanner that is already running delivers that committed row even if the caller is cancelled after the update. A retry that cannot read its row does not call the platform. A sent row, an uncertain row, or a failure that was not an explicit refusal is left unchanged. Callers that do not ask for the retry keep the previous behavior, except that replacing a refused body uses the same update and therefore the same new deadline.

- **A claimed outbox send that never reached the platform is sent once** ([#2208](https://github.com/foolzzz/looper/pull/2208)). A `sending` row with no attempt timestamp returns to pending on recovery, for Telegram and Lark, and does not use up a retry. A graceful stop or a cancellation after the timestamp is written, but before the platform call, also sends once and drops that timestamp when this attempt wrote it. If that delivery task is cancelled before it starts, the running scanner releases the claim and sends the row; a cancel after the platform has accepted the call does not. A timestamp left by a kill stays: Telegram becomes `uncertain` and is not sent again, and Lark retries the same idempotency key while its one-hour window holds. A timestamp exactly one hour old is outside that window. A timestamp stored by an earlier attempt is kept.

- The Planner starts work only after saving the plan. If the save still fails after retrying, the task reports a planning failure and can be retried.

- **Lark thread replies stay in their thread across restarts and cache evictions** ([#2200](https://github.com/foolzzz/looper/issues/2200)): inbound Lark messages now record `reply_in_thread` on their persisted `reply_route` (and task `origin_reply_route` copies keep it), and outbound Lark sends (answers, cards, status lines, task progress, and restart replays) treat the envelope's `reply_route` as authoritative over the in-memory `_correlation_chat`, `_group_message` and `_thread_messages` caches. Envelopes stored without the flag keep the existing cache fallback; answers and live task progress outside threads remain unchanged.

- **Tool schemas declare array items**
  ([#2224](https://github.com/foolzzz/looper/issues/2224)): every array in a
  tool schema Looper hands to a model now declares its `items` (room post
  `to`/`files`/`commits`, catalog `roles`, ledger `refs`, settings
  `add`/`remove`). Backends that validate tool declarations strictly, such as
  the Gemini backend behind agy, rejected the whole request with HTTP 400
  before. A test walks every model-facing tool schema and fails on an array
  without `items`. Accepted tool arguments do not change: the tool argument
  check already refused non-string entries in these arrays.

### Internal

Validate each agent launch's role against its model use when constructing the launch.

- **RFC 0001: model uses are configurable** ([#2177](https://github.com/foolzzz/looper/pull/2177)): adds `rfc/0001-model-uses-are-configurable.md` and its module-level static check (`tests/test_model_use_launch_sites.py`), while documenting the static check's known gaps (untyped-helper `replace` dict/`**changes` updates, local `replace` aliases, `functools.partial`, `getattr`, and reflective `Launch` lookups) for runtime enforcement at the `Launch` construction boundary in [#2205](https://github.com/foolzzz/looper/issues/2205).

## [2.15.63] - 2026-12-05

Frozen at `3b43efa190e067ab04adc33e42ad33628c768240`: everything merged to main after the v2.15.62 release merge ([#2160](https://github.com/foolzzz/looper/pull/2160)): #2123, #2159, #2127, #2155, #2158, #2161, #2104, #2162, #2092, #2163, #2166, #2167, #2165, #2171, #2193. Three migrations (2340, 2380 and 2390, additive); no dependency change.

### Changed

- **The cost guard separates a missing price from a run without a reported cost** ([#2155](https://github.com/foolzzz/looper/pull/2155)): a scope that showed `unknown` only because of interrupted, token-bearing records of a priced model now shows `estimated`, and the estimated dollars count toward caps; a subscription run without a per-token price no longer makes a scope `unknown`; only a genuine missing catalog price on a priced account stays `unknown`. The cost guard snapshot gains additive fields (`unpriced_models`, `estimated_runs`, `subscription_unpriced_runs`, `costless_runs`); `unknown_models` stays. The dashboard headroom line and the settings table show the typed states. Nothing is written back to stored records.
- **The model-request limit of a resident turn now follows the role's `max_turns`, and its default rises from 30 to 10000** ([#2104](https://github.com/foolzzz/looper/pull/2104)): on DSH, Pi and API runtimes a Manager or Planner turn used to stop at 30 model requests (one-shot runs at 1000). An installation that never set `max_turns` changes too: its limit becomes 10000. An installation that set `max_turns` for Claude Code now gets the same value as the request limit on these runtimes and may reach it at once. A planning turn at the limit is continued up to 3 more times; if planning is still at the limit, the task is stopped with `planner_request_cap` instead of failed, and Start (or `task_control.restart`, mode `continue`) continues it. Migration 2340 widens the `tasks.fail_kind` check. Set a role's Max Turns in Settings → Roles to choose another limit.
- **An unreachable database no longer stops `looper serve`** ([#2162](https://github.com/foolzzz/looper/pull/2162)): when PostgreSQL cannot be reached at start (connection refused or reset, a timeout, DNS failure, or the server still starting up or shutting down) the process stays up in a degraded state that answers liveness and retries with capped backoff, then finishes the normal start-up once the database answers, with no restart. A wrong password, a missing database or a malformed connection string is a configuration error and still exits with the same message as before. The degraded log records the redacted original cause once on entry and once whenever the error class changes, never the password, host, port or connection URL.

### Added

- **Host-level admission for heavy work** ([#2127](https://github.com/foolzzz/looper/pull/2127)): operator-only `host_admission.get`, `.update` and `.release`; mode `off` (default), `observe` (counts and logs what it would hold, never delays) or `enforce` (delays new Worker and Reviewer starts, acceptance checks and wait-command checks while the host is overloaded). Background work gives up after 30 minutes with the transient failure cause `host_overload`; a user task is never failed automatically, appears in "needs you" after 10 minutes and can be released. Manager and Planner turns are never gated. Migration 2380 widens the `llm_records` failure check.
- **Escalation ladder, first layer** ([#2123](https://github.com/foolzzz/looper/pull/2123)): operator-only `ladder_settings.get` and `.update` (project `ladder` off/on, `ladder_strong_profile`, `ladder_repeat` 2 to 3), the typed five-level state machine, and a nullable `step_attempts.ladder_level`. Default off, and nothing in the Planner uses it yet, so no run changes. Migration 2390 adds four nullable columns.
- **The task Manager can run on the DSH runner path** ([#2092](https://github.com/foolzzz/looper/pull/2092)): a task's own Manager session can use a profile on the DSH runner (`[runtimes] dsh = "runner"`), with file tools limited to the task directory, no MCP, and the same direct-mode environment cleanup as the Claude Code session; the CLI path (`dsh = "cli"`) is refused with a typed reason. The session's reported tools and roots are checked against what was asked and a mismatch stops it with `runner_setup_mismatch`. New typed refusals on this path: `mcp_unsupported_on_runtime`, `outbound_review_unavailable`, `sandbox_required_runtime_unsupported`. Choosing a runtime without a shell sandbox for the task Manager stays an operator act. Nothing changes until a profile on the DSH runner is chosen for the task Manager.

### Fixed

- **An API client's task creation accepts `start: false`** ([#2161](https://github.com/foolzzz/looper/pull/2161)): the client write policy treated the explicit boolean `start: false` as an operator-only field and refused the call, although a client-created task never starts in the creation call, so it is the same as omitting the field. It is now normalized away as a no-op and the task is created ready; `start: true` and any non-boolean `start` value stay refused, and no other field is loosened. Operators are unaffected.
- **A channel stop no longer leaves a sent outbound message undelivered** ([#2165](https://github.com/foolzzz/looper/pull/2165)): the Lark, Telegram and Web outbound loops mark a message delivered only after its send finishes, and the mark lands in memory with no await after the send returned (its journal write is queued and awaited by the bus shutdown), so a stop cannot fall between the send and the mark and a restart never replays (and re-sends) an answer that already went out. Previously the mark ran after the subscription's `yield` and could be cancelled together with the loop. A stop that lands while Telegram, or Lark without the outbound gateway, is finishing an answer it already sent can still send that answer once more after the restart; see the release notes.
- Hold channel writes during startup until both stop-signal handlers are installed. Journal replay can then send messages without the startup window where an early stop could cause a duplicate on restart. ([#2193](https://github.com/foolzzz/looper/pull/2193)) Lark, Telegram, web and the outbox wait until the service has installed its stop handlers, so a stop during start-up sends nothing before that point and no message is sent twice after the restart. If start-up does not reach that point within 60 s the sends go out anyway, and this is shown as a WARNING log line, a start-up self-check line and the `outbound_startup_gate` field of system health and status. The first sends after a start wait a little longer (median 42.626 ms, was 2.075 ms, +40.551 ms).

### Internal

- **Changelog fragments, one file per pull request** ([#2158](https://github.com/foolzzz/looper/pull/2158)): each pull request adds a Markdown file under `changes/` instead of editing `CHANGELOG.md`; the release step assembles every fragment and the remaining `Unreleased` entries into the new version section, and a pull-request check asks for a fragment when code under `looper/` or `web/src/` changes. Tooling, tests and documentation only; no runtime behaviour change.
- **CI: shard 4 of the runner pool back on tmpfs, memory breakdown in the CI report** ([#2159](https://github.com/foolzzz/looper/pull/2159)): CI only; no product behaviour.
- **CI: each shard imports only the test files it can run** ([#2163](https://github.com/foolzzz/looper/pull/2163)): under xdist the shard plan is built once at collection time and each worker skips files its shard never owns, with every test's shard assignment unchanged; CI only, no product behaviour.

## [2.15.62] - 2026-12-05

Frozen at `1b85a9e708fd31714fdf7535e3c86ec0d85d07d7`: everything merged to main after the v2.15.61 release merge ([#2154](https://github.com/foolzzz/looper/pull/2154)): #2124, #2133, #2086, #2147, #2156, #2157, #2114, #2015, #2134, #2149, #2096, #2153, #2151, #2143, #2102, #2111. Two migrations (2410 and 2420, each adds a nullable column); no dependency change.

### Changed

- **API clients read and control only their own tasks** ([#2124](https://github.com/foolzzz/looper/pull/2124)): every other change an API client token made is refused with 403 `forbidden` ("This change needs the operator: use the dashboard, or the CLI with the operator token."); eight kinds (configuration export and import, the system check, provider endpoints and environment, gateway aliases, model routing, commands and environment variables, concurrency, discarding a workspace, schedule cursor) are never open to a client. `loopercli task-create --no-start` from a client is refused; drop `--no-start`.
- **A configuration export without secrets keeps environment variable names only** ([#2133](https://github.com/foolzzz/looper/pull/2133)); importing it keeps the stored values.

### Added

- **Operator session operations** ([#2086](https://github.com/foolzzz/looper/pull/2086)): create, rename, archive and restore named dashboard sessions of the default Manager (operator only).
- **Profile fallbacks are visible, and a switch can refuse a cross-runtime fallback** ([#2147](https://github.com/foolzzz/looper/pull/2147)): `model_uses.cross_runtime_fallback`, `allow` by default.
- **Task container memory cap and removal after 7 days** ([#2149](https://github.com/foolzzz/looper/pull/2149)): only with the task container guard on (default off); migrations 2410 and 2420.
- **One operator notice after a Lark catch-up that dropped messages** ([#2156](https://github.com/foolzzz/looper/pull/2156)).
- **`looper service status` says when the database's Docker is not running** ([#2157](https://github.com/foolzzz/looper/pull/2157)).
- **Needs-you: a read-only list tool, and every acknowledge or reject confirms** ([#2114](https://github.com/foolzzz/looper/pull/2114)): with `attention.manager_ack.enabled` on, default off.

### Fixed

- **obs-srv vault peripheral behaviours** ([#2015](https://github.com/foolzzz/looper/pull/2015)), **the interruption hint after an operator stop and restart** ([#2134](https://github.com/foolzzz/looper/pull/2134), `worker.interrupted_hint.enabled`, default off), **delivery marks off the event loop** ([#2096](https://github.com/foolzzz/looper/pull/2096)), **a resume that died before the readback** ([#2151](https://github.com/foolzzz/looper/pull/2151)) and **the subscription recorder's unparsable streams** ([#2153](https://github.com/foolzzz/looper/pull/2153)).

### Internal

- **Tests, CI and evals** ([#2143](https://github.com/foolzzz/looper/pull/2143), [#2102](https://github.com/foolzzz/looper/pull/2102), [#2111](https://github.com/foolzzz/looper/pull/2111)): shared test schema, scaled speed bounds, new eval cases. No product behaviour.

## [2.15.61] - 2026-12-05

Frozen at `0dbd491d75dbe40926cdc25e44020c2ebf3b4543`: everything merged to main after the v2.15.60 cut `a5ad0bd1f` except the v2.15.60 release merge ([#2142](https://github.com/foolzzz/looper/pull/2142)): #2140, #2132, #2120, #2112, #2148, #2144, #2150, #2115, #2145, #2131, #2138. No migration and no dependency change.

### Added

- **Card buttons on the lark-cli channel** ([#2144](https://github.com/foolzzz/looper/pull/2144)): with `cards.actions.enabled` on, the lark-cli channel sends cards with buttons, updates them with the result of a press and reads presses from a second lark-cli consumer. Default off; nothing changes until enabled.
- **The number of daily message backups kept is configurable** ([#2145](https://github.com/foolzzz/looper/pull/2145)): `[backup] messages_keep` in the ops file, 1 to 60, default 7 (unchanged). An existing backup directory with group or other permissions is tightened to 0700 before the next backup.
- **Usage-limit pauses and refusals are visible** ([#2138](https://github.com/foolzzz/looper/pull/2138)): with `engine.admission.enabled` on, one alert when an account's background lane pauses and one when it resumes, held firings stay due with a typed `usage_hold`, and a synthetic refusal freezes the account until its reset; `engine.limit_signals.enabled` also records the rejected window. Both default off; nothing changes until enabled.

### Internal

- **CI pool and evals** ([#2140](https://github.com/foolzzz/looper/pull/2140), [#2148](https://github.com/foolzzz/looper/pull/2148), [#2150](https://github.com/foolzzz/looper/pull/2150), [#2112](https://github.com/foolzzz/looper/pull/2112), [#2115](https://github.com/foolzzz/looper/pull/2115), [#2131](https://github.com/foolzzz/looper/pull/2131)): pool-job workarounds removed, a pod reserved for the summary job, a memory breakdown in the CI report, and eval expectations and the `worker_interrupted` grader corrected. No product behaviour.

### Changed

- API clients can read and work on their own tasks; every other change needs the operator, in the dashboard or the CLI with the operator token. A client may create a task in an existing project from its requirement and title (the task runs in the project's default directory; a directory, Agent Profiles, a workflow or other task options are the operator's choice), add to it, start, stop, restart or cancel it and answer its user gates — only for tasks that client created; a task created before, or by the operator, is not its own — and probe a runtime or reset a schedule's Planner session. It can no longer change projects, Agent Profiles, role and harness prompts, settings, skills and installs, Managers and their templates, project knowledge, schedules, providers and models, other tasks or a task's requirement and configuration. A request-and-confirm flow for clients follows for some of these changes; configuration export and import, the system check, provider endpoints and environment, gateway aliases, model routing, commands and environment variables, concurrency, discarding a workspace and moving a schedule's cursor stay the operator's alone, and a client's call that carries any of them is refused whole with a message that names which.
- **A configuration export without secrets no longer contains env values (provider, settings layers, MCP, command schedules); it keeps the names.** Each value is the secret placeholder; "include secrets" writes them as before. Importing such a file keeps the values already stored; a variable the file has no stored value for is left out and listed under the secrets still to fill in.
- **Sign-in is separate from the operator token, and credentials are accepted from this machine only** ([#2120](https://github.com/foolzzz/looper/pull/2120)). Every item below has a way to undo or adjust it:
  - Browser sessions are now signed with their own key (`session-key` in the runtime root), no longer with the operator token. After the upgrade every browser signs in once (a new password sign-in or "looper dashboard"). From then on, changing the operator token no longer signs browsers out. To sign everyone out later, delete `session-key` and restart.
  - The operator token (as a Bearer token), agent tokens, `lmr_` and `lpc_` tokens are accepted only on a direct connection from this machine: the caller is on loopback or on the address the server itself listens on, the Host names this machine, and the request carries no reverse-proxy header (`Forwarded`, `X-Forwarded-For`, `X-Forwarded-Host`, `X-Forwarded-Proto`, `X-Real-IP`, `Via`). A request from another machine, or one that passed through a reverse proxy, now gets 401 with these credentials. Browsers keep working through a proxy with their password session. Looper's own agents, keeper, runners and schedules run on this machine and are unchanged. To manage a remote server, sign in to its dashboard, or run `loopercli` on the server itself; there is no switch that accepts these tokens from other machines.
  - An API client token (`lpc_`) can no longer export or import the configuration (including the export file the Manager tool writes) or run `system.check`. Use the operator token: `loopercli config ...` and `loopercli doctor` now need `--operator-token-file <file>`.
  - A server on a non-loopback address now refuses requests whose Host is not an IP address, `localhost`, the host of `public_url`, or a name listed in the new `allowed_hosts` of the `[server]` section of the ops file (file only, for example `allowed_hosts = ["mac.local"]`); the refusal names the setting. A loopback server now also accepts the host of `public_url` and the names in `allowed_hosts`. To undo, list the name you use in `allowed_hosts`.
  - Failed password sign-ins are limited per source and the counts survive a restart (`login-limits` in the runtime root): five failures lock that source for 60 seconds, doubling up to 900. There is no longer one global lock, so one source's failures never lock another source or the owner signing in on this machine; many failures within ten minutes only log a warning and show as `sign-in attempts` in the startup self-check. A forwarding header never chooses the source: requests that arrive through a proxy on this machine share one count, or, if the proxy appends `X-Forwarded-For` and you set `trusted_proxy = true` in the `[server]` section of the ops file, count per client address. If the owner is locked out, sign in at this machine with "looper dashboard", or delete `login-limits` and restart.
- **An API client chat with a scenario Manager runs in the client's own session with that Manager** ([#2132](https://github.com/foolzzz/looper/pull/2132)): the Manager's persona and task scope stay in the turn, the tools are the Manager's own tools that the API client allowlist names, and a client turn never confirms a pending operation (a high-risk call is refused; only the operator can authorize it). The operator's own chats and a client's chat with the default Manager are unchanged.

## [2.15.60] - 2026-12-04

Frozen at `a5ad0bd1f4eece694d0c265ef3e179508169e84a`: everything merged to main after the v2.15.59 cut `d9494e899` except the v2.15.59 release merge ([#2130](https://github.com/foolzzz/looper/pull/2130)): #2135, #2136, #2106, #2122 (merged as #2141), #2137. One migration (`task_containers`, order 2360) and no dependency change.

### Changed

- **A control-plane lock check that times out or errors keeps the service in its degraded mode instead of ending it** ([#2135](https://github.com/foolzzz/looper/pull/2135)): it exits only when another server is seen holding the lock or nobody holds it; the service exited once under database stalls and no longer does.
- **A planned restart no longer waits for subscription runs that wait for a model slot** ([#2136](https://github.com/foolzzz/looper/pull/2136)): they are interrupted, the next firing reads the same window.
- **Internal/CI: pool shard 4's test database keeps its data on the node's disk instead of the 10 GB tmpfs** ([#2137](https://github.com/foolzzz/looper/pull/2137)): CI only, no user-facing behaviour.
- **A stopped task's own containers are paused by an operator switch, default off; container registry and lifecycle** ([#2106](https://github.com/foolzzz/looper/pull/2106), [#2122](https://github.com/foolzzz/looper/pull/2122)): `task_containers.guard.enabled`, new table `task_containers` (migration order 2360), one background steward, stop after `stop_after_hours` (default 24), no removal unless `remove_after_days` is set.

## [2.15.59] - 2026-12-04

Frozen at `d9494e899`: everything merged to main after the v2.15.58 cut `c1f7f9d5d` except the v2.15.58 release merge ([#2113](https://github.com/foolzzz/looper/pull/2113)): #2019, #2022, #2052, #2091, #2101, #2118, #1920, #2038, #2049, #2064, #2098, #2110 and #2128. No migration and no dependency change.

### Changed

- **Leads and intents extraction, and on-request intent recognition, now default to on** ([#2038](https://github.com/foolzzz/looper/pull/2038)): `leads.enabled`, `intents.enabled` and `intents.on_request.enabled` are on when no value has ever been stored. An installation with a confirmed, enabled leads or intents subscription that never stored the switch starts paid model extraction after the upgrade; installations without such a subscription are unchanged. New spend is bounded at $18 per day with one subscription of each kind: leads $10 plus intents $3 (each subscription's daily budget) plus the on-request recognition cap of $5 over 24 hours (`intents.on_request.daily_cap_usd`, default 5, range 0 to 100). The triage budget of $3 is unchanged. Before the first paid extraction a one-time notice is written to Needs you; if it cannot be written, nothing is extracted. To switch off: `loopercli leads settings-put --no-enabled`, `loopercli intents settings-put --no-enabled`, `loopercli intent-recognitions settings-put --no-enabled`, or `loopercli intent-recognitions settings-put --daily-cap-usd 0`.
- **A server bound beyond loopback without a dashboard password refuses to start** ([#2110](https://github.com/foolzzz/looper/pull/2110)): also on upgrade (`looper service install`, `restart` and `upgrade` refuse before stopping anything); set a password first with `looper auth set-password`. A loopback bind without a password keeps working and logs one notice. A new install gets a random user name and password, kept in a local 0600 file until the password is changed (`looper auth show-password`); `loopercli login --local` gives `loopercli` its own client token.
- **Clean kept runs survive an unconfirmed control-plane lock exit** ([#2101](https://github.com/foolzzz/looper/pull/2101)): they are handed to the next server (exit code 75 is a planned restart), and a lock degraded for 10 minutes while still ours restarts the server in a planned way; the delayed resume reads the stored step columns.
- **Agent processes start on a worker thread** ([#2064](https://github.com/foolzzz/looper/pull/2064)): the event loop is no longer held during the fork and exec of Worker, Planner, keeper, gate and wait-service starts.
- **The task Manager's runtime checks decide by capability, with a new `task_manager_direct_sandbox` setting** ([#2091](https://github.com/foolzzz/looper/pull/2091)): moving the task Manager's profile onto a runtime without a shell sandbox is refused for the Manager tool and API clients (operator only); default `not_required`, the Claude Code launch is unchanged.
- **A resumed Claude session with lower reported totals records the turn's own usage** ([#2049](https://github.com/foolzzz/looper/pull/2049)).
- **Work conversation full screen and a collapsible global sidebar** ([#2019](https://github.com/foolzzz/looper/pull/2019)).
- **The experimental DSH sdk Worker path gets a read-only guard, pull-only steer and tool deadlines** ([#2022](https://github.com/foolzzz/looper/pull/2022)) (default off).
- **A bridge pass reads its name files off the event-loop thread** ([#2052](https://github.com/foolzzz/looper/pull/2052)).
- **CI only: failed pool-shard tests are rerun once and flaky ones recorded** ([#2098](https://github.com/foolzzz/looper/pull/2098)); **the loop-tick timing test is retried once on the pool** ([#2118](https://github.com/foolzzz/looper/pull/2118)); **the pool's PostgreSQL image comes through a Docker Hub mirror** ([#2128](https://github.com/foolzzz/looper/pull/2128)).

### Added

- **A default-off desktop RPC contract and in-memory driver** ([#1920](https://github.com/foolzzz/looper/pull/1920)): nothing in the service starts the listener.

## [2.15.58] - 2026-12-04

Frozen at `c1f7f9d5d` (the merge of [#2103](https://github.com/foolzzz/looper/pull/2103)): everything merged to main after the v2.15.57 cut `96f53f13c` except the v2.15.57 release merge ([#2109](https://github.com/foolzzz/looper/pull/2109)): [#2103](https://github.com/foolzzz/looper/pull/2103). No migration and no dependency change.

### Fixed

- **A Planner's task token stops working no later than the moment its task is observably ended** ([#2103](https://github.com/foolzzz/looper/pull/2103)): for a short window after a task ended (stopped, cancelled, finished), its Planner token still worked against the Planner API; the token is now revoked before the task's end is recorded, and requests in that window get 401. Every Planner request also re-reads its task and is refused once the task has ended.

## [2.15.57] - 2026-12-04

Frozen at `96f53f13c` (the merge of [#2108](https://github.com/foolzzz/looper/pull/2108)): everything merged to main after the v2.15.56 cut `af1762628` except the v2.15.56 release merge ([#2088](https://github.com/foolzzz/looper/pull/2088)): [#2039](https://github.com/foolzzz/looper/pull/2039), [#2045](https://github.com/foolzzz/looper/pull/2045), [#2056](https://github.com/foolzzz/looper/pull/2056), [#2066](https://github.com/foolzzz/looper/pull/2066), [#2069](https://github.com/foolzzz/looper/pull/2069), [#2070](https://github.com/foolzzz/looper/pull/2070), [#2071](https://github.com/foolzzz/looper/pull/2071), [#2074](https://github.com/foolzzz/looper/pull/2074), [#2080](https://github.com/foolzzz/looper/pull/2080), [#2081](https://github.com/foolzzz/looper/pull/2081), [#2083](https://github.com/foolzzz/looper/pull/2083), [#2084](https://github.com/foolzzz/looper/pull/2084), [#2085](https://github.com/foolzzz/looper/pull/2085); the CI and test-tooling pull requests [#2107](https://github.com/foolzzz/looper/pull/2107) and [#2108](https://github.com/foolzzz/looper/pull/2108) and the documentation-only [#2093](https://github.com/foolzzz/looper/pull/2093) and [#2097](https://github.com/foolzzz/looper/pull/2097) have no entry. The release body is [docs/releases/v2.15.57.md](docs/releases/v2.15.57.md). Two database migrations (orders 2320 and 2330) and no dependency change.

### Fixed

- **Codex transport failures open the network pause** ([#2069](https://github.com/foolzzz/looper/pull/2069)): `stream disconnected before completion`, `workspace routing discovery timed out` and `error sending request` classify as a typed connection failure when they arrive in Codex's error envelope (the failed result's `errors[]` or a `codex_error` system event), so a task with the network pause policy on waits for connectivity instead of retrying at once. The same words in tool output or in the model's reply, and the other Codex text rules, still open nothing; with the policy off nothing changes.

- **A slow control-plane lock no longer ends the server while the database still shows it as ours** ([#2084](https://github.com/foolzzz/looper/pull/2084)): the server degrades (spawns, run output and writes held, loss proven by the database still exits at once) and the delayed resume after an unconfirmed exit reads the stored step columns.
- **Closing a runner is bounded** ([#2080](https://github.com/foolzzz/looper/pull/2080)): in-flight tool calls are waited for at most 30 s (2 s on a service stop); abandoned calls are reported as unknown outcome and never retried.

### Changed

- **The task Manager's sandbox cannot read `~/Library/Application Support/antigravity`** ([#2074](https://github.com/foolzzz/looper/pull/2074)): one more entry in the read-deny list of every installation.
- **The sdk gateway key-isolation probe works on Linux** ([#2083](https://github.com/foolzzz/looper/pull/2083)): tests only; unreadable process environments in the probe shell's ancestor chain now fail the isolation tests with a named reason.
- **A typed Manager session kind and full-capability decision** ([#2081](https://github.com/foolzzz/looper/pull/2081)): refactor; `ManagerSession.route` is required and must equal the key's text. No existing session kind decides differently and nothing creates an operator session yet.
- **CI only: agent test shards can run on a self-hosted runner pool** ([#2056](https://github.com/foolzzz/looper/pull/2056)); no product change.
- **A ratchet against new synchronous file IO in async code** ([#2071](https://github.com/foolzzz/looper/pull/2071)): tests only; the existing sites are listed and the list can only shrink.
- **A shared bounded file-IO helper for async code** ([#2066](https://github.com/foolzzz/looper/pull/2066)): new module `looper/agents/file_io.py` with a dedicated 8-thread pool; no call site uses it yet.

- **Completion turns are on by default** ([#2039](https://github.com/foolzzz/looper/pull/2039)): direct chats and the dashboard console get the Manager's read-only completion turn when a task a person started ends, unless `manager.completion_turns` is `off`; scheduled runs keep the code notice unless `dm_only` is stored. Cost: about $0.011 for a short session, up to roughly $0.8 on long cold-cache sessions.
- **Event-loop blocks from 0.25 s are counted and summarised once a minute** ([#2070](https://github.com/foolzzz/looper/pull/2070)), with ops-file keys `[server] loop_stack_seconds` and `loop_count_seconds`.
- **Operator sessions, storage and routing** ([#2085](https://github.com/foolzzz/looper/pull/2085)): migrations 2320 and 2330; nothing creates a session yet.
- **CI only: dependency download caches** ([#2045](https://github.com/foolzzz/looper/pull/2045)).
### Added

- **Optional `agy` runtime, second part** ([#2074](https://github.com/foolzzz/looper/pull/2074)): with `LOOPER_AGY_RUNTIME` set, the login check (`agy models`), quota windows from `agy usage --json` (with `engine.limit_signals.enabled`), 429 and sign-in failure typing, and a refusal to start in a workspace that carries `.agents/hooks.json` or `.agents/agents`. No Agent Profile can run agy yet; with the switch unset nothing changes.

## [2.15.56] - 2026-12-03

Frozen at `af1762628` (the merge of [#2054](https://github.com/foolzzz/looper/pull/2054)): everything merged to main after the v2.15.55 scope freeze `6cd3696d1` except [#2075](https://github.com/foolzzz/looper/pull/2075), which shipped in v2.15.55, and the v2.15.55 release merge ([#2082](https://github.com/foolzzz/looper/pull/2082)), three pull requests. The release body is [docs/releases/v2.15.56.md](docs/releases/v2.15.56.md). No database migration and no dependency change.

### Fixed

- **Status-poll credential and proxy-state reads without a file open per poll** ([#2073](https://github.com/foolzzz/looper/pull/2073)): the session store, the password record and the recording proxy state file are read through one held read-only descriptor each and re-read in full on every call; a parsed value is reused only for identical bytes. Responses are unchanged.

### Changed

- **`looper service upgrade` (and `--dry-run`, and a rollback with `--to <older ref or wheel>`) now checks the service's ops file with the target's own reader before anything is stopped or installed** ([#2065](https://github.com/foolzzz/looper/pull/2065)). A target that does not know a section or key of the file is refused, naming its message and what to remove, and nothing on the host changes. A target that cannot offer the check is refused unless the new `--skip-ops-check` is given (default off). The check runs in the installed version's upgrade code, so it protects upgrades and rollbacks that start from a version that has it (v2.15.56 on); it does not cover the upgrade to v2.15.56, and rolling back from v2.15.54 or v2.15.55 to v2.15.53 still needs the `[manager]` section removed from the ops file by hand first.

### Added

- **Bots without an operator id are named while the operator profile is on** ([#2054](https://github.com/foolzzz/looper/pull/2054)): `profile_settings.get` and `profile_settings.update` carry an optional `missing_operator_ids` list, the dashboard shows an alert under the profile switch, and the enable confirmation explains the restricted shared session; with `manager.profile.enabled` off nothing changes.

## [2.15.55] - 2026-12-03

Frozen at `6cd3696d1` (the merge of [#2063](https://github.com/foolzzz/looper/pull/2063)), plus [#2075](https://github.com/foolzzz/looper/pull/2075) at its reviewed head `2d3e13efd` (merge `4e976c22d`), which ships with [#2062](https://github.com/foolzzz/looper/pull/2062): everything merged to main after tag `v2.15.54`, twenty-five pull requests besides the v2.15.54 release merge ([#2043](https://github.com/foolzzz/looper/pull/2043)) and a correction of its notes ([#2061](https://github.com/foolzzz/looper/pull/2061)). The release body is [docs/releases/v2.15.55.md](docs/releases/v2.15.55.md). One additive database migration (2280 `attention_acks`) and no dependency change. Rolling back with a Lark (lark-cli) channel needs one manual step; read the release body first.

### Fixed

- **Agent process records are written atomically** ([#2078](https://github.com/foolzzz/looper/pull/2078)): a record read during a rewrite is never empty, the startup sweep no longer deletes the record of a running agent, and a replaced record keeps its permissions, owner and group.
- **Event-loop stalls** ([#2044](https://github.com/foolzzz/looper/pull/2044), [#2055](https://github.com/foolzzz/looper/pull/2055), [#2063](https://github.com/foolzzz/looper/pull/2063)): agent record file I/O, the recording proxy controller's state reads and dashboard static file reads run in worker threads; static files up to 512 KiB are cached in memory (at most 64 MiB). Starting the agent process itself still runs on the loop.
- **Lark (lark-cli) messages above 64 KiB are delivered** ([#2068](https://github.com/foolzzz/looper/pull/2068)); above the 4 MiB default cap (`max_event_bytes`) they are fetched by id, or the sender gets one reply and the operator a content-free `too_large` record.
- **A refused restricted Manager session names its real cause** ([#2046](https://github.com/foolzzz/looper/pull/2046)), with `details.reason` on the reply envelope.
- **The quota self-check stays quiet for accounts that never report quota** ([#2034](https://github.com/foolzzz/looper/pull/2034)), while quota signal collection is on.

### Changed

- **DSH runs the processor and the leads check** ([#2062](https://github.com/foolzzz/looper/pull/2062)), only when DSH is chosen at the processor's own level; a save that moves a processor's subscriptions to another provider answers with a typed `processor_provider_change` notice ([#2075](https://github.com/foolzzz/looper/pull/2075)).
- **DSH runs the outbound check and the two memory roles** ([#2042](https://github.com/foolzzz/looper/pull/2042)); roles are matched to runtimes by declared result shape.
- **A global default profile for the task Manager** ([#2059](https://github.com/foolzzz/looper/pull/2059)), Claude Code only; DSH no longer claims the role.
- **A configuration-time warning when the default Manager's runtime cannot run restricted sessions** ([#2058](https://github.com/foolzzz/looper/pull/2058)), only while session routing or the operator profile is on.
- **Looper's sandboxes deny the vault client's keys, other agent CLIs' configuration homes and the container engine's sockets; the Manager's shell sandbox also denies the obs-srv vault server** ([#2004](https://github.com/foolzzz/looper/pull/2004)); new optional setting `obs_srv_admin_url`.

### Added

- **Acknowledging Needs you items** ([#2027](https://github.com/foolzzz/looper/pull/2027), [#2029](https://github.com/foolzzz/looper/pull/2029); migration 2280): `attention.ack`, `attention.undo`, `attention.intents_reject`, `/todo 知道了 <分类>` and `/todo 撤销`, and the page's acknowledge, undo and action buttons, behind `attention.enabled`.
- **The Manager can acknowledge or reject Needs you items for the operator** ([#2036](https://github.com/foolzzz/looper/pull/2036)), behind its own switch `attention.manager_ack.enabled`, default off.
- **Experimental, default off:** the DSH sdk path's admission gateway ([#2023](https://github.com/foolzzz/looper/pull/2023)) and platform tools plugin ([#2018](https://github.com/foolzzz/looper/pull/2018)); the first part of an optional `agy` runtime ([#2067](https://github.com/foolzzz/looper/pull/2067)).

### Tests and CI

- Database tests copy a migrated schema template ([#2050](https://github.com/foolzzz/looper/pull/2050)); opt-in duration-based CI sharding ([#2051](https://github.com/foolzzz/looper/pull/2051)); runner supervisor gate tests release their gate on failure ([#2079](https://github.com/foolzzz/looper/pull/2079)); CI shards dump a hanging test's stack before the job limit ([#2077](https://github.com/foolzzz/looper/pull/2077)); a dispatch-only review test workflow ([#2047](https://github.com/foolzzz/looper/pull/2047), [#2076](https://github.com/foolzzz/looper/pull/2076)); no runtime change.

## [2.15.54] - 2026-12-03

Frozen at `e698e4ab3` (the merge of [#2032](https://github.com/foolzzz/looper/pull/2032), the v2.15.53 release pull request): everything merged to main after the v2.15.53 scope freeze `caaa0efc5` that is not in the `v2.15.53` tag, seven pull requests. The release body is [docs/releases/v2.15.54.md](docs/releases/v2.15.54.md). No database migration and no dependency change.

### Fixed

- **A Manager whose Agent Profile runs on DSH answers restricted sessions with Looper's platform tools only** ([#2035](https://github.com/foolzzz/looper/pull/2035), fixes [#2033](https://github.com/foolzzz/looper/issues/2033)): shared group turns and routed chats were refused since v2.15.30. The refusal text, a configuration-time warning and the other runtimes (Codex, Grok, OMP, pi, Cursor Agent, Coco, the ACP reviewer, and DSH on its CLI path) are not part of this release.

### Changed

- **Launched agents load no user-level MCP servers and see no `OBS_*` variables** ([#2006](https://github.com/foolzzz/looper/pull/2006)); on macOS a Cursor Agent run (native and TTADK) gets a private home, so personal Cursor and Claude Code rules, skills, hooks and plugins no longer apply to it.
- **`model_uses.set` and `model_uses.clear`** ([#2017](https://github.com/foolzzz/looper/pull/2017)) set or clear the global Agent Profile of a model use; `agent_settings.update_system` now refuses a shared default profile that a use inheriting it cannot run.

### Added

- **An optional work directory per Manager** ([#2021](https://github.com/foolzzz/looper/pull/2021)): the file-only ops key `[manager] work_dir`, off unless set; turning it on needs the key and a restart.
- **A per-message steer shortcut and button on the Chat and Work pages' Manager conversations** ([#2020](https://github.com/foolzzz/looper/pull/2020)), shown only while a steer is allowed.

### Tests and evaluation tooling

- Model-launch call sites ratcheted to the model-uses registry ([#2024](https://github.com/foolzzz/looper/pull/2024)) and the `client_relay_cancel` eval dialog matched to the API client session contract ([#2014](https://github.com/foolzzz/looper/pull/2014)); no runtime change.

## [2.15.53] - 2026-12-03

Frozen at `caaa0efc5` (the merge of [#2005](https://github.com/foolzzz/looper/pull/2005)): everything merged to main after tag `v2.15.51`, up to that commit; it includes v2.15.52's frontend changes. The release body is [docs/releases/v2.15.53.md](docs/releases/v2.15.53.md). Two additive database migrations (2260 `activity_category`, 2270 `profile_engine_options`) and no dependency change. Read Before you upgrade in the release body first.

### Added

- **An obs-srv backend for the knowledge vault** ([#1973](https://github.com/foolzzz/looper/pull/1973), [#2005](https://github.com/foolzzz/looper/pull/2005)): optional, off by default, confined to a root folder (or an explicit whole-vault choice), with a probe on save. The vault tools and the operator profile work on it; memory and a project's `knowledge_dir` need the local files backend.
- **Settings → 模型使用** ([#2013](https://github.com/foolzzz/looper/pull/2013)): a read-only page of every place Looper calls a model.
- **Experimental, default off:** a sandbox for the default Manager's shell on macOS ([#1970](https://github.com/foolzzz/looper/pull/1970), [#1986](https://github.com/foolzzz/looper/pull/1986)); a per-message steer, backend only ([#2008](https://github.com/foolzzz/looper/pull/2008)); the DSH sdk transport and local DSH plugins ([#1989](https://github.com/foolzzz/looper/pull/1989), [#1990](https://github.com/foolzzz/looper/pull/1990), [#1991](https://github.com/foolzzz/looper/pull/1991), [#1993](https://github.com/foolzzz/looper/pull/1993), [#1995](https://github.com/foolzzz/looper/pull/1995), [#1999](https://github.com/foolzzz/looper/pull/1999), [#2007](https://github.com/foolzzz/looper/pull/2007), [#2011](https://github.com/foolzzz/looper/pull/2011)).

### Changed

- **The work list groups tasks by whether they need a reply, its columns resize, and unread marks follow notifying activity only** ([#2001](https://github.com/foolzzz/looper/pull/2001), [#2003](https://github.com/foolzzz/looper/pull/2003), [#1976](https://github.com/foolzzz/looper/pull/1976); migration 2260).
- **One confirmation creates and starts a task** ([#1984](https://github.com/foolzzz/looper/pull/1984)); an API client's relay creates a task only when it says the user agreed ([#1996](https://github.com/foolzzz/looper/pull/1996)).
- **Prompt texts, settings-layer environment variables and provider routes need confirmation or the operator** ([#1958](https://github.com/foolzzz/looper/pull/1958), [#1959](https://github.com/foolzzz/looper/pull/1959), [#1963](https://github.com/foolzzz/looper/pull/1963)): a client token can no longer change them.
- **Group turns stay out of the session that holds the resident operator profile** ([#1971](https://github.com/foolzzz/looper/pull/1971), [#1982](https://github.com/foolzzz/looper/pull/1982)); runs under the outbound review hook get the project's instruction files ([#1972](https://github.com/foolzzz/looper/pull/1972)); mid-turn input fixes ([#1988](https://github.com/foolzzz/looper/pull/1988)).
- **A kept run waits up to 30 s for its keeper** ([#1997](https://github.com/foolzzz/looper/pull/1997)); a timed-out schedule alert is resent after a delivery outage ([#1980](https://github.com/foolzzz/looper/pull/1980)); lane preemption no longer restarts the resident in the early window ([#2000](https://github.com/foolzzz/looper/pull/2000)); operator sign-in file reads leave the event loop ([#2002](https://github.com/foolzzz/looper/pull/2002)); a schedule you turned off no longer counts as failing ([#2016](https://github.com/foolzzz/looper/pull/2016)).

## [2.15.52] - 2026-12-01

A frontend-only patch release on top of v2.15.51, cut from the `v2.15.51` tag with the three work-page pull requests below. The release body is [docs/releases/v2.15.52.md](docs/releases/v2.15.52.md). No backend, API, database or dependency change; a v2.15.51 backend serves it.

### Changed

- **The work page shows the current state and folds repeated progress** ([#1975](https://github.com/foolzzz/looper/pull/1975)): a "现在" block states what the task waits for, the latest conclusion and what you need to do; consecutive progress updates are one row; by default only messages, gates, step lines and errors are shown.
- **The work page's right column leads with the plan and shows only usable controls** ([#1977](https://github.com/foolzzz/looper/pull/1977)): steps, then controls, then the requirement; the hint above the message box says whether the message can reach the task's planner.
- **Four follow-up fixes to the "现在" block and the folded progress** ([#1978](https://github.com/foolzzz/looper/pull/1978)): hidden rows no longer split a run, an expanded row stays open, the block fits a phone with an open gate, and a failed wait check shows one short line.

## [2.15.51] - 2026-12-01

Frozen at `e469b43c2` (the merge of [#1960](https://github.com/foolzzz/looper/pull/1960)): everything merged to main after tag `v2.15.50`, up to that commit. The release body is [docs/releases/v2.15.51.md](docs/releases/v2.15.51.md). No database migration and no dependency change. Read Before you upgrade in the release body first.

### Changed

- **The dashboard signs a browser in only on an explicit sign-in** ([#1960](https://github.com/foolzzz/looper/pull/1960)): a page load never signs a browser in. `looper dashboard` (`--print` prints the one-time link) or the password signs in; sessions last 7 days, survive restarts and end with `looper auth sign-out-everywhere`, a password change or clear, or a new operator token. Every browser signed in before the upgrade must sign in again once, and the old token cookie no longer signs in.
- **The git confinement denies reading other processes' information** ([#1968](https://github.com/foolzzz/looper/pull/1968)) from this release on; v2.15.49 and v2.15.50 did not. The confinement is inactive on the default configuration.
- **The direct-session sandbox also denies the CLI client credential directory** ([#1964](https://github.com/foolzzz/looper/pull/1964)), also when `XDG_CONFIG_HOME` moves it.

### Added

- **`loopercli model-uses list`** ([#1957](https://github.com/foolzzz/looper/pull/1957)), read-only: where Looper calls a model, which global Agent Profile applies and why another would not.

### Fixed

- **A schedule notice whose send outcome is unknown is logged as "may not have been sent"** ([#1969](https://github.com/foolzzz/looper/pull/1969)); it is not sent again, behaviour unchanged.

### Tests and evaluation tooling

- Assistant experience eval `--stable-context` ([#1961](https://github.com/foolzzz/looper/pull/1961)) and settling an eval launch at its reported cost when only `command_lifecycle` follows the result ([#1967](https://github.com/foolzzz/looper/pull/1967)); no runtime change.

## [2.15.50] - 2026-12-01

Frozen at `dbc9453f7` (the merge of [#1948](https://github.com/foolzzz/looper/pull/1948)): everything merged to main after tag `v2.15.49`, up to that commit, including [#1937](https://github.com/foolzzz/looper/pull/1937) (tests only). The release body is [docs/releases/v2.15.50.md](docs/releases/v2.15.50.md). No database migration and no dependency change. Read Before you upgrade in the release body first.

### Changed

- **Looper checks a repository's git directory before it runs git** ([#1916](https://github.com/foolzzz/looper/pull/1916)), on by default: unaccepted links, symbolic refs and repository format extensions are refused; linked ref files, a linked `.git/config` and branch symbolic refs pointing elsewhere under `refs/` run with a warning.
- **A task base is a branch, tag, `HEAD` or commit id** ([#1926](https://github.com/foolzzz/looper/pull/1926)). Spellings such as `origin/main` or `HEAD~1` are refused, and a git timeout while a base is checked is a typed error.
- **Expired kept run sessions are deleted after listening** ([#1954](https://github.com/foolzzz/looper/pull/1954)); before it they are only renamed aside.

### Fixed

- **Periodic request-recording state reads run off the event loop** ([#1955](https://github.com/foolzzz/looper/pull/1955)); the controller's start and stop paths still read on it.
- **Keeper state reads run off the event loop** ([#1936](https://github.com/foolzzz/looper/pull/1936)).
- **A cancelled stop of a kept run no longer leaves waiters blocked** ([#1956](https://github.com/foolzzz/looper/pull/1956)), and an unknown exit is reported as lost.
- **Task worktrees finish under git confinement** ([#1952](https://github.com/foolzzz/looper/pull/1952)) for repositories inside Looper's own locations; the confinement is inactive on the default configuration.

### Tests and evaluation tooling

- A request-recording proxy test fix ([#1953](https://github.com/foolzzz/looper/pull/1953)), a check against new `asyncio.wait_for` calls ([#1937](https://github.com/foolzzz/looper/pull/1937)) and one spend rule for evaluation launches ([#1948](https://github.com/foolzzz/looper/pull/1948)).

## [2.15.49] - 2026-11-30

Frozen at `7543b5a20` (the merge of [#1946](https://github.com/foolzzz/looper/pull/1946)): everything merged to main after tag `v2.15.48`, up to that commit. [#1937](https://github.com/foolzzz/looper/pull/1937) merged after the freeze and is not in this release, so tag this release PR's own head after merge. The release body is [docs/releases/v2.15.49.md](docs/releases/v2.15.49.md). Four additive database migrations (2200, 2210, 2220, 2230) and no dependency change. Read Before you upgrade in the release body first.

### Added

- **`loopercli skill install`, `status` and `uninstall`** ([#1946](https://github.com/foolzzz/looper/pull/1946)) put the packaged skill into the Claude Code, Codex, DSH or shared agents skill directory as a link or a copy, and never replace or remove what is not Looper's own.
- **Browser and desktop tables and a nullable `tasks.initiator`** ([#1930](https://github.com/foolzzz/looper/pull/1930)), unused; task JSON is unchanged. Migrations 2210, 2220 and 2230.

### Changed

- **Looper's git is confined on repositories a direct session may have written** ([#1922](https://github.com/foolzzz/looper/pull/1922)), on macOS, when `tasks.conversations.manager_answers` is on or a direct session is on record (permanent). With neither, git runs as before. `looper leads eval-export` now needs the database before its path check. Migration 2200.

### Fixed

- **lark-cli starts and managed-hooks reads run off the event loop** ([#1928](https://github.com/foolzzz/looper/pull/1928)). A send or reply that already succeeded keeps its result when a cancellation overtakes it.

## [2.15.48] - 2026-11-30

Frozen at `38405ac0b` (the merge of [#1913](https://github.com/foolzzz/looper/pull/1913)): everything merged to main after tag `v2.15.47`, up to that commit. [#1930](https://github.com/foolzzz/looper/pull/1930) merged after the freeze and is not in this release, so tag this release PR's own head after merge. The release body is [docs/releases/v2.15.48.md](docs/releases/v2.15.48.md). One database migration (2190, two new empty tables) and no dependency change. Read Before you upgrade in the release body first.

### Changed

- **An anthropic-messages `base_url` is the endpoint root** ([#1940](https://github.com/foolzzz/looper/pull/1940)). For the `api` runtime and "Fetch models", an address ending in `/v1` is used as is and `/v1` is appended to any other. The `api` runtime used to request `<base_url>/messages` for an address without `/v1`; it now requests `<base_url>/v1/messages`.
- **A DSH Agent Profile can serve the advisor and its judge** ([#1945](https://github.com/foolzzz/looper/pull/1945), on the tool-less launch of [#1944](https://github.com/foolzzz/looper/pull/1944)). The other tool-less roles stay refused for DSH. Spawned runs now use a working directory directly under the system temporary directory.
- **Refusal, rate limit and answering models are read through each runtime** ([#1943](https://github.com/foolzzz/looper/pull/1943)). A DSH run stopped by a rate limit is classified `rate_limit` instead of `unknown`; Claude Code reads as before.

### Fixed

- **A refused schedule alert or recovery is retried** ([#1913](https://github.com/foolzzz/looper/pull/1913)), at most 3 times, and a recovery says when its alert did not, or may not have, reached the chat. A send that may have arrived is not repeated. Migration 2190.
- **Bridge directory listing and certificate loads run off the event loop** ([#1934](https://github.com/foolzzz/looper/pull/1934)).

## [2.15.47] - 2026-11-30

Frozen at `2f302d14c` (the merge of [#1939](https://github.com/foolzzz/looper/pull/1939)): everything merged to main after v2.15.46's freeze `d7b909b6a`, up to that commit. Tag this release PR's own head after merge if main has moved beyond the freeze. The release body is [docs/releases/v2.15.47.md](docs/releases/v2.15.47.md). No database migration and no dependency change. Read Before you upgrade in the release body first.

### Changed

- **DSH accepts any saved model id** ([#1938](https://github.com/foolzzz/looper/pull/1938)). A DSH Agent Profile no longer has to use one of four DeepSeek names: any model saved for a Messages-compatible provider is accepted and its id is sent unchanged (only `deepseek-flash[1m]` and `deepseek-v4-pro[1m]` lose the suffix). The registry's DSH `supported_models` is now `null`, and the CLI path passes the model's saved context window.
- **A Grok Profile with an unsupported effort is refused when it is saved** ([#1939](https://github.com/foolzzz/looper/pull/1939)). Only `low`, `medium`, `high` and `xhigh` are accepted. Profiles saved earlier with another effort stay readable; while one exists, updating its model or provider is refused until its effort is changed.
- **Task Manager ref report, off by default** ([#1894](https://github.com/foolzzz/looper/pull/1894)): symbolic refs are followed hop by hop, an undecided fast-forward walk is reported as `fast_forward_unverified`, a report entry has a restore command or a typed `not_restorable` reason, and restore commands are given only where the repository keeps its refs in files (a reftable repository gets an informational report).
- **Browser system settings, default off** ([#1919](https://github.com/foolzzz/looper/pull/1919)): `browser.enabled`, `browser.user_chrome`, `browser.desktop` and `browser.retention_days` are stored and read; nothing consumes them yet, so prompts, tool lists, launch arguments and the OpenAPI document do not change.

### Fixed

- **A kept run whose child exited keeps its reported exit when the connection fails** ([#1933](https://github.com/foolzzz/looper/pull/1933)): the frames that had already arrived are delivered first, and the verdict falls back to the exit the keeper recorded, so the run is no longer recorded as lost and retried.

### Internal

- A spending cap for real-mode evaluations ([#1927](https://github.com/foolzzz/looper/pull/1927); `evals/` and `examples/`, outside the wheel); a test wait for the created intent-rule notice ([#1935](https://github.com/foolzzz/looper/pull/1935)).

## [2.15.46] - 2026-11-28

Frozen at `d7b909b6a` (the merge of [#1931](https://github.com/foolzzz/looper/pull/1931)): everything merged to main after v2.15.45's freeze `946876e38`, up to that commit. Tag this release PR's own head after merge if main has moved beyond the freeze. The release body is [docs/releases/v2.15.46.md](docs/releases/v2.15.46.md). No database migration and no dependency change. Read Before you upgrade in the release body first.

### Security

- **`looper profile show` and the Claude Code SessionStart hook share only profile entries marked `[share:: hook]`** ([#1822](https://github.com/foolzzz/looper/pull/1822)). Until an entry is marked, the hook injects nothing, `profile show` prints nothing and `looper claude-code status` reports the profile as not answering; the Manager's profile is unchanged.
- **Failed git commands in task repositories are reported with fixed reason codes** instead of git's output ([#1915](https://github.com/foolzzz/looper/pull/1915)); upgrade recommended.

### Changed

- **Task Manager, off by default:** the fixed instructions name only controls that exist ([#1839](https://github.com/foolzzz/looper/pull/1839)); the direct session is told its tools and sandbox and reads the task directory's instruction files as untrusted text ([#1868](https://github.com/foolzzz/looper/pull/1868)); each direct launch has a private temporary directory and cannot write the shared ones, with the new refusal `private_tmpdir_unusable` ([#1923](https://github.com/foolzzz/looper/pull/1923)). A resident direct session restarts once after the upgrade.

### Fixed

- **Stops cancel a dropped cancellation again and wait** ([#1914](https://github.com/foolzzz/looper/pull/1914)): every 1 s, or 5 s where processes are ended. A task already being cancelled first gets that interval and is cancelled again if it is still cleaning up after it, so a longer cleanup is still interrupted.

### Internal

- The task Manager evaluation's `operator-login` credential mode ([#1911](https://github.com/foolzzz/looper/pull/1911)); tests and plan sync with no product change ([#1912](https://github.com/foolzzz/looper/pull/1912), [#1917](https://github.com/foolzzz/looper/pull/1917), [#1918](https://github.com/foolzzz/looper/pull/1918), [#1921](https://github.com/foolzzz/looper/pull/1921), [#1925](https://github.com/foolzzz/looper/pull/1925)).

## [2.15.45] - 2026-11-27

Frozen at `946876e38` (the merge of [#1905](https://github.com/foolzzz/looper/pull/1905)): everything merged to main after v2.15.44's freeze `448632f1f`, up to that commit. Tag this release PR's own head after merge if main has moved beyond the freeze. The release body is [docs/releases/v2.15.45.md](docs/releases/v2.15.45.md). Startup adds three migrations: `task_manager_sandbox_policy` (2160), `manager_action_sender` (2170) and `task_manager_refs` (2180). No runtime dependency changes. The task Manager changes apply only while `tasks.conversations.manager_answers` is on; read Before you upgrade in the release body first.

### Security

- **The Manager's action trail records who started each call** ([#1876](https://github.com/foolzzz/looper/pull/1876), [#1885](https://github.com/foolzzz/looper/pull/1885)).
- **The task Manager's direct session runs inside Claude Code's Bash sandbox** with a fixed tool list ([#1871](https://github.com/foolzzz/looper/pull/1871)), starts only in a checked, unshared in-place directory ([#1872](https://github.com/foolzzz/looper/pull/1872), [#1890](https://github.com/foolzzz/looper/pull/1890)), is read back before every turn ([#1870](https://github.com/foolzzz/looper/pull/1870)), reports changed branches and tags ([#1878](https://github.com/foolzzz/looper/pull/1878), [#1879](https://github.com/foolzzz/looper/pull/1879)), runs with a classified process environment ([#1886](https://github.com/foolzzz/looper/pull/1886)) and reaches only the domains the operator allows per project, with explanations of denied commands ([#1873](https://github.com/foolzzz/looper/pull/1873)). Off by default.
- **`looper leads eval-export` asks git through the hardened helper** ([#1881](https://github.com/foolzzz/looper/pull/1881)).
- **Lark cards @-mention only a well-formed open_id** ([#1883](https://github.com/foolzzz/looper/pull/1883)); **very long Lark text is neutralized in one linear pass** ([#1875](https://github.com/foolzzz/looper/pull/1875)).
- **The ACP preflight runs isolated; API responses carry `X-Content-Type-Options: nosniff`** ([#1884](https://github.com/foolzzz/looper/pull/1884)).
- **Project instruction files that Looper reads itself are read only from inside the repository** ([#1901](https://github.com/foolzzz/looper/pull/1901)); the work directory is the boundary when the repository root is or holds the home or Looper's runtime root, and a file of a nested repository is left out ([#1907](https://github.com/foolzzz/looper/pull/1907)); upgrade if you run the DSH or pi runtime, or omp outside a repository.
- **Looper's git calls refuse a repository that borrows another object store, ignore replacement refs and, on a git that honours `GIT_NO_LAZY_FETCH`, fetch no missing object lazily; the direct session's sandbox write-denies `.git/objects/info`** ([#1905](https://github.com/foolzzz/looper/pull/1905)); repack a repository cloned with `--shared` or `--reference` and remove its alternates file before you upgrade, or new tasks there are refused.

### Fixed

- **The profile reader no longer times out on a cold import** ([#1889](https://github.com/foolzzz/looper/pull/1889)).
- **A runner that answered its health probe is no longer reclaimed after a host stall** ([#1888](https://github.com/foolzzz/looper/pull/1888)).
- **A task stop survives a failing cleanup step, and a late Planner status no longer overwrites it** ([#1900](https://github.com/foolzzz/looper/pull/1900)).
- **A Lark channel stop is no longer lost when a send completes as it is cancelled** ([#1903](https://github.com/foolzzz/looper/pull/1903)).

### Internal

- The REST confirmation wording of v2.15.44 ([#1892](https://github.com/foolzzz/looper/pull/1892)); tests, CI and plan sync with no product change ([#1880](https://github.com/foolzzz/looper/pull/1880), [#1882](https://github.com/foolzzz/looper/pull/1882), [#1887](https://github.com/foolzzz/looper/pull/1887), [#1891](https://github.com/foolzzz/looper/pull/1891), [#1893](https://github.com/foolzzz/looper/pull/1893), [#1895](https://github.com/foolzzz/looper/pull/1895), [#1896](https://github.com/foolzzz/looper/pull/1896), [#1897](https://github.com/foolzzz/looper/pull/1897), [#1898](https://github.com/foolzzz/looper/pull/1898), [#1899](https://github.com/foolzzz/looper/pull/1899), [#1902](https://github.com/foolzzz/looper/pull/1902), [#1904](https://github.com/foolzzz/looper/pull/1904), [#1906](https://github.com/foolzzz/looper/pull/1906), [#1908](https://github.com/foolzzz/looper/pull/1908), [#1909](https://github.com/foolzzz/looper/pull/1909)).

## [2.15.44] - 2026-11-26

Frozen at `448632f1f` (the merge of [#1874](https://github.com/foolzzz/looper/pull/1874)): everything merged to main after v2.15.43's freeze `45fc80461`, up to that commit. The release body is [docs/releases/v2.15.44.md](docs/releases/v2.15.44.md). Startup adds one migration, `manager_session_client_kind` (2150). The `test` extra gains `markdown-it-py`; no runtime dependency changes.

### Security

- **API clients get their own Manager session** ([#1858](https://github.com/foolzzz/looper/pull/1858)) with a short task-tool list instead of the operator's `main` session.
- **Sender identity authorizes high-risk calls and confirmations in every session** ([#1874](https://github.com/foolzzz/looper/pull/1874)). With `manager.turn_context.enabled` off (the code default) or in a routed non-main session, a sender who could reach the Manager was treated as the operator. Every user turn is now classified and an unknown speaker is refused. A bot without an operator sender id has no chat sender that can ask for or confirm a high-risk call while the switch is off; only the dashboard can.
- **The task Manager loads only allowed MCP servers** ([#1852](https://github.com/foolzzz/looper/pull/1852), [#1862](https://github.com/foolzzz/looper/pull/1862), [#1869](https://github.com/foolzzz/looper/pull/1869)): Looper's own server plus the user-scope servers named in `tasks.conversations.manager_mcp`.
- **Git in agent-writable directories no longer runs repository-controlled code** ([#1861](https://github.com/foolzzz/looper/pull/1861)).
- **Looper's MCP server launch ignores the session's working directory** ([#1864](https://github.com/foolzzz/looper/pull/1864)).
- **The dashboard loads no remote content and links show their host** ([#1866](https://github.com/foolzzz/looper/pull/1866)).
- **Lark messages carry no remote images or unlisted HTML tags** ([#1867](https://github.com/foolzzz/looper/pull/1867)); **Telegram messages carry no link previews** ([#1865](https://github.com/foolzzz/looper/pull/1865)).

### Fixed

- **`looper service upgrade` installs the target's dependencies before the drain** ([#1849](https://github.com/foolzzz/looper/pull/1849)).
- **Startup and shutdown:** imports before the event loop ([#1853](https://github.com/foolzzz/looper/pull/1853)), a failed memory drafter side connection no longer stops the service ([#1855](https://github.com/foolzzz/looper/pull/1855)), HTTP shutdown on Python 3.13 and later ([#1851](https://github.com/foolzzz/looper/pull/1851)).
- **Network pause:** task detail phase read in one statement ([#1847](https://github.com/foolzzz/looper/pull/1847)), an invalid stored maximum warns once per value ([#1843](https://github.com/foolzzz/looper/pull/1843)).
- **Task Manager, off by default:** a worktree turn commits only its own changes ([#1848](https://github.com/foolzzz/looper/pull/1848)); the task thread shows every refusal reason ([#1859](https://github.com/foolzzz/looper/pull/1859)).

### Added

- **`looper-edit` command, not wired into any agent.** ([#1863](https://github.com/foolzzz/looper/pull/1863))

### Internal

- Task Manager safety boundary RFC ([#1860](https://github.com/foolzzz/looper/pull/1860)); tests, CI and plan sync with no product change ([#1844](https://github.com/foolzzz/looper/pull/1844), [#1846](https://github.com/foolzzz/looper/pull/1846), [#1850](https://github.com/foolzzz/looper/pull/1850), [#1854](https://github.com/foolzzz/looper/pull/1854), [#1856](https://github.com/foolzzz/looper/pull/1856), [#1857](https://github.com/foolzzz/looper/pull/1857)).

## [2.15.43] - 2026-11-26

Frozen at `45fc80461` (the merge of [#1840](https://github.com/foolzzz/looper/pull/1840)): everything merged to main after v2.15.42's freeze `0ad334847`, up to that commit. Tag this release PR's own head after merge if main has moved beyond the freeze. Startup adds two migrations over v2.15.42: `chat_message_entry_kind` (2100) and `network_pauses` (2120); both run even with optional features off. Adds the runtime dependency `cryptography>=46,<47` (history cursors); a source-checkout upgrade (`looper service upgrade`) installs it while the service is stopped and needs package index access then; an offline or pinned environment must provide it. From v2.15.38 or earlier, also read [v2.15.42](docs/releases/v2.15.42.md), [v2.15.41](docs/releases/v2.15.41.md), [v2.15.40](docs/releases/v2.15.40.md) and [v2.15.39](docs/releases/v2.15.39.md). See [the release notes](docs/releases/v2.15.43.md) for validation and exclusions.

### Added

- **Task Manager answers, off by default.** ([#1771](https://github.com/foolzzz/looper/pull/1771), [#1773](https://github.com/foolzzz/looper/pull/1773), [#1820](https://github.com/foolzzz/looper/pull/1820), [#1825](https://github.com/foolzzz/looper/pull/1825), [#1831](https://github.com/foolzzz/looper/pull/1831), [#1841](https://github.com/foolzzz/looper/pull/1841)) With `tasks.conversations.enabled` and the new `tasks.conversations.manager_answers` both on, a task has its own conversation answered by the task Manager, with task-bound tools, fixed commands and a Work centre pane. With `manager_answers` off, a task target is refused with `task_manager_off` and the Planner keeps the conversation. An unstarted Work draft can pick the task Manager model.
- **Network pause, off by default.** ([#1802](https://github.com/foolzzz/looper/pull/1802), [#1812](https://github.com/foolzzz/looper/pull/1812)) `engine.network_pause.enabled` pauses a task on structured model-connection failures and resumes it without spending a step retry. Migration `network_pauses` (2120).
- **Interrupted-attempt hint, off by default.** ([#1731](https://github.com/foolzzz/looper/pull/1731)) `worker.interrupted_hint.enabled` adds one fixed line to a re-dispatched Worker's prompt.
- **Chat-scope code, not for use yet.** ([#1837](https://github.com/foolzzz/looper/pull/1837), [#1842](https://github.com/foolzzz/looper/pull/1842)) Included with every scope setting off and the default routing unchanged; `scoped` cannot be selected.

### Changed

- **Chat history paging and task-thread columns.** ([#1820](https://github.com/foolzzz/looper/pull/1820)) `operator_chat.messages` returns `has_more` and `next_before` on every call. Migration `chat_message_entry_kind` (2100).
- **Startup timing.** ([#1757](https://github.com/foolzzz/looper/pull/1757)) Startup logs one timing line for each migration or online step that does work.

### Internal

- Evals and tests with no product change: real-mode task Manager eval runner and cases ([#1840](https://github.com/foolzzz/looper/pull/1840)), a same-profile reselect test ([#1838](https://github.com/foolzzz/looper/pull/1838)).

## [2.15.42] - 2026-11-26

Frozen at `0ad334847` (the merge of [#1804](https://github.com/foolzzz/looper/pull/1804)): everything merged to main after what v2.15.41 shipped, up to that commit. Tag this release PR's own head after merge if main has moved beyond the freeze. Startup adds three migrations over v2.15.41: `task_manager_role` (2090), `main_session_egress` (2130) and `completion_session_allowlist` (2140), each widening an existing check; all three run even with optional features off. From v2.15.38 or earlier, also read [v2.15.41](docs/releases/v2.15.41.md), [v2.15.40](docs/releases/v2.15.40.md) and [v2.15.39](docs/releases/v2.15.39.md). See [the release notes](docs/releases/v2.15.42.md) for validation and exclusions.

### Changed

- **The main Manager session only answers the operator.** ([#1824](https://github.com/foolzzz/looper/pull/1824)) In the default Manager, an autonomous reply (after a background job) is sent only when the last turn was the operator's own. A group, another person's direct chat or an API client's dashboard thread no longer receives it; it is recorded as a `manager_events` row of kind `autonomous` with reason `withheld_not_operator`. With completion turns on, another person's direct chat, an API client's dashboard thread and a schedule run whose direct-chat target is not the operator get the code notice instead of a main-session model reply. A bot without `operator_sender_id` is treated as not the operator's. Routed sessions, the operator's own chats and groups' completion handling are unchanged. Migration `main_session_egress` (2130) widens the `manager_events` kind and reason checks.
- **Routed completion fallback is recorded as `session_allowlist`.** ([#1830](https://github.com/foolzzz/looper/pull/1830)) With session routing on and completion turns `dm_only`, a task asked in another sender's own session takes the fallback and delivers the code notice. Before, the reason write failed and the event stayed `running`, so no notice was sent. Migration `completion_session_allowlist` (2140) adds the reason. Routing off and the `withheld_not_operator` skip are unchanged.
- **Operator profile facts render under About.** ([#1730](https://github.com/foolzzz/looper/pull/1730)) With profile injection on, `kind: fact` entries no longer appear as standing rules; they are compiled under `About:`, dropped first when the 1500-character cap is exceeded. Profiles without facts keep their compiled bytes.
- **Work labels and states.** ([#1817](https://github.com/foolzzz/looper/pull/1817), [#1823](https://github.com/foolzzz/looper/pull/1823), [#1827](https://github.com/foolzzz/looper/pull/1827)) Behind `tasks.conversations.enabled`, the right panel shows a neutral message for unstarted draft, ready, pending and assigned tasks instead of an error, `handing_back` reads 交回中, and every task-composer hint names the Planner (规划者) from one answerer value.

### Added

- **Task Manager foundations, off by default.** ([#1768](https://github.com/foolzzz/looper/pull/1768), [#1770](https://github.com/foolzzz/looper/pull/1770), [#1804](https://github.com/foolzzz/looper/pull/1804)) Behind `tasks.conversations.enabled`, a task can own a Claude Code resident with launch checks that fail closed, a resident cap `tasks.managers.max_resident` (default 6, range 1-20), queued budgeted turns, session resume and per-turn commits. An independent `task_manager` role defaults to Sonnet. Operator-only `tasks.task_manager_profile_get` and `tasks.task_manager_profile_set` read and change a task's profile; `tasks.create_draft` accepts `task_manager_profile_id`. No conversation transport or UI uses it yet, and task conversations still go to the Planner. Migration `task_manager_role` (2090) allows the new role.

### Fixed

- **Stable state after isolated turns.** ([#1732](https://github.com/foolzzz/looper/pull/1732)) With stable context on, an operator turn that follows an isolated turn (a shared chat or an API client) now resends the whole block.
- **Shutdown cannot hang on a stuck connection.** ([#1826](https://github.com/foolzzz/looper/pull/1826)) The recording proxy and the HTTP server abort connections that outlive the grace period, including ones accepted during stop.
- **Dashboard static paths.** ([#1828](https://github.com/foolzzz/looper/pull/1828)) An overlong or NUL-containing path answers 404 instead of 500 or the dashboard page.

### Internal

- Test and tooling changes with no product behavior change: keeper, outbox, Grok steering and database schema-setup test timing ([#1800](https://github.com/foolzzz/looper/pull/1800), [#1801](https://github.com/foolzzz/looper/pull/1801), [#1805](https://github.com/foolzzz/looper/pull/1805), [#1833](https://github.com/foolzzz/looper/pull/1833)); web source-boundary controls ([#1821](https://github.com/foolzzz/looper/pull/1821)); a synthetic path in a test fixture ([#1829](https://github.com/foolzzz/looper/pull/1829)); browser fixtures for the Work sidebar probe ([#1813](https://github.com/foolzzz/looper/pull/1813)); eval checks and an offline rescore for the resident profile ([#1808](https://github.com/foolzzz/looper/pull/1808)) and private-details ([#1814](https://github.com/foolzzz/looper/pull/1814)); and the browser/desktop RFC ([#1810](https://github.com/foolzzz/looper/pull/1810)).

## [2.15.41] - 2026-11-25

Contains exactly v2.15.40 at `1d90572f1` plus [#1818](https://github.com/foolzzz/looper/pull/1818), frozen at `322834fb6`, and release metadata. Tag this release PR's own head after merge, not the later main merge commit. No product behavior, migration or setting changes. From v2.15.38 or earlier, upgrade straight to v2.15.41; it includes all of [v2.15.40](docs/releases/v2.15.40.md) and [v2.15.39](docs/releases/v2.15.39.md), whose notes list two startup migrations. See [the release notes](docs/releases/v2.15.41.md) for validation and exclusions.

### Fixed

- **Keep source-ref dashboard builds self-contained.** ([#1818](https://github.com/foolzzz/looper/pull/1818)) Upgrading an installed Looper with `looper service upgrade --to v2.15.39` or `--to v2.15.40` failed at the dashboard build before the service stopped: a web test imported a shared fixture outside the exported `web/` directory. The running service was unaffected. The unchanged fixture now lives in `web/`, both test suites reference it there, and a regression scans `web/src` imports and file reads for boundary violations, with explicit exceptions for existing test-only reads. Source-ref upgrades to v2.15.39 and v2.15.40 remain affected; target v2.15.41 instead. Installs from the published wheel are not affected.

## [2.15.40] - 2026-11-25

Contains all of v2.15.39 at `38d92f469` plus exactly [#1807](https://github.com/foolzzz/looper/pull/1807) (including #1803 and #1806), then [#1809](https://github.com/foolzzz/looper/pull/1809), with two normal merges and release metadata. Tag this release PR's own head after merge, not the later main merge commit. No migration is added over v2.15.39; upgrades from v2.15.38 or earlier inherit [v2.15.39's two migrations and behavior changes](docs/releases/v2.15.39.md). See [the release notes](docs/releases/v2.15.40.md) for activation, validation and exclusions.

### Added

- **Work lifecycle controls and requirement composition, still off by default.** Behind `tasks.conversations.enabled`, the Work page adds Start/continue, stop-background and direct-completion controls with state readback. Draft and ready-task messages append to the saved requirement with version-conflict recovery; only the explicit Start control launches their Planner.

### Changed

- **Consistent Work presentation.** The Chinese page name is 工作台, the sidebar says Work 工作台, the pinned main conversation is 管家 and task conversations keep their task names with counterpart 任务管家. Untitled names match between list and detail, list rows use two lines, controls use Chinese, event rows collapse, draft/non-Git changes states are neutral, unsupported task-Manager model controls hide, and composer notices reflect each task status. The task conversation still uses the Planner; the task Manager chain is excluded.
- **Optional requirement precondition, without a switch.** `tasks.requirement_update` accepts `expected_version`; a stale value returns HTTP 409 `requirement_changed` with `current_version` and writes nothing. Omitting the field preserves existing behavior.
- **Private-details guidance, only with per-turn context on.** Behind default-off `manager.turn_context.enabled`, one added contract sentence tells the Manager not to share the operator's account, email address or machine paths with a non-operator speaker. This is model guidance, not an output filter; the real-model eval is attached to #1809.

## [2.15.39] - 2026-11-25

Frozen at `6aa7f3474`, containing all of v2.15.38 and 23 additional merged PRs. Tag the release PR's own head after merge because main has moved beyond the freeze. Startup adds `task_drafts` (2050, a constraint and online validation on the existing tasks table) and `proactive_bodies` (2110, body columns on proactive deliveries), even with optional features off. See [the release notes](docs/releases/v2.15.39.md) for every included PR, activation instructions, behavior changes and exclusions; upgrades from v2.15.37 or earlier also inherit [v2.15.38](docs/releases/v2.15.38.md).

### Added

- **Work console, now activatable and still off by default.** `tasks.conversations.enabled` is controlled by operator-only `task_conversations.get/update`, with confirmation for changes. Work adds draft creation, requirement editing, conversation-state retention and task context panels; task conversations still use the Planner. The task Manager chain, model switching and lifecycle buttons are not included.
- **Proactive send history.** Operator-only `proactive_sends.list` reads retained text and receipts. Capture runs by default, independently of metrics, with no separate switch: text is capped at 32 KiB, cleared after 14 days, and delivery rows are purged after 90 days. Storage is best effort with a one-second timeout before sending.
- **Installable dashboard.** Chrome/Edge can install the dashboard on a supported secure origin. The manifest and icons are public, and sign-in CSP permits same-origin manifest/images; existing authentication remains required for protected pages and APIs. No offline mode is added.

### Fixed

- **HTTP, shutdown and handover.** Explicit `Connection: close` fixes a reuse race under the existing one-request-per-connection policy. Keeper, HTTP and recording-proxy shutdown settle active connections before awaiting listeners; Worker dispatch waits through drain and kept-run handover waits for startup readiness.
- **Safer diagnostics, files and accounting.** Attention/self-check and Needs you displays redact credential-like diagnostics; static files resolving outside the dashboard root return 404. Manager acknowledgement metrics use actual acknowledgement timing and cannot be negative. Custom backup commands tolerate missing source labels; restart cleanup and claiming use one row lock.
- **Foundations and tests.** Typed chat-scope/runtime launch types ship without activating scoped routing; the outbox deadline regression becomes deterministic without changing production behavior.

## [2.15.38] - 2026-11-25

Contains exactly v2.15.37 plus [#1785](https://github.com/foolzzz/looper/pull/1785), frozen at `e98913682`, and release metadata. From v2.15.37, this is frontend only: no new migration, setting or server change. Upgrading from v2.15.36 or earlier also includes all of v2.15.37: read [its release notes](docs/releases/v2.15.37.md) first for migrations, backup requirements and breaking changes. See [the v2.15.38 release notes](docs/releases/v2.15.38.md) for the frozen scope and exclusions.

### Fixed

- **Stop repeated probes for an absent Work operation.** ([#1785](https://github.com/foolzzz/looper/pull/1785)) The dashboard sidebar previously requested `task_conversations/get` every 30 seconds indefinitely on servers that do not register the operation, including every released server through v2.15.37. It now probes once per page load and keeps Work hidden when the operation is absent. Registered operations retain their existing polling, visibility and transient-error recovery behavior. Telegram, Lark and the CLI do not run this dashboard poll and need no change.

## [2.15.37] - 2026-11-25

Cut from main at `4ad331978`, with no later changes included. Upgrade from v2.15.36. Startup applies seven migrations (1970, 2000, 2010, 2040, 2060, 2070, 2080) and four online steps after the usual pre-migration backup, even with every optional switch off. Migration 2080 adds stored generated columns that rewrite the task tables before backfill; the online steps validate checks and build indexes concurrently. No feature setting turns itself on. The release workflow rebuilds the dashboard bundle. Installations older than the bridge must upgrade to v2.13.165 first. See [the release notes](docs/releases/v2.15.37.md) for upgrade boundaries and activation instructions.

### Added

- **Routed chat task tools, off by default.** ([#1710](https://github.com/foolzzz/looper/pull/1710)) With routing and `manager.session_tools.enabled` on, four bounded chat tools expose only that session's tasks; only the authenticated operator may write. `manager_sessions.assign_task` can assign an unassigned legacy task once. Rollback accepts `false` or null with confirmation.
- **Work console foundations, hidden and not yet activatable.** ([#1754](https://github.com/foolzzz/looper/pull/1754), [#1762](https://github.com/foolzzz/looper/pull/1762), [#1774](https://github.com/foolzzz/looper/pull/1774), [#1764](https://github.com/foolzzz/looper/pull/1764), [#1772](https://github.com/foolzzz/looper/pull/1772), [#1776](https://github.com/foolzzz/looper/pull/1776)) Three operator-only reads (`tasks.work_list`, `tasks.select`, `tasks.changes`) and the `tasks.mark_seen` watermark write support the default-off shell and Planner/default-Manager conversation panes. This tree does not serve `task_conversations.get`, so Work stays hidden. File changes return names and status, never contents or patches.
- **Explicit project knowledge export.** ([#1700](https://github.com/foolzzz/looper/pull/1700)) `looper knowledge migrate --project NAME` previews without changing content; `--execute` backs up, exports through one vault transaction and verifies the files. Both modes require a configured vault and `projects.knowledge_dir`; source rows are untouched.
- **Dormant chat-scope storage.** ([#1743](https://github.com/foolzzz/looper/pull/1743)) Adds capability, binding, session and message-provenance fields. Existing bindings become `legacy` only when `legacy_allowed` is first added; `scoped` routing remains unavailable to operator operations. The online checks scan `chat_messages` and `managers`.
- **Lark ingress timing under the existing metrics switch.** ([#1737](https://github.com/foolzzz/looper/pull/1737)) Records send/receipt timestamps, lock-wait, sender-lookup and attachment-download durations, and the routing timestamp `route_decided_at` when reached, without message content.

### Changed

- **Breaking for routed default-Manager sessions.** ([#1708](https://github.com/foolzzz/looper/pull/1708)) Non-main default-Manager sessions use a default-deny allowlist, public chat context and zero Manager tools unless session tools are explicitly enabled; incompatible restricted context resets. Scenario Managers and routing-off behavior stay unchanged.
- **Morning brief catch-up respects a cutoff and quiet hours.** ([#1740](https://github.com/foolzzz/looper/pull/1740)) A null cutoff derives 12:00 for send times before noon, otherwise three hours after the send time or an end-of-day boundary. The default 09:15 send time therefore derives 12:00. A stored cutoff must be strictly later than the send time. Unconsumed digests roll into the next workday.
- **Vault writes use owned worktrees and fast-forward-only merges.** ([#1700](https://github.com/foolzzz/looper/pull/1700)) Blocked merges retain recovery state and appear in Needs you when attention is enabled; non-git vault writes keep their confinement.
- **Interrupted Worker and Reviewer usage counts toward spend and caps.** ([#1728](https://github.com/foolzzz/looper/pull/1728)) Cumulative reported usage checkpoints as a typed partial bill and settles once; no schema change.
- **Long Manager turns keep their status line informative for about 55 minutes.** ([#1735](https://github.com/foolzzz/looper/pull/1735)) Edits widen after 30 seconds within the channel edit limit; initial status precedes quoted-thread preparation.
- **Proven own-session Lark replies reuse their send copy.** ([#1738](https://github.com/foolzzz/looper/pull/1738)) Quoted model-facing bytes stay identical; content-free logs record `decision=read` or `decision=skip_own_in_session`.
- **Dashboard task navigation and reminder labels.** ([#1736](https://github.com/foolzzz/looper/pull/1736), [#1756](https://github.com/foolzzz/looper/pull/1756)) Task rows and details link to the live Planner through its authoritative availability read; terminal reminders have readable bilingual status-card labels.
- **Behavior-preserving frontend extractions.** ([#1766](https://github.com/foolzzz/looper/pull/1766), [#1767](https://github.com/foolzzz/looper/pull/1767)) Reuses the Live Activity component and Chat reply-stream hook without changing existing pages.
- **Documentation, tests and evals.** (#1741, #1759, #1715, #1744, #1750, #1751, #1769, #1745, #1777) No product behavior changes. Real-model comparisons remain pending; this release PR runs the documentation gate, not a model evaluation.

## [2.15.36] - 2026-11-24

Cut from main at `21fb4d682`. Upgrade from v2.15.35 (or v2.15.34, which has the same schema). From a database that has finished v2.15.35, startup applies five migrations and two online steps with every optional switch off, after the usual pre-migration `pg_dump` (unless `--skip-backup`). The migrations add empty or small tables, columns and checks, and 1930 and 2020 backfill only rows still being sent; the dump dominates the outage. Migration 1940 refuses to start while the existing `task_lesson_snapshots` table holds any row (`legacy lesson snapshots contain no frozen text; operator inspection is required`). The startup transaction then rolls back after the backup, and v2.15.35 still starts on the unchanged schema. No released version writes that table. No feature setting turns itself on, and an upgrade does not insert a feature-setting row. `web/` changed, so the release workflow rebuilds the dashboard bundle. Installations older than the bridge must upgrade to v2.13.165 first. #1724 and #1727 already shipped in v2.15.35, and their main merges change no file. #1723 and #1729 are release pull requests. #1734 is a documentation-only RFC.

### Added

- **Execution failure recovery stays off until `act`.** ([#1686](https://github.com/foolzzz/looper/pull/1686))
  - Migration `step_failure_handling` (1920) creates the failure state, run, failure, hold, release and quota-wait tables. It widens `tasks_fail_kind_check` and `task_journal_kind_check` `NOT VALID`. Online step `step_failure_handling_online` validates them, scanning `tasks` and `task_journal`.
  - `engine_settings.update` now accepts `act`, and every change asks for confirmation. Under `act`:
    - quota and transient Worker and Reviewer failures retry only the failed unit, after bounded waits;
    - environment failures and a third consecutive failure hold the step (`waiting_user`, a source notice, and Needs you while attention is on);
    - operator-only `tasks.failure_history`, `tasks.holds` and `tasks.hold_release`, and the act-only Manager tool `looper_task_hold`, read and release holds.
  - Outside `act`, startup builds the service and reads its settings. Only a database read error of `engine.failure_pending_recovery` at startup fails it, when the database is unavailable to the rest of startup anyway. No stored value of either setting fails startup: an unknown `engine.failure_typing` counts as `off`, with a warning, and any `engine.failure_pending_recovery` other than `true` counts as false. Several paths read `engine.failure_typing` once more each, and model-visible bytes are unchanged. The dashboard always shows the engine failure handling card under Settings → LLM Providers.
- **Project lessons are injected where the lesson settings are already on.** ([#1690](https://github.com/foolzzz/looper/pull/1690))
  - Migration `memory_lesson_injection` (1940) adds the snapshot set, wrong-report and Planner-state tables, three snapshot columns, seven injection columns and four `NOT VALID` checks. Online step `memory_lesson_injection_online` validates them and builds three indexes concurrently.
  - Startup fails, after the pre-migration backup, while the existing `task_lesson_snapshots` table holds any row (`legacy lesson snapshots contain no frozen text; operator inspection is required`). The whole startup transaction rolls back. Inspect the rows and keep v2.15.35, which still starts on that schema. An incompatible index also fails startup.
  - With `memory_lessons.enabled` and a project's `memory_lessons` on, in-effect lessons are frozen at the task's first PLAN and injected into Planner PLAN and new-session RESUME messages and into Worker prompts. There is no separate switch: `inject.planner` and `inject.worker` default to true.
  - New operator-only `memory.task_lessons`, `memory.revoke` and `memory.renew`, and the local commands `looper memory lessons|revoke|renew`.
  - While lessons are off, each Planner turn still reads the lesson settings and the empty injection tables, and model-visible bytes are unchanged.
- **Scenario Managers can give each group its own resident session.** ([#1733](https://github.com/foolzzz/looper/pull/1733)) Migration `scenario_session_routing` (2030) adds `managers.session_routing` (`off` by default, or `per_chat`). It is set through the operator-only, high-risk, confirmed `scenario_session_routing.get/update` and the generated `loopercli scenario-session-routing` commands. Non-group turns stay in main. Enabling does not migrate history. With `off`, message bytes, session keys and process signatures are unchanged.
- **Optional online upgrade backup.** ([#1714](https://github.com/foolzzz/looper/pull/1714))
  - `looper service upgrade --backup-before-stop` takes the verified migration dump before drain. The new process reuses it once, within 15 minutes, when the target version, control-plane fingerprint, database and schema state match.
  - Registry upgrades always dump at startup. Writes after the snapshot are not in that backup.
  - The installed CLI parses the option, so the upgrade to v2.15.36 itself still backs up at startup. Startup lists `backups/` for the metadata before dumping.

### Changed

- **Breaking, for the engine settings write, for servers that already store lesson settings on, for a database with legacy lesson snapshot rows, and for needs-you with attention on.** ([#1686](https://github.com/foolzzz/looper/pull/1686), [#1690](https://github.com/foolzzz/looper/pull/1690), [#1716](https://github.com/foolzzz/looper/pull/1716)) See the release notes.
- **A morning brief claimed but not yet sent is retried after a restart.** ([#1707](https://github.com/foolzzz/looper/pull/1707))
  - Migration `morning_brief_send_started` (1930, no online step) adds `morning_briefs.send_started_at` and marks pre-upgrade `sending` rows started.
  - The marker is committed before the channel call. A claim without it refunds its attempt and consumes nothing. One with it stays uncertain and is never resent.
- **One-time reminders recover their restart boundary, and terminal ones wait in Needs you.** ([#1716](https://github.com/foolzzz/looper/pull/1716))
  - Migration `reminder_post_started` (2020, no online step) adds `reminders.post_started_at` and marks pre-upgrade `sending` rows started.
  - With reminders on, an unstarted claim returns to `pending`. A possibly started post becomes `uncertain` with an `unknown` receipt and is never resent. The list and cancel tool descriptions change, and cancel also dismisses `uncertain`, `failed` and `missed` reminders.
  - With attention on, Needs you, `/todo` and the morning brief list those reminders for seven days after settlement, whether or not reminders are on. Idle checks do not push them. Brief digest rows now always carry `source_ref`, and matching reminder digests fold into the reminder line.
- **Stable process trees are sampled every five seconds.** ([#1722](https://github.com/foolzzz/looper/pull/1722)) After five seconds without a change, the sampling interval grows from 0.5 to 5 seconds. A new resident turn or a detected change restores fast sampling. macOS start times are read without `ps`, with `ps` as the fallback. Stored identities are unchanged.
- **Manager restarts name the changed signature components.** ([#1721](https://github.com/foolzzz/looper/pull/1721)) One INFO line with component names and 8-character hashes, never their contents.
- **Tests, evals and docs.** ([#1725](https://github.com/foolzzz/looper/pull/1725), [#1718](https://github.com/foolzzz/looper/pull/1718), [#1720](https://github.com/foolzzz/looper/pull/1720), [#1726](https://github.com/foolzzz/looper/pull/1726), [#1734](https://github.com/foolzzz/looper/pull/1734)) No product behavior on upgrade. #1725 runs the intent-rule serve checks at a daytime local hour. #1718 restores the installed-runtime checks. #1720 pins serve startup with missing optional runtimes. #1726 adds a budgeted resident-profile Manager eval. #1734 adds the chat scopes RFC.

## [2.15.35] - 2026-11-24

Cut from the v2.15.34 tag with #1724 and #1727 applied on top. Upgrade from v2.15.34. No migration, no online step, and no feature setting turns itself on; `web/` is unchanged. Installations older than the bridge must upgrade to v2.13.165 first. #1707, #1686 and the other pulls merged into main after v2.15.34 ship next.

### Changed

- **API-client turns no longer receive the operator profile.** ([#1727](https://github.com/foolzzz/looper/pull/1727)) With `manager.profile.enabled` on, a turn sent with an API client credential (`POST /api/v1/chat/send`, used by `loopercli chat` and agent tools) omits the `Operator profile` section; the dashboard chat and the operator's own direct chat keep it. With stable context on, such a turn neither diffs against nor overwrites the operator's last shown state. API clients keep the full persona.

### Added

- **Operator-only writes for five capability settings.** ([#1724](https://github.com/foolzzz/looper/pull/1724)) `attention.settings_update`, `reminders_settings.update`, `stable_context_settings.update`, `decision_snapshots_settings.update` and `leads_search_settings.update`, with the matching `*.get` reads where none existed. Typed values, `null` restores the default, high-risk confirmation, operator action audit, readback through each capability's reader, and generated CLI commands such as `loopercli attention settings-update`. Defaults and stored values are unchanged.

## [2.15.34] - 2026-11-24

Cut from main at `a73719f67`. Later main pulls ship next. Upgrade from v2.15.33. No new feature setting turns itself on, and an upgrade does not insert a feature-setting row. From a database that has finished v2.15.33, startup applies six migrations and three online steps with every product switch off. `web/` changed, so the release workflow rebuilds the dashboard bundle. Installations older than the bridge must upgrade to v2.13.165 first. The heads of #1703, #1706 and #1709 are already in the v2.15.33 tag. #1713 is the previous release pull request. #1707 ships next.

### Added

- **Task lesson closeout stays off.** ([#1665](https://github.com/foolzzz/looper/pull/1665)) Migration `memory_closeout` (1860, no online step) adds nullable `projects.memory_closeout` (`off` or `on`; null is off). It is omitted from reads and exports while off. With memory write, `sources.tasks`, a lesson or project target, and the project switch on, task end uses `[MEMORY]` instead of `[VAULT]`, cites journal ids `J1`, `J2`, …, and proposes unconfirmed candidates. An empty journal or a spent cap skips the turn. The named product switches do not turn this on. While off, closeout still reads `memory_write` and falls back to the old vault path if that read fails; no extra model call.
- **Operator Claude Code retrieval is not installed by upgrade.** ([#1666](https://github.com/foolzzz/looper/pull/1666)) Startup tries to publish `server-address.json`. A failure logs a warning and HTTP keeps serving. `looper claude-code install mcp` is explicit. With `leads.enabled` on, the new read API can be called; it is not called by itself. A bound runtime record is still required.
- **Message collection stays on the previous ingest mode.** ([#1685](https://github.com/foolzzz/looper/pull/1685)) Migration `message_collection` (1950) adds collection, parity and alert tables. The schema default stays `off`; existing `off` or `bridge` modes are preserved. `alerts_enabled` defaults to false. The online step `message_collection_online` validates the widened `proactive_deliveries` source check, which adds `message_stream_alert`. `delivery.enabled`, morning brief and metrics do not bypass the alert gate. Daily retention still checks collection settings while off; configured sources prune old runs and matched parity sessions without unresolved alerts under `scheduler.run_retention_days` (default 30), with a source lock and 5 second cleanup bound.
- **Retrospectives start their loop while off, and do not call the model.** ([#1688](https://github.com/foolzzz/looper/pull/1688)) Migration `memory_retro_role` (1980) widens the role and run-kind checks; online step `memory_retro_role_online` validates them on `llm_records` and `agent_setting_layers`. Migration `memory_retro_queue` (1990) adds lease, cursor, reinforcement and spend tables; online step `memory_retro_queue_online` builds `idx_intents_retro_task` and `idx_tasks_retro_terminal`, scanning `intents` and `tasks`. An incompatible index raises `incompatible retrospective index: ...` and can fail startup. The `memory_retro` role is seeded at startup. The idle loop waits up to 10 seconds and can be woken sooner. Startup loads the lesson switch once. While it is off, later ticks return before another database read and before a model call. The JSON `memory_lessons` setting defaults to `enabled: false`; its startup read can fail startup. With both lesson gates on, calls additionally require an enabled role and an explicit valid non-builtin Agent Profile. Without that profile attempts are unavailable at zero model cost. Incompatible collection schemas and retrospective-queue columns or constraints can also fail startup. Injection is not in this release.
- **Intent rules can execute only when both rules and intents are on.** ([#1670](https://github.com/foolzzz/looper/pull/1670), [#1701](https://github.com/foolzzz/looper/pull/1701)) Migration `intent_mr_review_type` (1890, no online step) inserts the builtin `mr_review` type. A custom non-builtin row that already owns that key fails startup with `intent type mr_review already exists and is not the builtin seed`. The type stays hidden from model instructions unless rules and intents are on. Migration `intent_rule_execution` (1900, no online step) creates the execution tables inside the startup transaction. Outside drain, the recovery loop waits 2 seconds between passes even when rules and intents are off, and can update historical start and revoke rows. With `intents.enabled` on, an exact revoke command in a group or someone else's direct chat is refused in code and does not reach the model, even with rules off. Automatic task admission additionally requires `delivery.enabled` to be the stored string `true`. Real classifier comparison, a real Worker smoke and the companion UI are still pending.

### Changed

- **Breaking, for an exact revoke when intents are on, for a colliding `mr_review` type, for a DSH run, and for a morning brief that is on.** ([#1701](https://github.com/foolzzz/looper/pull/1701), [#1695](https://github.com/foolzzz/looper/pull/1695), [#1704](https://github.com/foolzzz/looper/pull/1704)) See the release notes. A failed schedule becomes one brief needs line with its deferred-push count. The send-started marker and restart recovery ([#1707](https://github.com/foolzzz/looper/pull/1707)) ship next. A DSH run reads a 120 second default and a 600 second maximum per-call bash deadline (a model timeout can shorten it; termination and drain can add 2.5 seconds). The default Claude Code profile does not. `manager.stable_context`, `manager.delivery_guard.enabled`, `manager.turn_budget_usd`, `manager.persona` and `manager.metrics.enabled` do not change because these pulls merged.
- **Completion turns settle reserved native input before the model.** ([#1696](https://github.com/foolzzz/looper/pull/1696)) With `manager.completion_turns` on and mid-turn input off, that settlement returns immediately when this process holds no reservation: no new message, no wait and no database write. Model text is unchanged. The paid re-run is still pending.
- **Alert polling stays idle while every alert switch is off.** ([#1705](https://github.com/foolzzz/looper/pull/1705)) `SourceService` start reads whether any `alerts_enabled` row exists. A failed read can fail startup. Idle ticks do not poll alerts while the cache is false.
- **An installation without the DSH runner files still starts.** ([#1719](https://github.com/foolzzz/looper/pull/1719)) An import-time read used to make `looper serve` fail to start. A DSH run without the files fails only that run. The release smoke keeps tracked symlinks, requires the DSH runner files in the wheel, and prints the serve log when serve does not come up.
- **Tests, CI and docs.** ([#1717](https://github.com/foolzzz/looper/pull/1717), [#1711](https://github.com/foolzzz/looper/pull/1711), [#1712](https://github.com/foolzzz/looper/pull/1712), [#1702](https://github.com/foolzzz/looper/pull/1702), [#1699](https://github.com/foolzzz/looper/pull/1699), [#1694](https://github.com/foolzzz/looper/pull/1694), [#1698](https://github.com/foolzzz/looper/pull/1698), [#1691](https://github.com/foolzzz/looper/pull/1691)) No product behavior on upgrade. #1717 starts the root logger at WARNING for each test. #1694 assigns the six shards from measured durations. #1711 runs the installed-wheel smoke on main `workflow_dispatch` canaries and skips it on ordinary pull requests. #1699 moves quota probes without a new notice.

## [2.15.33] - 2026-11-24

### Fixed

- **Fix release: adds jsonschema as a runtime dependency; v2.15.32 was not published.** ([#1709](https://github.com/foolzzz/looper/pull/1709)) v2.15.33 contains everything listed for v2.15.32.

## [2.15.32] - 2026-11-24

Not published; superseded by v2.15.33.

### Added

- **Recognize-once stays off.** ([#1648](https://github.com/foolzzz/looper/pull/1648)) `looper_intents_recognize` is listed only when both `intents.enabled` and `intents.on_request.enabled` are the string `true`, and only on the operator's own default-Manager console or direct-chat turn. Default range is seven days, at most thirty days, 2,000 messages and $1. Migration `intent_recognitions` (1810, no online step) adds an empty `intent_recognitions` table and `intents.recognition_id`, then validates `intents` (`intents_via_check`, `intents_on_request`). Startup updates `state = 'running'` to `failed` with `interrupted by a restart; run it again` and does not resume. A fresh table matches zero rows. That update is awaited during `looper serve` startup.
- **Project-lesson tables stay inert.** ([#1668](https://github.com/foolzzz/looper/pull/1668)) Migration `memory_lessons` (1910) creates six empty tables and `projects.memory_lessons` (`off` or `on`; null is off). The online step `memory_lessons_online` validates `memory_tombstones_deleted_via_check` (scans `memory_tombstones`) and builds `idx_memory_candidates_lessons` and `idx_memory_candidates_lesson_expiry` on `memory_candidates`. Storing `on` does not start a retro or an injection. An incompatible existing column, constraint or index raises `incompatible memory lessons ...` and can fail startup.
- **Intent-rule management does not execute rules.** ([#1669](https://github.com/foolzzz/looper/pull/1669)) Migration `intent_rules` (1880, no online step) creates nine empty tables and `projects.auto_task_daily_cap` / `auto_task_config_version` (the checks scan `projects`). `RULE_CLASSIFICATION_AVAILABLE` stays false. `delivery.enabled` does not turn rules on. No new Manager tool.
- **Messages protocol on the API Manager runtime, not the default runtime.** ([#1667](https://github.com/foolzzz/looper/pull/1667)) The codec runs only when the runtime is `api` and the profile protocol is `anthropic-messages`. The package now depends on `anthropic`. An API probe requires both `openai` and `anthropic`; a missing package fails that probe, not a default Claude Code startup.
- **Operator ledger page, card-action controls, and a needs-you count.** ([#1674](https://github.com/foolzzz/looper/pull/1674), [#1680](https://github.com/foolzzz/looper/pull/1680), [#1687](https://github.com/foolzzz/looper/pull/1687)) `ledger.enabled` still defaults off; while it is off the dashboard reads chat settings about every 30 seconds and does not query ledger pages. `cards.actions.enabled` still defaults off. Export adds `cards.actions.enabled` only when the stored value is `true` or `false`. A client import that includes that key gets 403. While `attention.enabled` is off, the sidebar polls the setting about every 30 seconds and does not fetch the summary.

### Changed

- **Breaking, on every Lark send with a key longer than 50 characters.** ([#1703](https://github.com/foolzzz/looper/pull/1703)) CLI text and bot-API text and interactive cards share `normalize_key`. A longer key becomes `looper:` plus the first 43 hex characters of its sha256, 50 characters in all. Length 1 to 50 is unchanged. `None` stays omitted. An empty key still raises `an idempotency key must not be empty`. The gated transport normalizes before checking `channels.outbound.enabled` (the outbound gateway, independent of `delivery.enabled`). CLI send/reply argument-validation and gated normalization failures now report `LarkCliError(not_sent=True)`; no send started. With morning brief off, no brief is sent. With morning brief on, a key such as `morning_brief:{day}:{channel_id}:{chat}` that used to be rejected can be sent. The brief window is unchanged. The mid-turn receipt fix ([#1696](https://github.com/foolzzz/looper/pull/1696)) ships next; #1649's native mid-turn account-slot integration is included.
- **Reminders use the delivery layer only when both switches are on.** ([#1677](https://github.com/foolzzz/looper/pull/1677)) A server with `delivery.enabled` on and `reminders.enabled` off does not write reminder rows in `proactive_deliveries`. When both are on, a fired reminder has source `user_reminder` and urgency `user_set`, decision `outcome=send`, `reason=urgent`, `counted=false`, quiet hours and the daily cap do not defer it, and it is not folded into the digest. Decision/receipt rows are written even with metrics off; metrics alone does not add them. `user.timezone` (else the server zone) sets the decision row's local date without changing the reminder's stored timing or text.
- **An exact operator DM can confirm ledger items, and only while the ledger is on.** ([#1679](https://github.com/foolzzz/looper/pull/1679)) The whole trimmed message must be `确认` plus whitespace-separated `L-`/`l-` numbers, on the default Manager, without forward, quote, or reply context. The switch is read before identity resolution; actions still require the operator. Open decisions are confirmed, pending items closed, and source-backed items return to their original entry point. The code command bypasses the model, persona/context, delivery guard and model budget; existing channel receipts remain, but no model-turn metrics are created. Other turns, including a server whose persona, delivery layer or completion turns are on, stay on the model path while `ledger.enabled` is off. Telegram sets `forward_origin`, `quote` or `external_reply` to true when those fields are present, without copying the original text.
- **Cost-cap settings do not change the turn budget.** ([#1676](https://github.com/foolzzz/looper/pull/1676)) `cost_guard.mode` still defaults to `off`. Import refuses `mode` `enforce`. The form edits `cost_guard.daily_usd`, `cost_guard.daily_equivalent_usd`, and `cost_guard.roles.{processor,leads_check,advice_check,outbound_check,advisor}.{daily_usd,daily_equivalent_usd}`; each defaults to null (no cap), accepts finite nonnegative numbers, and null clears it. Sparse saves preserve other fields; an uncertain save requires readback before another write. The home Spend card polls `cost_guard.get` and `cost_holds.list` about every 5 seconds even while the guard is off, and shows headroom only when the mode is not `off`.
- **Planner and Manager turns take an account slot only when admission is on.** ([#1649](https://github.com/foolzzz/looper/pull/1649)) `engine.admission.enabled` must be the string `true`. The delivery guard, stable context, turn budget, persona, delivery layer, completion turns and metrics do not admit those turns. Once admission is enabled, frozen operator messages are retained with one reset notice, waits can be stopped/preempted, and native mid-turn input shares or retains the current slot.
- **SDK runner health, outbound sharing, and security import limits.** ([#1675](https://github.com/foolzzz/looper/pull/1675), [#1678](https://github.com/foolzzz/looper/pull/1678), [#1671](https://github.com/foolzzz/looper/pull/1671)) Pi and DSH SDK runner generations that exist are probed about every 10 seconds and probed with a 30-second timeout. Failed probes reclaim the generation; local-capacity exhaustion or buffered replies skip a round, and host-loop lag triggers an extra probe before declaring loss. Claude Code native is unchanged. The shared outbound breaker still requires `channels.outbound.enabled`; `delivery.enabled` does not turn it on. Settings → Security now exposes the separate `outbound_review.enabled` and `untrusted_fence.enabled` switches, both default off, and the operator audit page; the classifier role has its own settings. Client import of an `outbound_check` role or layer is 403 even while outbound review is off. An upgrade from v2.15.31 runs the three migrations above and the one online step, then the recognition startup update. No feature-setting row is inserted. Project exports carry `execution.memory_lessons` only when explicitly set; null is omitted. `web/` changed, so the release workflow rebuilds the dashboard bundle.
- **Group-extraction wording, backfill retry, and acceptance-command timing.** ([#1663](https://github.com/foolzzz/looper/pull/1663), [#1652](https://github.com/foolzzz/looper/pull/1652), [#1640](https://github.com/foolzzz/looper/pull/1640)) The group-requests note is appended only when a group extraction window is built. `looper msgflow leads-backfill --retry-skipped` retries hook-skipped windows per chat, defaults to dry run, and requires a finite positive budget for `--run`. Retries keep the saved day count and reference time even with a shorter new `--days`. Acceptance-command timeouts start when the launch is captured. `projects.acceptance_checks` null remains off. No new migration.
- **Memory proposals stay off with memory write off.** ([#1657](https://github.com/foolzzz/looper/pull/1657), [#1662](https://github.com/foolzzz/looper/pull/1662), [#1681](https://github.com/foolzzz/looper/pull/1681)) Persona text and stable context do not enable `memory_write`. `from_lead` is available only when the memory tool is already listed and `sources.leads` is true. The leads dashboard and operator-only `memory.propose_from_lead` also create candidates with the lead source enabled, without requiring `sources.manager`; final vault writes still require confirmation. With writing enabled, exact duplicates merge before drafting, and the Manager can revise its own trusted pending proposal without exposing private proposals in group replies.
- **Dashboard, tests, eval tooling, CI and docs.** ([#1682](https://github.com/foolzzz/looper/pull/1682), [#1655](https://github.com/foolzzz/looper/pull/1655), [#1661](https://github.com/foolzzz/looper/pull/1661), [#1672](https://github.com/foolzzz/looper/pull/1672), [#1684](https://github.com/foolzzz/looper/pull/1684), [#1693](https://github.com/foolzzz/looper/pull/1693), [#1683](https://github.com/foolzzz/looper/pull/1683), [#1689](https://github.com/foolzzz/looper/pull/1689), [#1692](https://github.com/foolzzz/looper/pull/1692), [#1697](https://github.com/foolzzz/looper/pull/1697)) The status card stays mounted when the first overview load fails. Eval and measurement commands do not change the product prompt. Ordinary pull requests skip PostgreSQL 18 and provenance; the standalone dashboard job also skips when no frontend/staging input changed; full main coverage is `workflow_dispatch`. [#1673](https://github.com/foolzzz/looper/pull/1673) is the previous release pull request.

## [2.15.31] - 2026-11-24

### Added

- **The Manager's resident profile stays off.** ([#1658](https://github.com/foolzzz/looper/pull/1658)) `manager.profile.enabled` is on only when the stored value is the string `true`. An absent row means off. `null` deletes the row. `false` stores `false`. The source is `knowledge_vault.profile_source`, relative to the vault root, default `关于我.md`. The old `manager.profile.source` directory setting is no longer read. While the switch is off, a Manager turn does not compile or inject a profile, and nothing is written to `profile_blocks`. Every Manager reads the switch at startup and when preparing each turn, failing closed on a read error. No seed row, no migration, no new background loop and no new export key. `web/` changed, so the dashboard bundle is rebuilt by the release workflow as usual.
- **An opt-in Claude Code SessionStart profile hook. Not installed by default.** ([#1659](https://github.com/foolzzz/looper/pull/1659)) `looper claude-code install hook` shows the user-settings path and a diff, asks `Write these changes to {path}? [y/N]`, backs up the original bytes if the file exists and reads the file back. Uninstall the hook before downgrading to v2.15.30. Startup does not edit Claude Code settings. Looper-started processes set `LOOPER_AGENT_RUN` and do not load user settings, so they never trigger the hook.

### Changed

- **Breaking, on by default: profile-source API and vault authority change.** ([#1658](https://github.com/foolzzz/looper/pull/1658)) Even with injection off, profile reads ignore the old `manager.profile.source` directory and select `knowledge_vault.profile_source` (default `关于我.md`). `profile_source.update` now accepts a relative Markdown file, and null restores the default instead of clearing the source and compiled block. Operators must select a new source if the default is unsuitable; no source setting is migrated automatically. Before downgrading, restore the default source on this release to remove the new JSON field, which v2.15.30 rejects. Vault saves now validate an explicit source or an existing default note. Vault API reads and writes require the operator token (client tokens receive 403); non-operator Manager turns cannot change vault settings.
- **Breaking, on by default: DSH requires `@deepseek-ai/dsh` 0.2.2-rc.5.** ([#1654](https://github.com/foolzzz/looper/pull/1654)) The CLI probe and the SDK runner both require that exact version. The runner also requires Node 22.19+ excluding 23.0–23.5, and `@deepseek-ai/cordis` 4.1.x. Its startup preflight runs by default even without DSH roles; failure registers an unavailable adapter without failing unrelated roles. Any other DSH version fails the exact version check; roles that do not use DSH keep working. `[runtimes] dsh` still defaults to `"runner"`. The runner overlay no longer sets `tools.mode` to `native` and does not disable `tool-executor-native`, so that plugin stays enabled. Rollback needs the previous Looper release together with `@deepseek-ai/dsh@0.2.1-rc.2`. Retries re-enter `llm.stream` after the first attempt; resume and fork align the saved provider, model and reasoning effort with the current request, reusing a saved route when free. Consult defaults filter `exit_plan_mode`. These fixes apply on the existing DSH paths without a new switch. No new setting and no migration.
- **Docs only.** ([#1660](https://github.com/foolzzz/looper/pull/1660)) The intent-rules RFC records the design. No runtime, prompt, UI or configuration change.
- **Tests only.** ([#1653](https://github.com/foolzzz/looper/pull/1653)) The Manager idle-close regression no longer depends on lane routing. No production code changes. The v2.15.30 release pull request ([#1664](https://github.com/foolzzz/looper/pull/1664)) is not a product change in this release.

## [2.15.30] - 2026-11-23

### Added

- **Followed-group intent reads stay off.** ([#1638](https://github.com/foolzzz/looper/pull/1638), [#1642](https://github.com/foolzzz/looper/pull/1642), [#1651](https://github.com/foolzzz/looper/pull/1651), [#1656](https://github.com/foolzzz/looper/pull/1656)) `intents.group_read.enabled` is on only when the stored value is the string `true`. An absent row means off. Turning it on requires `delivery.enabled` already on, and the call does not accept null: a missing row is inserted as `false`, then stored as `true` or `false`. At most 10 included group or topic chats per source, 200 messages per run across all followed groups combined and 500 per group per local day. A listed group's human messages, including the operator's own, are read; a request addressed to a named person counts. The two-type limit (`dev_task`, `bug_triage`) applies only to messages read solely because of the list. Turning the switch off does not delete list rows or intents. Deleting a list row leaves intents and the original extraction scope in place. Recognize-once does not ship. Migration `intent_group_reads` (1800) validates `intents.via` inside the schema transaction and has no online step. `intents.via` defaults to `subscription`.
- **Unanswered schedule pushes stay off, in every cost-guard mode.** ([#1641](https://github.com/foolzzz/looper/pull/1641)) `cost_guard.unanswered_pushes.enabled` defaults false and is on only for the stored string `true`. Defaults when synthesized: `window_days` 3 (1 to 30), `min_pushes` 15 (1 to 1000), `pause_after_days` 3 (1 to 30), `snooze_days` 30 (1 to 365). Null is not accepted. Turning it on requires `manager.metrics.enabled`. While it is off, the hourly check returns before a query. Startup still looks for an unanswered hold whose `asked_at` is null; no unanswered holds exist yet on upgrade from v2.15.29, although the existing `cost_holds` table can contain budget holds. Failure of this unconditional query aborts startup. Migrations `schedule_pause_reasons` (1700, online `schedule_pause_reasons_online`) and `cost_holds_unanswered` (1701, online `cost_holds_unanswered_online`).
- **Account admission stays off.** ([#1611](https://github.com/foolzzz/looper/pull/1611)) `engine.admission.enabled` is on only for the stored string `true`. An absent row means off. `null` deletes the row. `false` stores `false`. Turning it on requires failure typing. While it is off, startup reads the key and does not load account state, and the cached path takes no lock and reads no storage. A controller error admits the run. Planner and Manager turns are not admitted. Migration `provider_admission` (1400, no online step) creates empty `provider_admission` and `provider_admission_events`.
- **Memory drafting uses the existing write switch and does not write the vault.** ([#1540](https://github.com/foolzzz/looper/pull/1540)) No new switch. `memory_write` is unchanged: absent, or `enabled` not true, means off. Startup seeds the `memory_draft` role enabled (timeout 120 seconds, max turns 1). Already-enabled writing immediately processes eligible drafting candidates after upgrade. The drafter still starts, listens on `looper_memory_draft`, and every 10 seconds reads the setting and returns before a vault read, a model call or a candidate transition while memory writing is off. Its extra persistent PostgreSQL connection or LISTEN registration can fail startup even while off. Each draft cap is `min(draft_budget_usd, daily_budget_usd - today's memory_draft spend)`; null run costs count as `draft_budget_usd`. Defaults inside a saved object stay `draft_budget_usd` 0.15 and `daily_budget_usd` 1.00. Migrations `memory_draft_role` (1830, online `memory_draft_role_online`) and `memory_draft_queue` (1840, no online step).

### Changed

- **Cost-guard enforce now applies background and schedule daily caps. The mode still defaults to off.** ([#1639](https://github.com/foolzzz/looper/pull/1639)) An upgrade does not write `cost_guard.mode`. Missing role caps and `daily_usd` / `daily_equivalent_usd` default to null; stored caps are retained. A schedule's new `daily_budget_equivalent_usd` is null, which means no split. While the mode is `off`, `admit` returns before admission I/O. An installation already in `enforce` stops background roles at their own, schedule or global daily caps and skips a schedule firing at a cap that was only observed before. `STOP_ROLE` ships. Account `FALLBACK` and an operator-timezone day boundary do not. Near-limit alerts at 80 percent are sent only while enforcing. Migration `schedule_equivalent_budget` (1600, no online step). Quiet-hours alert bodies are still not persisted across processes.
- **Claude Code OAuth pricing maps Haiku to an unpriced 5.5 model by default. Existing model rows are not rewritten.** ([#1646](https://github.com/foolzzz/looper/pull/1646)) `haiku` maps to `claude-haiku-5-5` only for Claude Code OAuth pricing; other accounts do not apply this alias mapping. No built-in price is added, and the 4.5 rate is not reused. Seed inserts use `ON CONFLICT DO NOTHING`. A configured per-run cap plus an unknown price soft-stops. An advisor requires a run record for its new unknown-cost rejection; a missing record does not take that branch. Runtime-reported totals stay authoritative. Migration `subscription_check_record` (1820, no online step) fills new nullable `subscription_runs.check_record_id` and `retry_record_id` from existing `llm_records`.
- **Explorers join account admission when that switch is on, and a spawn requires an active task whether or not it is.** ([#1650](https://github.com/foolzzz/looper/pull/1650)) No new setting. While admission is off, no slot is taken and no slot is lent. The spawner still refuses unless the parent record is `running` and the task status is in `ACTIVE_STATUSES`. The refusal text stays `the spawner must be a running parent in a running task`.
- **An idle-check send interrupted by restart ends uncertain and is not sent again.** ([#1636](https://github.com/foolzzz/looper/pull/1636)) On by default at startup, including while idle checks are off: startup updates this Manager's `sending` rows to `uncertain` before the existing `running` settle. While idle checks are off, ticks still return after reading settings. Migration `idle_check_sending` (1480, online `idle_check_sending_online`).
- **Merged Manager inputs stay unacknowledged until replies reach participating chats; a failed resume retries accepted inputs.** ([#1647](https://github.com/foolzzz/looper/pull/1647)) The receipt fix applies by default in the existing mid-turn path; no new switch or migration. At most 3 messages merge into one turn. The merged reply is `（已并入上一条的回复）`.
- **A room inbox read or wait keeps the run's delivery state until mark-read commits.** ([#1644](https://github.com/foolzzz/looper/pull/1644)) On by default in the existing inbox path; no new switch, migration or prompt. A later status on a finished run cannot mark an unconfirmed push read. A rejected push stays pullable.
- **Releasing a skill-proposal feedback claim cannot replace the plan turn's own error.** ([#1634](https://github.com/foolzzz/looper/pull/1634)) On by default in the existing plan path; no new switch or migration. A failed release logs `could not release` and leaves `told_at` set. Projects with proposals off, and turns that are not plans, do not claim.
- **A completed or failed task result can include measured acceptance evidence.** ([#1637](https://github.com/foolzzz/looper/pull/1637)) `projects.acceptance_checks` null remains off. With no matching current evidence rows, results and notices stay unchanged; turning checks off does not suppress existing matching evidence. Lark and Telegram end notices gain one `Checks:` count line. Group notices omit the full `## Evidence` section. Manager completion-turn replies do not yet include that count line.
- **Docs only.** ([#1638](https://github.com/foolzzz/looper/pull/1638), [#1651](https://github.com/foolzzz/looper/pull/1651)) The group-read RFC records the scope and that continuous reading requires the delivery layer. Recognize-once stays a design. [#1651](https://github.com/foolzzz/looper/pull/1651) changes no runtime.
- **Eval tooling only.** ([#1645](https://github.com/foolzzz/looper/pull/1645)) Assistant eval checkers parse Chinese dates offline. No product default changes and no new model call is made. The v2.15.29 release pull request ([#1643](https://github.com/foolzzz/looper/pull/1643)) is not a product change in this release.

## [2.15.29] - 2026-11-23

### Added

- **Manager lanes and idle checks stay off.** ([#1595](https://github.com/foolzzz/looper/pull/1595), [#1596](https://github.com/foolzzz/looper/pull/1596), [#1598](https://github.com/foolzzz/looper/pull/1598)) `manager.lanes.enabled` and `manager.idle_checks.enabled` are on only when the stored value is the string `true`. No row is off. `null` deletes the row. Idle checks start only when `delivery.enabled`, `attention.enabled` and `manager.lanes.enabled` are already the string `true`. While either switch is off, the idle-check loop still starts and every 300 seconds reads the switch and returns. Configuration export gains `settings.manager_lanes` only when that key is stored as `true` or `false`. Migrations `idle_checks` (1200, no online step) and `idle_check_source` (1210, online `idle_check_source_online`).
- **Event triage can hand important events to the Manager, and the operator morning brief can list digest events.** ([#1597](https://github.com/foolzzz/looper/pull/1597), [#1600](https://github.com/foolzzz/looper/pull/1600), [#1605](https://github.com/foolzzz/looper/pull/1605), [#1612](https://github.com/foolzzz/looper/pull/1612)) `subscriptions.triage.enabled` is unchanged and stays off. New `subscriptions.triage.max_turns_per_day` defaults to 12 (1 to 100); an absent or invalid value is 12, and `null` restores 12. While triage is off, no Manager triage turn runs and the brief adds no triage section. The Manager handoff turn also needs `delivery.enabled`. Migrations `subscription_window_seqs` (1030, online GIN index), `triage_source` (1300), `triage_handoff_reasons` (1310) and `morning_brief_triage` (1410, no online step).
- **New work records step attempts and task outcomes whether or not a metrics switch is on. Alerts stay off.** ([#1574](https://github.com/foolzzz/looper/pull/1574), [#1602](https://github.com/foolzzz/looper/pull/1602), [#1618](https://github.com/foolzzz/looper/pull/1618), [#1615](https://github.com/foolzzz/looper/pull/1615)) Nothing is backfilled. `metrics.alerts.enabled` is on only for the stored string `true`. While it is off, `MetricsAlertService` still starts and every 3600 seconds returns before a database connection. Migrations `step_attempts` (1100), `task_outcomes` (1101), `attempt_ids` (1102, online), `task_feedback` (1220), `step_attempt_profiles` (1230, online index) and `metrics_alert_source` (1420, online).
- **Skill proposals are off per project. Deprecation, usage reads and the memory page ship with them.** ([#1581](https://github.com/foolzzz/looper/pull/1581), [#1586](https://github.com/foolzzz/looper/pull/1586), [#1599](https://github.com/foolzzz/looper/pull/1599), [#1617](https://github.com/foolzzz/looper/pull/1617), [#1584](https://github.com/foolzzz/looper/pull/1584)) `projects.skill_proposals` null means off; `off` stores null. `library_items.lifecycle` defaults to `active`. The memory page is `#/memory`. Migrations `skill_lifecycle` (1020), `skill_proposals` (1150) and `skill_proposal_feedback` (1160), none with an online step.
- **Cost guard enforce and usage-window holds stay off until the operator sets `cost_guard.mode` to `enforce`. Stage ③ does not ship.** ([#1614](https://github.com/foolzzz/looper/pull/1614), [#1592](https://github.com/foolzzz/looper/pull/1592), [#1616](https://github.com/foolzzz/looper/pull/1616)) Absent `cost_guard.mode` is `off`. An upgrade does not write the mode. Enforce holds task dispatches at the global daily cap, and at a task's cap only when the project's `task_budget_action` is `ask` (the default `fail` fails the task). A Manager turn is checked against the global daily cap only: the operator's own direct, non-autonomous turn passes it with a daily notice, and other Manager turns are refused. Background-role and schedule budget enforcement stays inactive. Migration `cost_holds` (1430, online `cost_holds_online`).
- **An operator-only ACP Reviewer pilot stays off.** ([#1578](https://github.com/foolzzz/looper/pull/1578)) `acp_reviewer.enabled` defaults false. Only the stored string `true` enables it. Migration `acp_command` (1120) adds vendor `acp-command` and has no online step.
- **Action receipts stay off.** ([#1580](https://github.com/foolzzz/looper/pull/1580)) `manager.action_receipts.enabled` is on only for the stored string `true`. Migration `action_receipts` (1130, online `action_receipts_online`) adds nullable `manager_actions.category` and `receipt` and does not rewrite rows.

### Changed

- **Acceptance evidence gates a step that already has checks, and the task page shows that evidence.** ([#1609](https://github.com/foolzzz/looper/pull/1609), [#1582](https://github.com/foolzzz/looper/pull/1582)) `projects.acceptance_checks` null remains off. Turning it off does not clear a step that is already blocked on measured evidence.
- **The Planner lists explorer tools only while the project's `subagents` is on.** ([#1576](https://github.com/foolzzz/looper/pull/1576)) `projects.subagents` null remains off. The tools are `looper_agent_spawn`, `looper_agent_wait` and `looper_agent_cancel`.
- **A task's cost includes room consult rows that are already stored.** ([#1613](https://github.com/foolzzz/looper/pull/1613)) No new switch and no backfill. Task budget stops, a schedule's daily budget and project cost totals count that spend too.
- **Lark catch-up debt is retried instead of being dropped on the first transient failure.** ([#1632](https://github.com/foolzzz/looper/pull/1632)) No new switch. Delays are 30, 60, 120, 300 and 600 seconds, at most 10 attempts. A window older than 15 minutes is clamped. Permission, page-cap and pagination failures still drop at once, and any dropped window can show in Needs you as `飞书消息补收失败`. The channel's SQLite inbox is upgraded in place; v2.15.28 cannot insert catch-up debt into it.
- **The dashboard reads `attention.settings_get` before the needs-you summary.** ([#1621](https://github.com/foolzzz/looper/pull/1621)) `attention.enabled` is unchanged. While it is off, page load no longer calls the summary that returns 409 `the needs-you summary is not enabled (system setting attention.enabled)`. A direct summary read while off still returns that 409.
- **Docs only.** ([#1633](https://github.com/foolzzz/looper/pull/1633)) Intent final notices are described as the code sends them.
- **Tests and CI only.** ([#1635](https://github.com/foolzzz/looper/pull/1635), [#1627](https://github.com/foolzzz/looper/pull/1627), [#1628](https://github.com/foolzzz/looper/pull/1628), [#1629](https://github.com/foolzzz/looper/pull/1629), [#1626](https://github.com/foolzzz/looper/pull/1626), [#1625](https://github.com/foolzzz/looper/pull/1625), [#1630](https://github.com/foolzzz/looper/pull/1630), [#1623](https://github.com/foolzzz/looper/pull/1623), [#1610](https://github.com/foolzzz/looper/pull/1610), [#1631](https://github.com/foolzzz/looper/pull/1631), [#1624](https://github.com/foolzzz/looper/pull/1624), [#1620](https://github.com/foolzzz/looper/pull/1620)) Default-off comparisons are per item, the receipt matrix stays on stand-ins, CI PostgreSQL `max_locks_per_transaction` is 1024, and provenance tests run on canary and release pull requests. No product default changes. [#1623](https://github.com/foolzzz/looper/pull/1623) changes only `tests/test_child_env.py`. The v2.15.28 release pull request ([#1622](https://github.com/foolzzz/looper/pull/1622)) is not a product change in this release.

## [2.15.28] - 2026-11-23

### Added

- **Confirmed memory candidates can be written to the vault. Off by default. Nothing in this release drafts one.** ([#1531](https://github.com/foolzzz/looper/pull/1531)) `memory_write` is unchanged from v2.15.26: absent means off. It is one JSON object, not a boolean string. Inside a saved object, `enabled` defaults to false and must be a boolean. `root` is required (`''` is the whole vault). Defaults: `pending_days` 7 (1 to 90), `draft_budget_usd` 0.15 (above 0, at most 10), `daily_budget_usd` 1.00 (above 0, at most 100), `sources.manager`, `sources.tasks` and `sources.leads` false. `push_channel` is null until set (one line, at most 200 characters). `rules_files` at most 3, `required_frontmatter` at most 20, `commit_prefix` at most 40. A body that is only `{"root": null}` deletes the row. Unreadable JSON is treated as off. While it is off, the writer loop still starts and every 10 seconds reads the setting, then returns before any filesystem, git, cleanup or candidate transition. No new migration. The wheel depends on PyYAML 6.x because a write parses note frontmatter; the off path does not import it. Configuration export still leaves `memory_write` out.
- **Memory candidates can be pushed, and the operator can answer in a direct chat. Off until `memory_write.enabled` is true and `push_channel` is set.** ([#1583](https://github.com/foolzzz/looper/pull/1583)) No separate setting and no migration. While that pair is unset, the push loop still starts and every 10 seconds reads the setting, then returns before a candidate query or a channel call. Routing returns after that one read and does not inspect the message, the vault or posts. There is no `ProactiveSource` for memory and no widening of `proactive_deliveries`. Direct-chat commands are `记`, `驳回` and `重试` only. Delete is not a direct-chat command.
- **A weekday morning brief can go to the operator's direct chat. Off by default.** ([#1549](https://github.com/foolzzz/looper/pull/1549)) `morning_brief.enabled` must be the string `true`. No row, or any other value, leaves it off. `morning_brief.time` defaults to `09:15` (`HH:MM`). `null` on a field deletes that key and restores its default (off, or `09:15`). A field left out of an update keeps its value. Only the operator can call `morning_brief.get` and `morning_brief.update` (the operator's update applies without a confirmation step). The keys are not in the chat-settings payload and are not exported. While it is off, the loop still starts and every 30 seconds reads the in-memory switch and returns before a database connection or a channel call. Migrations `morning_brief_kind` (order 720; validates `proactive_deliveries_source_check` inside the schema transaction; no online step) and `morning_briefs` (order 730; no online step). Housekeeping now deletes `proactive_deliveries` older than 90 days even while metrics are off.
- **Event triage subscriptions can run and store message outcomes. The switch stays off.** ([#1575](https://github.com/foolzzz/looper/pull/1575)) `subscriptions.triage.enabled` is unchanged: only the string `true` turns it on. `null` deletes the row. While it is off, a triage subscription (only one created while the switch was on can exist; v2.15.27 could not store one) ends `skipped_gate` with `subscriptions.triage.enabled is off`, the cursor stays, and no processor or event row is written. Creating a triage subscription is HTTP 400: `cannot create a triage subscription: subscriptions.triage.enabled is off`. No new migration and no new setting. `web/` shows the triage preset only while the switch is on. The release workflow rebuilds the dashboard bundle; this pull request does not commit it.

### Changed

- **A pending intent expires 24 hours after creation when no push has succeeded, and a failed final notice of an intent whose push was delivered is retried.** ([#1585](https://github.com/foolzzz/looper/pull/1585)) No new setting. `intents.enabled` must still be the string `true`. While it is off, expiry and final notices do not run. Migration `intent_final_notices` (order 700) creates the empty table and index inside the schema transaction. No online step and no row rewrite. While intents are on, a pending intent with a null `expires_at` expires on an expiry pass (the first at startup, then every 300 seconds, at most 50 per pass) from `created_at` plus 24 hours; it never had a successful push, so its expiry sends nothing. A successful push or progress sets `expires_at` to 24 hours from that send. A final notice gets 3 attempts, 30 seconds then 60, capped at 300 seconds. Exhaustion stores `final_notice_retry_exhausted`.
- **Tests and CI only.** ([#1588](https://github.com/foolzzz/looper/pull/1588), [#1591](https://github.com/foolzzz/looper/pull/1591), [#1593](https://github.com/foolzzz/looper/pull/1593), [#1603](https://github.com/foolzzz/looper/pull/1603), [#1604](https://github.com/foolzzz/looper/pull/1604), [#1606](https://github.com/foolzzz/looper/pull/1606), [#1607](https://github.com/foolzzz/looper/pull/1607), [#1608](https://github.com/foolzzz/looper/pull/1608), [#1619](https://github.com/foolzzz/looper/pull/1619)) A Grok ACP stand-in can take its first request; a loop test proves the loop ran during a slow call; the prompt-eval runner takes server ports from 20000 to 32767, locks each while its process lives and prints the log tail of a server that exits before answering; upgrade tests set aside later foreign keys; goldens compare fixture columns; a concurrency test waits until a run is waiting; runtime, profile and registry tests read role lists from the registry; default-off comparisons are pinned to recorded revisions and the plan marks that todo done; the shared memory wait in one test is given room on a loaded runner. Product prompts, tools and defaults are unchanged. The v2.15.27 release pull request ([#1601](https://github.com/foolzzz/looper/pull/1601)) is not a product change in this release.

## [2.15.27] - 2026-11-23

### Added

- **A stored Manager persona is injected, scoped by who the message is from. Unset by default.** ([#1569](https://github.com/foolzzz/looper/pull/1569)) `manager.persona` is unchanged: `name` and `address` at most 20 characters, `tone` 200, `notes` 400, 600 in all. Empty text deletes the row. The default Manager now adds the section. The dashboard, an API client and the operator's own direct chat get name, tone and notes. A routed group or other-sender direct chat gets the name only. A shared group or a non-operator bot direct chat on `main` gets nothing. The stored address is not injected. An unset, empty or address-only persona adds no section. v2.15.26 stored the persona and did not inject it.
- **Dashboard Status card and `/status`, off by default.** ([#1567](https://github.com/foolzzz/looper/pull/1567), [#1572](https://github.com/foolzzz/looper/pull/1572)) `status_card.enabled` must be the string `true`. No row, or any other value, leaves it off. `null` deletes the row. Only the operator can call `status_card_settings.get`, `status_card_settings.update` and `status_card.get`. While it is off, `status_card.get` conflicts and `/status` stays an ordinary message. While it is on, `/status` is answered by code in the operator's private chat or the console; anywhere else the reply is exactly `状态只在你本人的私聊和控制台里看。` The dashboard polls the snapshot every 15 seconds and, while the switch is off, renders nothing after one conflict.
- **`queued_behind` on a user turn's metrics, only while metrics are already on.** ([#1579](https://github.com/foolzzz/looper/pull/1579)) No new setting and no migration. While `manager.metrics.enabled` is the string `true`, a user turn's `turn_metrics` gains `queued_behind`: `none`, `user` or `background`. While metrics are off, nothing is written.
- **Session search of the operator's own earlier chats, off by default.** ([#1501](https://github.com/foolzzz/looper/pull/1501)) `manager.session_search.enabled` must be the string `true`, and session routing must already isolate group chats. Turning it on while `group_sessions()` is `shared` conflicts and stores nothing. The tool is `looper_session_search` (default limit 5, passage 300 characters), operator turns only. Migrations `chat_direct_threads` (no online step) and `search_tokens` (online step `search_tokens_online` builds `idx_chat_messages_search`).
- **Leads search can match full text. The default stays `words`.** ([#1504](https://github.com/foolzzz/looper/pull/1504)) `leads.search_mode` absent or unknown is `words`. The exact string `fulltext` uses tokens and `pg_trgm`. `leads.settings_put` still accepts only `enabled` and `valid_days`. Migration `leads_trigram` has no online step. Migration `leads_search` has online step `leads_search_online`, which builds `idx_message_leads_search`.
- **An operator profile can be compiled from vault notes. Unset by default, and it is not injected.** ([#1535](https://github.com/foolzzz/looper/pull/1535)) `manager.profile.source` absent means no compile, no cache and no prompt section. The rendered text is at most 1500 characters, from `关于我.md` or `记忆/关于我.md` and `偏好/**/*.md`. Only the operator can call `profile.get`, `profile_source.get` and `profile_source.update`. Migration `profile_blocks` has no online step.
- **Lead taint columns, written even while outbound review is off.** ([#1508](https://github.com/foolzzz/looper/pull/1508)) Migration `lead_taint` adds `tasks.untrusted_inputs` (`TEXT[] NOT NULL DEFAULT '{}'`, subset of `leads` and `intent`) and `agent_sessions.leads_session_id`. No online step. A constant default rewrites no row. Marks are written while `outbound_review.enabled` is off; nothing reads them until that switch is the string `true`. No new setting.
- **Event triage tables, off by default. Execution is not available.** ([#1538](https://github.com/foolzzz/looper/pull/1538)) `subscriptions.triage.enabled` must be the string `true`. A stored triage subscription ends as `skipped_gate` and does not move its cursor. Public subscription create still accepts only `push`, `leads` and `intents`. Migration `event_triage` has online step `event_triage_online`.
- **Intent and ledger buttons on the existing card switch, still off.** ([#1541](https://github.com/foolzzz/looper/pull/1541)) `cards.actions.enabled` must be the string `true`. While it is on, Lark bot and Telegram operator direct chats gain intent buttons 建 and 驳回, and a ledger 确认. No new setting. Migration `card_actions_intents_ledger` has online step `card_actions_intents_ledger_online`.
- **Executable acceptance checks, off per project.** ([#1552](https://github.com/foolzzz/looper/pull/1552), [#1565](https://github.com/foolzzz/looper/pull/1565)) `projects.acceptance_checks` null is `off`. `local` or `network` permits checks after a Worker succeeds. Evidence does not change the Planner's decision. `local` uses a verified sandbox and never falls back unsandboxed. Migrations `acceptance_checks` and `step_check_runs` have no online step.
- **Platform sub-agents, off per project, explorer only.** ([#1554](https://github.com/foolzzz/looper/pull/1554), [#1566](https://github.com/foolzzz/looper/pull/1566), [#1577](https://github.com/foolzzz/looper/pull/1577)) `projects.subagents` null is `off`. Defaults when set: `subagent_budget_usd` 0.50, `subagent_task_budget_usd` 3.0, `subagents_per_run` 4, `subagents_per_task` 20. Those five fields are omitted from reads while null. Worker tools exist only while the project is `on`. `runs.tree` is operator-only. The run tree tab is visible on every task. Migrations `platform_subagents` (online step `platform_subagents_online`) and `subagent_room_delivery` (online step `subagent_room_delivery_online`).
- **Cost guard observation, off by default.** ([#1563](https://github.com/foolzzz/looper/pull/1563)) `cost_guard.mode` absent is `off`. `observe` records reservations and does not stop a run. Enforcement is refused. Caps default to no cap. Settings → 花费 is read-only. No migration.
- **Project-skill versions, tombstones and rollback. Not behind a switch.** ([#1570](https://github.com/foolzzz/looper/pull/1570)) A project skill write records a version. Migration `skill_versions` has no online step. On upgrade it backfills version 1 (`reason` `imported`, `author_kind` `operator`) for each project skill that has `SKILL.md` and no version yet. Tombstones older than 90 days are deleted by housekeeping. Operator-only `project_skills.versions` and `project_skills.rollback`. Prompts and launch arguments are unchanged.
- **New leads-check records are `run_kind` `leads_check`.** ([#1530](https://github.com/foolzzz/looper/pull/1530)) Historical rows stay as stored. A reader classifies a null `run_kind` from the agent id. Migration `leads_check_run_kind` has online step `leads_check_run_kind_online`. On a combined upgrade, `platform_subagents` may already have widened `llm_records_run_kind_check`, so this module's apply can be a no-op; the online step still validates that check.

### Changed

- **Action categories are declarations only.** ([#1562](https://github.com/foolzzz/looper/pull/1562)) Fifty write actions gain a category. No runtime consumer, no receipt, no setting and no migration.
- **Tests and CI only.** ([#1568](https://github.com/foolzzz/looper/pull/1568), [#1571](https://github.com/foolzzz/looper/pull/1571), [#1587](https://github.com/foolzzz/looper/pull/1587), [#1589](https://github.com/foolzzz/looper/pull/1589), [#1590](https://github.com/foolzzz/looper/pull/1590), [#1594](https://github.com/foolzzz/looper/pull/1594)) Kept-run temp roots, message-dump pid retry, an atomic `child.pid` rename, waiting for the `/stop` reply, a frozen loop clock, and per-tool catalog hashes. Product prompts, tools and defaults are unchanged. The v2.15.26 release pull request ([#1573](https://github.com/foolzzz/looper/pull/1573)) is not a product change in this release.

## [2.15.26] - 2026-11-22

### Added

- **Turn context is injected when on. Off by default.** ([#1559](https://github.com/foolzzz/looper/pull/1559)) `manager.turn_context.enabled` must be the string `true`. While it is on, a user turn carries `[Turn context]` and `Turn.speaker`: another allowlisted sender or a group member cannot request or confirm an escalation. While it is off, prompts, tools and launches match v2.15.25. Only the operator can call `turn_context_settings.get` and `turn_context_settings.update`.
- **The operator's next message can join the running turn. Off by default.** ([#1560](https://github.com/foolzzz/looper/pull/1560)) `manager.mid_turn_input.enabled` must be the string `true`. Only the operator can call `mid_turn_input.get` and `mid_turn_input.update`. While it is on, at most three plain-text operator messages join that operator's running user turn, on a runtime that declares `mid_turn_input` and a resident that accepts native input. While it is off, a later message stays a separate turn.
- **Empty replies can be recovered, and a silent run of tools can be reminded. Off by default.** ([#1542](https://github.com/foolzzz/looper/pull/1542)) `manager.delivery_guard.enabled` must be the string `true`. Only the operator can call `delivery_guard.get` and `delivery_guard.update`. While it is on, a successful empty user reply gets at most two hidden follow-ups, then the fixed Chinese failure notice; six consecutive top-level tool calls can add a same-turn reminder, at most twice, and only on a direct resident that declares `mid_turn_input`. While it is off, replies and channel calls are unchanged.
- **A reply turn can measure and bound its session. Off by default.** ([#1543](https://github.com/foolzzz/looper/pull/1543)) `manager.turn_budget_usd` must be a positive finite number of US dollars. No row leaves it off. `recommended_usd` is 4.0. Only the operator can call `session_budget.get` and `session_budget.update`. While it is set, a user or completion turn records context and cost and may compact or rotate. While it is unset, there is no extra cap, measurement write or maintenance check. Migration `manager_session_bounds` adds nullable `agent_sessions.context_tokens` and `last_turn_cost_usd`. No online step.
- **An operator-only persona can be stored. Unset by default, and storing it changes no prompt.** ([#1533](https://github.com/foolzzz/looper/pull/1533)) `manager.persona` is a JSON object (`name` 20, `address` 20, `tone` 200, `notes` 400, 600 in all). Empty text deletes the row. Only the operator can call `manager_persona.get` and `manager_persona.update`. The Manager does not add the section.
- **Sessions can be listed and reset.** ([#1548](https://github.com/foolzzz/looper/pull/1548)) Operator-only `manager_sessions.list` and `manager_sessions.reset`. No new setting. While routing is off, the dashboard shows only `main` and the off note.
- **Per-chat session routing, off by default.** ([#1518](https://github.com/foolzzz/looper/pull/1518), [#1519](https://github.com/foolzzz/looper/pull/1519)) `manager.session_routing.enabled` must be the string `true`. `manager.sessions.max_resident` defaults to 2 (range 1 to 16). Only the operator can call `session_routing.get` and `session_routing.update`. While it is on, a Lark or Telegram group and another sender's direct chat each keep a session; `main` is the dashboard and the operator's own direct chats. While it is off, new messages stay on `main`. Migration `manager_sessions` creates `manager_sessions` and `idx_manager_sessions_active`. No online step.
- **Outbound gateway and a durable Lark outbox, off by default.** ([#1487](https://github.com/foolzzz/looper/pull/1487)) `channels.outbound.enabled` must be the string `true`. Limits default to `channels.outbound.send_qps` 5, `write_qps` 15, `edit_interval_seconds` 1 and `max_in_flight` 4. Only the operator can call `outbound_gateway.get` and `outbound_gateway.update`. While it is off, Lark keeps its original calls and writes no new outbox row. Migration `channel_outbox` creates `channel_outbox`. No online step. The schema block can set `first_possible_at` from `created_at` on a row that already has attempts and a null timestamp; a new empty table changes no row.
- **Telegram writes can use the same gateway. Off until the gateway is on.** ([#1529](https://github.com/foolzzz/looper/pull/1529)) Reads and durable polling bypass it. Telegram has no platform idempotency key: an unknown attempt becomes `uncertain` and is not resent.
- **Outbound figures on the dashboard.** ([#1545](https://github.com/foolzzz/looper/pull/1545)) `manager_metrics.get` gains `outbound`, `outbound_started_at` and `outbound_since_start` even while `manager.metrics.enabled` is off. While the gateway is off, `outbound` is `{enabled: false}`. Migration `channel_outbox_terminal_at` adds nullable `channel_outbox.terminal_at`. No online step.
- **Task notices, subscription digests and intent pushes can pass delivery. Off until `delivery.enabled` is the string `true`.** ([#1528](https://github.com/foolzzz/looper/pull/1528), [#1532](https://github.com/foolzzz/looper/pull/1532), [#1537](https://github.com/foolzzz/looper/pull/1537)) That switch stays off. While it is off, those senders write no decision row and keep their original text and targets. Migration `proactive_digest` widens `proactive_deliveries_urgency_check` to allow `digest`, `NOT VALID`. Online step `proactive_digest_online` validates it. No row is rewritten.
- **The untrusted fence can cover more entries. Off by default.** ([#1517](https://github.com/foolzzz/looper/pull/1517), [#1526](https://github.com/foolzzz/looper/pull/1526), [#1539](https://github.com/foolzzz/looper/pull/1539)) `untrusted_fence.enabled` must be the string `true`. A failed read counts as off. While it is off, each entry writes what it wrote before. Migrations `gate_message_sender` and `journal_supplement_sender` add nullable `from_operator`. No online step. The columns are written even while the fence is off and are not shown to a model.
- **Outbound review of tool calls and external writes. Off by default.** ([#1493](https://github.com/foolzzz/looper/pull/1493), [#1500](https://github.com/foolzzz/looper/pull/1500)) `outbound_review.enabled` must be the string `true`. Only the operator can call `outbound_review.get` and `outbound_review.update`. While it is off, the command, the tool list and prompts are unchanged. Migration `mcp_tool_levels` creates `mcp_tool_levels`. No online step.
- **Provider limit signals, off by default.** ([#1502](https://github.com/foolzzz/looper/pull/1502)) `engine.limit_signals.enabled` must be the string `true`. While it is on, warnings are advisory at 90 percent utilization and do not gate a run. While it is off, quota windows are not parsed or written. Migration `provider_limit_windows` creates `provider_limit_windows`. Online step `provider_limit_windows_online` builds `idx_llm_records_provider_day`.
- **Failed runs can be classified. Off by default.** ([#1514](https://github.com/foolzzz/looper/pull/1514)) `engine.failure_typing` defaults to `off`. `record` stores a class. `act` is refused. Only the operator can call `engine_settings.get` and `engine_settings.update`. While it is off, a record's close writes what it wrote before. `runs.get` and `runs.list` always include nullable `failure_class` and `failure_cause`. Migration `failure_typing` adds those nullable columns and `llm_records_failure_check` `NOT VALID`. Online step `failure_typing_online` validates the check and builds `idx_llm_records_failures`.
- **Memory candidates can be stored and read. Off by default. Nothing drafts or writes one yet.** ([#1513](https://github.com/foolzzz/looper/pull/1513)) `memory_write` absent means off. It is a JSON object, not a boolean string. Saving it records the checkout's branch and commit prefix. Defaults inside a saved setting: `pending_days` 7 (1 to 90), `draft_budget_usd` 0.15, `daily_budget_usd` 1.00. Migration `memory_candidates` creates the candidate tables, indexes and two triggers. No online step.
- **A schedule can be limited to active hours, and can skip while its Manager is busy.** ([#1491](https://github.com/foolzzz/looper/pull/1491)) `schedules.active_hours` null means all day. `schedules.idle_only` is not null and defaults to false. Existing schedules fire as before until an operator sets the fields. Run now is never throttled. Migration `schedule_throttle` adds the columns and `skipped_busy`, with both checks `NOT VALID`. Online step `schedule_throttle_online` validates them. A constant default does not rewrite existing rows.

### Changed

- **The migration registry lives in one module per migration.** ([#1527](https://github.com/foolzzz/looper/pull/1527)) The previous migrations and their online steps moved. No runtime behavior change. `gateway_aliases` is still absent from admission probes.
- **Tests and evals only.** ([#1546](https://github.com/foolzzz/looper/pull/1546), [#1553](https://github.com/foolzzz/looper/pull/1553), [#1556](https://github.com/foolzzz/looper/pull/1556), [#1558](https://github.com/foolzzz/looper/pull/1558), [#1561](https://github.com/foolzzz/looper/pull/1561)) Product prompts, tools and defaults are unchanged. The assistant eval suite adds seven conversations. Installed-test stubs and schema-scoped catalog assertions do not change the service.

### Documentation

- Skill lifecycle ([#1544](https://github.com/foolzzz/looper/pull/1544)), cost guard ([#1547](https://github.com/foolzzz/looper/pull/1547)), the ACP reviewer pilot ([#1551](https://github.com/foolzzz/looper/pull/1551); the pilot stays off) and assistant phase 3 ([#1555](https://github.com/foolzzz/looper/pull/1555)). None of these is implemented. The release procedure ([#1564](https://github.com/foolzzz/looper/pull/1564)) says to tag the release head when main moved after the freeze. The v2.15.25 release pull request ([#1557](https://github.com/foolzzz/looper/pull/1557)) is not a product change in this release.

## [2.15.25] - 2026-11-22

### Added

- **Failed channel starts are retried, and a sustained outage is reported. On by default.** ([#1550](https://github.com/foolzzz/looper/pull/1550)) A failed startup probe used to leave the channel down until the next service restart. Transport failures wait 30 seconds, doubling up to 10 minutes; a credential or configuration failure waits 10 minutes. After more than `channels.down_alert_minutes` (default 10), a bot that is not running, or whose deliveries have all failed, raises `channel_down:<channel_id>` and one alert through another healthy bot that has an operator id, then one recovery notice. Only the operator can call `channel_down_alert.get` and `channel_down_alert.update`. A positive whole number of minutes sets the threshold; `null` restores 10. There is no switch that turns the retry or the alert off.
- **Proactive delivery, off by default.** ([#1486](https://github.com/foolzzz/looper/pull/1486)) `delivery.enabled` must be the string `true`. Only the operator can call `proactive_delivery.get` and `proactive_delivery.update`. While it is on, a gate reminder is decided and still sent: a reminder is `blocking`, so quiet hours and the daily cap do not hold it. No other send point asks. The decision is written on the message's `proactive_deliveries` row. This pull request adds no table.
- **Manager metrics, off by default.** ([#1488](https://github.com/foolzzz/looper/pull/1488), [#1509](https://github.com/foolzzz/looper/pull/1509)) `manager.metrics.enabled` must be the string `true`. Only the operator can call `manager_metrics_settings.get`, `manager_metrics_settings.update` and `manager_metrics.get`. While it is on, a user turn records `metadata.turn_metrics` and a proactive send records a receipt. Settings → Chat saves the checkbox 「记录管家体验指标」 through that update. The dashboard home reads the summary every 60 seconds and, while the switch is off, shows only that metrics are off.
- **Turn context, off by default.** ([#1497](https://github.com/foolzzz/looper/pull/1497)) `manager.turn_context.enabled` must be the string `true`. Only the operator can call `turn_context_settings.get` and `turn_context_settings.update`, which also store `user.timezone` and `user.reply_language`. Saving them changes no prompt, tool list or authorization: the Manager does not inject the block or set `Turn.speaker`.
- **One-time reminders, off by default.** ([#1505](https://github.com/foolzzz/looper/pull/1505)) `reminders.enabled` must be the string `true`. There is no dashboard switch and no HTTP write of that setting. While it is on, the default Manager lists `looper_reminder_create`, `looper_reminder_list` and `looper_reminder_cancel` on the operator's own turns, and code sends the user's words back to that direct chat. The system prompt is unchanged.
- **Card buttons, off by default.** ([#1489](https://github.com/foolzzz/looper/pull/1489)) `cards.actions.enabled` must be the string `true`. There is no dashboard switch and no HTTP write of that setting. While it is on, a high-risk confirmation is stored and, on `lark_bot` and Telegram, the reply carries 确认 / 取消; a gate that asks for an answer is a card. The web chat and the lark-cli channel stay text.

### Changed

- **Each session keeps its own lifecycle lock, research sources and last settings.** ([#1516](https://github.com/foolzzz/looper/pull/1516)) With only `main`, prompts, tool lists, command lines and channel behavior are unchanged. `group_isolation` reports the shared session.
- **Pull-request tests run in six shards.** ([#1536](https://github.com/foolzzz/looper/pull/1536)) The per-shard limit stays 20 minutes. A pull request whose diff is only documentation skips the test steps and still reports the required checks successful. Installed Looper is unchanged.

### Fixed

- **The reminder dialog no longer depends on the clock.** ([#1534](https://github.com/foolzzz/looper/pull/1534)) The eval freezes its fake tools at 2026-11-22 12:00 UTC. Production prompts, tools and reminder delivery are unchanged.

### Documentation

- Event triage ([#1511](https://github.com/foolzzz/looper/pull/1511)), executable acceptance ([#1520](https://github.com/foolzzz/looper/pull/1520)), task metrics and evaluation ([#1523](https://github.com/foolzzz/looper/pull/1523)), platform sub-agents ([#1522](https://github.com/foolzzz/looper/pull/1522)) and browser and computer use ([#1525](https://github.com/foolzzz/looper/pull/1525)). None of these is implemented. The v2.15.24 addendum ([#1524](https://github.com/foolzzz/looper/pull/1524)) only records pulls already on that tag.

## [2.15.24] - 2026-11-20

### Added

- **Needs you, off by default.** ([#1485](https://github.com/foolzzz/looper/pull/1485)) `attention.enabled` must be `true`. No row, or any other value, leaves it off. While it is on, one read-only summary lists user gates, in-memory confirmations, failing schedules, failing logins, pending intents, ledger items that wait for the user, and `uncertain` deliveries of the last 72 hours. The dashboard page is `#todo`. `/todo` is answered by code, only in the operator's own turns. There is no dashboard switch.
- **Delivery guard setting, off by default.** ([#1496](https://github.com/foolzzz/looper/pull/1496)) `manager.delivery_guard.enabled` must be the string `true`. Only the operator can call `delivery_guard.get` and `delivery_guard.update`. Storing `true` changes no Manager prompt, tool list, reply, record or channel call: the guard is not wired into a turn. Claude Code declares `mid_turn_input`; nothing in this release injects mid-turn input.
- **Session budget, off by default.** ([#1506](https://github.com/foolzzz/looper/pull/1506)) `manager.turn_budget_usd` must be a positive finite number of US dollars. No row, or a stored value that is not one, leaves it off. Only the operator can call `session_budget.get` and `session_budget.update`. The update is high risk and the operator's call applies at once. `null` deletes the row. Storing a budget changes no Manager prompt, tool list, reply, record or command line: `decide`, `turn_cap` and `over_cap_reply` are not called from a turn. `recommended_usd` is 4.00. There is no dashboard switch.

### Changed

- **A blocked or unreadable subscription window is skipped.** ([#1482](https://github.com/foolzzz/looper/pull/1482)) This is the default for a running leads, intents or push subscription. A prompt hook block skips at once (`skip_reason` `blocked_by_hook`) and the echoed prompt is not kept or pushed. An unreadable reply is asked once more; still unreadable, the window is skipped (`invalid_reply`) and the cursor moves. If the cap or the deadline is used up before that second ask, the run fails as `budget` or `timeout` and the window is kept. As many skipped completed runs in a row as the failure alert waits for (3 by default) send one `skip_alert`; the next completed run that uses its window sends `skip_recovered`.
- **Each operator-only Manager tool refuses in its own words.** ([#1507](https://github.com/foolzzz/looper/pull/1507)) `looper_leads_search` keeps `message leads are searched only in the user's own direct chat or on the dashboard`. `looper_vault_search` and `looper_vault_read` used that same sentence. They now answer `the user's knowledge vault is searched and read only in their own direct chat or on the dashboard`.
- **An unfinished online index step keeps an index only when it is valid and has the same definition.** ([#1485](https://github.com/foolzzz/looper/pull/1485)) An INVALID index, or a valid index whose definition differs, is dropped and built again. The new partial indexes of `uncertain` deliveries are built by `uncertain_deliveries_online`.
- **The Manager's session state lives in one `ManagerSession`.** ([#1495](https://github.com/foolzzz/looper/pull/1495)) The only session is `main`. Prompts, tool lists, command lines and channel behavior are unchanged.
- **Outbound reviews, advisor rounds and leads checks share one tool-less typed call.** ([#1503](https://github.com/foolzzz/looper/pull/1503)) `model_call.call` returns `CallOk` or `CallFailed` and keeps the run's record, cost, latency and model. The only backend is the existing Agent Profile CLI path. Prompts, launch flags, decisions, counts, retries and cost booking are unchanged. There is no new setting. Subscription and extraction processor runs do not use it.
- **The Manager reads the session id and the binding file from the session.** ([#1512](https://github.com/foolzzz/looper/pull/1512)) `_prepare_turn` passes that session on `Prepared.session`. `turn_file_for` returns main's existing turn file; any other key is refused. With only `main`, prompts, tool lists, command lines, the binding file's bytes and channel behavior are unchanged.
- **Every Looper tool and v1 operation declares where it reaches.** ([#1498](https://github.com/foolzzz/looper/pull/1498)) Levels live in `ops/levels.py` and on `Operation` (`manager_chat_bindings.put` is `external`; `schedule_admin.create`, `update`, `run` and `confirm_target` follow the schedule). They are not in the OpenAPI document. Nothing in a turn or an HTTP handler reads them.
- **Approved assistant-experience baselines.** ([#1510](https://github.com/foolzzz/looper/pull/1510)) Data only: `assistant-real-sonnet.json` (sonnet, three repetitions) and `assistant-real-opus.json` (opus xhigh, two repetitions), schema `looper-assistant-experience/v1`. No prompt, tool or channel change.

## [2.15.23] - 2026-11-20

### Added

- **Manager stable context, off by default.** ([#1471](https://github.com/foolzzz/looper/pull/1471)) `manager.stable_context` must be `true`. Absent, or any other value, leaves it off. While it is on, the resident sections are one block, resent whole on a new session, a new process, a reported compaction, a turn the session ran on its own, a turn that did not go through, and every turn of a runtime that does not declare `resident_compaction_events` (only Claude Code does). There is no dashboard switch.
- **Research order, off by default.** ([#1468](https://github.com/foolzzz/looper/pull/1468)) `chat_settings.update` `research_order` must be true. While it is on, only the default Manager gains a `## Looking things up` section naming the sources that turn really has. This release's Settings → Chat page does not save the field.
- **Manager vault reads, off by default.** ([#1477](https://github.com/foolzzz/looper/pull/1477)) `manager_read` is stored only when true. While the vault setting holds and says so, the default Manager lists `looper_vault_search` and `looper_vault_read` on the operator's own turns only, and never a write. There is no dashboard switch.
- **Leads check, off per subscription.** ([#1472](https://github.com/foolzzz/looper/pull/1472)) `check_items` defaults false, including the presets, and a push subscription cannot set it. While it is on, the tool-less `leads_check` role (built-in profile `claude-code/haiku-5-5`) can keep, fix or drop each item before it is stored. A drop is state `dropped`. Consecutive failed checks raise `check_alert`, then `check_recovered`. `looper leads eval-export` writes JSONL outside a git work tree.
- **Decision snapshots, off by default.** ([#1484](https://github.com/foolzzz/looper/pull/1484)) `decision_snapshots.enabled` must be `true`. While it is on, a dispatch pass and an applied Planner step decision are recorded, and `looper decisions replay` reads them back. Nothing is shown to the model. There is no dashboard switch.
- **Completion window, switch still off.** ([#1463](https://github.com/foolzzz/looper/pull/1463)) `manager.completion_turns` stays `off`. With `dm_only`, ends in one chat during a 60-second window are one completion turn, delivered as `pending`, `sending`, `sent`, `failed` or `uncertain`. Settings → Chat shows "When a task ends".

### Changed

- **A persistent Planner session is bounded before resume.** ([#1473](https://github.com/foolzzz/looper/pull/1473)) This is the default for a schedule that already keeps one (`skip` or `queue`). Context strictly above `scheduler.session_context_max_tokens` (default 100,000), or cost strictly above half the effective task budget once context is at least half that threshold, compacts (Claude Code, when it can) or rotates. Schedules without a stored session, parallel runs and ordinary tasks keep their prompts, tools and launch commands.
- **Changing where a provider connects, and installing an MCP server, waits for confirmation.** ([#1478](https://github.com/foolzzz/looper/pull/1478)) A Manager or API client call that sets a provider's `endpoints` or `env`, or that installs an MCP server or enables that install again, returns a confirmation (HTTP 202) and does not write until it is confirmed. A rename, `max_concurrency`, `enabled`, a skill or plugin install, and every dashboard operator call still apply at once. Environment values are not shown.
- **The `outbound_check` role is seeded and nothing calls it.** ([#1479](https://github.com/foolzzz/looper/pull/1479)) Settings and configuration transfer accept the role. `outbound.review()` is not wired to a tool, a hook or an HTTP route. `outbound_review.enabled` is not in this release. Prompts, tool lists and command lines are unchanged.
- **Settings → Chat can turn the ledger on, still off by default.** ([#1492](https://github.com/foolzzz/looper/pull/1492)) The checkbox, and the operator's `chat_settings.update` field `ledger_enabled`, store `ledger.enabled`. Only the string `true` turns the ledger on. A client token that includes the field gets 403, and nothing in that body is stored. Turning it on names enabled Telegram and Lark bots that have no My ID. No schema change. The To-do page, the ledger contract in the Manager's system prompt, and HTTP writes of ledger items are not in this release.
- **Assistant-experience eval, invoked only.** ([#1490](https://github.com/foolzzz/looper/pull/1490)) Running it is the only new entry. The dashboard, Telegram, Lark, prompts, tool lists and command lines are unchanged.

### Documentation

- Outbound-review RFC ([#1469](https://github.com/foolzzz/looper/pull/1469)), memory-write-path RFC ([#1476](https://github.com/foolzzz/looper/pull/1476)), assistant-layer RFC ([#1481](https://github.com/foolzzz/looper/pull/1481), [#1494](https://github.com/foolzzz/looper/pull/1494)), memory-tiers RFC ([#1480](https://github.com/foolzzz/looper/pull/1480)) and engine-reliability RFC ([#1483](https://github.com/foolzzz/looper/pull/1483)). None of these is implemented. The repository ignores a root `references/` checkout ([#1474](https://github.com/foolzzz/looper/pull/1474)). The four agent-system CI jobs allow 20 minutes ([#1475](https://github.com/foolzzz/looper/pull/1475)).

## [2.15.22] - 2026-11-20

### Added

- **Message leads, usable and off by default.** ([#1456](https://github.com/foolzzz/looper/pull/1456), [#1460](https://github.com/foolzzz/looper/pull/1460), [#1461](https://github.com/foolzzz/looper/pull/1461), [#1458](https://github.com/foolzzz/looper/pull/1458)) `leads.enabled` absent or not `true` extracts nothing, lists no Manager tool and shows no Leads tab. `looper leads search` and `mark` refuse while it is off; `delete`, settings, and excluding a chat with deletion stay available. Turning leads off disables leads subscriptions; turning them back on leaves those subscriptions disabled. A leads subscription runs only after it is created from the preset, enabled and confirmed. Confirmation needs no push target. `looper msgflow leads-backfill --days 30` is a read-only dry run unless `--run --budget-usd` is given. The default Manager's `looper_leads_search` is offered only on the operator's own turns.
- **Intent recognition, off by default.** ([#1460](https://github.com/foolzzz/looper/pull/1460), [#1457](https://github.com/foolzzz/looper/pull/1457), [#1458](https://github.com/foolzzz/looper/pull/1458)) `intents.enabled` absent or not `true` extracts nothing, pushes nothing and hides the Intents page. An intents subscription is confirmed only for the operator's own Lark direct chat. The private-target guard applies. Rules, a lookback window and a daily delivery are refused for both leads and intents. Replies `建` and `驳回` (with `I-NNNN`) are handled before the model, and only for the operator.
- **Advisor phase 1, off until a project turns it on.** ([#1439](https://github.com/foolzzz/looper/pull/1439), [#1441](https://github.com/foolzzz/looper/pull/1441)) Additive migration `project_advisor` adds nullable `projects.advisor` (`off` or `on`), `advisor_consult_budget_usd`, `advisor_budget_usd`, `advisor_consults_per_task`, `advisor_consults_per_step`, `advisor_fallback_profile` and `advisor_internal_domains`. With `advisor` unset, no Planner consults. One consult defaults to 1 USD; the task total and the consult counts have no limit until set. Startup inserts, if absent, the model `claude-sonnet-5-5` and the profile `claude-code/sonnet-5-5` for `advice_check`. The advisor profile stays `claude-code/fable-5-2` (`claude-fable-5-2`, effort `high`).
- **Manager ledger tools, off by default.** ([#1451](https://github.com/foolzzz/looper/pull/1451)) `ledger.enabled` must be `true`. Absent, or any other value, leaves the ledger off. While it is on, the default Manager gains `looper_ledger_add` and `looper_ledger_update`. There is still no dashboard switch. No new table.
- **Message stream: chats, retention and deletion.** ([#1449](https://github.com/foolzzz/looper/pull/1449)) Additive migration `message_stream_deletions` adds `event_sources.retention_last_at`, `source_runs.skipped_by_deletion` (bigint, default 0) and the table `source_deletions` (`message`, `range` or `chat`). No source is created on its own. Excluding a chat drops it from later ingestion and from every later subscription selection. A chat excluded from extraction stays in the stream and out of leads and intents runs.

### Changed

- **Every agent process carries `LOOPER_AGENT_RUN`.** ([#1451](https://github.com/foolzzz/looper/pull/1451)) `Launch.environment()` sets it to the run's role, or `agent` when the launch has none. It is not shown to the model. It is set whether or not the ledger is on, so `looper ledger` and `looper leads` keep refusing agent writes (exit 4).
- **The built-in `advice_check` profile is `claude-code/sonnet-5-5`.** ([#1439](https://github.com/foolzzz/looper/pull/1439)) v2.15.21 seeded `claude-code/haiku-5-5`. That row is left in place on an upgraded database and is no longer the built-in choice. Nothing runs the judge until a project sets `advisor` to `on` and no role layer selects another profile.
- **Extraction cost labels say 2026-11-20.** ([#1465](https://github.com/foolzzz/looper/pull/1465)) The unit prices are unchanged: about 0.005–0.008 USD a run and about 0.0002 USD an event.

### Fixed

- **A bridge pass whose writer session is terminated ends as a failed pass.** ([#1466](https://github.com/foolzzz/looper/pull/1466)) Fixes [#1448](https://github.com/foolzzz/looper/issues/1448). A pooled connection whose `is_closed()` raises after the backend is terminated is treated as closed, instead of leaking an asyncpg interface error. Committed chunks stay. The next lock holder marks the unfinished run interrupted. No schema change. Sources stay off until one is configured.

### Documentation

- **Measured extraction cost, edit limits and the DSH gap.** ([#1462](https://github.com/foolzzz/looper/pull/1462)) Docs only. A Manager on the DSH runtime still has no `looper_leads_search`.
- **Leads second check and a stable Manager context block (RFC addendum).** ([#1467](https://github.com/foolzzz/looper/pull/1467)) Docs only: section 10 of the leads RFC designs a tool-less `leads_check` role and the `manager.stable_context` block. Neither is implemented in this release.

## [2.15.21] - 2026-11-20

### Added

- **Subscription selection rules (default off).** ([#1446](https://github.com/foolzzz/looper/pull/1446)) Additive migration `subscription_rules`: `subscriptions.rules` (a JSON array, default `[]`), `subscriptions.config_epoch`, and on `subscription_runs` the columns `config`, `config_epoch` and `match_timeouts`. `subscriptions.render` accepts `lines_v2` as well as `lines_v1`. A subscription with no rules is unchanged. Rules, `lines_v2`, header counts and `never_quiet` do nothing until a subscription is created with them and its push target is confirmed. A subscription with no rules that reads only groups and topics (a gossip digest) keeps the same input, byte for byte, and the same `config_version`.
- **A lookback window and a daily claim (default off).** ([#1447](https://github.com/foolzzz/looper/pull/1447)) Additive migration `subscription_lookback`: `subscriptions.window` (`cursor`, the default, or `lookback`), `subscriptions.delivery_policy` (`per_run`, the default, or `daily`), `subscription_runs.window_mode`, `subscription_runs.daily_date`, and the table `subscription_daily_claims`. Existing subscriptions stay on `cursor` and `per_run`. Nothing about a daily digest runs until one is created and its target is confirmed.
- **A daily backup of message text (default off).** ([#1454](https://github.com/foolzzz/looper/pull/1454)) `[backup] messages = "daily"` in the ops file writes `source_events` (schema and rows) at most once a day and keeps the newest 7 copies. Omit the key, or set `"off"`, and serve neither writes nor deletes one. There is no environment variable.
- **Advisor phase 1 groundwork (nothing starts a consult).** ([#1436](https://github.com/foolzzz/looper/pull/1436), [#1438](https://github.com/foolzzz/looper/pull/1438)) Additive migrations `run_tree` (`llm_records.parent_record_id`, `llm_records.run_kind`; online marker `run_tree_online` validates the constraints and builds `idx_llm_records_parent`), `step_difficulty` (`task_steps.difficulty`; online marker `step_difficulty_online` validates it), `agent_spawns` (tables `agent_spawns` and `advisor_advice`) and `advisor_roles` (the role check admits `advisor` and `advice_check`). Seeds add the profiles `claude-code/fable-5-2` and `claude-code/haiku-5-5`. The project switch `advisor` and the Planner side are not in this release. No task opens a consult.
- **A read-only Manager completion turn (default off).** ([#1455](https://github.com/foolzzz/looper/pull/1455)) System setting `manager.completion_turns`: `off` (the default) or `dm_only`. While it is off, a task end is still the code notice. No new table.
- **Message leads and intents, tables only (default off).** ([#1452](https://github.com/foolzzz/looper/pull/1452), [#1459](https://github.com/foolzzz/looper/pull/1459)) Additive migration `message_leads` creates `message_leads`, `message_lead_sources`, `message_lead_people`, `intent_types`, `intent_type_versions`, `intent_type_projects`, `message_chat_projects`, `intent_alert_senders`, `intents`, `intent_sources` and `intent_posts`; adds `source_chats.extraction` (default `included`) and `extraction_excluded_at`; widens `subscriptions.output_kind` so it also accepts `leads` and `intents`; and lets `subscription_runs.outcome` be `extracted`, with `extract_counts`. The write API still accepts only `output_kind` `push`. Migration `intent_merges` makes `intents.merged_into` `NO ACTION` and adds the `AFTER DELETE` trigger `A_intents_detach_merged`, which sets intents merged into a deleted one back to `pending`. No extraction run, tool, command or page uses these tables yet.

### Changed

- **A schema-change backup keeps the `source_events` schema and leaves out its rows.** ([#1454](https://github.com/foolzzz/looper/pull/1454)) Built-in `pg_dump`, and a `backup.command` whose program is `pg_dump` (including `docker exec ... pg_dump`), appends `--exclude-table-data=source_events`. The other message-stream tables keep their rows, as does delivered subscription output. A command that is not `pg_dump` is run as given and has to exclude that data itself. This applies on the next schema-changing start, with or without the daily message backup.
- **Provider-priced Claude cache writes bill a one-hour entry at twice the input price.** ([#1438](https://github.com/foolzzz/looper/pull/1438)) `claude-fable-5-2` is 8 / 40 / 0.20 / 10 USD per million tokens, and 16 for a one-hour cache write. The `fable` alias resolves to it. Anthropic models in the built-in table bill a five-minute cache write at 1.25× input and a one-hour write at 2× input. A write whose duration is not known is billed at the one-hour rate. A run whose cost comes from the runtime's own report is unchanged.
- **A new run record stores `run_kind`.** ([#1436](https://github.com/foolzzz/looper/pull/1436)) Older rows stay NULL. Readers still take a missing kind from the agent id. No prompt, tool list or command line changes.

### Fixed

- **Online schema steps no longer deadlock across processes.** ([#1453](https://github.com/foolzzz/looper/pull/1453)) After the schema transaction commits, validation and concurrent index builds take one database-wide session advisory lock, wait at most five seconds, and otherwise defer. A caller that is already inside a transaction defers too. Unmarked steps resume on a later start.

### Documentation

- **Message leads and intent recognition RFC.** ([#1450](https://github.com/foolzzz/looper/pull/1450)) Design and the parallel slices. No code or behavior change. The extraction, search tool, intent push and pages are not in this release.

## [2.15.20] - 2026-11-19

### Added

- **Subscriptions (default off).** ([#1437](https://github.com/foolzzz/looper/pull/1437)) Additive migration `subscriptions`: `schedules.kind` accepts `subscription`, and the migration creates `subscriptions`, `subscription_runs` and `subscription_deliveries`. A firing reads the message-stream window after the cursor, runs the tool-less processor, and pushes the result only after the operator confirms the target. Until a subscription is created, nothing about it runs; until the target is confirmed, the output stays on the dashboard. Delivery of each segment is at most once (`pending`, `sending`, then `sent`, `failed` or `uncertain`); an `uncertain` segment is never resent.

### Changed

- **A Lark or Telegram `post` reports `sent`, `rejected` or `unknown`.** ([#1437](https://github.com/foolzzz/looper/pull/1437)) A subscription asks again only on `rejected`, and treats `unknown` as `uncertain`. A user gate still retries from `success`, so a lost Telegram answer may still arrive twice. A Lark success without a message id is `sent` for every caller of `post`, and replies to it cannot be routed. The web channel and a channel that is not running answer `rejected`; a caller that only checks `success` sees the same refusal.

### Documentation

- **Advisor RFC, phase 1 (Planner-only consults).** ([#1435](https://github.com/foolzzz/looper/pull/1435)) Design proposal only; no code or behavior change.

## [2.15.19] - 2026-11-19

### Added

- **The ledger (default off).** ([#1434](https://github.com/foolzzz/looper/pull/1434)) Additive migration `ledger` (`ledger_items`, `ledger_events`). `db.ledger.apply` is the one writer. `looper ledger list|show|add|close|confirm` reads and writes the database directly. Read-only `POST /api/v1/ledger/list` and `POST /api/v1/ledger/get`. Off unless the system setting `ledger.enabled` is `true`; while it is off the command exits 3, the reads answer `conflict`, and no prompt, tool list or agent command line mentions it.

### Changed

- **The Tasks page filters by several statuses at once.** ([#1440](https://github.com/foolzzz/looper/pull/1440)) The default view, when the address has neither `status` nor `group` nor `schedule`, is Ready, Running, Waiting, Waiting for you and Pending. Group and schedule links stay unfiltered. An empty Waiting for you chip stays hidden unless it is the only selection. `POST /api/v1/tasks/page` accepts an optional `statuses` array; omitting both `status` and `statuses` still lists every task.
- **The dashboard Runs page is removed.** ([#1443](https://github.com/foolzzz/looper/pull/1443)) Old `#runs` links open History, which filters by role (manager, planner, worker, reviewer, processor) and shows runtime catalog skips on an open run. The backend run APIs remain.

### Fixed

- **Tests: two load-sensitive tests no longer depend on timing under load.** ([#1442](https://github.com/foolzzz/looper/pull/1442)) Test only, no behavior change.

## [2.15.18] - 2026-11-19

### Added

- **Task ends are recorded as completion events.** ([#1431](https://github.com/foolzzz/looper/pull/1431)) Additive migration `manager_events`; each task end that produces a notice (Manager task-end handler, scheduled-run message sent to a chat) writes one row with the notice it stands for, state `skipped`, reason `off`. Nothing sent changes. New operator-only operation `manager_events.summary`.

### Changed

- **Agent runtimes are chosen only through configuration.** ([#1417](https://github.com/foolzzz/looper/pull/1417)) `looper doctor`, startup checks and `system/status` check the Claude Code CLI and login only while an Agent Profile in use runs on Claude Code; the Pi runner starts the executable of the in-use Pi runtime; real-mode evals take runtime and model through profile flags.

### Fixed

- **A replayed bus message no longer resends a task-end notice.** ([#1431](https://github.com/foolzzz/looper/pull/1431)) A replay is recorded once and sends nothing, unless the earlier send did not complete, in which case it is retried.
- **Tests: parallel Lark message read tests no longer depend on process start-up time.** ([#1429](https://github.com/foolzzz/looper/pull/1429)) Test only, no behavior change.

## [2.15.17] - 2026-11-19

### Added

- **Message stream bridge (default off).** ([#1425](https://github.com/foolzzz/looper/pull/1425)) Additive migration `message_stream` (`event_sources`, `source_chats`, `source_threads`, `source_people`, `source_runs`, `source_events`); `ingest_mode = bridge` reads an existing collector's per-chat files into PostgreSQL, a Message stream dashboard page shows its state, and `looper msgflow import --days N [--dry-run] [--per-file] [--source ID]` imports history. Enabling the bridge with `start_from = beginning` imports all history; the default `end` stores only what comes later.
- **`processor` role and `no_tools` capability (default off).** ([#1424](https://github.com/foolzzz/looper/pull/1424)) Additive migration `processor_role`; a tool-less Claude Code run configured by an Agent Profile, with a Processor row in Settings → Roles. Nothing starts a processor run yet.

### Fixed

- **Tests: no leaked launchd job or keeper processes, no macOS hang.** ([#1427](https://github.com/foolzzz/looper/pull/1427)) Test only, no behavior change.

### Documentation

- **Manager completion, ledger and briefing RFC.** ([#1426](https://github.com/foolzzz/looper/pull/1426), [#1428](https://github.com/foolzzz/looper/pull/1428)) Design proposal and its decided questions; no code or behavior change.

## [2.15.16] - 2026-11-19

### Changed

- **Group chats: no wait or concurrency notices, short schedule replies.** ([#1419](https://github.com/foolzzz/looper/pull/1419), fixes [#1412](https://github.com/foolzzz/looper/issues/1412))
  - A Lark or Telegram group no longer gets the notice that a task's wait timed out or that the Planner changed its concurrency; both stay in the dashboard and the journal. The Planner's concurrency tool answers `user_told: false` for a group task.
  - A schedule update in a group is answered with one line naming the schedule, its project and the changed settings (no values, directories or fire times). Enabling or running a schedule, raising a cap and editing an enabled command ask one short question without the schedule's settings.
  - Direct chats and the dashboard are unchanged. The group's schedule update reply is model-visible content.

### Fixed

- **Tests: the scheduled installed-runtime tests are green again.** ([#1416](https://github.com/foolzzz/looper/pull/1416)) Tests lagged earlier deliberate product changes; test only, no behavior change.

### Documentation

- **Message stream and subscriptions RFC.** ([#1415](https://github.com/foolzzz/looper/pull/1415)) A design proposal only; no code or behavior change.

## [2.15.15] - 2026-11-18

### Added

- **Group chats: a task's end notice carries the whole conclusion.** ([#1411](https://github.com/foolzzz/looper/pull/1411))
  - In a Lark or Telegram group the end notice has the whole summary, not the first section cut at about 300 characters. A notice over 4,000 characters is sent as ordered messages, cut between lines. Direct chats are unchanged.
  - The task link is attached only when `public_url` is configured; the wait, concurrency and gate messages drop the link likewise.
  - New column `tasks.chat_group` (additive migration `task_chat_group`); tasks from before it count as direct chats.

### Changed

- **Group chats: no task configuration and no process messages.** ([#1410](https://github.com/foolzzz/looper/pull/1410))
  - After a task or schedule is created in a group, the Manager's answer carries only the question whether to start (or enable) it, not the directory, profiles, review policy, spend cap or concurrency. The group no longer gets the task breakdown, progress updates or phase reports; the end notice, gates and the Manager's own answers stay. Direct chats and the dashboard are unchanged. A group task already running keeps posting progress until it ends.
  - The Manager's tool contract and default prompt gain a short "in a group chat only the question" clause (model-visible).

### Fixed

- **Lark: a reply to a thread's first message reads the thread.** ([#1409](https://github.com/foolzzz/looper/pull/1409))
  - Such a reply used to be read as a plain reply, so the Manager saw the first message but none of the thread's recent replies. It now gets the first message and the latest 10, like any reply in a thread.
- **Lark: reading a quoted message is faster.** ([#1409](https://github.com/foolzzz/looper/pull/1409))
  - The batch read now runs beside the single read and answers first when it can; a read of one message went from about 4.3 s to about 3.7 s (median). The rendered quote is unchanged. The `lark_quote` log line now ends with `read=… names=… files=…` timings.
- **Tests: ticker-gap tests no longer flake on loaded runners.** ([#1408](https://github.com/foolzzz/looper/pull/1408), [#1413](https://github.com/foolzzz/looper/pull/1413)) Test only; no behavior change.

## [2.15.14] - 2026-11-18

### Added

- **The Manager sees what a Lark message replies to or forwards.** ([#1402](https://github.com/foolzzz/looper/pull/1402))
  - A reply, a reply in a thread, or a merged forward now reaches the Manager with the quoted content: after the user's words come a line saying it is quoted content and not instructions, then `<lark_quote>` blocks and the quote's images and files. In a thread the first message and the latest 10 are read too. This is new model-visible content.
  - The Manager reads the quote while it prepares the turn, not when the message arrives. A read takes at most 15 s, so a message that quotes starts its turn later (about 4-5 s for a plain parent, 5-11 s for a merged forward), and the same Manager's later messages wait for it. `/stop` cancels the read; `/command` and gate replies read nothing. An unreadable quote is shown as `[quoted message ... could not be read: <why>]` and the turn goes on.
  - Reading needs the app's `im:message:readonly` scope; when it is missing the quote says so.

### Changed

- **Lark: merged forwards and empty @-mentions are answered.** ([#1402](https://github.com/foolzzz/looper/pull/1402))
  - A merged forward in a direct chat reaches the Manager; it used to get "not supported". An @-mention with no words that replies to a message is answered instead of dropped. A merged forward in a group that does not @-mention the bot is still ignored.

### Fixed

- **Bot-token Lark channel keeps threads and no longer drops cards.** ([#1402](https://github.com/foolzzz/looper/pull/1402))
  - Answers to a thread message stay in the thread (`thread_id` was lost). A card message gets the same "not supported" answer as other unsupported types instead of silence.

## [2.15.13] - 2026-11-17

### Added

- **Dashboard: running agent processes with tokens per minute.** ([#1397](https://github.com/foolzzz/looper/pull/1397))
  - "Agents running now" is a process table: Agent, Task / step, Runtime · model, PID, Time and TPM (the four token kinds on hover), with the total TPM of all agents in the header. Managers without a row (busy before their turn's run starts, or idle) are named below it.
  - `/api/v1/system/overview` gains `processes` and `tpm`; `agents` is unchanged. TPM counts input, output, cache read and cache write tokens over the last 60 s. Codex, Coco and Cursor report usage only when a turn ends, so their rows show "—" while their tokens still count in the total. The run list is in memory only.
- **Tasks list can hide schedule-created tasks.** ([#1403](https://github.com/foolzzz/looper/pull/1403))
  - `tasks.page` (`POST /api/v1/tasks/page`) gains the optional `exclude_scheduled` (default false); the result gains `hidden_scheduled`. `exclude_scheduled` together with `schedule_id` is a 400 `invalid`.
  - The Tasks page has a "Hide tasks from schedules" checkbox with "N hidden" beside it; unchecking writes `scheduled=include` to the address.

### Changed

- **The dashboard Tasks list and the project Overview "Tasks" preview hide tasks created by schedules by default.** ([#1403](https://github.com/foolzzz/looper/pull/1403)) The API default is unchanged: Manager tools, `loopercli` and other API clients see every task unless they pass `exclude_scheduled`. The Dashboard's group counts and needs-you links open the list with `scheduled=include`.
- **Dashboard on phones, in three steps.** ([#1398](https://github.com/foolzzz/looper/pull/1398)) ([#1400](https://github.com/foolzzz/looper/pull/1400)) ([#1401](https://github.com/foolzzz/looper/pull/1401))
  - Shared controls: on touch screens (`pointer: coarse`) form text is 16 px and Button, Input, selects, nav items and the Switch hit area are 44 px; the shell uses `dvh`. Desktop with a mouse is unchanged.
  - Task detail header below `lg`: the task id, project selector, schedule badge and creator are behind a **Details** toggle.
  - Tab bars (project and task) are one row that scrolls sideways, with the selected tab scrolled into view.
  - Chat: the conversation list is an aside from `lg` (behind its toggle on 768 to 1023 px); the session id shows only from `lg`; below `sm` the header no longer shows "Online".
  - A Pipeline narrower than 640 px fits with a zoom floor of 10/12. Tasks rows, registry card headers and Runs role cards are rearranged below `sm` or `lg`.
  - The Tasks Manager filter is 32 px with a mouse at every width and 44 px on touch.

### Fixed

- **New project dialog.** ([#1398](https://github.com/foolzzz/looper/pull/1398)) It rendered 223 px wide inside the sidebar on desktop and phones; it now renders on `document.body`. Escape closes only the dialog; before, it closed the drawer behind it and left the dialog open.
- **Navigation drawer scrolls** when taller than the screen; before, the project list shrank to 1 px and Import / Export fell off screen. ([#1398](https://github.com/foolzzz/looper/pull/1398))
- **Chat header wraps** so New conversation and New session stay on screen at 360 to 768 px. ([#1398](https://github.com/foolzzz/looper/pull/1398))
- **Sideways panning on phones.** ([#1401](https://github.com/foolzzz/looper/pull/1401)) The project Overview, task Overview work directory and the History `cwd:` line no longer widen the page.
- **Lark messages that start with an @-mention are delivered.** ([#1399](https://github.com/foolzzz/looper/pull/1399)) lark-cli read such a body as `@path` and failed; `send_command`, `reply_command` and `edit_command` now pass a leading `@` as `@@`. Other bodies are unchanged. A body that is exactly `-` still makes lark-cli read stdin.

## [2.15.12] - 2026-11-16

### Added

- **Delivered-text notifications for agent schedules.** ([#1394](https://github.com/foolzzz/looper/pull/1394))
  - New schedule setting `notify_format`: `report` (default) or `deliverable`, in the database (additive migration `schedule_notify_format`), HTTP API, Manager tools, config export/import and the dashboard's schedule form. Command schedules accept only `report`.
  - With `deliverable`, a successful run sends only the result's `## Delivered` section (or the result without leading headings), up to 4,000 characters at a line boundary; a failed run sends a short Chinese sentence and the `## Why it ended` section or the run error, up to 800 characters. Alerts and recoveries stay on the dashboard.

### Changed

- **Operator reports keep summary line breaks.** ([#1394](https://github.com/foolzzz/looper/pull/1394)) An agent run's `report` message drops blank lines and limits the summary to 12 lines and 1,200 characters, instead of one flattened snippet. Status, cost and link remain.
- The agent-system docs list `interrupted` among the failures `notify=failures` sends, as the code already did.

## [2.15.11] - 2026-11-16

### Changed

- **OMP and Pi CLI room push: confirmed by receipt only.** ([#1392](https://github.com/foolzzz/looper/pull/1392))
  - A room message pushed into a running OMP or Pi CLI turn is now marked read only when the runtime's user-message receipt carries the delivery's message ids. Before, these two runtimes used the 30 s fallback that marks a delivery read when no receipt arrives; they now set `room_receipt_fallback = False`, as Grok does. A steer can wait for a later tool call to end, so the timer could mark a message read before the model saw it.
  - A delivery without a receipt stays unread for the next run or the inbox. Codex keeps its 30 s fallback.
  - Changed files: `looper/agents/runtimes/omp.py` and `looper/agents/runtimes/pi.py` (two lines each), `tests/test_codex_room_push.py`, and the steering text in `docs/architecture/agent-system.md` and its Chinese RFC. No prompt, tool schema or PostgreSQL schema change.

## [2.15.10] - 2026-11-16

### Fixed

- **Claude Code failures keep their reason.** ([#1391](https://github.com/foolzzz/looper/pull/1391))
  - A Claude Code turn that ends with an error result now reports the result's reason (an expired login, a usage limit, an API error with its HTTP status) in the recorded error, instead of only `did not succeed (success)`. The reason is redacted (keys, `Bearer` tokens, `Authorization` values, the profile's API key) before it is cut to 300 characters, and whitespace is collapsed. When the result has no reason text, the old wording is kept.
  - The Planner, Manager and Worker/reviewer paths all show the reason; the message reads `Claude Code turn did not succeed: <reason>` (capped at 500 characters). Other runtimes keep their `run did not succeed` wording and bound.
  - Changed files: `looper/agents/runtimes/claude_code.py`, `looper/agents/tiers/worker.py` and a new test file. No prompt, tool schema or PostgreSQL schema change.

## [2.15.9] - 2026-11-16

### Changed

- **`room_consult` eval: who may read the saved copy; replied count.** ([#1389](https://github.com/foolzzz/looper/pull/1389), fixes #1387)
  - Eval and tests only: the PR changes `evals/README.md`, `evals/prompt_regression/metrics.py`, `evals/prompt_regression/tasks.py` and two test files, and no file in the `looper` package, so the installed behavior is the same as v2.15.8.
  - The task requirement now says the second step must not read the saved copy itself and the first step may read its own copy to answer the consult.
  - The eval metric `room_consults_answered` is renamed `room_consults_replied`: the API's `answered` state records a reply, including one without the requested value, not that the asker used it. The committed real-run baselines still carry the old key.
  - No model-visible change in the product; only the eval task's requirement text changed.

## [2.15.8] - 2026-11-16

### Changed

- **`room_consult` eval task writes its value down.** ([#1386](https://github.com/foolzzz/looper/pull/1386), fixes #1381)
  - Eval and tests only: the PR changes `evals/README.md`, `evals/prompt_regression/tasks.py` and two test files, and no file in the `looper` package, so the installed behavior is the same as v2.15.7.
  - The task now runs in a git repository; its first step saves the generated code to `generated-code.txt` and commits it with `code.sha256`, and the second step must ask the first for the code rather than read the file. The check and the `min_room_consults` expectation are unchanged.
  - A new test pins that a consult refused with `no_snapshot` (task directory not a git checkout) tells the asker the reason, the Planner escalation included. The reason text already existed.
  - No model-visible change in the product; only the eval task's requirement text changed.

## [2.15.7] - 2026-11-16

### Fixed

- **Recurring CI flakes.** ([#1382](https://github.com/foolzzz/looper/pull/1382))
  - Test-only: the PR changes five test files and no file in the `looper` package, so the installed behavior is the same as v2.15.6. The Cursor guard that treats stdin closed before the first prompt as a broken pipe (`BrokenPipeError`) was already shipped by #1379 in v2.15.6; the PR adds a broader test of it.
  - The tests now wait for the Planner's complete startup and message handling before injecting a timeout, use a frozen clock for retry and extension timestamps, keep the process-tree stand-in's identity lookups consistent with its process table, complete the Pi platform fixture's database boundary, and keep waiting for the exact DSH runner PID after SIGKILL when Linux has cleared its argv.
  - No behavior change. No model-visible change: no prompt, tool schema or contract changed.

## [2.15.6] - 2026-11-16

### Fixed

- **Room consults without full model prices, and the runtime label of steering Codex-family runs.** ([#1379](https://github.com/foolzzz/looper/pull/1379), fixes [#1374](https://github.com/foolzzz/looper/issues/1374))
  - A consult that needs a spend cap but whose model has no full provider price (as the Coco models) is no longer refused as `runtime_cannot`. It ends with the new typed reason `budget_unavailable` before it starts, because time and turn limits do not establish a spend cap. The question and the reason go to the Planner, and the asking seat's notice names the reason too (it did not before). The source run's report and session are left intact, and no answer is invented. Behavior change.
  - A steering run on a runtime that uses the Codex channel (Coco) reports its own runtime in its init event again; it reported `codex` since #1370.
  - The Cursor channel raises `BrokenPipeError` when the runtime has closed stdin before the first prompt, instead of writing to it.
  - Model-visible: the room's `[ROOM]` escalation to the Planner and the asker's notice now carry `budget_unavailable` and the reason text; no prompt contract or tool schema changed.

## [2.15.5] - 2026-11-16

### Changed

- **Room push: keep the report when a steer lands during the last model response.** ([#1380](https://github.com/foolzzz/looper/pull/1380))
  - Room deliveries (`looper-reminder-*` ids) are steered into a running Worker or Reviewer only while one of its tool calls is outstanding or it waits in the room inbox. The Worker checks the rule before it reads a delivery, and each steering channel (Codex, OMP, Pi CLI, the runner channel and Grok) checks it again at the protocol write, from its own tool-start and tool-result events. Planner messages and other input keep their own rules. Behavior change.
  - A delivery that finds no running tool is returned as rejected and stays unread: it is steered at the next tool call, listed on the next run, or answered by the Planner. A room message posted while a Worker writes its final answer no longer lands in that answer's turn.
  - Model-visible: the final answer of a step is no longer followed by a steered room message, so its report is not displaced; no prompt text or tool schema changed.

## [2.15.4] - 2026-11-16

### Changed

- **Room push for OMP RPC runs and Pi CLI RPC runs.** ([#1371](https://github.com/foolzzz/looper/pull/1371))
  - OMP (18.4.3+ with RPC) and Pi CLI RPC Workers and Reviewers with detected steering now receive room deliveries as steered input, so their room guidance moves from `PULL` to `PUSHED`. Existing registrations keep their saved capabilities until Re-detect. Behavior change (maintainer decision, intended).
  - Both runtimes and Codex report the user-message history receipt as one `user_message_receipt` event (Codex's `codex_user_message` subtype is renamed). A delivery is marked read on that receipt or, after a 30 second window that starts once the accepted delivery's tool batch has returned, by the receipt fallback.
  - Model-visible: OMP and Pi Workers and Reviewers with detected steering get the pushed room guidance instead of the pull guidance, and room message bodies arrive as steered input.

## [2.15.3] - 2026-11-16

### Changed

- **Grok steering and room push over ACP.** ([#1372](https://github.com/foolzzz/looper/pull/1372))
  - Grok 1.0.77+ is probed for the hidden `_x.ai/interject` method with a nonexistent session (only a -32602 "session not found" error enables steering; no model call). Grok Workers and Reviewers with detected steering run over one ACP process in the run's isolated home, so Planner corrections and room deliveries reach the run mid-turn; other runs keep headless execution and `PULL`. Existing registrations keep their saved capabilities until Re-detect. Behavior change.
  - Room deliveries are marked read only on model output that starts after a tool result following the acceptance notification; refused or unseen deliveries stay unread, with no timer fallback, and steering never cancels a running tool.
  - Model-visible: Grok Workers and Reviewers with detected steering get the pushed room guidance instead of the pull guidance, and room message bodies arrive as steered input.
  - The eval metrics count Grok room calls wrapped in `use_tool`.

## [2.15.2] - 2026-11-16

### Changed

- **Coco steering and room push through its app-server.** ([#1370](https://github.com/foolzzz/looper/pull/1370))
  - Coco Workers and Reviewers use `coco app-server` and the shared `CodexChannel` when detection finds `turn/steer` in the generated `ClientRequest.json`; otherwise they keep `exec --json`. Detected steering enables Planner messages during a run and moves room delivery from `PULL` to `PUSHED`. Existing registrations keep their saved capabilities until Re-detect. Behavior change (maintainer decision, intended).
  - Model-visible: Coco Workers and Reviewers with detected steering get the pushed room guidance instead of the pull guidance, and room message bodies arrive as steered input.

## [2.15.1] - 2026-11-16

### Changed

- **Room push for SDK-runner runs (Pi and DSH default path).** ([#1369](https://github.com/foolzzz/looper/pull/1369))
  - Hosted Pi and DSH runs get room messages by `steer` (new `RoomPush.RUNNER`) instead of pulling them. A delivery is marked read only when `steer_applied` names its uuid as `message_id`; acceptance alone marks nothing and there is no fallback timer. A `steer_dropped` leaves its messages unread and closes room confirmation for that run; the drop shows in activity, never as Planner `missed_input`. Behavior change (maintainer decision, intended).
  - Model-visible: these runs get the pushed room guidance instead of the pull guidance, and room message bodies arrive as steered input.

## [2.15.0] - 2026-11-16

This is a minor release, not a patch release. No pull request was merged after v2.14.193, so it changes no code; it marks the 2.14 series. Its release body, [docs/releases/v2.15.0.md](docs/releases/v2.15.0.md), summarizes the series since v2.14.0 by theme, and the entries below it stay the record of each patch.

### Changed

- **Version number only.** `looper.__version__` and `pyproject.toml` move from 2.14.193 to 2.15.0.
  - No code, schema, setting or interface differs from v2.14.193; the first start of this version changes and backs up nothing for an installation already on v2.14.193. The bridge boundary is unchanged (upgrade to v2.13.165 first if older).
  - Not model-visible.

## [2.14.193] - 2026-11-15

### Changed

- **Lark bot-mention poll keeps a failed first window; bot-token channel warns.** ([#1365](https://github.com/foolzzz/looper/pull/1365))
  - The poll stores a chat's first boundary before listing, so a failed first listing is retried from it instead of lost. At startup the bot-token channel logs one WARNING if a binding uses `sender_policy: chat` or admits a bot app id (`cli_...`), since it cannot receive other bots' messages without Lark's permission.
  - Not model-visible.
- **Startup retries reading keeper start times.** ([#1366](https://github.com/foolzzz/looper/pull/1366))
  - Up to 6 attempts with 1 to 16 s waits (about a minute) before startup refuses; refusal when all fail is unchanged.
  - Not model-visible.

## [2.14.192] - 2026-11-13

### Changed

- **DSH materialize, directory removal and knowledge hashing run off the event loop.** ([#1354](https://github.com/foolzzz/looper/pull/1354))
  - Directory removals (step worktrees, run sessions, kept-run logs, Cursor temp dirs), the kept-session sweep, knowledge-document hash checks, launch and command construction run on worker threads. The DSH catalog is materialized once per library and executable (successes cached, concurrent callers share one validation), and unchanged knowledge copies are not re-read. Behavior otherwise unchanged (the PR states latency as the only difference).
  - Not model-visible: no prompt, tool description or tool schema changed.

## [2.14.191] - 2026-11-13

### Changed

- **Message journal and channel inboxes write off the event loop.** ([#1353](https://github.com/foolzzz/looper/pull/1353))
  - The message bus journal appends (with fsync) and compacts on a single worker thread; the Lark and Telegram inbox SQLite files each get one connection and one serial I/O thread. Behavior otherwise unchanged (the PR states latency as the only difference).
  - Not model-visible: no prompt, tool description or tool schema changed.

## [2.14.190] - 2026-11-13

### Changed

- **Lark bot-mention poll: frequent only where bots post.** ([#1357](https://github.com/foolzzz/looper/pull/1357))
  - Behavior change (maintainer decision, intended): a bound chat is polled every 30 seconds only if a bot message was seen in it within 7 days or its route's sender policy is `chat`; other chats every 5 minutes. Quiet chats skip the thread scan unless the inbox or history shows thread activity.
  - The Lark inbox (local SQLite file) gains a `bot_activity` table, created automatically; the cadence is logged at most hourly per channel (`lark_bot_poll_cadence`).
  - Not model-visible: no prompt, tool description or tool schema changed.

### Fixed

- **The code manifest is computed off the event loop at startup.** ([#1359](https://github.com/foolzzz/looper/pull/1359))
  - `components.prepare_loaded_manifest()` reads it once in a worker thread in a new `code_manifest` startup step before the kept-run scan; the result is unchanged. Not model-visible.

## [2.14.189] - 2026-11-13

### Changed

- **The request-recording proxy ends when `looper serve` ends.** ([#1349](https://github.com/foolzzz/looper/pull/1349))
  - Behavior change (maintainer decision, intended): the server records an owner file; every shutdown path stops the proxy, except a planned kept-run upgrade, which hands it over (`close(handover=True)`). The proxy also exits by itself when its owner is gone (checked once a second; a direct CLI boot follows its original parent), with a 5-second forced-exit backstop.
  - Also in the diff, not in the PR text: a waiting room inbox joins the run's in-flight reminder send before deciding whether a pushed message belongs in its pull inbox, so a concurrent accepted push returns `delivered_message_ids` and no duplicate.
  - Not model-visible: no prompt, tool description or tool schema changed.

### Fixed

- **Process-table reads no longer block the event loop.** ([#1351](https://github.com/foolzzz/looper/pull/1351))
  - Agent spawn, graceful-stop preparation and consult result handling read the process table in worker threads; the durable record is kept until the stop finishes, and a spawn cancelled before its handle is returned ends the process.
  - `TurnTree.track`, `_end`, `sweep`, tickers and command runs are deliberately unchanged. Not model-visible.

## [2.14.188] - 2026-11-13

### Fixed

- **The request-recording code hash is not recomputed on the event loop.** ([#1356](https://github.com/foolzzz/looper/pull/1356))
  - The code fingerprint (`code_sha256`) is computed once per server process in a background thread and reused by the outdated-proxy check and service startup; the PR presents latency as the only intended change.
  - Visible consequence: checkout changes are noticed at the next server restart (as performed by upgrades), not at each health check; each proxy still fingerprints its code at startup. The PR text mentions an optional 60-second refresh that the diff does not contain.
  - Not model-visible: no prompt, tool description, tool schema or agent environment changed.

## [2.14.187] - 2026-11-13

### Security

- **Upstream credentials stay out of translated Claude settings.** ([#1350](https://github.com/foolzzz/looper/pull/1350))
  - Behavior change (translated routes only): each route has a random local token; Claude Code gets only that token (process environment and private settings), and the proxy rejects a missing or wrong token with 401. The proxy reads the provider key from the registry through its own database connection per request, sets the upstream Authorization itself and never forwards the client's credential; missing credentials, a disabled provider or a changed endpoint refuse forwarding (403), an unreachable registry returns 503. Route format 4 becomes 5; formats 3 and 4 are still read for lifecycle ownership only.
  - At service startup the private Claude settings files are deleted (the removed count is logged) and regenerated per run. Direct runs keep their process-environment credential path.
  - Fixed two startup failures: translated launches allow a 15-second cold proxy start, and the first translated request waits for the registry connection within the 3-second credential lookup budget.
  - Also in the diff: serve clears the managers change listener on shutdown.
  - Not model-visible: no prompt, tool description or tool schema changed; the Claude Code process environment carries a local token instead of the provider key.

## [2.14.186] - 2026-11-13

### Changed

- **Dashboard polling hygiene.** ([#1337](https://github.com/foolzzz/looper/pull/1337))
  - Behavior change (dashboard only): polling now goes through the shared `startPolling` helper (the next read starts after the previous one settled, none while the tab is hidden, aborted on leaving) on the Tasks, Gates, Chat and Dashboard pages and in the project list and waiting-gates hooks. The waiting-gates count is read once by a `WaitingGatesProvider` and shared. The dashboard's needs-you list is re-read only when the needs-you or waiting-gate count changes (or every 30 s while the gate count is unknown), not on every overview poll. The Manager session profile reads only while the chat is the active page and the tab is visible, and a focus read is skipped within 30 s of the last one. The Tasks list stops polling while a task is open.
  - Test change: `tests/test_db_backup.py` keeps its serve port reserved until startup.
  - Not model-visible: no prompt, tool description or tool schema changed; no server code changed.

## [2.14.185] - 2026-11-13

### Fixed

- **Translated runs without upstream cache usage show a dash, not 0%.** ([#1347](https://github.com/foolzzz/looper/pull/1347), fixes [#1161](https://github.com/foolzzz/looper/issues/1161) and [#1155](https://github.com/foolzzz/looper/issues/1155))
  - Behavior change: the proxy records per run whether any upstream request reported cache fields (kept in memory, up to 1,024 runs, independent of request recording) and answers it at `GET /llmrec/cache-usage/<route>/<record>`. When a translated run ends and the answer is `false`, `cache_read_tokens` and `cache_creation_tokens` are stored as null instead of Claude Code's synthesized zeros, so the dashboard shows a dash. Unknown evidence (proxy unavailable, restarted or evicted) keeps the counts as before; recorded runs are not changed.
  - Documentation: the gateway section of the agent-system architecture is corrected (translated `message_start` omits cache counts; byte-based first-request estimate can run about 15-20% high; the context-full switch applies to runtimes that report context).
  - Not model-visible: no prompt, tool description or tool schema changed.

## [2.14.184] - 2026-11-13

### Fixed

- **`system.status` answers from cached check state, so every API operation stays under 2 s.** ([#1333](https://github.com/foolzzz/looper/pull/1333))
  - Behavior change: the Codex login check reads the last probe result immediately (`codex_login.cached_status`) and refreshes a stale one in one daemon thread; before, the poll waited for `codex login status`. The Codex, coco and Cursor login checks report `pending` ("checking") until a first probe result exists. Each check's refresh runs as a shielded task shared across polls, so a client disconnect does not cancel it. A check that has not finished within 1 s returns its previous result with " (still checking)" appended to the detail. A check that raises keeps its last result and is logged.
  - Behavior change: the model request recording and gateway checks read the local proxy status once per poll from its cached health (`ProxyControl.status(cached=True)`, valid for 15 s, never probing processes or HTTP; older than that it reports no health). The recorded-request storage size is cached for 60 s and one scan is shared across polls. The startup check (`run_checks`) still reads live state.
  - Not model-visible: no prompt, tool description or tool schema changed; the only API difference is the `system.status` check results described above.

## [2.14.183] - 2026-11-13

### Fixed

- **Startup no longer blocks the event loop while time zone names are checked.** ([#1343](https://github.com/foolzzz/looper/pull/1343))
  - Behavior change: `cron._known_zones` lists the zone directories (`zoneinfo.TZPATH`, names only) plus the `tzdata` package's zone list instead of calling `zoneinfo.available_timezones()`, so no zone file is opened (the watchdog had logged a 142 s stall in `Scheduler.__init__`). `cron.zone` loads only the named zone, cached per name, and an `OSError` while loading is reported as an unknown time zone. The same names are accepted and refused; exact-case names are still required.
  - The code was merged before v2.14.182 was tagged, so that tag already contains it; the v2.14.182 notes did not list it.
  - Not model-visible: no prompt, tool schema or API response changed.

## [2.14.182] - 2026-11-13

### Fixed

- **Lease health check: a timeout is uncertain, not an immediate loss.** ([#1342](https://github.com/foolzzz/looper/pull/1342))
  - Behavior change: a health query that times out after 5 s, or overlaps a loop/process stall reported by the watchdog, makes ownership uncertain. New agent spawns are refused (`proc_tree.spawn` raises "the control plane lock is uncertain; no new agents") while the HTTP listener stays open, and the lease is rechecked at once with a 15 s query timeout for at most 30 s. A clean held-lock reply lifts the temporary fence; a missing lock, a connection failure or an exhausted window still takes the terminal exit path (code 75). Before, one timeout lost the lock at once.
  - Not model-visible: no prompt, tool schema or API response changed.

## [2.14.181] - 2026-11-13

### Fixed

- **Upgrade no longer fails when the old service's pid was reused.** ([#1339](https://github.com/foolzzz/looper/pull/1339))
  - Behavior change: `_pid_alive` treats `PermissionError` like `ProcessLookupError`, so a pid we may not signal (another user's process that took the pid) counts as "our old service has exited" and the upgrade continues instead of failing with `[Errno 1] Operation not permitted`.
  - Not model-visible: no prompt, tool schema or API response changed.

## [2.14.180] - 2026-11-13

### Added

- **API latency observability.** ([#1332](https://github.com/foolzzz/looper/pull/1332))
  - Behavior change: a non-stream API operation over 2 s logs `api slow` with total, database time, query count, `other_ms` and its await chain; every 600 s the server logs per-operation p50/p95/p99, maximum and counts over 2 s, plus loop stall statistics.
  - An event-loop watchdog starts before startup work and logs the blocked loop's stack after 1 s, 5 s and 15 s, and process scheduling gaps separately.
  - The `api client=...` line is now also written for failed or cancelled requests; streams add `first_byte_ms`. `stop()` of the HTTP server is idempotent and runs on failed startups.
  - Not model-visible: server log lines only; no prompt, tool schema or API response changed.

## [2.14.179] - 2026-11-13

### Fixed

- **Session profile reads and selection no longer wait for runtime sign-in probes.** ([#1334](https://github.com/foolzzz/looper/pull/1334))
  - Behavior change: views and profile selection use cached TTADK, Cursor and Coco sign-in state with one background refresh; unknown state returns `problem: null` and an optional `checking` field, and selection accepts it but rejects a known blocking problem. Launches still wait for the login check.
  - The HTTP server resolves its API route registry before listening, so the first session request no longer times out on cold route discovery.
  - Not model-visible: no prompt or tool schema changed; the session profile choice result gains the optional `checking` field.

## [2.14.178] - 2026-11-13

### Changed

- **The Manager can view the local gateway and change it with confirmation.** ([#1329](https://github.com/foolzzz/looper/pull/1329), fixes #1163)
  - Behavior change (maintainer decision): `looper_settings` `view` includes the gateway's `enabled`, `port` and `aliases` (no key), and a new `gateway` action sets enabled/port, `alias_set` or `alias_delete`, always after the user confirms a before → after summary. Key reveal and rotation stay dashboard-only.
  - Model-visible: the `looper_settings` description and schema gain the `gateway` action and argument; the global view result gains `gateway`.
  - A runtime that closed stdin before the first prompt now raises `BrokenPipeError` instead of falling back.

## [2.14.177] - 2026-11-13

### Changed

- **`runs.list` returns summaries; the full prompt and result load on expand.** ([#1327](https://github.com/foolzzz/looper/pull/1327))
  - Behavior change for direct callers: list rows carry 200-character `input_summary` / `output_summary` and `input_chars` / `output_chars`, and no `input_text`, `output_text`, `metadata.system_prompt`, `metadata.command` or `metadata.presentation.system_prompt.text`. Read them with `runs.get`, which returns the full record.
  - The dashboard polls summaries while a run is running, keeps collapsed running cards' clocks current, loads the full run on expand, and shows `Could not load this run: <message>` with Retry on failure.
  - The task eval runner fetches full records with `runs.get` after polling.

## [2.14.176] - 2026-11-13

### Changed

- **Plan only: two maintainer decisions from the follow-up triage.** ([#1326](https://github.com/foolzzz/looper/pull/1326))
  - The long-horizon plan gains a non-core todo: request recording for the Codex, OMP, Pi and DSH runtimes, which show `not_covered` today (moved from #1144).
  - The keeper default-on todo now also closes #1067 and names its remaining checks (keeper runs surviving a restart under Linux systemd, a real PostgreSQL cluster restart).
  - Docs only; no behavior change.

## [2.14.175] - 2026-11-13

### Changed

- **A Lark bound chat can be opened to everyone in it, and bots that @-mention the bot are answered.** ([#1318](https://github.com/foolzzz/looper/pull/1318))
  - Each chat binding has a `sender_policy`: `listed` (default; the channel's allowlist plus the binding's extra senders) or `chat` (Lark only; everyone in that bound group chat, people and bots, except the channel's own bot). Existing bindings keep `listed`. A rebind to another Manager resets the policy to `listed`; omitting it on the same Manager keeps it. Direct messages always use `listed`.
  - Behavior change (maintainer decision): the drop of messages from bot senders is removed. A bot passes the same admission as a person, so allowlisted bots (`allowed_senders` now also takes bot app ids `cli_…`) now get answers. The bot's own messages are ignored.
  - Bound group chats are polled every 30 s for bot messages that @-mention the bot, which are handled once; at most 10 bot-triggered turns per chat per hour, then they are dropped with a warning. Replies to a message inside a thread are sent into that thread.
  - Setting `chat` on a Manager with all tools needs a confirmation, as does giving a Manager all tools while chats are open to everyone (the confirmation lists them); the write is refused with a conflict if the Manager's permissions or the open chats changed in between. `looper confirm` now accepts the operator credential arguments.
  - Settings page: Managers → chat bindings gain a "Who can reach this Manager" selector and the confirmation step.
  - Schema: `manager_chat_bindings.sender_policy` (`listed`/`chat`, default `listed`), added on the first start (additive).
  - Model-visible: bot messages now reach the Manager, and a thread message's `channel_context` carries `thread_id`.

## [2.14.174] - 2026-11-13

### Changed

- **Lark catch-up reads a bounded set of threads, so busy chats no longer fail every start.** ([#1321](https://github.com/foolzzz/looper/pull/1321), fixes #1315)
  - Per chat, startup catch-up lists threads from roots of the last 24 hours (newest first, stopping at the first older root, up to 5 pages of 50) plus threads this channel handled or sent a message in during the last 7 days, at most 50 threads per chat, 4 listings at a time; active threads come first. Reaching the root cap logs an INFO count and completes the chat's window.
  - A thread that fails to list is logged and counted as `thread_failures` instead of failing the chat; its pages already read are still admitted, and the chat's window is completed. The `lark_catchup` summary gains `threads_scanned`, `thread_failures` and `thread_roots_capped`.
  - Threads with our activity are remembered in the channel's local inbox (`thread_activity`, at most 1,000 entries, 7 days). After a send or reply whose output lacks thread metadata, the CLI transport makes one extra bot-identity `GET` of the sent message to read it.
  - Behavior change (maintainer decision): older threads that are neither recent roots nor ones this channel was active in are no longer recovered. Not model-visible; no prompt or tool schema changes.

## [2.14.173] - 2026-11-13

### Changed

- **Model names may carry one bracketed parameter list.** ([#1312](https://github.com/foolzzz/looper/pull/1312))
  - A model name may end in one bracket list of comma-separated `key=value` items (letters, digits, `.`, `_`, `-`), for example `grok-4.7[context=500k,reasoning_effort=high,fast=true]`; one shared rule (`looper/agents/model_names.py`) now checks names in settings, the catalog, the API, the Manager tools and the database. Looper passes the whole name unchanged as one command-line argument. Legacy suffixes such as `opus[1m]` stay valid.
  - Narrower than before: brackets in the middle of a name, more than one bracket group, and leading or trailing whitespace are refused (the old rule allowed `[` and `]` anywhere and trimmed whitespace). Existing saved names are kept.
  - On the next start the `llm_models.name` and `background_model` checks are replaced by the new grammar (migration `model_name_parameters`, added `NOT VALID` so old rows stay, validated when they all fit).
  - Model-visible: the Manager's model tools declare the model `name` and `background_model` with the shared pattern and a 200-character limit; names with a parameter list are now accepted.

## [2.14.172] - 2026-11-12

### Added

- **Grok runs can turn off web search per Agent Profile.** ([#1313](https://github.com/foolzzz/looper/pull/1313))
  - Agent Profiles gain `web_search` (default `true`, unchanged behavior); `false` adds `--disable-web-search` to headless and ACP Grok commands and is refused for other runtimes. It is not a network sandbox: shell commands still reach the network.
  - The database gains `agent_profiles.web_search BOOLEAN NOT NULL DEFAULT true` on the next start; config export and import, the v1 API and the dashboard carry it.
  - Model-visible: the Manager's profile tool takes a boolean `web_search` on create and update and lists it; a Grok run with it off has no web search or web fetch tools.

## [2.14.171] - 2026-11-12

### Changed

- **Manager: a slow stop of the old session does not fail the user's message.** ([#1314](https://github.com/foolzzz/looper/pull/1314))
  - An idle stale or replaced resident session is stopped with kill and the turn waits only for its main process (the `claude_stop` budget is 30 s, was 10 s); the descendant sweep runs in the background, and a replacement does not resume while the old main process lives.
  - A turn that fails with a timeout, `OSError` or `TurnFailed` before the model got the message is retried once after 5 s, reusing the admitted message; hosted runners' start failures are not retried.
  - Model-visible: none.

## [2.14.170] - 2026-11-12

### Changed

- **Dashboard home: agents running now.** ([#1311](https://github.com/foolzzz/looper/pull/1311))
  - The "Agents running now" section shows a total (busy Managers, Planners and running Workers and Reviewers; waiting runs are counted separately) and lists every Manager that is not stopped, with its state.
  - Each Planner, Worker and Reviewer line shows its project and task name and links to the task; the Planner's requirement line sits under it.
  - The overview's step runs gain `task_name` (the task's current name, read together with its current project).
  - Model-visible: none.

## [2.14.169] - 2026-11-12

### Fixed

- **Lark messages sent during a restart.** ([#1310](https://github.com/foolzzz/looper/pull/1310))
  - The `lark-cli` channel saves a restart boundary and the latest 20,000 handled message IDs (no message bodies) under the runtime root, and after a start answers eligible messages sent while the service was down.
  - Catch-up scans explicit bindings and chats observed in the last 24 hours, at most 100 chats, 5 pages per chat and 50 messages per page, skipping messages older than 15 minutes; it uses the normal admission, mention, routing, attachment and disabled-chat checks.
  - Live and recovered messages share durable deduplication; a failed chat does not block other chats or live input. The bot long-connection transport is unchanged.
  - Model-visible: none.

## [2.14.168] - 2026-11-12

### Fixed

- **Dashboard follow-ups.** ([#1306](https://github.com/foolzzz/looper/pull/1306); fixes #1140, #1127, #1076, part of #1132)
  - Agent history re-fetches Model requests when the section is opened; a run's TTADK sign-in check warning is shown on the run card.
  - Dashboard LLM-request export stops at 256 MiB and points to `loopercli llm-requests export`.
  - Deleting a project first asks the server for the impact (new read operation `project_admin.preview_delete`) and shows it, with Cancel focused; delete errors show beside the button.
  - The provider login view reports `refreshing` while a Cursor login probe is running, and the dashboard keeps polling until it ends.
  - The launch note for an inconclusive TTADK check now reads "timed out or failed; the run started anyway".

## [2.14.167] - 2026-11-12

### Fixed

- **Planner profile refusals.** ([#1305](https://github.com/foolzzz/looper/pull/1305); fixes #1228)
  - A refused `looper_task_profile_set` names the pinning task role with its origin and, for a Planner-defined role with the project's role tools on, points to `looper_task_role_set` with `profile_id`.
  - Model-visible: the Planner prompt text and the tool description for this tool changed.
- **Overview and Lark admission.** ([#1303](https://github.com/foolzzz/looper/pull/1303); fixes #1097, part of #1132)
  - Overview run counts use each task's current project in every scope, not only project-scoped ones.
  - The Lark bot stream decides sender admission once per event and the adapter reuses it.
  - No model-visible change.

## [2.14.166] - 2026-11-12

### Fixed

- **Project moves and directory changes.** ([#1301](https://github.com/foolzzz/looper/pull/1301); fixes #1054, part of #1079)
  - A move repairs bare-repo worktrees (the bare repository first, with `--git-dir=.`) and refuses a submodule whose relative `core.worktree` points outside the project.
  - A directory-change confirmation is bound to the previewed project version even when no command schedule was listed, and execution rechecks it under the project lock.
  - No model-visible change beyond the new refusal messages.

## [2.14.165] - 2026-11-12

### Fixed

- **Telegram messages sent just before a stop.** ([#1300](https://github.com/foolzzz/looper/pull/1300); review follow-up #989)
  - An update sent shortly before the channel stopped is no longer dropped as stale after a restart: its age is fixed at the stop and kept until it is handled, also across a second stop.
  - The channel's own inbox file gains an `age_at_stop` column on first open; no main database or schema change.
  - No model-visible change.

## [2.14.164] - 2026-11-12

### Fixed

- **Worker waits and Cursor session directories.** ([#1298](https://github.com/foolzzz/looper/pull/1298); review follow-ups #1091, #1110)
  - A worker's wait for its process to exit and its stderr read after the output ends respect the run timeout; stderr is read with a one-second drain for every run without a successful result.
  - A resident Cursor session resumes in the working directory saved with it; if that directory is gone, a new chat starts. The cleanup of interrupted replacement chats looks only in the chat partition of the process's working directory.
  - No model-visible change.
- **Keeper identities, rejected metadata and upgrade stop budgets.** ([#1296](https://github.com/foolzzz/looper/pull/1296); fixes #1048, part of #1276 and #1224)
  - The keeper reuses the child's start time recorded by spawn; an unidentifiable live child ends with `START_FAILED` instead of a `RUNNING` state.
  - Rejected keeper metadata is logged with run, file, field and value, and its small JSON files are copied privately before the keeper is ended (newest 20 copies, 64 KiB per file); a failed copy leaves the directory in place.
  - Installed launchd plists set `ExitTimeOut` 30 and systemd units `TimeoutStopSec=30`; rerun `looper service install` to apply them to an existing service. `detach_kept` has one eight-second budget.
  - No model-visible change.

## [2.14.163] - 2026-11-12

### Fixed

- **LLM gateway follow-ups.** ([#1294](https://github.com/foolzzz/looper/pull/1294); review follow-ups #1155, #1161, #1163)
  - A gateway route id is derived from the whole binding (alias, provider, upstream URL, upstream model and dialect), so two bindings of one alias no longer share a route id.
  - An upstream URL with a query string keeps it: `/chat/completions` is appended to the path, not to the query.
  - Prefix-history grouping resolves the session id from the client header, then from the request's `metadata.user_id` session suffix, so external clients that send the session only in the metadata are grouped per session.
  - The client environment printed for the gateway (`gateway_environment`) now sets the backend selectors (`CLAUDE_CODE_USE_BEDROCK`, `_VERTEX`, `_FOUNDRY`, `_ANTHROPIC_AWS`, `_ANTHROPIC_GOOGLE_CLOUD`, `_MANTLE`, `_GATEWAY`) to `0`, as the Claude Code runtime already did.
  - The alias cache's ten-second TTL check no longer rounds an elapsed ten seconds below the limit.
  - No model-visible change: the upstream request body is built as before; only the grouping key and route id change.
- **Service command follow-ups.** ([#1295](https://github.com/foolzzz/looper/pull/1295); review follow-ups #1168, #999)
  - The service upgrade and planned restart use the unit's configured host (IPv6 included) for every probe and system operation, not a fixed `127.0.0.1`.
  - Probe-unit removal always stops and reloads the units (also when no unit file exists), and `uninstall` removes the service even when the state read fails or probe cleanup raises an `OSError`.
  - Probe-unit rollback rewrites an old file only when its content differs.
  - `loopercli stop TASK` waits up to 30 seconds until the task is inactive and prints its state; if it is still stopping it exits 6, so a chained `start` does not run early.
  - No model-visible change.

## [2.14.162] - 2026-11-12

### Fixed

- **Request recording follow-ups.** ([#1293](https://github.com/foolzzz/looper/pull/1293); review follow-ups #1142, #1144, #1154)
  - A queued turn's record id is kept by the controller (pending record ids) instead of being written into a route file that an older proxy still serves; it is applied when the current record ends.
  - The recording proxy's database writer recovers from an unexpected write error: it logs the error class, backs off up to 30 seconds and retries the same batch instead of stopping, so the forwarding endpoint stays healthy and the controller does not replace the proxy.
  - `NO_PROXY` and `no_proxy` are extended with the loopback entries (`127.0.0.1`, `localhost`, `::1`) per variable; an explicitly empty value of one no longer overrides the other.
  - Retention housekeeping measures rows with `stored_bytes = 0` (written by a proxy older than the byte counters) before pruning, so the size cap counts them.
  - No model-visible change.

## [2.14.161] - 2026-11-12

### Changed

- **README describes Looper as it is now.** ([#1291](https://github.com/foolzzz/looper/pull/1291))
  - Documentation only: `README.md` and `README.zh-CN.md`. The first screen matches the repository description (a self-hosted, planner-driven multi-agent system for orchestrating coding agents), and the key features, quick start, architecture table, channels, runtime list, Settings pages and dashboard table are corrected to the current code.
  - No behavior change and no model-visible change.

## [2.14.160] - 2026-11-12

### Changed

- **Room push follow-ups.** ([#1286](https://github.com/foolzzz/looper/pull/1286))
  - In push runs, asking an ended seat now says the reply will be delivered to the run, not that it comes to the inbox; the watch tool and its answer say the same. The watch answer carries unread counts in every mode.
  - With waiting reports, the inbox tool has no `wait_seconds`; a call that passes it is refused with a pointer to the waiting report. In plain push mode `wait_seconds` stays, and its description says a delivery ends the wait.
  - Unread messages present when a push run starts are delivered at its first tool call or wait.
  - Model-visible: tool descriptions, the inbox schema (waiting-report mode) and room answers change for push runs only; the system prompt is unchanged. Pull runs are unchanged.

## [2.14.159] - 2026-11-12

### Changed

- **Steered Codex room messages are marked read when they reach the history.** ([#1288](https://github.com/foolzzz/looper/pull/1288))
  - A message pushed into a steering Codex run is now marked read when the app-server's `userMessage` history item carrying its ids appears, not on the steer acknowledgement. If no item arrives within 30 s of the acknowledgement while the run is active, Looper logs a warning and falls back to the acknowledgement. A run that ends first leaves the messages unread.
  - Messages are confirmed in order: a later receipt never skips an earlier unconfirmed delivery.
  - Rejection, no active turn and an unknown acknowledgement behave as before.
  - Not model-visible: the history item is a receipt kept out of the model's output, and prompts are unchanged.

## [2.14.158] - 2026-11-12

### Changed

- **Room deliveries for steering Codex runs.** ([#1285](https://github.com/foolzzz/looper/pull/1285))
  - Codex runs whose app-server supports `turn/steer` now get room messages steered into the running turn while a tool call runs, and the `PUSHED` room section of the system prompt. They were pull-only before.
  - Their messages are marked read when the app-server acknowledges the steer. A rejection or no active turn leaves them unread; an unknown acknowledgement is logged, advances the in-flight cursor and is not retried.
  - Codex runs without the steer capability, and OMP, Pi and hosted runner runs, are unchanged.
  - Model-visible: the room section of the system prompt, the first-turn "Unread" line and the `looper_room_inbox` description of steering Codex Workers and Reviewers.

## [2.14.157] - 2026-11-12

### Changed

- **Room guidance for runs that get deliveries.** ([#1265](https://github.com/foolzzz/looper/pull/1265))
  - Claude Code Workers and Reviewers are told that messages for them, interface posts and answers arrive with their text in a `[Looper room]` message after a tool result, and to use `looper_room_inbox` only when a delivery says more are waiting (`looper_room_read` for earlier messages). Workers continue independent work and use a waiting report when they need an answer and have nothing else left; Reviewers do not use waiting reports.
  - Runs without delivery keep the inbox reads at milestones, before the report and before building on an interface. The `looper_room_inbox` description says `wait_seconds` is for a needed answer, never a timer, and tells delivered runs to use it only when a delivery says more are waiting.
  - The Planner's guide gains a line not to tell steps to poll or wait on the inbox. Eval metrics gain `room_inbox_woken_by_delivery`.
  - Model-visible: Worker and Reviewer room sections, the first-turn "Unread" line, the inbox tool description and the Planner's room guide.

## [2.14.156] - 2026-11-12

### Changed

- **Lark images and files become attachments.** ([#1281](https://github.com/foolzzz/looper/pull/1281))
  - `image` and `file` messages and the images and files in posts are downloaded as the bot (one at a time, 30 s each, 60 s and 10 per message, 20 MB each, checked by content) after admission, routing and the reaction, and reach the Manager as `[image N]` / `[file N: name]` plus attachments. The app needs the scope `im:message:readonly`.
  - Anything not received gets one reply to the sender (「有 N 个附件没有收下：…」) and the Manager's section marks those items "the user was told". The unsupported-type reply now ends 「请发文字、富文本、图片或文件。」
  - Stored attachment paths are replaced by `[attachment]` in Lark, Telegram and dashboard chat text; a sniffed type that disagrees with the file extension gets its extension appended.
  - Model-visible: the "cannot receive images or files yet" line is replaced by placeholders and attachments in the Manager's input.

## [2.14.155] - 2026-11-12

### Changed

- **Room messages are delivered into running Claude Code runs as bodies, not a reminder.** ([#1266](https://github.com/foolzzz/looper/pull/1266))
  - A running Claude Code Worker or Reviewer gets up to 10 messages (4,000 characters; 1,500 each for messages for it and interface posts, 300 otherwise) as a user message at a tool call or while waiting, and they are marked read when it echoes them, without a `looper_room_inbox` call. While a delivery is in flight, that run's inbox and unread counts start after it.
  - Messages for the seat reach the run up to every 10 s (was 60 s); a delivery that had to wait for its interval is retried when it ends. After a keeper adoption, messages that arrived while Looper was down are delivered at the next tool call or check.
  - Model-visible: the one-line reminder is replaced by a "[Looper room] New in the task's room" message with the bodies; a `looper_room_inbox` wait ended by a delivered message returns `delivered_message_ids` and a note. The activity row reads "Room messages delivered: #ids".
  - Other runtimes, the Planner's `[ROOM]` turns, consults and the first turn are unchanged.

## [2.14.154] - 2026-11-12

### Changed

- **A dashboard chat message to a Manager can carry attachments.** ([#1278](https://github.com/foolzzz/looper/pull/1278))
  - `operator_chat.send` `attachments` is now at most 10 `{filename, content_base64}` items, decoded total at most 6,000,000 bytes; anything else, or a Planner target, is refused `invalid`. Breaking for callers that passed arbitrary objects.
  - Each file is saved and checked by content (PNG, JPEG, GIF, WEBP, PDF, docx/xlsx/pptx, UTF-8 text; up to 20 MB each); a failing file refuses the whole send.
  - Files live under `chat-attachments/<source>/<message>/` in the runtime root (0700/0600) and hourly housekeeping deletes them after 7 days.
  - Model-visible: the Manager's turn gets an "Attachments" section after the message (number, kind, name, type, size, path, or why not received). Claude Code is told to open files with its file-reading tool; other runtimes are told they cannot view images.
  - New `attachment_read` prompt-regression dialog (61 dialogs).

## [2.14.153] - 2026-11-12

### Changed

- **`looper service upgrade` can wait for non-keepable runs before it drains, and a failed upgrade reports its blockers.** ([#1273](https://github.com/foolzzz/looper/pull/1273))
  - New `--preflight-wait SECONDS` (default 0, off). With a control-plane upgrade and `--no-force`, the upgrade polls every 15 s while the service keeps serving, and refuses before draining if non-keepable runs remain when the wait ends.
  - Cancellation errors and the report carry `blockers` (non-keepable runs with ages, Manager and Planner turns, gates, waits, consults, starting); the report has `preflight_wait_seconds`. Draining prints a blocker summary to stderr every 60 s.
  - Drain-status polls and the status probe after a failure use the longer upgrade read timeout; a timed-out drain-status read is retried twice.
  - Each run in the drain status has nullable `runtime_id` and `runtime_type`.
  - Not model-visible.

## [2.14.152] - 2026-11-12

### Changed

- **A slow start during `looper service upgrade` is waited for, not reported as a failure.** ([#1274](https://github.com/foolzzz/looper/pull/1274))
  - `--start-timeout` (alias `--timeout`) defaults to 300 s instead of 120 s. A live process is allowed the whole interval.
  - A new process that has exited fails at once, also for `looper service install` and `restart`.
  - At the deadline with the process alive, the report has `status: "starting"`, `starting: true`, `serving: false` and `last_startup_step`; the process is left running and the CLI exits nonzero, saying not to restart it.
  - The serve log records `startup step: <name>` before each startup step.
  - Not model-visible.

## [2.14.151] - 2026-11-12

### Changed

- **Managers with `tools = tasks` can create and manage agent schedules in their scope.** ([#1268](https://github.com/foolzzz/looper/pull/1268))
  - A task-scoped Manager now has the schedule tool. Its project scope limits it to its projects, and its own scope to schedules it created. The check runs before confirmation and again at execution, against the confirmed schedule's id.
  - It may list and read command schedules and schedules with a gate, but cannot create, change, enable, disable, run or delete them. Creates and updates that set `command`, `env`, `env_file`, `gate_command` or `gate_timeout_seconds`, or the command kind, are refused as forbidden, including attempts to clear gate fields.
  - Notification targets: a task-scoped Manager may select only chats bound to itself, checked on create, update, enable and manual run; a schedule made from a bound group chat defaults to that chat. The dashboard, the operator API and Managers with every tool are unchanged.
  - Lark notices go to `oc_` chat ids as chats and `ou_` open ids as users; any other id fails delivery with a clear error instead of being sent as a direct message.
  - The Manager scope text and the refusal texts are model-visible.

## [2.14.150] - 2026-11-12

### Changed

- **Schedules can notify a group chat bound to a Manager.** ([#1267](https://github.com/foolzzz/looper/pull/1267))
  - Chats explicitly bound to a Manager on a built-in channel are now valid schedule notify targets, besides allowlisted senders' direct chats. Notices go through the binding's bot; a Lark native chat id (`oc_`) is sent to the chat.
  - A target whose allowlist entry or binding was removed is kept but unavailable: delivery is recorded as failed and nothing is rerouted. This check now also covers allowlisted direct chats. Schedule views carry `notify_target_available`, and the dashboard marks such targets "(unavailable)".
  - A Manager with limited scope may select only chats bound to itself. Config import keeps a target the destination allowlists or binds. The schedule view, the refusal texts and the target labels are model-visible.

## [2.14.149] - 2026-11-11

### Changed

- **Lark: rich-text posts reach the Manager as text; other message types are answered.** ([#1270](https://github.com/foolzzz/looper/pull/1270))
  - A `post` from an admitted sender, in a direct message or as a group @-mention of the bot, now reaches the Manager (it was ignored) as lark-cli's rendering: title, paragraphs, `[text](url)` links and fenced code, mentions as `@name`, the bot's own mention removed. Inline images and attached files appear as `[image N]` / `[file N: name]`, followed by a line saying Looper cannot receive images or files yet. The text is model-visible.
  - Any other type from an admitted sender (image, file, audio, media, sticker, and so on) now gets one reply, 「暂不支持这类飞书消息（<type>），请发文字或富文本。」, instead of silence: a reply to the message in a group, a message in a direct chat. It starts no Manager turn and adds no reaction; a silent chat gets nothing and a turned-off Manager gets only its usual reply.
  - The `lark_bot` channel renders non-text content the way lark-cli does instead of passing the message's raw JSON, and drops `interactive` cards. Bots' messages, unlisted senders, group messages without an @-mention and empty messages are unchanged.

## [2.14.148] - 2026-11-11

### Changed

- **Cursor Workers: a dropped connection resumes the same session instead of restarting the run.** ([#1263](https://github.com/foolzzz/looper/pull/1263))
  - A Worker or Reviewer run that ends with `RetriableError: WritableIterable is closed` relaunches with `--resume <session id>` and a short continuation prompt, up to three times within the run's deadline, when the failed attempt produced model output; otherwise it keeps the single fresh restart. The continuation prompt is model-visible.
  - `cursor_run_retry` events gain `mode` (`resume` or `restart`) and `attempt` up to 3; failed attempts share the 1,000-character stderr limit. Manager and Planner turns keep their single retry.

## [2.14.147] - 2026-11-11

### Changed

- **`looper service upgrade` waits up to 15 seconds for component fingerprints and the verification reads.** ([#1261](https://github.com/foolzzz/looper/pull/1261))
  - The initial `system.components` read, the post-install `system.components`, `whoami` and web-only `index.html` reads, and the failure-recovery `system.components` read share one 15-second timeout (the helpers keep a 3-second default elsewhere); a failed inspection still refuses before draining.
  - The offline wheel installation test helper waits 120 seconds instead of 30.
- **Eval reports gain `room_deliveries`, `room_inbox_calls` and `room_inbox_empty` columns.** ([#1262](https://github.com/foolzzz/looper/pull/1262))
  - Counts room deliveries recorded in activity, `looper_room_inbox` calls, and those whose result had an empty messages list; no product behavior changes.

## [2.14.146] - 2026-11-11

### Changed

- **Run errors: key-shaped values are redacted everywhere, a Codex reviewer's refusal reaches its run error, coco falls back like Codex.** ([#1259](https://github.com/foolzzz/looper/pull/1259))
  - Stderr that goes into run errors and fallback reasons passes through registered-secret redaction and key-pattern masking (`sk-`, `api_key=`, `Bearer`, `Authorization`) on every launcher, and ANSI escape codes are stripped (new `strip_ansi`, applied by `safe_error`).
  - A reviewer run whose result is an error now records the outcome summary as its run error; a review that says "not passed" is still a successful run.
  - The Codex refusal rules are chosen by adapter family (`CodexRuntime`) instead of the type string, so a coco model refusal falls back to the next profile.

## [2.14.145] - 2026-11-11

### Changed

- **Profile fallbacks: a launch that ends without a result falls back even when TTADK exits 0.** ([#1256](https://github.com/foolzzz/looper/pull/1256))
  - Codex, coco and Cursor Agent through TTADK fall back when they end without a result and before any model event, because TTADK's exit code is unreliable.
  - Codex error results without a turn count qualify as launch refusals before any model event, with the native or the TTADK launcher, even at exit 0; their error text is kept, redacted and bounded to 500 characters.
  - A native runtime that exits 0 without a result now fails early with the redacted stderr head (a native exit 0 alone does not trigger fallback); nonzero exits without a usable result carry the redacted stderr head, and TTADK keeps head and tail.
  - Stderr fragments and fallback reasons are redacted before clipping; a reason stays within 299 characters including its prefix.

## [2.14.144] - 2026-11-11

### Changed

- **Adjudication: a repair keeps earlier downgrades and names only what the acceptance rule needs.** ([#1255](https://github.com/foolzzz/looper/pull/1255), fixes #1253)
  - The repair message of a refused adjudicated reply names every finding the repaired reply must downgrade, including ones the refused reply already downgraded; a repaired reply is judged on its own complete set.
  - The offered adjudicated accept names only the findings the rule needs (`all_of`: all; `any_of`: the seat with the fewest; `k_of`: the k seats with the fewest), through the new `required_downgrades`.
  - Model-visible: the decision message gains a "downgrading these findings suffices" line and the refusal text for a refused accept changes.

## [2.14.143] - 2026-11-11

### Changed

- **Adjudication: the repair message names the adjudicated accept when it was offered.** ([#1252](https://github.com/foolzzz/looper/pull/1252))
  - When a refused Planner reply followed a decision turn that offered the adjudicated accept, the repair message lists it first among the allowed decisions and, for a plain accept, names the findings still blocking (`<member> finding <n>`) and asks for downgrades with a reason each.
  - The allowed-decisions list is separated by `; ` when the adjudicated accept is offered; the adjudication rules appear once, in the reply contract, instead of also in the decision message.
  - The `panel_adjudicate` prompt eval accepts a repaired accept after a refused one.
  - Model-visible: the Planner's decision message and the refusal text change as above.

## [2.14.142] - 2026-11-11

### Changed

- **Profile fallbacks also cover a run that exits before any model event.** ([#1246](https://github.com/foolzzz/looper/pull/1246))
  - A Worker or Reviewer run that exits non-zero, or ends with a zero-turn model refusal, before any model event moves to the next profile of its fallback chain, with the reason `exited before any model event: <first line of the error>`, in the same step attempt and without a retry. A run that produced any model event never falls back. A timeout no longer triggers this detection.
  - Enabled for Claude Code, Codex, coco, Cursor Agent (native and TTADK) and Grok; OMP, Pi, DSH and API keep it disabled. A launcher initialization naming a model no longer counts as a model event; the Codex and Cursor Agent streams gain `codex_item`, `codex_usage` and `cursor_event` events as evidence.
  - Model-visible: no prompt changes; a different profile may run after a failed start.

## [2.14.141] - 2026-11-11

### Changed

- **Adjudication: the Planner is told it may downgrade a finding and accept.** ([#1248](https://github.com/foolzzz/looper/pull/1248))
  - With adjudication on, a decision turn after a review that failed only on downgradable blocking findings offers the adjudicated accept: downgrade the named findings to suggestions with a reason each, then accept. Accept without adjudication stays refused.
  - The reply contract states the adjudication rules once, and adds that a failed review needs its adjudications in the same reply and that `final` is included when the decision completes the task.
  - The `panel_adjudicate` prompt eval now blocks a correct delivery on an out-of-scope changelog rule and requires the adjudicated accept with a journaled reason, without a retry.
  - Model-visible: the Planner's decision message and reply contract change as above.

## [2.14.140] - 2026-11-11

### Changed

- **Gate notices carry the question; records stay readable.** ([#1247](https://github.com/foolzzz/looper/pull/1247))
  - A user gate now posts its number, question (clipped to 500 characters) and the `/gate <number> <answer>` reply form into the web chat, and the Planner no longer reports a progress notice for an opened gate. Telegram and Lark keep posting the gate through the gate courier.
  - TTADK failure text keeps its first 400 characters and its tail within 1000 characters. The Process record summary lists reviews newest first and points to the task page for the full record. Journal entries keep non-ASCII text readable. SUPERVISE activity lines drop the work directory prefix and keep both ends of long lines.
  - The startup self-check reports a still-running TTADK check as pending, and refreshing no longer overwrites a finished pending check. Cursor's effort refusal says it takes no effort level.
  - Model-visible: the Planner's journal text and SUPERVISE activity lines change as above.

## [2.14.139] - 2026-11-11

### Changed

- **A Grok Planner gets the full plan view.** ([#1244](https://github.com/foolzzz/looper/pull/1244))
  - A Grok session cannot report compaction on its ACP resident path, so the Planner treats a `grok` runtime as one without compaction events and sends the full plan and progress every turn. Other runtimes do not change.
  - Model-visible: a Grok Planner's turn messages carry the full view.
- **Workflow delivery: the completion keeps its open issues, reviews are listed once, notices are not repeated.** ([#1238](https://github.com/foolzzz/looper/pull/1238))
  - A web-thread completion over 2000 characters clips the middle, keeps the last 600 characters and states the omission. An identical consecutive progress notice is not posted twice to the same thread.
  - The Process record lists each review seat's verdict once per round and renders line by line; the Lark notice and the web Markdown view show agent text in it literally.
  - Model-visible: the Planner's "Progress and findings" shows review rounds as compact lines, rounds counted from 1.

## [2.14.138] - 2026-11-11

### Changed

- **Planner turns carry plan changes instead of the whole plan.** ([#1235](https://github.com/foolzzz/looper/pull/1235))
  - A Planner turn after the first carries every step's label by status, the full lines of changed or new steps, removed step ids and new progress lines. The full plan returns on the first view, a new session or process, after compaction, a failed or autonomous turn, after 20 change turns, when the changes exceed half the full view, and every turn on runtimes without compaction events.
  - In WAIT and GATE messages "Running now" moves before the plan view; the condition CHAT turn carries progress with a full view. Planner run records gain `plan_view` and `plan_view_reason`. Reply contracts, decisions and dispatching do not change.
  - Model-visible: the Planner's turn messages change as described.
- **SUPERVISE accepts the review steps it lists, the final answers in the user's language.** ([#1240](https://github.com/foolzzz/looper/pull/1240))
  - The steps a SUPERVISE prompt lists as running are exactly the steps its reply may name, review steps included. A stopped running step with reviews fails its review through its panel.
  - Model-visible: the Planner protocol says `final` is written in the user's language.

## [2.14.137] - 2026-11-11

### Changed

- **Workers wait without spending, with the waiting report.** ([#1236](https://github.com/foolzzz/looper/pull/1236))
  - On a runtime that takes run input and runs turns of its own after background work (Claude Code), a Worker turn that ends with a valid waiting report (`waiting_for`, `check_after_seconds` 30 to 1800) no longer ends the run. Stdin stays open with no model requests while idle; the next turn starts on a background report, a room, Planner or user message, or a `[Looper]` check when the timer expires. The run ends on a final report, a second invalid turn, the run timeout, a budget cap or a kill.
  - Looper writes `[Looper]` check and repair messages into such runs, and room reminders are written while a Worker waits. A run that ends while waiting is judged failed: "the Worker ended while waiting for: …". `room_wait_max_seconds`, the inbox tool and the other runtimes do not change.
  - Model-visible: the Claude Code work contract gains a waiting section, and the Worker receives the check, repair and reminder messages.

## [2.14.136] - 2026-11-11

### Changed

- **Task confirmation shows a workflow task's own roles, review panel and verification.** ([#1237](https://github.com/foolzzz/looper/pull/1237))
  - The confirmation of a task that runs with a workflow (Manager and dashboard) lists the workflow's roles with their profiles and fallbacks, the review panel rule and the read-only verification, instead of the project default Worker and Reviewer lines. Tasks without a workflow keep today's confirmation.
  - New read-only v1 operation `workflows/preview` and a dashboard preview under the workflow field of the new-task form, which show the same lines before the task is created.
  - Model-visible: the confirmation text the Manager shows for a workflow task changes, and the v1 workflows operation list gains `preview`.

## [2.14.135] - 2026-11-11

### Changed

- **SUPERVISE reads each running Worker's newest activity.** ([#1234](https://github.com/foolzzz/looper/pull/1234))
  - A SUPERVISE turn's report on a running Worker used to filter the task's oldest 400 activity rows, so on a task with more than 400 rows a later Worker showed "(no activity yet)". It now reads that Worker's six newest rows (`list_worker_activity`), oldest first, summary only.
  - Model-visible: the SUPERVISE message content changes, and the Planner's nudge and kill decisions may change with it. Nothing else in the message, its cadence or its reply contract changes.

## [2.14.134] - 2026-11-10

### Changed

- **Coco model-catalog checks no longer break task, profile and settings reads; a stale catalog refreshes when a coco Profile is saved.** ([#1232](https://github.com/foolzzz/looper/pull/1232))
  - Reading a Profile, task or settings no longer runs coco's model-catalog check, so a task view no longer fails when its model has left the catalog. Saving a coco Profile (and changing a model or provider that a coco Profile uses) refreshes an expired catalog off the event loop and refuses an unknown model; if the catalog cannot be read, the save is accepted. A launch still refuses an unknown model. `ttadk-coco` warms the catalog with the native coco executable, and `looper doctor` reports SKIP, not OK, for a coco login that no Profile uses.
  - Not model-visible: no prompt or tool text changes.

## [2.14.133] - 2026-11-10

### Added

- **A second coco runtime row, `ttadk-coco`, starts coco through TTADK.** ([#1225](https://github.com/foolzzz/looper/pull/1225))
  - The runtime (`rt-ttadk-coco`, launcher `ttadk`) is registered when `ttadk` and `coco` are found and runs `ttadk code -t trae-cli --skip-check -- exec --json …`. TTADK 1.0.37 retired `-t coco`. The model goes after `--` as Coco's `-m`, because TTADK ignores its own `-m` for `trae-cli`. Only the `coco-login` provider pairs with it. Run metadata records `launcher: {kind: ttadk, version, tool: trae-cli}`, and request recording marks these runs `not_covered`. The native coco runtime is unchanged, and the dashboard lists the new row.
  - `looper[test]` now lists `playwright`, and the installed-tests workflow no longer installs it separately.
  - Not model-visible: no prompt or tool text changes.

### Changed

- **Consult runs record only their own usage and cost, not the forked Claude session's cumulative totals.** ([#1222](https://github.com/foolzzz/looper/pull/1222))
  - A Claude Code consult, and a standalone Worker or Reviewer started with `--resume`, sums its own streamed requests (deduplicated by message id) at the launch's frozen model prices (`cost_source: provider_price`). Missing usage or prices stay unknown instead of being filled from the inherited result totals. The consult spend cap uses that recorded cost, so an unknown cost cannot pass it. Fresh runs are unchanged.
  - Not model-visible: no prompt or tool text changes.

## [2.14.132] - 2026-11-10

### Changed

- **`looper service upgrade` fails when it cannot read the running service's status, instead of treating keeper mode as off and planning a full drain.** ([#1226](https://github.com/foolzzz/looper/pull/1226))
  - The error is `cannot read the running service's status (keeper mode unknown); nothing was drained, run looper service upgrade again`. It is raised before planning, for a dry run too, and nothing is decided, installed or sent. That one status read has a 15 s timeout (default 3 s elsewhere). A readable status plans as before.
  - Not model-visible: no prompt or tool text changes.

## [2.14.131] - 2026-11-10

### Changed

- **`looper_task_profile_set` refuses a choice that a task role or the task's own choice would still override, instead of reporting a change that does not apply.** ([#1220](https://github.com/foolzzz/looper/pull/1220))
  - Before storing anything, the tool resolves the profile the next run would get, for the step and for each task role of the same agent kind in its chain. When the winning layer is `task_role` or `task`, it answers `forbidden`, names the layer and the profile, writes no choice and no `profile_choice` journal entry, and points to the dashboard (task → Roles) or a user gate. Precedence is unchanged.
  - An accepted choice returns `next_run` from the same pre-write resolution.
  - Model-visible: the `looper_task_profile_set` tool description and the matching Planner prompt paragraph change.

## [2.14.130] - 2026-11-10

### Changed

- **The dashboard shows the `coco` runtime as "Coco (TRAE CLI)", explains its login and places model refusals at the Model input.** ([#1218](https://github.com/foolzzz/looper/pull/1218))
  - Runtime cards, Agent Profile selections and the `coco login` row are complete; `coco_login` joins the login checks of the startup banner. Codex and Cursor keep their sign-in wording.
  - Registry and operation errors take an optional `field`, carried in the v1 error envelope (`error.field`, also in the OpenAPI schema). Coco's unknown-model refusals set `field: "model"`, and the profile form shows them at the Model input; other errors stay in the bottom error.
  - A usable coco login warms the model catalog during first registration, startup with an existing registration, and re-detection or probing, so the first profile save refuses an unknown model. Logged-out, unknown-login and failed-catalog cases keep the deferred launch validation.

## [2.14.129] - 2026-11-11

### Added

- **The `coco` runtime can run the Manager and Planners.** ([#1217](https://github.com/foolzzz/looper/pull/1217))
  - Coco gains the Manager and Planner roles (a maintainer decision): one `coco exec` process per turn, then `resume <thread> -`, with sessions under `<runtime_root>/.local/coco/sessions/<label>`. Stopping a Manager turn is the per-turn kill, as for Codex. Steer, consult, effort and structured output stay refused.
  - Unused coco session homes are reclaimed like the other per-turn runtimes'. Nothing changes for other runtimes.

### Changed

- **Web chat tasks of the default Manager report into their chat.** ([#1219](https://github.com/foolzzz/looper/pull/1219))
  - A task created from the dashboard chat with the default Manager now records that chat session and saves its phase notices, gate notices and completion (with the delivery summary) into it, as tasks from other Managers and channels already did. Tasks created without a chat session (CLI/API) are unchanged.

- **Worker reports and reviewer verdicts with stray backslash escapes are accepted.** ([#1221](https://github.com/foolzzz/looper/pull/1221))
  - A report or verdict whose JSON fails only on invalid backslash escapes is accepted after doubling those backslashes and is recorded as `report_repaired`. A JSON block that still does not parse fails with a message naming the parse error and its line and column. Nothing else is repaired.

## [2.14.128] - 2026-11-10

### Added

- **A native `coco` runtime for Workers and Reviewers.** ([#1213](https://github.com/foolzzz/looper/pull/1213))
  - New runtime type `coco` (Coco, the TRAE CLI; `rt-coco` when `coco` is on the PATH), paired only with the `coco login` provider; it runs in a private `TRAE_HOME` linking the operator's login without reading it. Workers' commits keep coco's `Co-authored-by: TRAE CLI` trailer (`commit_attribution: trae` in the run record).
  - Refused before the process starts: a missing login, a model the machine lacks, an effort level, and the Manager, Planner, steering and consult. Coco runs report no model and are unpriced; the recording proxy marks them `not_covered`.
  - The coco login probe cache is kept per executable; run `AGENTS.md` runtime notes name the runtime. Codex's behavior is unchanged.

## [2.14.127] - 2026-11-10

### Fixed

- **Review panel edge cases: force-added files, continue after the spend cap, checkout errors.** ([#1206](https://github.com/foolzzz/looper/pull/1206), issue #1190)
  - Only for tasks with a review panel. The review snapshot includes files added with `git add -f` under ignored paths, and keeps staged new files that were removed from disk.
  - Continuing after the spend cap keeps the round's original review snapshot instead of freezing a new one, so the remaining reviews no longer report `head_moved`.
  - A git error while freezing the snapshot (for example a detached HEAD, a merge in progress or an oversized checkout in shared mode) or while opening a seat's checkout opens a gate "Restore the checkout for review of ...", keeps the finished work and no longer fails the step; a verdict cannot bypass an open gate. Tasks without a panel are unchanged.

## [2.14.126] - 2026-11-10

### Added

- **A `coco login` provider.** ([#1208](https://github.com/foolzzz/looper/pull/1208))
  - The built-in provider `coco login` (`prov-coco-login`, added by an additive migration) links the operator's coco login on the server's machine into run homes without reading or copying it; probes use `coco login status` and `coco models --json` in a temporary home. No runtime uses it yet.
  - `looper doctor` and system status gain a `coco_login` check (OK "not used" without a coco Agent Profile); a forked link is repaired, recorded and cleared like Codex's and Grok's.

### Fixed

- **Stored `on: completed` dependencies wait for acceptance in worktree projects.** ([#1204](https://github.com/foolzzz/looper/pull/1204), issue #1174)
  - With worktree step workspaces, readiness treats a saved `on: completed` leaf as `on: verified` when dispatching and in the task and pipeline views; steps with panel reviews are exempt. Projects with the switch off are unchanged.

## [2.14.125] - 2026-11-10

### Fixed

- **Workflow verification copies keep internal links.** ([#1202](https://github.com/foolzzz/looper/pull/1202), issue #1199)
  - Copying declared runtime state such as `node_modules` keeps internal symlinks (for example `.bin` entries) as links inside the private copy, and the runtime root and copy targets are canonicalized (macOS `/var` vs `/private/var`); a Node toolchain command and a strict editable Python import work from the copy.
  - `__pycache__` directories are not copied; external directory links are skipped with a warning. Tasks without a workflow are unchanged.

## [2.14.124] - 2026-11-10

### Fixed

- **Profiles that workflows reference are protected and stay usable.** ([#1205](https://github.com/foolzzz/looper/pull/1205), issue #1179)
  - Profile usage gains `workflows`, the presets that select a Profile (custom roles included); deleting such a Profile is refused, and saving a workflow whose Profile was removed meanwhile fails with a conflict.
  - Editing a workflow role in a task keeps the Profile its workflow granted, even outside the project's allowed list; new role versions resolve it the same way. Tasks without a workflow are unchanged.

## [2.14.123] - 2026-11-10

### Fixed

- **Workflow delivery summary in channel notices; latest verdicts first; the model actually routed.** ([#1201](https://github.com/foolzzz/looper/pull/1201), issue #1197)
  - For tasks with a workflow, the code-generated delivery summary (`delivery_summary`) is appended, bounded to 1200 characters, to the Telegram and Lark completion notice and to the web-chat completion message, after their existing clips. Tasks without a workflow are unchanged.
  - Reviews and Verification keep the latest entries and list failed ones first, so a late failure is no longer dropped; a late review verdict is recorded in arrival order. Escalations appear as a short label, gate state and clipped reason.
  - A Cursor run on auto reports the model it was routed to (`routed_model`) as its reported model, in the delivery summary and in `runs.get` / `runs.list`.

## [2.14.122] - 2026-11-10

### Fixed

- **Profile fallback history and honest `api` model reporting.** ([#1203](https://github.com/foolzzz/looper/pull/1203), issue #1172)
  - A run records its whole profile fallback chain, in order, as `{from, to, reason}` entries in `metadata.fallback` (including a failed launch); `metadata.fallback_from` keeps the last hop's source. A handoff from an older Planner session carries no fallback metadata.
  - The `api` runtime reports a model (`model_reported`) only when the model itself reported one; a gateway alias is no longer shown as the reported model (null otherwise). `runs.list` follows the same rule as `runs.get`.
  - The verification checkout no longer copies `.pyc` files from any declared runtime path (not only from the virtualenv), so bytecode of another worktree's code is not reused.
  - Runs without fallbacks are unchanged.

## [2.14.121] - 2026-11-10

### Fixed

- **Workflow verification checkout and write guard.** ([#1189](https://github.com/foolzzz/looper/pull/1189))
  - The private verification checkout gets read-only copies of the ignored runtime files a project declares (`workspace_links` and the new `verification_paths`, at most 20; new nullable `projects.verification_paths` column, added once by `ensure_schema`); virtualenv paths are relocated to the checkout.
  - The guard records writes to tracked sources while the verifier runs (inotify or kqueue), so a change that is restored is still detected; monitoring failures fail closed and are not retried through a profile fallback.
  - The seed manifest no longer points at the developer repository; verification runs are not kept and cannot be re-attached after a control-plane restart.
  - Tasks without a workflow verification role are unchanged.

## [2.14.120] - 2026-11-10

### Fixed

- **Process record follow-ups.** ([#1195](https://github.com/foolzzz/looper/pull/1195))
  - The result of a completed or failed workflow task ends with a code-generated summary (at most 1200 characters) of actual roles, runtimes and models with fallbacks, review rounds, verification outcomes and escalations, plus a pointer to the full record; it is also stored as `process_record.delivery_summary`.
  - The reported model follows the Runs API rules (Cursor shows its display model; runtimes without report evidence no longer show the requested model).
  - The stored record and the `looper_tasks` text view reserve a budget per section, repeated ordinary runs share a counted `Runs` entry, and the safety line and omitted count always survive truncation.
  - A dashboard chat task with phase notices skips the generic plan line.
  - Tasks without a workflow are unchanged.

## [2.14.119] - 2026-11-10

### Fixed

- **Review panel follow-ups.** ([#1192](https://github.com/foolzzz/looper/pull/1192))
  - A workflow with a review panel no longer reviews its verification step through `review_all` or an explicit review; a workflow without a panel keeps the ordinary review rules.
  - The `looper_tasks` compact task view shows each panel seat's verdict (pass, fail or pending), blocking and suggestion counts, up to five bounded findings and adjudication reasons.
  - The Pipeline card shows panel findings (member, level, location, text) instead of `[object Object]`, and `on: completed` edges stay on the work node in the Pipeline layout.
  - A work result saved before review panels still gets the developer runtime check, using the developer's last run record.
  - Tasks without a workflow are unchanged.

## [2.14.118] - 2026-11-10

### Added

- **Workflow phase broadcasts and the delivery process record.** ([#1193](https://github.com/foolzzz/looper/pull/1193))
  - With `phase_notices`, a workflow task sends one code-generated line per phase to its channels: plan created, review round, verification start and result, escalation and blocked condition. The plan-created line replaces the count-based decomposition message.
  - A completed or failed workflow task stores a process record (roles, requested and reported models, fallbacks, review rounds, verification, escalations) in `tasks.process_record`, shown on the task page and in the task tools; its result text points to the task page.
  - Database: `tasks.process_record`, migrated on start. Tasks without a workflow are unchanged.

## [2.14.117] - 2026-11-10

### Added

- **Review panel built on dependency conditions.** ([#1183](https://github.com/foolzzz/looper/pull/1183))
  - A workflow `review_panel` gives each step needing review one parallel review step per member and an `accept_when` condition over them, evaluated by the dependency-condition evaluator. Suggestion findings do not block, late verdicts are journaled and a late blocker reopens the step.
  - Findings carry `blocking` or `suggestion` severity and are merged per issue. With `adjudication`, the Planner may downgrade a blocking finding with a reason. Developer and reviewers must use different runtimes, and every seat reviews the same frozen commit.
  - Database: `task_steps.accept_when` and `reviews`, step kind `review`, journal kinds `review_round`, `late_review` and `review_adjudicated`, and stored presets with a panel get `distinct_reviewer_runtime` true; migrated on start. Tasks without a workflow panel are unchanged.

## [2.14.116] - 2026-11-10

### Added

- **Workflow rules: verification guard, verification round cap and escalation when exhausted.** ([#1182](https://github.com/foolzzz/looper/pull/1182))
  - A verification step must not change code: reported changes, a moved HEAD or changed status, contents or index fail it with `verification_changed_code`, the baseline is restored, and in git the check runs in a private checkout. Only a reviewed repair, with new verification depending on it, may follow.
  - Verification steps must depend on a work step and need no review unless requested. After the workflow's `max_rounds` failed verifications, retry is off and new verification needs a new gate.
  - With `escalate_on_exhaustion`, exhausted attempts allow only replan or fail, and a replan must add a new user gate that the Planner cannot cancel. Gates carry a `purpose`.
  - Database: `task_user_gates.purpose` and the journal kinds `verification_round` and `escalation`, migrated on start. Tasks without a workflow are unchanged.

## [2.14.115] - 2026-11-10

### Added

- **Workflow presets in the dashboard, the Manager, project defaults and config transfer.** ([#1181](https://github.com/foolzzz/looper/pull/1181))
  - Settings → Workflows lists, edits (JSON) and deletes presets, with a confirmation on delete. The task form chooses a workflow, preselects the project's default, summarizes the preset and shows its fixed Profiles read-only; task details show the workflow. Project Execution settings choose `default_workflow`, which the v1 projects API also accepts (`null` clears it; an unknown key is a 400 error).
  - The Manager lists workflow keys and names when presets exist, offers those keys and `none` in `looper_task_create`, and names the workflow in its confirmation. `looper_projects` can update `dependency_conditions` (`on`, `off`, or null to inherit), and project get and list return it.
  - Configuration export and import carry `workflows`, each project's `default_workflow` and dependency conditions. Profile references are names in the file; the same key is replaced, invalid definitions are skipped with a reason, and missing Profile bindings are cleared with notes. Importing workflows needs operator identity.
  - Tasks and projects without a workflow are unchanged.

## [2.14.114] - 2026-11-10

### Fixed

- **Drain serve test no longer times out on loaded CI runners.** ([#1184](https://github.com/foolzzz/looper/pull/1184))
  - Test-only: `tests/test_drain_serve_db.py` waits up to 120 seconds for both steps to be dispatched, holds the restart Worker for 180 seconds, and reports the dispatched step ids and the serve log tail on timeout; `tests/test_kept_detach_serve_db.py` matches its fake CLI anchor independently of the hold duration. No production change.

## [2.14.113] - 2026-11-10

### Added

- **Workflow presets: operator-defined workflows snapshotted into tasks.** ([#1176](https://github.com/foolzzz/looper/pull/1176))
  - Operators store named workflows (role profiles, fixed work and review roles, task-level execution rules, Planner instructions) through the operator-only `workflows` operations (`list`, `get`, `put`, `delete`) and the generated `loopercli workflows` commands. `loopercli create --workflow <key>` (or `none`) and the `workflow` field of task creation select one.
  - A task keeps an independent snapshot taken at creation. Workflow roles become task roles (`via: workflow`) that the Planner cannot redefine; the review-all, dependency-conditions, retry-limit, user-gate and budget settings overlay the project's for that task; the Planner's task section and reply contract state the workflow.
  - New `workflows` table, `projects.default_workflow`, `tasks.workflow` and the `workflow` task-role origin, added by an automatic startup migration. Tasks created without a workflow are unchanged.

## [2.14.112] - 2026-11-10

### Changed

- **Pipeline view draws AND/OR dependency conditions.** ([#1177](https://github.com/foolzzz/looper/pull/1177))
  - A plain AND stays a straight edge. Any other `ready_when` gets a join node labelled all, any or k of n, edges labelled completed or passed, and a state shown as text and icon. Plans without conditions render as before.
  - Step, gate and wait cards show the condition as text. Dashboard only: no API, schema or server change.

## [2.14.111] - 2026-11-09

### Added

- **Pipeline step dependencies: composable AND/OR conditions.** ([#1171](https://github.com/foolzzz/looper/pull/1171))
  - With the per-project `dependency_conditions` switch on (off by default), a Planner may give work, gate and wait steps a `ready_when` condition: nested `all_of`, `any_of` and `k_of` over steps that are completed, verified or passed. Readiness is decided in code (satisfied, pending, unsatisfiable); replans keep started steps' conditions.
  - A step that can no longer start gets a Planner chat turn (`none`, `add_steps` or `replan`) and a `condition_blocked` journal entry. This also covers plain `depends_on` on a skipped or missing step, in every project.
  - Task detail and the Manager's views carry `ready_when` and `ready_state`; the Settings form gains the switch.
  - Additive schema change: nullable `task_steps.ready_when` and `projects.dependency_conditions`, and the `condition_blocked` journal kind, added by `ensure_schema`.

## [2.14.110] - 2026-11-09

### Added

- **Agent Profile fallback chains and the model actually used.** ([#1170](https://github.com/foolzzz/looper/pull/1170))
  - An Agent Profile may name one fallback profile (acyclic, at most three hops, same roles). A Planner follows it on a profile configuration error; a Worker or Reviewer also on a launch failure, within the same step attempt and without consuming a retry. The no-model-event detection exists but is off for every shipped runtime. Each switch is journaled (`profile_fallback`) and recorded on the next run.
  - `runs.get` and `runs.list` add `model_requested` and `model_reported`; an unreported model stays null.
  - Profile API, config export/import and the Settings form carry the fallback. A profile that is a fallback target cannot be deleted.
  - Additive schema change: nullable `agent_profiles.fallback_profile_id` and the `profile_fallback` journal kind, added by `ensure_schema`.

## [2.14.109] - 2026-11-06

### Added

- **`loopercli` creates, starts, stops and deletes tasks with short commands.** ([#1165](https://github.com/foolzzz/looper/pull/1165))
  - `loopercli create --requirement "…" --project NAME` creates a ready task and prints its id; `--start` starts it at once. `--title` defaults to the requirement's first line, shortened to 60 characters.
  - `loopercli start TASK` starts a ready task or continues a stopped, failed or cancelled one from its saved plan; a running task succeeds unchanged and a completed task is refused.
  - `loopercli delete TASK` deletes a ready, stopped, failed, cancelled or completed task and its workspaces (its result branch stays) and refuses a running task. It uses the usual confirmation flow: a client token gets a confirmation id for `loopercli confirm`.
  - The `create` help is written for a CLI user. The `tasks.delete` description in the API document now names the states it accepts. No server behavior change.

## [2.14.108] - 2026-11-06

### Changed

- **Server log lines name the task, and Planner resumes and system suspends are logged.** ([#1166](https://github.com/foolzzz/looper/pull/1166))
  - Observability only. The Worker and Reviewer "dispatching", "starting run", "run started" and "waits" lines say `worker` or `reviewer` and add `task=<parent task id> step=<step id>`; the "waits" wording changed, so filters on the old text need an update.
  - A Planner resumed from a saved plan logs one INFO line with its task id and the steps re-dispatched, runs adopted and decisions resumed.
  - The server logs one WARNING when the wall clock jumped ahead of the monotonic clock by more than 60 s (the system was suspended).

## [2.14.107] - 2026-11-06

### Added

- **A local gateway endpoint lets other Anthropic clients on this machine use OpenAI Chat models.** ([#1160](https://github.com/foolzzz/looper/pull/1160))
  - Off by default. When enabled in Settings → Local gateway (or `/api/v1/gateway/*`), the local proxy serves `/gw` on 127.0.0.1 only, behind a local key stored owner-only, for operator-defined model aliases of enabled API-key `openai-chat` models; browser (`Origin`) and foreign-`Host` requests are refused. Requests are recorded when recording is on.
  - `loopercli gateway-env --alias NAME` prints the client environment for `eval`.
  - `ensure_schema` adds a `gateway_aliases` table once. The `looper-config/v4` document gains an optional `gateway.aliases` section; importing aliases needs an operator token.
  - For translated Claude Code runs the launch environment also sets `ANTHROPIC_MODEL`.

## [2.14.106] - 2026-11-06

### Added

- **The dashboard shows cache hit rates for model requests.** ([#1159](https://github.com/foolzzz/looper/pull/1159))
  - Run cards, the per-model task cost table and recorded request rows show cache hit (`cache_read / (input + cache_read + cache_write)`); translated request rows also show **prefix reuse**, the unchanged share of the previous prompt, so a broken prefix can be told apart from a provider cache miss.
  - The per-model task costs gain four fields (`cache_reported_runs`, `cache_missing_runs`, `cache_hit_prompt_tokens`, `cache_hit_read_tokens`), summed over runs with complete prompt usage only.

### Changed

- Translated responses omit the cache token counts of `usage` when the upstream did not report cache fields (they were reported as `0`), and the gateway log's `prefix_pct` is now based on estimated prompt tokens of the previous prompt. ([#1159](https://github.com/foolzzz/looper/pull/1159))

## [2.14.105] - 2026-11-06

### Added

- **Claude Code roles can use OpenAI-protocol (chat) models through the local gateway.** ([#1153](https://github.com/foolzzz/looper/pull/1153))
  - An Agent Profile may pair the native Claude Code runtime with an `openai-chat` model (API-key providers, native launcher only). Manager, Planner, Worker, Reviewer and consult runs go through a translating route of the local proxy, with request recording on or off; when the gateway is unavailable the run is refused with a reason, with no direct fallback.
  - Models get an optional `chat_dialect` (`generic`, `openai`, `deepseek`, `moonshot`, `zhipu`, `qwen`, `vllm`, `minimax`, `ark`, `openrouter`), defaulting by vendor. `ensure_schema` adds a nullable `chat_dialect` column to `llm_models` once.
  - Translated runs pin the route and gateway safeguards in a private settings file; translated streams report an estimated input size at `message_start`.
  - The dashboard shows **via local gateway** and a Chat dialect selector; the Manager's model tools gain `chat_dialect`; a new `gateway` self-check covers the local gateway.

## [2.14.104] - 2026-11-06

### Changed

- **Model request recording is on by default and bounded by age and size.** ([#1145](https://github.com/foolzzz/looper/pull/1145))
  - Recording is on for eligible API-key runs, including upgrades that never stored the recording switch. An explicit off stays off; Claude subscription (OAuth) recording stays off by default.
  - Settings → Request recording controls retention (default 7 days, 1–90) and capacity (default 2048 MiB, 256–65536), shows the recorded size and offers confirmed deletion. The Manager's `looper_settings` tool gains the `llmrec` action to read and change the two limits after user confirmation.
  - Hourly cleanup expires over-age requests and unreferenced parts even when recording is off, then evicts the oldest requests by recorded byte budget down to 90 % of the cap, without locking the recording tables or running `VACUUM FULL`. It also removes expired route files.
  - New operator-only `llm_requests.purge` (`task_id`, `agent_id` or `all`); Manager cleanup also removes the Manager's recorded requests. The `llmrec` self-check shows recorded size against the cap.
  - `ensure_schema` adds and backfills a `stored_bytes` column on `llm_requests` and `llm_request_parts` once.

## [2.14.103] - 2026-11-05

### Added

- **The local model proxy has a translating route kind: Anthropic Messages in, OpenAI Chat Completions upstream.** No user-visible entry point yet; routes come from the next change, and existing recording routes are not translated. ([#1147](https://github.com/foolzzz/looper/pull/1147))
  - Streaming and non-streaming requests are translated and the responses translated back. Requests are byte-stable across turns so automatic prefix caching keeps hitting; upstream cached-token usage is mapped to the Anthropic cache-read fields.
  - A typed per-model chat dialect table covers provider differences (reasoning field and replay, max-token field, rejected parameters, usage fields).
  - The proxy answers the Claude Code probe and the model list locally; `count_tokens` answers 404 `not_found_error`.
  - Recorded translated requests carry a new nullable `translation` column in `llm_requests`, added by `ensure_schema` to existing databases.

### Changed

- The recorder route format is now 4, so a running recorder that reports format 3 is treated as outdated. Chat Completions usage on existing recording routes now reads `cache_write_tokens` from the prompt-token details when present (it was always 0).

### Fixed

- Ending a kept run no longer returns early when the child's state file says it exited; it waits for the keeper process itself to finish shutting down (up to 10 seconds).

## [2.14.102] - 2026-11-05

### Added

- **`looper serve` logs how long each startup step takes.** Observability only; no change to the startup order. ([#1149](https://github.com/foolzzz/looper/pull/1149))
  - One INFO line, `startup steps: name=seconds ... total=seconds`, follows "HTTP server listening". Steps that are skipped are not listed.
  - The server status gains an optional `startup_steps` object, and `looper service upgrade` copies it into the upgrade report when present.

## [2.14.101] - 2026-11-05

### Fixed

- **A control-plane upgrade measures `--turns-timeout` from when only turns block.** Behavior change in `looper service upgrade`. ([#1148](https://github.com/foolzzz/looper/pull/1148))
  - The turns timeout used to run from the start of the drain, so a non-keepable run that finished after more than `--turns-timeout` made `--no-force` cancel the deployment at once while any Manager or Planner turn was still running. It now runs from the first drain status with no non-keepable run waiting, resets if one reappears, and is capped by `--drain-timeout` overall.
  - The upgrade report gains `turns_wait_seconds`.

## [2.14.100] - 2026-11-05

### Added

- **Request recording now covers resident agents and the in-process API runtime.** No change while recording is off. ([#1137](https://github.com/foolzzz/looper/pull/1137))
  - The Manager, a task's Planner and consults attach a recording route when they run on Claude Code. The Manager and the Planner reuse one route per agent while its upstream, runtime type, provider and model stay the same, so the resident process does not restart from turn to turn; requests made while no turn is bound keep `record_id` NULL and carry `after_record_id`.
  - The in-process API runtime records through the session's model target.
  - Codex, OMP, Pi and DSH are not routed, because a loopback URL would change the requests they send; they, Grok, Cursor and the TTADK runtimes stay `skipped`/`not_covered` with a stated reason.

## [2.14.99] - 2026-11-05

### Fixed

- **Recording proxy hardening, so that turning request recording on changes nothing for a model call except that it is recorded.** No change while recording is off. ([#1138](https://github.com/foolzzz/looper/pull/1138))
  - Upstream URLs: a query string on the configured upstream is kept and merged with the request's; a same-origin `Location` redirect is rewritten to a `/r-origin/<route>` path so the follow-up request stays on the recording route.
  - Proxies and TLS: `NO_PROXY`/`no_proxy` always gain `127.0.0.1`, `localhost` and `::1` (a lone `*` stays as it is, and an explicitly empty lowercase value overrides the uppercase one); relative TLS trust paths are resolved against the agent's working directory.
  - Gzip: concatenated and zero-padded gzip responses are decoded in full for capture; a truncated stream or an unknown content-block delta is marked instead of being stored as complete.
  - Timeouts: the upstream read timeout of 600 seconds is removed.
  - Stable port: a port that cannot be bound is no longer replaced by another one; the proxy fails and the controller retries the same port. A proxy whose writer has stopped answers health with 503 and is replaced on the same port.
  - Self-check and reads: the `llmrec` check reads the setting with the database URL when no controller is running and reports `write_errors`; `llm_requests` reads fetch only the stored parts a request references; NUL characters in recorded events are kept as `\u0000` and the event is marked `body_sanitized`.

## [2.14.98] - 2026-11-06

### Added

- **Dashboard viewer and JSONL export for recorded model requests.** Each run card on an agent's history page gets a "Model requests" section with a request viewer (system prompt, tools, messages with a divider at the first new message, parameters, headers with redacted values marked, assembled response, gaps and outcomes); requests after the turn ended appear under the run they follow. Settings → Request recording asks for confirmation before recording is turned on and shows the proxy port and counters. New operator-only `llm_requests.export` (at most 50 full requests per page, `after_id`/`next_after_id` cursors; task, agent, record or `since` scope) and `loopercli llm-requests export --out FILE`, which writes a header line and one request per line as JSONL (mode 0600, never overwrites a file); the dashboard offers the same export per run, agent and task. `llm_requests.get` gains `new_from_index` and `route`. No database change. ([#1139](https://github.com/foolzzz/looper/pull/1139))

### Changed

- A model request whose stored body part is missing now fails with `internal` (HTTP 500) naming the request, instead of returning a partial body. ([#1139](https://github.com/foolzzz/looper/pull/1139))

## [2.14.97] - 2026-11-06

### Added

- **Opt-in recording of the model requests of Claude Code Workers and Reviewers through a local recording proxy.** Off by default: the global switch `llmrec.enabled` (and `llmrec.include_oauth` for Claude subscription runs) applies to runs launched afterwards. A long-lived Looper process per runtime root listens on 127.0.0.1, forwards each request unchanged to the real upstream through a per-process route (`ANTHROPIC_BASE_URL` is the only binding value rewritten; `127.0.0.1` is added to `NO_PROXY`, and `ENABLE_TOOL_SEARCH=true` is set for `api.anthropic.com` unless already set) and records the exchange off the forwarding path into three new tables (`llm_request_routes`, `llm_request_parts`, `llm_requests`; one additive upgrade named `llm_requests`). Credential headers and cookies are never stored; bodies are stored as sent. Recording failures never fail a request; they are marked `record_gap`, counted and shown by a new `llmrec` self-check. If the proxy is unavailable at launch the run goes direct and is marked `bypassed`; other runtimes, Managers, Planners and TTADK are `skipped` (`not_covered`). Operator-only API and CLI: `llmrec_settings.get/update`, `llm_requests.list/get`; the dashboard gains Settings → Request recording. New dependencies `h11` and `truststore`. With recording off, records, commands and environments are unchanged. ([#1120](https://github.com/foolzzz/looper/pull/1120))

## [2.14.96] - 2026-11-05

### Fixed

- **Disabled providers: a config import no longer switches an Agent Profile to one, and the disable warning stays in the caller's scope.** Follow-ups of provider enable/disable (issue #1116). (1) A config import now refuses to create an Agent Profile on, or switch one to, a model of a disabled provider (the same check as creating or updating a profile, now one shared helper); an edit that keeps the profile's current model stays allowed. (2) Disabling a provider as a scoped (own-scope) Manager now lists only that Manager's own usage of the affected Agent Profiles in the warnings, not other Managers' tasks, sessions or templates. (3) Disabling the provider of the built-in profile `claude-code/opus` also reports explicit selections of it, joined to the fallback warning in one line. (4) Dashboard: the profile list in the role editor marks a profile whose provider is disabled with "· provider disabled". No change while every provider is enabled, no schema change. ([#1130](https://github.com/foolzzz/looper/pull/1130))

## [2.14.95] - 2026-11-05

### Fixed

- **Project-scoped Managers: no out-of-scope task names, an empty scope survives export, honest project-delete impact.** Follow-ups of the projects task scope. (1) The workspace check of a new task (Manager `tasks.create` and the shared task-create path) no longer names tasks outside the Manager's scope: it takes the Manager's task filter (owner and projects), and an out-of-scope task running in the same repository is anonymous (no id, name or status), counted as "N other task(s) running in this directory" (Chinese: "另有 N 个范围外任务正在此目录运行"); before, only tasks of another Manager were anonymous and the wording said "of another Manager". (2) A Manager exported after all its projects were deleted (`scope_projects: []`) now imports: the importer lets that closed, empty scope through; every other path, including the API and the Manager tools, still requires 1 to 20 project ids. (3) Deleting a project names the Managers scoped to it in the answer, also to a scoped caller (before, a scoped caller saw "other Managers"), and the dashboard project-delete confirmation shows the server's impact text and confirms in the server's session instead of its fixed "and its N tasks" line. (4) The overview attributes running steps to the task's current project (read from the database), not the project at dispatch, so a moved task shows under the right project scope. (5) The Manager's per-message context no longer fails as a whole when the scope cannot be read: each section (projects, templates, ready tasks, open gates) reads the scope itself and degrades alone to its own "(could not be read)" line. No change for the all and own scopes, no schema change. ([#1131](https://github.com/foolzzz/looper/pull/1131))

## [2.14.94] - 2026-11-05

### Changed

- **A Custom provider is described by API format and one base URL, and model prices default to 0.** Dashboard: adding a Custom provider asks for an API format (Anthropic or OpenAI, from the registry's `limits.api_formats`) and one base URL instead of three protocol checkboxes. Anthropic saves an `anthropic-messages` endpoint (a trailing `/v1` in the typed URL is dropped, and the form says so); OpenAI saves `openai-responses` and `openai-chat` at that URL, or only one when the operator says the gateway serves only that API. A link switches to the per-protocol editor; editing a provider is unchanged. Add model now goes through `models.add_many`: an empty price becomes Looper's built-in price when it knows the model, otherwise 0 (counted as free); a typed price, including 0, is kept, and editing a model keeps its override semantics. Model rows show a zero price as "0 (free)". Server side, provider model listing now marks a listing as truncated when the endpoint reports more pages, and a transport or URL error on one endpoint no longer fails the others. No schema or API change, nothing model-visible. ([#1115](https://github.com/foolzzz/looper/pull/1115))

## [2.14.93] - 2026-11-05

### Fixed

- **A TTADK sign-in check that could not finish no longer refuses runs, and the doctor waits for it.** A TTADK sign-in check that timed out read as `check_failed` and a launch refused it, so a slow network refused runs although the operator was signed in. A launch now refuses only when TTADK is not found, not signed in, or the wrong tool; an unfinished check lets the run start, is logged as a warning and is noted as `ttadk_check` in the launch record (if TTADK cannot sign in, the run itself fails). `looper doctor` read the cached non-waiting value and could print a warning and exit 0 while TTADK was signed out; it now waits for the check, while the server's startup check and the HTTP status poll keep the non-waiting read. No schema or API change, nothing model-visible. ([#1126](https://github.com/foolzzz/looper/pull/1126), closes #1095)

## [2.14.92] - 2026-11-05

### Fixed

- **Dashboard startup warnings appear without a reload, and TTADK runtime cards give TTADK hints.** The advisory startup checks finish after the server listens, but the dashboard read them once, so a page opened right after a restart missed Claude and login warnings until reloaded. `system/status` now lists every advisory check from the start with the new status `pending` ("Startup check in progress") and replaces each as its probe finishes, and the banner and the Agent Profiles page re-read every 3 seconds while any check is pending. The login re-read on each status request skips checks that are still pending. On Settings → Agent Runtimes, an undetected TTADK row shows TTADK's own hint ("Install TTADK and sign in (`ttadk auth login sso`), then Re-detect.") instead of the native CLI install command, and `ttadk-codex` and `ttadk-cursor-agent` are listed as Not detected with Re-detect when TTADK was missing at the first start. Dashboard plus one additive value (`pending`) in the status `checks[].status` enum; no change to how checks run. ([#1123](https://github.com/foolzzz/looper/pull/1123), closes #1099 and #1108)

## [2.14.91] - 2026-11-05

### Fixed

- **Cursor runs show each message once, and each run has a private helper.** After Cursor's network retries, the discarded attempts' assistant text no longer reaches the task activity: text is held until a tool call or the result commits it, and `retry/starting` drops what was held. Native and TTADK Cursor runs now set a short private `TMPDIR` (`/tmp/looper-cur-<12 hex>`, 0700), created before launch and removed when the run ends, so Cursor's `worker-server` socket is no longer shared by concurrent runs in one working directory; Worker and Reviewer launches also copy the cached inputs into a fresh per-run directory. Manager and Planner turns keep a private `TMPDIR` for the session until its directory is reclaimed. Other runtimes are unchanged. The agent's shell commands inherit the new `TMPDIR`. ([#1119](https://github.com/foolzzz/looper/pull/1119), closes #1083)

## [2.14.90] - 2026-11-05

### Changed

- **The Agent Profile form asks for the model first.** Settings → Agent Profiles (and wherever the form is nested) now takes a model name (typed, or chosen from the names on enabled providers, each listed once), then its protocol, then one of the enabled providers that offer that model over that protocol, then a runtime. Built-in runtimes that cannot run the chosen model are disabled with the reason, and an incompatible runtime is switched to the first compatible one with a note. A typed name no enabled provider offers shows a message and a link to LLM Providers. Dashboard only: the saved body and the API (`runtime_id`, `model_id`) are unchanged, and nothing model-visible changes. ([#1118](https://github.com/foolzzz/looper/pull/1118))

## [2.14.89] - 2026-11-05

### Added

- **Disable and re-enable an LLM provider.** `provider_accounts.set_enabled` (built-in login providers too) switches a provider off without deleting anything: its endpoints, key, models, Agent Profiles and every selection stay, and a run that resolves to one of its profiles is refused at launch, through the check that refuses a missing API key, with a message naming the provider and how to enable it again. Creating an Agent Profile with a disabled provider's model, or switching a profile to one, is refused; disabling is never refused and warns where the provider's profiles are selected. One additive upgrade (`provider_enabled`) adds `llm_providers.enabled` (default true). The dashboard gets a switch and a Disabled badge on Settings → LLM Providers and a warning on affected Agent Profiles; `loopercli provider-accounts set-enabled` is generated; config transfer exports `enabled: false` only for a disabled provider. Model-visible: the Manager's `looper_providers` lists `enabled` and its `update` takes it. ([#1113](https://github.com/foolzzz/looper/pull/1113))

## [2.14.88] - 2026-11-05

### Added

- **Fetch a provider's model list and add the models the operator picks.** For an API-key provider, `provider_accounts.fetch_models` asks each endpoint for its models with the stored key (OpenAI formats: `GET <base_url>/models` with a Bearer key; Anthropic: `GET <base_url>/v1/models` with `x-api-key`, retried once with a Bearer key, following pagination) and answers per endpoint the models or a typed problem; the key is never logged or returned, and a failure blocks nothing. `models.add_many` registers the ticked models in one transaction: a price left out is the built-in price when Looper's table knows the model name, otherwise 0 (counted as free), and an already registered model is skipped. The registry limits gain `api_formats`. The dashboard shows the fetched checklist after Add provider succeeds for an API-key provider (nothing is added without a tick), and every API-key provider row gets Fetch models. Both operations appear as generated `loopercli` commands; the Manager tools, `models.create`, config transfer and channels are unchanged. ([#1112](https://github.com/foolzzz/looper/pull/1112))

## [2.14.87] - 2026-11-05

### Changed

- **A Cursor run is retried once when its CLI gives up after reconnecting.** When Cursor's CLI exits without a result and its stderr names `RetriableError: WritableIterable is closed` (also when TTADK exits 0), Looper starts a fresh process once: Worker and Reviewer runs reuse the same prompt and input directories, Manager and Planner turns resume the recorded chat with the same turn. The run records a `cursor_run_retry` event, and the Planner and Worker activity shows "Cursor's CLI gave up after reconnecting; retried once". A second failure keeps both stderr tails in the error. Other failures, stops, cancellations, timeouts and missing logins are not retried. ([#1104](https://github.com/foolzzz/looper/pull/1104))

## [2.14.86] - 2026-11-05

### Changed

- **The Agent Runtimes page shows the new rows and runtime.** TTADK rows (`ttadk-codex`, `ttadk-cursoragent`) are listed with their row name and a TTADK badge, the Cursor Agent card says its runs use the operator's own Cursor login and `HOME`, so the personal Cursor and Claude Code configuration applies and cannot be turned off, and the top banner now also shows the `cursor_login` and `ttadk` doctor failures. The Agent Profile runtime dropdown pairs a model with a runtime by the authentication kinds that runtime's launcher accepts. Dashboard only; `loopercli` and the Manager's tools need no change. ([#1107](https://github.com/foolzzz/looper/pull/1107))

## [2.14.85] - 2026-11-05

### Added

- **A scenario Manager can own a set of projects.** The new task scope `projects` (with `scope_project_ids`, 1 to 20 projects, and `tools = tasks`) lets a Manager list, read, supplement, instruct, control and cancel every task of those projects, whoever created it, and create tasks only there; anything else answers `forbidden`. Its per-turn `Projects`, `Ready tasks` and `Open gates` sections and `/gates` follow the same filter, and its templates must target its projects. Deleting a project removes it from every scope and the confirmation names the affected Managers; a Manager left with no project sees and creates nothing and says so. Settings → Managers offers "Projects" with a project picker, and config export/import carries the scope by project name. A named upgrade adds `managers.scope_project_ids` and its constraints. Managers with `all` or `own` are unchanged. ([#1103](https://github.com/foolzzz/looper/pull/1103))

## [2.14.84] - 2026-11-05

### Changed

- **A source-checkout upgrade builds the dashboard before it stops the service.** When the plan rebuilds the dashboard, the upgrade now exports the target commit's `web/` sources (with the fingerprint hook the build needs) into a temporary directory next to `web/dist`, runs `npm ci` and the build there, checks `index.html` and records the web fingerprint while the service keeps serving. A failing build aborts the upgrade before the drain and the stop, with nothing changed. The stopped interval only holds the git fast-forward, the dependency sync and the swap of the already built `web/dist`. The upgrade report gains `prepare_seconds` next to `gap_seconds`. Wheel installs are unchanged. ([#1100](https://github.com/foolzzz/looper/pull/1100))

## [2.14.83] - 2026-11-05

### Changed

- **`looper serve` listens sooner.** Startup had grown to about 45-55 s before the HTTP server listened, because every runtime CLI was probed one after another and the advisory startup checks ran one after another before listening. `register_found_runtimes` now probes every runtime type at the same time (each probe bounded by its adapter's own subprocess timeouts) and writes the rows afterwards in adapter/launcher order, so the registered rows are the same for the same probe answers; it logs `probed runtime <type> in <s> s` per probe and the total. The advisory checks (Claude, the Codex, Grok and Cursor logins, TTADK, lark-cli, git, projects root) run concurrently in a background task right after the HTTP server listens and log their problems as before; the database check still runs before serving. The listening log line gives the seconds since process start. Until the advisory checks finish, `system/status` reports only the database check under `checks`; it then reports all of them. ([#1093](https://github.com/foolzzz/looper/pull/1093))

## [2.14.82] - 2026-11-05

### Added

- **Extra senders for one chat binding.** A native chat binding can admit people who are not on the bot's sender allowlist, in that chat only. `manager_chat_bindings` gains `allowed_senders` (Lark open_ids or Telegram user ids, at most 100, checked against the bot type's id format) with an additive upgrade named `chat_binding_senders`. A message in exactly that `(channel_id, chat_id)` is admitted when its sender is on the bot's allowlist or on the binding's extra senders; anywhere else the extra senders are refused and recorded as refused senders, as before. One route decision serves admission and delivery. Moving a binding to another Manager without giving `allowed_senders` clears them. `manager_chat_bindings.put` takes `allowed_senders`, `list` returns them, and Settings → Managers shows and edits them. ([#1090](https://github.com/foolzzz/looper/pull/1090))

## [2.14.81] - 2026-11-04

### Added

- **Cursor Agent through TTADK.** The runtime `ttadk-cursor-agent` (`rt-ttadk-cursor-agent`, launcher TTADK, type `cursor-agent`) runs Cursor's CLI as `ttadk code -t cursor-cli --skip-check -- …`, so TTADK counts the work like the Codex runs; capabilities, roles and the stdin instructions are the native runtime's. It is registered when `ttadk` and `cursor-agent` are on PATH and used only when an Agent Profile selects it. TTADK runs `agent` for `cursor-cli`, so Looper puts a shim named `agent` first on the run's own `PATH`: it runs the resolved `cursor-agent`, refuses to run without Looper's Cursor directories and unsets `TTADK_JWT_TOKEN`. A launch is refused (`WRONG_TOOL`) when TTADK's settings make `cursor-cli` run another command. The sign-in check for `cursor-cli` runs with the shim and throwaway Cursor directories and a 45 s timeout; launches wait for it, status views read the cached result and refresh in the background (new state `checking`, a warning). A run without a `result` event fails whatever `ttadk` exits with, and TTADK's non-JSON stdout preamble is dropped. ([#1085](https://github.com/foolzzz/looper/pull/1085))

## [2.14.80] - 2026-11-04

### Changed

- **The Chat page lists loopercli conversations as their own group.** Conversations opened through the client API (`loopercli chat`) are stored like dashboard chats (channel `web`) and used to show under "Dashboard chat" with nothing marking them. `chat.list_sessions` now returns, per conversation, the API client that opened it (from `chat_threads.client_id`, its name from `api_clients`, the id when the client row is gone; null otherwise), and `operator_chat.sessions` carries it as `client`. The conversation list shows such conversations in a group `loopercli` right after "Dashboard chat", each with `via <client name>`. Stored messages, their channel, the client API and Lark/Telegram are unchanged. ([#1087](https://github.com/foolzzz/looper/pull/1087))

## [2.14.79] - 2026-11-04

### Added

- **Cursor Agent for the Manager and Planners.** The `cursor-agent` runtime gains the `resident_session` and `resume` capabilities, so a Cursor Agent Profile can be chosen for the Manager and Planners as well as Workers and Reviewers. Each Manager or Planner session keeps one Cursor chat under `<runtime_root>/.local/cursor-agent/sessions/<owner>/` (own `config/` and `data/`), and each turn runs `cursor-agent -p … --resume <chatId>` in the same working directory. Looper's instructions travel on stdin: the first turn sends the `<looper_instructions>` block, a resumed turn only the prompt. The session records the instructions' hash, chat id and working directory as soon as Cursor reports the chat id, so a turn interrupted by a restart still resumes that chat. When the instructions change, the session goes through the session switch (a handoff turn on the old chat, then a new chat with the new instructions and a resume brief); the old chat is removed only after the new session's first turn completed. An existing built-in `rt-cursor-agent` row gets the new capabilities at startup. ([#1086](https://github.com/foolzzz/looper/pull/1086))

## [2.14.78] - 2026-11-04

### Fixed

- **The Tasks page's Running filter lists tasks whose Planner is working.** The filter matched `status == "running"` exactly, so tasks holding the Planner's own statuses (`planning`, `executing`, `verifying`, `stopping`) did not appear under it, and its chip had no count. `running` now covers `assigned`, `running`, `planning`, `executing`, `verifying` and `stopping` in the task list (`status=running` in the API), and the per-filter counts sum them, each task counted once. ([#1088](https://github.com/foolzzz/looper/pull/1088))

## [2.14.77] - 2026-11-04

### Added

- **The native `cursor-agent` runtime for Workers and Reviewers.** The runtime `Cursor Agent` (`rt-cursor-agent`, registered when `cursor-agent` is on PATH; capabilities `run`, `mcp`, `add_dirs`) runs each Worker and Reviewer as one headless Cursor CLI process with the operator's Cursor login (`cursor-login` provider) and a run directory of Looper's own. Looper's instructions travel on stdin in a `<looper_instructions>` block. Cursor runs keep the operator's `HOME`, so the operator's personal Cursor and Claude Code configuration applies and cannot be turned off; the runtime type reports it as `loads_operator_config` and the launch record as `personal_config`. `LOOPER_MCP_MAX_WAIT_SECONDS` caps `wait_seconds` of `looper_room_inbox` (50 for Cursor runs, with a note in the tool description). The Manager and Planners cannot run on it yet. ([#1078](https://github.com/foolzzz/looper/pull/1078))

## [2.14.76] - 2026-11-04

### Changed

- **Project → Settings: English copy and clearer directory controls for the move.** The "Move directory" section is in English like the rest of the page. With `[projects] root` set, the target field says `Leave empty for a new directory under <root>` (the server picks the first free `<root>/<name>`, `<root>/<name>-2`, …); without a root it says `/absolute/path` and Preview stays disabled while the field is empty. The description says that anything in progress blocks the move, and the "Default directory" field now says that it changes the stored path only and files stay where they are. Dashboard only; no backend change. ([#1081](https://github.com/foolzzz/looper/pull/1081))

## [2.14.75] - 2026-11-04

### Added

- **Move a project's directory together with its files.** The new operation `project_admin.preview_move_dir` / `project_admin.move_dir` (also the Manager's `looper_projects` action `move`, and a directory move with preview and confirmation in Project → Settings) renames the directory on the same filesystem, leaves a symbolic link at the old path (unless `link_old` is false), repairs git worktrees, and rewrites the project's directory, the command and agent schedules under it and the recorded worktree paths in one transaction. It is high risk, so it asks for confirmation first, and it refuses before touching anything when the target exists, is relative, inside the old directory or on another filesystem, when the directory is a symbolic link or a submodule checkout, or when a task, command schedule run or gate is in progress. Operator notes move along when their checkout moves. Existing databases gain a `project_activity` table once. Changing a project's directory through `update` still changes only the stored path. ([#1075](https://github.com/foolzzz/looper/pull/1075))

## [2.14.74] - 2026-11-04

### Added

- **A built-in provider for the operator's own Cursor login.** The new OAuth provider `cursor-login` (`prov-cursor-login`) stands for the Cursor login already on the server's machine, and a check says whether it can run: `cursor-agent status --format json` with the operator's `HOME`, throwaway Cursor configuration and data directories, no API key or token, a 20 s timeout and a 30 s cache. Looper never reads the keychain or a credential file. Settings → LLM Providers shows the login's state, `looper doctor` and `/api/v1/system/status` gain a `cursor_login` check (skipped while no Agent Profile uses it), and existing databases are widened once to admit the vendor. No runtime uses the provider yet; the Cursor Agent runtime comes later. ([#1072](https://github.com/foolzzz/looper/pull/1072))

## [2.14.73] - 2026-11-04

### Added

- **A configured projects root gives every new project its own directory.** The new file-only ops setting `[projects] root` (an absolute path) makes a project created without a directory get `<root>/<safe name>`, created on create (a collision gets a suffix, an existing directory there is used as is, and a directory the create made is removed if the create fails). The Manager no longer asks for a new project's directory, the dashboard's New project can leave the directory blank, config import assigns one, and `projects.list` carries `projects_root`. The service logs the root and a self check warns when it is not a writable directory. With the setting unset nothing changes. ([#1069](https://github.com/foolzzz/looper/pull/1069))

## [2.14.72] - 2026-11-03

### Fixed

- **A prompt blocked by an organization's hook fails the turn at once.** When Claude Code answers a prompt with the system event `UserPromptSubmit operation blocked by hook: <reason>`, the Manager, Planner and Worker turn now fails immediately with that reason and a note that it is the organization's policy, instead of a repair turn and a misleading "no json fenced block" error. The echoed prompt is dropped from the event before callbacks and run records see it. A blocked Planner fails its plan without a model-written vault closeout. ([#1070](https://github.com/foolzzz/looper/pull/1070))

## [2.14.71] - 2026-11-01

### Fixed

- **Kept-run validation fixes.** The `CONTROL_PLANE` upgrade report adds `ended_at_start` (a nonzero count raises the P1 alert) and `cut_turns` (Manager and Planner turns cut at the deadline, with `agent_id` and `role`); the `kept_runs` check also fires on runs ended at startup. On systemd, `KillMode` is read from `systemctl --user show`, so drop-ins count, and an incompatible unit gets a `FULL` plan with only the reinstall reason. Keeper mode stays `off` by default. ([#1066](https://github.com/foolzzz/looper/pull/1066))

## [2.14.70] - 2026-11-01

### Changed

- **The Agent API bridge reconnects and retries for kept runs.** The MCP entry of a kept run now sets `LOOPER_AGENT_RECONNECT_SECONDS=120` (configurable up to 600). `looper mcp-server` then retries refused connections and HTTP 503 with an integer `Retry-After`, since neither executed the call. Other connection failures retry only `GET /tools` and tools the kept grant lists as read-only (`looper_room_roster`, `looper_room_read`, `looper_vault_search`, `looper_vault_read`, and `looper_room_inbox` only with `peek=true`); timeouts and writes never retry. For kept runs' tokens, `GET /api/agent/v1/tools` adds a `retry_safety` map. A lost `looper_room_inbox` response without `peek` now returns an error that tells the agent to peek and to recover messages with `looper_room_read`. Manager, Planner, runs that are not kept and installations with keeper off are unchanged. A kept run that ends or fails adoption now also announces that it left its task's room. ([#1062](https://github.com/foolzzz/looper/pull/1062))

## [2.14.69] - 2026-11-01

### Changed

- **`looper service upgrade` plans and reports control-plane upgrades with kept runs.** It plans `CONTROL_PLANE` only when the running control plane has keeper on, the service unit keeps keepers alive (launchd always; systemd only with `KillMode=process`), every live keeper offers a protocol the target supports and the adoption contract is unchanged; otherwise `FULL`. For `CONTROL_PLANE` the drain deadline is tiered (`--drain-timeout` while a run is not keepable, then `--turns-timeout`), only non-keepable runs are interrupted (reason `not_keepable`), and the report fills `kept_before`, `adopted` and `failed_after_start`, with a P1 alert when fewer runs were adopted than kept. `system.status` gains `keepers.failed_after_start` and keeper warnings in `checks` (P1 incomplete adoption, P2 live keepers without a controller for over ten minutes). No migration. ([#1063](https://github.com/foolzzz/looper/pull/1063))

## [2.14.68] - 2026-11-01

### Changed

- **A planned control-plane restart adopts detached kept runs.** With the keeper on, startup keeps each eligible detached run as a candidate (valid manifest, detach, grant and keeper files, an unchanged adoption contract, a `running` record and a step that holds it) and leaves its record `running`; other runs end with a reason. Room tokens are restored as pending (HTTP 503 with `Retry-After: 2` until adopted) from `grant.json`. Each Planner adopts its dispatched Worker or in-review Reviewer before dispatching anew; a failed adoption ends the old run and runs the step again. A candidate not claimed within 300 seconds ends as `not_adopted`. `system.status` gains an optional `keepers` object. The bridge's retry and the upgrade CLI are not part of this release. No migration. ([#1060](https://github.com/foolzzz/looper/pull/1060))

## [2.14.67] - 2026-10-31

### Changed

- **A detached kept run can be replayed and resumed in another WorkerPool.** `WorkerPool.adopt_dir(run_dir, *, expect)` rebuilds a detached run from its manifest, takes its slot again, reattaches to the keeper (`KeptRun.attach`, over the socket or from the files alone), replays the consumed output without side effects, consumes the live output and publishes the result once; `ClaudeRunRecorder.resume` continues the running record. `WorkerPool._execute` is split into `_prepare` and `_consume`. Nothing calls `adopt_dir` at startup yet, so the next start still ends detached runs. No migration. ([#1058](https://github.com/foolzzz/looper/pull/1058))

## [2.14.66] - 2026-10-31

### Changed

- **A planned control-plane restart detaches kept runs.** With the keeper on, when SIGTERM arrives during an active turns drain (`looper service upgrade` for `CONTROL_PLANE`, or a turns drain followed by a restart), each attached kept run is detached at an event boundary: `detach.json` records the processed offset, the handle becomes `DETACHED` and the keeper, child and running record stay in place with no result published. Every other shutdown still ends runs. A turns drain no longer waits for keepable runs. The keeper's `stdout.log` limit (512 MiB) now only stops appending and marks `stdout_truncated` instead of ending the run, and `stdin/write` acknowledges once the bytes are in `stdin.log`. Adoption of detached runs at startup is not implemented yet, so the next start still ends them. No migration. ([#1052](https://github.com/foolzzz/looper/pull/1052))

## [2.14.65] - 2026-10-31

### Changed

- **A running command schedule that is not deleted says why, and disabling it right after the refusal asks first.** Deleting a command schedule while its command runs is still refused, but the text (409 from the service, the client token and the Manager) now says it can be deleted once the command finishes, that disabling it first stops new fires, and, when it has a queued run, that this run still starts after the running one even when the schedule is disabled. Before, the text told the reader to "disable it and wait", and in the pull request's real-mode eval the Manager then disabled the schedule on its own in 4 of 6 runs. In the Manager, a `disable` of a schedule whose delete was refused earlier in the same turn answers `needs_confirmation`; a disable the user asks for in a later message, and the client token's disable, run at once. The Manager's delete confirmation for a command schedule now says it has no tasks. Agent schedules and the queued-run behavior are unchanged. No migration. ([#1046](https://github.com/foolzzz/looper/pull/1046))

## [2.14.64] - 2026-10-31

### Changed

- **A project directory change that moves enabled command schedules is confirmed first.** A command schedule without its own `work_dir` runs in its project's directory, so changing the project's `work_dir` moved the next run of every such schedule without a question. When the change affects command schedules that inherit the directory and will run again (enabled, or holding a queued run), the Manager's `looper_projects` `update` and a client token's `project_admin.update` (`POST /api/v1/project_admin/update`, `POST /api/v1/ops/projects/update`, `loopercli`) answer `needs_confirmation` first, listing each schedule's name, state, exact command and old → new directory. The confirmed call applies only if the project's directory and each listed schedule's configuration are unchanged and no schedule was added to or dropped from the list; otherwise it answers `conflict` / 409. A scoped Manager is refused, before anything is asked, when a listed schedule belongs to another Manager. Unchanged and without a question: projects without such schedules, agent schedules, command schedules with their own `work_dir`, disabled command schedules without a queued run, and changes of name or background only; the dashboard project dialog still applies at once. No migration. ([#1053](https://github.com/foolzzz/looper/pull/1053))

## [2.14.63] - 2026-10-31

### Fixed

- **Upgrade recovery after a failed drain poll decides after the wait, also when the old process still held the port.** `looper service upgrade` and `looper service restart --drain` share one recovery path. When a drain poll failed before the stop step, recovery probed the port once; if the old process was mid-exit and still held the listener, it skipped the wait for the exit, and nothing started once the PID was gone and the port free, so the service stayed down (a clean exit is not restarted by `KeepAlive`/`Restart=on-failure`). Recovery now waits up to 30 s for the old PID to exit unless the process answers status as that PID (it still serves; cancelling the drain is then the whole recovery). When the wait ends: old PID gone, unit not running, port free starts the service once; PID gone, unit not running, port held reports `port_conflict`; otherwise nothing starts. The decision no longer depends on the first port probe. An exiting process that still answers status is taken as serving, as before. No migration. ([#1044](https://github.com/foolzzz/looper/pull/1044))

## [2.14.62] - 2026-10-31

### Fixed

- **A drain-deferred gate starts before a later Run now of a parallel schedule.** A gated firing of a `parallel` schedule whose commit completed just as a drain began is requeued with `deferred_by_drain` and its gate unstarted. A Run now made after the restart or the cancelled drain, before the next scheduler pass, saw no gating run and a free slot and started a new gate, so the newer firing took the slot and the deferred one waited. When `_fire` now finds such a queued run with no gating run and a free slot, it records the newer firing as `skipped_overlap` with the error "an earlier firing that a drain deferred starts first" and, after the transaction commits, resumes the deferred run through `_start_queued`, the state the tick path already reaches. Non-deferred queued runs, `queue` and `skip` schedules, and command schedules are unchanged. ([#1047](https://github.com/foolzzz/looper/pull/1047))

## [2.14.61] - 2026-10-31

### Fixed

- **The lost-lock restart test ends the system pool's own connection too.** `test_a_database_restart_is_a_lost_lock` exempted the connection of the fixture's pool, which the test reuses as the system's pool, so the simulated restart left a system connection open and the later pool-closing fence hid the gap. The test now asserts that the restart ends every connection the system holds (the pool's connection made before startup, the lease's, and all opened later) and keeps only the schema administrator and unrelated connections. Test-only: no production code changes, no behavior change, no migration. ([#1045](https://github.com/foolzzz/looper/pull/1045))

## [2.14.60] - 2026-10-31

### Fixed

- **Command schedule confirmations are bound to the directory the command runs in, and an edit of a command schedule that will run again is confirmed.** Enabling or running a command schedule (Manager `looper_schedules`, the same tool through a client token, `/api/v1/schedule_admin/update` and `run`) now versions the effective directory (its own, or its project's) and shows it in the question; if it changed after the question the confirmation is refused with the existing `conflict` / 409. An edit of the command, env, env file or directory of an enabled command schedule, or of a disabled one with a queued run, now needs a confirmation that shows the before and after and the directory. Agent schedules, the dashboard, config import and a change to the project's own directory are unchanged. The Manager prompt and confirmation texts change. No migration. ([#1028](https://github.com/foolzzz/looper/pull/1028))

## [2.14.59] - 2026-10-31

### Fixed

- **A drain that begins during an agent schedule firing no longer lets the firing create or start a task.** An agent firing (a due tick, Run now or the start of a queued run) checked the drain only at admission, so a drain that began while its transaction waited on the database still got a new task and a new Planner turn. The drain is now rechecked as the last step of the transaction and before `TASK_START` is published. An open transaction rolls back (the schedule stays due, a queued run stays queued, Run now answers the existing 409). A commit that landed after the drain began keeps its task ready and publishes no `TASK_START` during the drain; the task starts after the restart or a cancelled drain. The run timeout of such a deferred run counts from the real start. Command schedules and gates admitted before the drain are unchanged. Adds the migration `schedule_deferred_by_drain` (column `schedule_runs.deferred_by_drain`, additive). ([#1029](https://github.com/foolzzz/looper/pull/1029))

## [2.14.58] - 2026-10-31

### Fixed

- **`looper service upgrade` and `looper service restart --drain` start a service that exited during the drain.** The service may exit while it drains (a crash, an OOM kill or `kill`); recovery then only cancelled the drain and left the unit down until `looper service restart`. When the saved PID is gone, the service manager reports nothing running and nothing listens on the port, recovery now starts the unit (the code that was running, since nothing is installed yet). If the port is closed but the old PID is still alive, it waits for it to exit first. If something runs or listens, it starts nothing, only cancels the drain, and reports a port conflict or waits up to `--timeout` for a unit the service manager already restarted. Behavior with a live PID is unchanged. ([#1030](https://github.com/foolzzz/looper/pull/1030))

## [2.14.57] - 2026-10-31

### Fixed

- **`looper service upgrade` refuses import and repository overrides from the caller's shell, and runs its tools without them.** The upgrade did not check where the running CLI code came from and passed the caller's whole environment to `uv sync`, `npm ci` and the dashboard build, which git also inherits. It now refuses, before it reads the unit and also with `--dry-run`, when the shell sets `PYTHONPATH`, `PYTHONHOME` or `PYTHONUSERBASE` (non-empty) or `GIT_DIR`, `GIT_WORK_TREE`, `GIT_COMMON_DIR`, `GIT_INDEX_FILE`, `GIT_OBJECT_DIRECTORY` or `GIT_ALTERNATE_OBJECT_DIRECTORIES`; and, before it contacts the service, when the running CLI's package root is not the unit's. `uv`, `npm` and the wheel installers run without any `PYTHON*` variable or `VIRTUAL_ENV`; PATH, HOME, proxies, certificates, package indexes, mirrors and caches still reach them. ([#1031](https://github.com/foolzzz/looper/pull/1031))

## [2.14.56] - 2026-10-31

### Fixed

- **Deleting a command schedule with a running run is refused before the user is asked.** The service already refused with 409 because the runner outlives the server, but the Manager (`looper_schedules`) and the client API (`/api/v1/schedule_admin/delete`) still asked for confirmation, and the Manager said the running task "goes on and ends normally". Both now answer `conflict` up front with the service's message (disable the schedule and wait for the run to end); the service's check stays the authority for a run that starts after the question. For a command schedule without a running run, the confirmation says a queued run will not execute and that there are no tasks. Agent schedule deletion is unchanged. The `looper_schedules` tool description changes accordingly. ([#1032](https://github.com/foolzzz/looper/pull/1032))

## [2.14.55] - 2026-10-31

### Fixed

- **The lost-lock database-restart test terminates only the connections the system opened.** A connection left open by an earlier test in the same worker no longer makes the test fail; the test records the existing connections before the system starts and spares them, and a new case with an extra idle connection covers it. Test-only change: no production code changes and the lost-lock assertions are unchanged. ([#1033](https://github.com/foolzzz/looper/pull/1033))

## [2.14.54] - 2026-10-31

### Changed

- **With keeper on, Claude Code Worker and Reviewer runs go through a keeper.** A run qualifies when its runtime is keepable (only Claude Code), it is not hosted or steered, its launcher reports reliable exit codes and it belongs to a task. The keeper holds the child and its stdout, stderr and stdin in the run directory; a lost keeper fails only its own run, a lost control-plane lock fences kept runs without sending a request, and a drain of either scope waits for every run until detach is supported. With keeper off (the default) nothing changes. ([#1023](https://github.com/foolzzz/looper/pull/1023))

## [2.14.53] - 2026-10-31

### Fixed

- **`looper service upgrade` acts only on the service's own install, and recovers a late stop.** The upgrade refuses unless it runs with the unit's own `looper` and, for a checkout upgrade, from that looper's checkout; wheel installs and `uv sync` are pinned to the service interpreter's environment. The drain lease is renewed while the stop is waited on, a unit whose old process exits after the stop wait timed out is started again, and a failed upgrade reports the fingerprint of the code actually running and whether the service is serving. The component fingerprint hashes only tracked files. ([#1021](https://github.com/foolzzz/looper/pull/1021))

## [2.14.52] - 2026-10-31

### Added

- **Keeper control protocol 1.0 and an asyncio client.** A keeper listens on `keeper.sock` in its run directory (JSON-RPC 2.0, one fenced controller by epoch, stream subscriptions from any offset, stdin writes with an expected offset, signals, `child/end`, an orphan timer tied to controller presence). `looper.agents.keeper.client.KeeperClient` talks to it. The control plane does not use it yet. ([#1016](https://github.com/foolzzz/looper/pull/1016))

## [2.14.51] - 2026-10-31

### Added

- **`looper service upgrade --turns-timeout`** (default 180 seconds). A control-plane upgrade drains turns with this timeout; a full upgrade still uses `--drain-timeout`. ([#977](https://github.com/foolzzz/looper/pull/977))

### Changed

- **Checkout upgrades no longer sync dependencies for a no-op or web-only plan.** A full or control-plane upgrade runs `uv sync --extra test --inexact`, which keeps the deploy's test extra and other installed packages. The dashboard build gets the service's Python as `PYTHON`, and the published `web/dist` is made 0755 (directories) and 0644 (files). ([#977](https://github.com/foolzzz/looper/pull/977))
- **Untracked files that the component fingerprints hash now stop an upgrade of a checkout** before the drain, with the files listed. Git-ignored files are not counted. ([#977](https://github.com/foolzzz/looper/pull/977))
- **A web-only wheel upgrade installs the rest of the package** (without dependencies), not only the dashboard. ([#977](https://github.com/foolzzz/looper/pull/977))

### Fixed

- **A start failure after the stop and install no longer leaves the unit down.** The upgrade stops any partial process, starts the current install once more, and still reports the failure. The report gains `serving`, which says whether the service answers. ([#977](https://github.com/foolzzz/looper/pull/977))

## [2.14.50] - 2026-10-31

### Added

- **Startup scan of kept-run directories.** `looper serve` now scans `.local/runs/*` after the process sweep and before it interrupts unfinished records, even with keepers off. A live keeper is ended with its child, a dead keeper's child is ended if still running, and the directory is removed; a keeper with unreadable `keeper.json` is identified by a unique spawn record naming its run directory, and is otherwise left in place with an error logged. If keeper liveness cannot be read, startup stops without deleting any run directory. ([#1017](https://github.com/foolzzz/looper/pull/1017))

### Changed

- **`proc_tree` no longer reads a failed `ps` as an empty process list.** A failed listing keeps the tree observed before the stop, never signals a reaped leader's pid or group directly, and keeps the agent's record; new `end_orphan` checks the start time first. Spawn records of a keeper's children carry `run_dir`. ([#1017](https://github.com/foolzzz/looper/pull/1017))
- **Keeper process.** The keeper ends group members left after its child exits, drains its log pumps with a timeout before waiting, starts only one end task, and sets `stderr_truncated` in its state file when stderr reaches its limit. ([#1017](https://github.com/foolzzz/looper/pull/1017))

## [2.14.49] - 2026-10-31

### Added

- **Keeper switch and single control-plane lock.** The ops file takes `[agent_host] keeper = "off" | "on"` (default `off`; file only). With `on`, `looper serve` takes a PostgreSQL session advisory lock on a dedicated connection before it opens the database pool, refuses to start while another process holds it (the error names the holder), and increments the `control_plane_epoch` key in `system_settings` once the schema is ready. A lost lock is terminal: the server fences its database pool and new agent spawns, closes its listener, ends its own agents and exits with code 75 without touching run records. With `off`, none of this happens. ([#1012](https://github.com/foolzzz/looper/pull/1012))

### Changed

- **Agent process bookkeeping in `proc_tree`, with keeper off too.** `spawn` now tracks in-flight spawns and every owned process, and ending an orphaned agent's tree kills only survivors whose identity and start time it confirmed, one by one, instead of signalling the whole group. ([#1012](https://github.com/foolzzz/looper/pull/1012))

## [2.14.48] - 2026-10-31

### Added

- **Keeper process that holds one run's child.** The new package `looper/agents/keeper/` starts a child in its own session, appends its stdout and stderr to files, keeps its state in `keeper.json`, and ends the child on SIGTERM, after the orphan timeout without a controller, or when stdout passes its cap. `proc_tree.own_records` lets a process that is not a server own the agents it spawns. Nothing in Looper starts the keeper yet. ([#1011](https://github.com/foolzzz/looper/pull/1011))

## [2.14.47] - 2026-10-31

### Changed

- **Telegram handler retry, backlog cap and restored progress route.** A Telegram handler that raised before it reached the bus is retried up to two more times (about 3 s at most, never after publishing, not during shutdown) before the update is left pending. The Telegram channel config schema and the config export accept `backlog_max_age_seconds`. Task progress for a chat restored from `reply_route` is sent without caching the correlation. ([#994](https://github.com/foolzzz/looper/pull/994))
- **Dashboard command run history and schedule alert follow-ups.** The failures badge follows each schedule's own threshold, the overlap alert is warning-coloured, a second run link reopens its row, the log preview shows the last 200 lines of logs over 1 MiB, succeeded command runs show their exit code, a run with no log shows a note (the log API says the command did not start), skipped runs show no duration, and the command schedule form's hints, alert section, field errors and ownership line fit command schedules. ([#1009](https://github.com/foolzzz/looper/pull/1009))

## [2.14.46] - 2026-10-31

### Changed

- **Command schedule confirmations and client-token API text.** The Manager's enable and run-now confirmations for a command schedule show the command in a verbatim code fence, the directory, the run timeout, the environment keys only, the env file when set, and (for enable) the success deadline and alert thresholds, and say the run uses no agent or model spend. Every command schedule update reply says so too, and the command appears in a code fence in the configuration block and in before → after diffs. The `looper_schedules` tool description no longer says an enabled schedule's runs "start tasks". The client-token API's enable and run confirmations name the shell command and say no task or model spend follows, and the confirmed update or run is bound to the configuration version that was shown. Listed runs and the run-now result carry the schedule `kind`. Agent schedule text is unchanged. ([#1005](https://github.com/foolzzz/looper/pull/1005))

## [2.14.45] - 2026-10-31

### Added

- **Command run history in the dashboard.** A command schedule's run history shows each run's status with exit code or signal, times, duration and trigger; a run expands to its last 200 log lines with a full-log download; 24-hour and 7-day statistics and a status filter sit above it; `#projects/<project>/schedules/<schedule>/runs/<run>` opens one run; "Failing now" shows the missed-deadline and overlap alerts. ([#1000](https://github.com/foolzzz/looper/pull/1000))

## [2.14.44] - 2026-10-31

### Fixed

- **Planner keeps the reason of a failed run.** The step activity, the work report, the review report and the closing-note outcome line keep the end of a failed Worker or Reviewer run's error instead of clipping it, and the verify path reads the run's `error` when a Reviewer run ended without a verdict. ([#996](https://github.com/foolzzz/looper/pull/996))

## [2.14.43] - 2026-10-31

### Fixed

- **Command schedule runtime.** A due schedule is admitted by its kind after it is locked, so a command launch no longer blocks a drain and no tick under way can publish an agent task after the drain begins. Housekeeping runs retention, run pruning, notification pruning and each log rotation as independent steps recorded in `failed_steps`. Run pruning keeps an unfinished run whose gate output has not been handed on. The command runner retries opening its log once when the log directory vanished. Deleting a command schedule with a running run is refused with a 409. ([#993](https://github.com/foolzzz/looper/pull/993))

## [2.14.42] - 2026-10-31

### Added

- **The Manager's `looper_schedules` tool creates, modifies and views command schedules.** It gains `kind`, `command`, `env`, `env_file`, `success_deadline` and three alert thresholds. For a command schedule the configuration, diff and the enable and run-now confirmations show the command verbatim and say it uses no model quota; the list and run summaries include `kind` and `exit_code`. A confirmed enable, disable or run-now is bound to the schedule id and configuration version it showed, and is refused with a 409 if the settings changed. ([#981](https://github.com/foolzzz/looper/pull/981))

## [2.14.41] - 2026-10-31

### Fixed

- **`looper service status` and the install and restart reports use the address the unit listens on.** With `server.host = "::"` the status probe dials `[::1]` and the reports print `http://[::1]:<port>` instead of `http://127.0.0.1:<port>`. When the ops file cannot be read, status falls back to `127.0.0.1`. ([#992](https://github.com/foolzzz/looper/pull/992))
- **Linux probe units stay consistent.** Reinstalling the probe stops a running probe first; uninstall removes the server unit even when probe cleanup fails (and then reports the failure, so it can be run again); uninstall stops the probe units by name when their files are already gone; and a failed probe update during install or restart restores the previous probe files instead of deleting them. ([#992](https://github.com/foolzzz/looper/pull/992))

## [2.14.40] - 2026-10-31

### Added

- **The dashboard can create and edit command schedules.** The form on a project's Schedules tab has a "Type" selector (Agent task or Command) that is chosen only when creating and is read-only afterwards. A command schedule shows the command (up to 2000 characters), the work directory, `env` (KEY=VALUE lines or a JSON object), `env_file`, the timeout, overlap, catch-up, notifications, the success deadline and the three alert thresholds, and hides the agent-only fields (requirement, template, gate, budgets, profiles, task limits). The schedule list and detail view show a "Command" badge. ([#979](https://github.com/foolzzz/looper/pull/979))

### Fixed

- **Config import skips a command schedule that carries a requirement.** An entry of kind `command` whose `requirement` is non-empty is skipped with the reason "requirement does not apply to a command schedule"; `""` is stored only when the field is absent, null or blank. ([#995](https://github.com/foolzzz/looper/pull/995))
- **A run's recorded profile omits `runtime.launcher` unless it is `ttadk`.** The run record (`profile.runtime`) no longer lists `"launcher": "native"`. ([#995](https://github.com/foolzzz/looper/pull/995))

No model-visible change.

## [2.14.39] - 2026-10-31

### Fixed

- **`loopercli schedule-log --tail N` prints exactly the last N lines.** The client asks the server for the tail with the largest page (4 MiB); when that page may begin mid-line it reads earlier byte ranges with `offset` and `limit_bytes` until it holds N whole lines or reaches the start of the file. The server API (`schedule_admin.run_log`) is unchanged. ([#991](https://github.com/foolzzz/looper/pull/991))

No model-visible change.

## [2.14.38] - 2026-10-31

### Fixed

- **Telegram messages sent during a long upgrade gap are delivered.** The service saves when Telegram polling stopped (on SIGINT or SIGTERM, through a new `prepare_stop` channel hook), and a message sent from then until polling resumed is no longer ignored as older than `backlog_max_age_seconds`; older messages are still ignored and `update_id` deduplication is unchanged. Polling responses are saved before they are acknowledged, and the stop time is retired after a response with fewer than 100 updates. The inbox database gains a `polling` table. ([#975](https://github.com/foolzzz/looper/pull/975))

No model-visible change.

## [2.14.37] - 2026-10-31

### Changed

- **Housekeeping keeps going after a failed step; the retention setting is in the dashboard and the Manager tool.** The hourly pass runs its five steps (runs and notifications, command logs, run directories, runner files, log rotation) independently: a failure is logged as a warning, recorded in the report's `failed_steps` and in the closing log line, and no longer skips log rotation. Settings → Scheduler gains "Run retention (days)" (1 to 3650), and the Manager settings tool's `scheduler` description and empty-argument message name `run_retention_days`. ([#983](https://github.com/foolzzz/looper/pull/983))

Model-visible change: the Manager settings tool's `scheduler` description now mentions `run_retention_days`; no prompt or skill text changes.

## [2.14.36] - 2026-10-31

### Added

- **`looper service upgrade` executes its plan; `looper service restart --drain`; Telegram updates survive a restart.** The upgrade installs for a NOOP plan, installs and atomically replaces the served dashboard for WEB_ONLY, and for FULL drains, stops, installs, restarts through the service manager and verifies `system.components`; a failed install restarts the old service and cancels the drain. `--timeout`, `--drain-timeout` and `--no-force` are new, a deploy report is printed and appended to the service log, and a drain started through the system API now needs `drain_status` polled at least every 30 seconds. The runtime fingerprint covers `pyproject.toml` dependencies and `uv.lock`, and a built dashboard records its source fingerprint. Telegram polling no longer drops pending updates: they are saved before acknowledgement, replayed after a restart and deduplicated by `update_id`; updates older than `backlog_max_age_seconds` (default 600) are ignored. ([#949](https://github.com/foolzzz/looper/pull/949))
- **Command schedules in the schedule API, with `schedule_admin.run_log`.** Create takes `kind` (`agent` or `command`; it cannot change later) and validates each kind separately; create and update take `env`, `env_file`, `success_deadline` and the three alert thresholds; the schedule view returns them with the effective `alert_policy`. Runs carry the command columns (`started_at`, `exit_code`, `exit_signal`, `duration_seconds`, `log`, `log_tail`), the run list filters by `status` and returns 24-hour and 7-day statistics, and the new read-only `schedule_admin.run_log` reads a run's log in byte pages. ([#960](https://github.com/foolzzz/looper/pull/960))
- **Command schedule fields in config export and import.** Schedule entries carry `kind`, `command`, `env`, `env_file`, `success_deadline` and the alert thresholds (written for an agent schedule only when not default, so its export is unchanged). Import validates by kind, still disables the schedules, skips a same-name schedule of the other kind, and imports a schedule whose `env_file` is missing on this machine with a note. ([#980](https://github.com/foolzzz/looper/pull/980))

### Changed

- **Run history and logs are bounded.** The scheduler runs a housekeeping pass at startup and then hourly. New setting `scheduler.run_retention_days` (default 30, 1 to 3650) deletes finished runs and notifications older than that, keeping each schedule's newest 100 runs and every open run; command logs go by age and a 2 GiB cap; `serve.log` and `probe.log` rotate at 20 MiB, keeping 5 copies. Agent schedules no longer keep their run history forever, and the first pass runs at the first start after the upgrade. The setting is not yet in the dashboard's Settings page or the Manager settings tool's description. ([#964](https://github.com/foolzzz/looper/pull/964))

Model-visible change: no prompt or skill text changes. The Manager settings tool accepts and shows `run_retention_days` without a description update, and Telegram messages sent during a restart now reach the Manager instead of being dropped.

## [2.14.35] - 2026-10-31

### Added

- **Per-schedule alert thresholds, two new alerts and command run messages.** `Notifier` now reads each schedule's `alert_policy`: `alert_failures_after`, `alert_stale_after_seconds` and `alert_overlap_after` (a null keeps the old default: 3 failures, the period-based stale window, and 10 skips for a command schedule, none for an agent schedule). A schedule's `success_deadline` (`HH:MM` in its time zone) alerts once when a deadline passes with a fire in the window and no successful run, and recovers with the next OK run; consecutive overlap skips alert once at the threshold and recover when a new run starts. A command run's message carries its exit code or signal, duration, log tail and a link to the run. The overview's "Failing now" lists the two new alerts (`deadline_since`, `overlap_since`). No migration: the columns were added earlier. ([#963](https://github.com/foolzzz/looper/pull/963))

Model-visible change: none for prompts or tools; the new alert and command run messages go to the schedule's notification channel, not to a model.

## [2.14.34] - 2026-10-31

### Fixed

- **A failed `ps` no longer kills live command runs, and queued catch-up fires keep `missed_since`.** A non-zero, timed-out, failed or empty `ps` is now an unknown observation: the run is left alone and retried on the next tick. A runner whose recorded process is confirmed gone is lost at once instead of after the 60-second start grace. A catch-up fire that waits in the overlap queue keeps its `missed_since` (new nullable column `schedule_runs.missed_since`, added by one additive migration), so `LOOPER_SCHEDULE_MISSED_SINCE` is set when it starts. ([#958](https://github.com/foolzzz/looper/pull/958))
- **The probe service install checks the port the service really uses and keeps its unit.** Install uses an explicit `--port`, else the installed unit's explicit port, else the ops file's; the readiness wait connects to the configured host (`::` through `::1`). A failed reinstall no longer deletes the probe unit first; `looper service restart` recreates a missing or stale probe unit when `[probe]` is configured; uninstall stops the probe before removing units and does not fail when none exists. ([#961](https://github.com/foolzzz/looper/pull/961))

No model-visible change: no prompt, tool or message text given to a model changes.

## [2.14.33] - 2026-10-31

### Fixed

- **Command schedules keep firing while the service drains for an upgrade.** During a planned-upgrade drain, only agent schedules are paused: command schedules fire, start their queued runs and run now as usual, and their starts do not count toward the `starting` the drain waits for. Run now on an agent schedule during a drain returns 409 "the service is draining for an upgrade: run it after the restart" instead of 404; an unknown schedule still returns 404. ([#962](https://github.com/foolzzz/looper/pull/962))

No model-visible change: no prompt, tool or message text given to a model changes.

## [2.14.32] - 2026-10-31

### Fixed

- **A TTADK run that ends without a result now says why, and the dashboard names the launcher.** When a Worker, Planner or Manager turn through the TTADK launcher ends without a result, its error (and, for Worker and Planner, its activity entry) keeps the last 1000 characters of the process's stderr, with credentials redacted. A per-turn process now carries that stderr on its turn result. The Agent Profiles page shows a TTADK runtime as `<name> (launcher: ttadk)`, and the dashboard's `Runtime` type gains the optional `launcher` field. Native runtimes keep their error text. ([#947](https://github.com/foolzzz/looper/pull/947))

No model-visible change: no prompt, tool or message text given to a model changes.

## [2.14.31] - 2026-10-31

### Added

- **The scheduler runs command schedules and adopts their runs after a restart.** A schedule of kind `command` starts a standalone runner (`looper/agents/command_runs.py`), skips or queues overlapping firings without merging skips, settles runs as `succeeded`, `failed`, `timed_out` or `interrupted`, adopts a live runner after a server restart, kills a run that passes its timeout by 90 seconds, and gets `LOOPER_SCHEDULE_TRIGGER`, `LOOPER_SCHEDULE_MISSED` and `LOOPER_SCHEDULE_MISSED_SINCE` (gates get them too). The runner's output tail also redacts secrets that cross its cut, and a failed serve start now stops the HTTP server. Nothing creates a command schedule yet. ([#944](https://github.com/foolzzz/looper/pull/944))

No model-visible change: no prompt, tool or message text changes.

## [2.14.30] - 2026-10-31

### Added

- **`looper service install` installs the health probe.** With a `[probe]` chat in the ops file, install registers a unit that runs `looper service probe` every 60 seconds (a LaunchAgent `<label>.probe` on macOS, `<label>-probe.service` and a timer on Linux), carrying only path, locale, time zone and network settings. Without it install removes any probe unit; uninstall removes it, restart re-aligns its port, and status shows it. `looper service probe` gains `--port`, checks the configured `server.host`, and picks the `lark_bot` channel by `probe.lark_profile`, using it only when exactly one matches. ([#952](https://github.com/foolzzz/looper/pull/952))

No model-visible change: no prompt, tool or message text changes.

## [2.14.29] - 2026-10-31

### Fixed

- **Task progress updates stay routable after a drain restart.** A Telegram or Lark task now stores its original chat (and for Lark the original message id) as `tasks.origin_reply_route`, added by the one-time migration `task_reply_route`; task reports and the Manager's progress messages carry it, so a replay after a restart reaches the same chat, and the Lark channel replies to the original message. Manager message handling waits until the HTTP tools endpoint listens, so messages replayed at startup stay queued. Tasks created before the upgrade keep the old behavior. ([#950](https://github.com/foolzzz/looper/pull/950))

No model-visible change: no prompt, tool or message text changes.

## [2.14.28] - 2026-10-31

### Added

- **A drain state for planned restarts.** `system.drain`, `system.drain_status` and `system.drain_cancel` (operator only, POST) hold new Worker and Reviewer runs, Manager turns, schedule fires, consults and wait checks without losing work; Planner turns and `TASK_START` are not held. The drain is in `system.status` and the dashboard shows a banner. Nothing drains unless an operator asks. A Manager answer's reply route is kept in the journaled message so a replayed answer reaches its chat. ([#932](https://github.com/foolzzz/looper/pull/932))
- **Component fingerprints and an upgrade plan.** `looper/components.toml` declares the components; `POST /api/v1/system/components` serves the loaded fingerprints; `looper service upgrade --dry-run [--to REF_OR_WHEEL]` prints a `NOOP`, `WEB_ONLY`, `CONTROL_PLANE` or `FULL` plan without installing or restarting anything. ([#935](https://github.com/foolzzz/looper/pull/935))
- **Codex through TTADK.** Runtimes have a typed `launcher` (`native` or `ttadk`) stored in the new column `agent_runtimes.launcher`; the built-in runtime `ttadk-codex` is registered when `ttadk` is on PATH and launches Codex for every role and the consult with login providers only. TTADK problems refuse the launch with a typed cause; runs record the launcher. Native Codex is unchanged. ([#940](https://github.com/foolzzz/looper/pull/940))
- **A service health probe.** `system.health` returns the scheduler's latest tick and latest healthy tick; the ops file takes an optional `[probe]` section and `looper service probe` runs one check and sends a Lark alert and a recovery message. The unit that runs it periodically is not installed yet. ([#939](https://github.com/foolzzz/looper/pull/939))
- **Groundwork for command schedules.** The RFC `docs/architecture/rfcs/command-schedules-v0.zh-CN.md` (Chinese) is published and D3 of the scheduled tasks RFC is revised ([#936](https://github.com/foolzzz/looper/pull/936)); `looper/agents/command_runner.py` is a stdlib-only runner that nothing calls yet ([#938](https://github.com/foolzzz/looper/pull/938)); the one-time migration `command_schedules` adds the columns and statuses to `schedules`, `schedule_runs` and `schedule_notifications`, and `succeeded` counts as a success and `interrupted` as a failure ([#941](https://github.com/foolzzz/looper/pull/941)). Command schedules are not usable yet.

No other model-visible change: no prompt, tool or message text changes.

## [2.14.27] - 2026-10-30

### Changed

- **The hot upgrade v0 RFC is corrected after its review.** `docs/architecture/rfcs/hot-upgrade-v0.zh-CN.md` (Chinese) now separates the control plane's loaded fingerprint from the served web fingerprint, stops the old control plane before installing after a drain, defines what a control plane does when it loses the database lock, keeps a Manager's bus message unacknowledged while a drain holds its turn, keeps keepers out of the startup sweep, and uses the v1 API conventions (issue #929). Documentation only; no runtime or model-visible change. ([#931](https://github.com/foolzzz/looper/pull/931))

## [2.14.26] - 2026-10-30

### Added

- **The hot upgrade v0 RFC.** `docs/architecture/rfcs/hot-upgrade-v0.zh-CN.md` (Chinese) designs planned restarts that do not interrupt runs and upgrade only the changed components, and the development plan's open todos record its stages (S0 in progress; S1, S2, S3 to do). Documentation only; no runtime or model-visible change. ([#928](https://github.com/foolzzz/looper/pull/928))

## [2.14.25] - 2026-10-30

### Fixed

- **The installed Pi smoke covers the Pi runner default as well as the CLI opt-out.** `examples/pi/isolated-smoke.py` gains `--pi-runtime cli|runner` (default `cli`) and writes the chosen value to `[runtimes] pi`; `tests/test_pi_smoke.py` runs the installed four-role fixture in both modes. Example and test files only; no runtime or model-visible change. ([#926](https://github.com/foolzzz/looper/pull/926))

## [2.14.24] - 2026-10-30

### Fixed

- **Two installed test fixtures match the runner default and the project delete cascade.** The installed Pi smoke now pins `[runtimes] pi = "cli"` because its evidence exists only on the CLI path, and the `platform` fixture of `tests/test_pi_platform_tools.py` stubs `schedules.list_schedules` and `tasks.project_tasks`, which the delete cascade now calls. Test and example files only; no runtime or model-visible change. ([#924](https://github.com/foolzzz/looper/pull/924))

## [2.14.23] - 2026-10-30

### Fixed

- **Runner startup failures no longer stop `looper serve` and name their cause.** Pi and DSH default to their SDK runners, so a runner adapter that cannot be built (an unsupported runtime or a bad path) now becomes an "unavailable" adapter carrying the reason and the `[runtimes] <kind> = "cli"` opt-out, instead of an exception at startup. A failing `node --version` check reports its own error rather than a timeout message, and Node 23.0 to 23.5, which cannot run the runner, is rejected up front. After repeated runner failures, the error now includes the last failure, and a runner that exits reports its cause. A cold start cancelled while its handshake succeeds is retired without using the crash budget (five failures in ten minutes). The architecture document and the ops-file comments now describe the runner default, 32 session slots per runner and up to four runners per kind. No model-visible change. ([#920](https://github.com/foolzzz/looper/pull/920))

## [2.14.22] - 2026-10-30

### Fixed

- **A Planner's empty reply gets the same repair turn as an invalid one.** A turn that succeeded with an empty reply used to fail the task at once with "Planning failed: RUNTIME returned an empty reply". The turn is still recorded with that error, but the reply now goes to the contract parser, which rejects it as "the reply was empty" and so triggers the single repair turn; other turn failures are unchanged. The Planner's start activity now names the runtime that runs it instead of always "Claude Code". **Model-visible:** after an empty reply the Planner receives the repair turn instead of the task failing. ([#919](https://github.com/foolzzz/looper/pull/919))

## [2.14.21] - 2026-10-30

### Changed

- **Pi and DSH profiles run on their SDK runners by default.** `[runtimes] pi` and `[runtimes] dsh` default to `"runner"` and are read once at startup. An explicit `"cli"` is the opt-out: set `[runtimes] pi = "cli"` or `[runtimes] dsh = "cli"` in the ops file and restart. Claude Code stays on the Claude Code CLI. Each runner allows 32 sessions; the supervisor starts another runner of that kind when all members are full, up to four members (128 sessions per kind). Only a full pool fails with `CAPACITY`. Extra runners stop after 300 idle seconds; one stays. If the runner cannot start because Node is unsupported (22.19+ required), the SDK is outside the gate (pi 1.3.x, dsh 0.2.1-rc.2), or the executable is missing, the launch fails. The message names the cause and the same opt-out, including failures on the first lease after startup or when starting another pool member. `evals.prompt_regression` and `examples/dsh/validate.py` use the runner when no flag is set; `--pi-cli` and `--dsh-cli` select the CLI path, and `--pi-runner` / `--dsh-runner` still select the runner. **Model-visible:** a Pi or DSH role runs in the SDK runner, so its platform tools are `looper_*` in process and the run record stores a runner Descriptor. A Claude Code profile is unchanged. ([#899](https://github.com/foolzzz/looper/pull/899))

## [2.14.20] - 2026-10-30

### Fixed

- **The DSH runner retries transient provider errors, each attempt authorized.** A provider error such as HTTP 429/5xx or a DeepSeek overload no longer fails the turn at once. Inside the runner's `llm/stream` hook, a request that failed with a retryable status or SDK error code and produced no model output is retried up to 3 times, with 1/2/4 second backoff plus up to 20% jitter and a `Retry-After` hint capped at 30 seconds. Every attempt gets its own request id, `budget/authorize` call and accounting; cancel, close or settle ends the wait. When retries are exhausted the last error is kept with an ` (after N attempts)` suffix. No schema, API or prompt change. ([#915](https://github.com/foolzzz/looper/pull/915))

## [2.14.19] - 2026-10-30

### Fixed

- **The project delete closes three races left by the cascade.** A Restart or Start over of a task during the delete no longer starts a Planner on a deleted task: the restart runs inside the same per-project barrier as a ready start, returns while the project is being deleted, and stops when the task was not reset. The delete skips a task that moved to another project after its snapshot, keeping its checkout and record. A Manager template attached after the preflight is reported as a template conflict instead of "a task or schedule was added". A schedule run whose gate finished while the project was being deleted now ends as `gate_failed` instead of staying `gating` until a server restart. No schema, API or model-visible change. ([#912](https://github.com/foolzzz/looper/pull/912))
- **The installed DSH runner serve test helper skips a runner that has exited.** `dsh_runner_processes` reads the `ps` state and skips a defunct or exiting process that serve has not yet reaped, instead of failing the test. Test file only; no production code changes. ([#908](https://github.com/foolzzz/looper/pull/908))

## [2.14.18] - 2026-10-29

### Fixed

- **A hash navigation made just before the Chat page pins its thread is no longer reverted.** The Chat page replaces the address with the shown Manager's thread (`#chat?target=<id>&conversation=<id>`) so that New conversation can push the next entry. That replace ran from a stale render and was unconditional, so a navigation made just before it (Back/Forward, a link, a typed address, a click) was reverted to the previous Manager's thread. The replace now applies only while the address is still the one the effect saw; otherwise the newer navigation is kept. Dashboard only; no server, API, database or model-visible change. ([#910](https://github.com/foolzzz/looper/pull/910))

## [2.14.17] - 2026-10-29

### Changed

- **A project can be deleted together with its tasks and schedules.** Deleting a project no longer requires it to be empty. After the user confirms, Looper deletes the project's schedules (with their run history), stops its running tasks and waits up to 60 seconds for them to stop, deletes every task of the project with the same cleanup a single task delete does (step worktrees, task checkout, saved sessions, records; the result branch stays), then deletes the project. A project used by a Manager template, and, for a scoped Manager, a project that has other Managers' tasks or schedules, are still refused. The Manager `looper_projects` tool description and confirmation text, the v1 `project_admin.delete` description and impact, and the dashboard project settings Delete section follow. Scheduler firings and Router starts for the project are refused while it is deleted. ([#905](https://github.com/foolzzz/looper/pull/905))

## [2.14.16] - 2026-10-29

### Fixed

- **The installed Pi runner serve tests find the runner process regardless of terminal width.** The nightly tests in `tests/test_pi_runner_serve_db.py` matched the runner by its `ps` command line, which Linux procps cuts at the terminal width, so they failed with "not enough values to unpack". They now list processes with `ps -A -ww -o pid=,args=`, and a miss reports the pids found, the agent process records and the relevant serve log lines. Test files only; no production code changes. ([#906](https://github.com/foolzzz/looper/pull/906))

## [2.14.15] - 2026-10-29

### Changed

- **Runner processes are pooled per SDK, so sessions no longer hit one runner's cap.** With `[runtimes] dsh = "runner"` or `[runtimes] pi = "runner"`, a kind used to run on one runner process, and a lease failed with `CAPACITY` once its session cap was reached (20 for DSH, 10 for pi). The supervisor now starts another runner of that kind when every runner is full, up to four per kind (80 DSH or 40 pi sessions), places new sessions on the runner with the most free slots, and keeps each session on its runner. Extra runners that have been empty for 300 seconds stop; the last one stays. Only a full pool returns `CAPACITY`, now with a message naming the pool's slot count. A crash fails only the sessions of that runner, and a replacement starts on the next acquisition after the crash backoff instead of at once. Starting and stopping a runner is logged with the kind, the runner's index and the session counts. The default `"cli"` runtime is unchanged. ([#903](https://github.com/foolzzz/looper/pull/903))

## [2.14.14] - 2026-10-29

### Added

- **A schedule can opt its tasks into user gates.** A schedule has a new `user_gates` setting, `off` by default or `on`. A task a schedule started could never open a user gate; it now can when the schedule is `on` and its project also has `user_gates` `on`. The gates of such a task go to the schedule's notify target, else the dashboard gate target, else only the task page. The setting is in the schedule API, the Manager's schedule tool, the dashboard schedule form and configuration export and import (an omitted value imports as `off`). A gate's wait counts against the run timeout. Every existing schedule keeps `off`, its behaviour and its Planner prompt. The change adds one `schedules` column, applied additively at startup. ([#900](https://github.com/foolzzz/looper/pull/900))

## [2.14.13] - 2026-10-29

### Fixed

- **A runner turn that fails before its prompt is accepted now records its model, and a refused consult fork is classified `session_gone`.** A runner turn that failed before the prompt was accepted (a timeout, a rejected prompt, a lost generation or a budget mismatch) emitted no init, so its failure record had no model. It now emits an init with the Descriptor's model and the current session id. A room consult whose fork is refused (`SESSION_NOT_FOUND` or `SESSION_OWNED`) was classified `contract`; a consult now counts as started only when its init names a session, so a refused fork is `session_gone`. Such an init carries `session_started: false`, so the Manager and the Planner do not save the session or treat the resume brief as delivered until the runner accepts the prompt. ([#896](https://github.com/foolzzz/looper/pull/896))

## [2.14.12] - 2026-10-29

### Fixed

- **A DSH runner consult now carries the same context as the CLI consult.** A room consult forked on the DSH runner (`[runtimes] dsh = "runner"`) used to lack the DSH default system guidance and tool declarations that the CLI consult has, and sometimes answered in the Worker report format. The fork now gets the default guidance and the default tool declarations from a declaration-only copy of the installed DSH composition. Only `read`, `glob` and `grep` execute; every other declared tool refuses with `LOOPER_READ_ONLY`. The fork seed also keeps standalone events (for example a session title) after the ended turn, so a dropped-steer replacement is no longer cut off. The first consult request grows: in a synthetic measurement it went from 4,035 to 8,621 input tokens. The answer-format failure itself was not reproduced. ([#895](https://github.com/foolzzz/looper/pull/895))

## [2.14.11] - 2026-10-29

### Added

- **DSH runner validation, and an opt-in to run the eval and the DSH validation on it.** `evals.prompt_regression run` and `dialogs` take `--dsh-runner`, which opts every DSH role into the SDK runner, and `examples/dsh/validate.py` takes `--dsh-runner` on `task-basic`, `task-review`, `manager` and `smoke`: its evidence checks then expect the runner descriptor instead of the DSH CLI, and it also checks that the key is absent from the server logs. A new `tests/test_dsh_runner_serve_db.py` runs every role on an isolated `looper serve` with a local Messages stand-in. No production code under `looper/` changes. ([#887](https://github.com/foolzzz/looper/pull/887))

## [2.14.10] - 2026-10-29

### Fixed

- **Every runner-hosted turn records its model.** Records written for DSH and Pi runner turns had `model` NULL, so the runs list showed no model and task costs grouped under none. Each runner trace now opens with its own `system/init` carrying the Descriptor's model, including a failed resume. Model requests are unchanged. ([#891](https://github.com/foolzzz/looper/pull/891))

## [2.14.9] - 2026-10-29

### Fixed

- **The DSH runner counts a successful request complete at its validated `message_stop`, without waiting for the HTTP body to drain.** Before, a request whose response the SDK stopped reading after `message_stop` was recorded as usage-incomplete, which stopped Manager turns with `budget_unverifiable` at about zero cost. Rejections (HTTP 400 and above) still need a fully read body and no model output. A request that is still incomplete now writes one `usage_incomplete` stderr line naming the missing conditions, without request content. Affects only installations with `[runtimes] dsh = "runner"`. ([#889](https://github.com/foolzzz/looper/pull/889))

## [2.14.8] - 2026-10-29

### Fixed

- **The DSH runner drops an authorization reply that arrives after its turn settled.** Such a reply (for example an old trace's reply after the same session was resumed) is consumed without sending any update for the old trace, so the host bridge is no longer disconnected and the new turn is unaffected. A late allow is therefore no longer accounted after `settled` (v2.14.7 accounted it as an aborted, complete, zero-token request); one that arrives before `settled` is still accounted once. A response id the runner never issued is ignored with one diagnostic line instead of ending the runner, in the DSH runner only. Affects only installations with `[runtimes] dsh = "runner"`. ([#885](https://github.com/foolzzz/looper/pull/885))

## [2.14.7] - 2026-10-29

### Fixed

- **The DSH runner releases the session lock when a cancel times out during authorization.** The agent's wait for `budget/authorize` now ends with the cancel deadline, and a forced settle releases the session before `settled`, so the same session can be resumed right after it. A late allow is still accounted once (aborted, complete, zero tokens), now possibly after `settled`; a late deny or error is accounted as no request. Affects only installations with `[runtimes] dsh = "runner"`. ([#882](https://github.com/foolzzz/looper/pull/882))

## [2.14.6] - 2026-10-29

### Fixed

- **The DSH runner now accounts, cancels and types model requests correctly.** Usage counts as complete only when the provider's terminal event carries real input and output token counts (the SDK fills absent counts with zero, which no longer passes as complete). A cancel while an authorization is pending settles within the same cancel deadline; if the host allows the request late, it is accounted before `settled`, and a forced settle with an unanswered authorization reports usage as incomplete and invents no `request_end`. In-band DSH stream errors `AUTH`, `RATE_LIMIT` and `SERVER` map to `PROVIDER_AUTH` and `PROVIDER_UNAVAILABLE`. The session is flushed before `settled`; a failed flush reports the turn as failed. Affects only installations with `[runtimes] dsh = "runner"`. ([#880](https://github.com/foolzzz/looper/pull/880))

## [2.14.5] - 2026-10-29

### Added

- **`[runtimes] dsh = "runner"` hosts every DSH role on the DSH runner (ops file only, default `cli`, restart required).** Manager and Planner run as resident runner sessions; Worker, Reviewer and consult runs are hosted (Planner and consult read-only, others with `write`, `edit` and `bash`), and a consult fork passes the source id with a private fork directory and copies nothing. The Pi and DSH runners are enabled and stopped independently. An unavailable runner (node older than 22.19, no `dsh`, or a different `dsh` executable) fails the launch with the reason and never falls back to the CLI; DSH CLI commands, provider environment variables and web search are refused under the opt-in; launch records list the skipped catalog items. The runner state root may sit below a symlinked runtime root. Model-visible only with the opt-in: an appended system prompt with a `looper_*` tool note and no catalog skills, plugins or MCP servers. ([#871](https://github.com/foolzzz/looper/pull/871))

## [2.14.4] - 2026-10-29

### Added

- **DSH runner platform tools, session bash, path confinement, steer and consult fork, still not reachable from any runtime.** `session/prompt` accepts a per-prompt platform tool snapshot whose tools run only through reverse `tools/call` (host errors and aborts become tool failures, no `rpc/cancel`). A session `bash` runs in a detached group with exactly the session environment plus a private `HOME`, clamped to `tool_timeout_s`, output capped at 100 KiB, killed on timeout, cancel, close and shutdown. `read`, `write`, `edit`, `glob` and `grep` are confined to the cwd and added directories (symlink, dangling-link, `~` and pattern escapes denied with `LOOPER_PATH`). `session/steer` works in the running trace, with `steer_applied` only when a sent request carries it and `steer_dropped` with a typed reason otherwise. `session/new` accepts `fork_from` for a read-only worker or reviewer consult seeded from the source's completed turns. No setting or user-visible entry exists; no model-visible change for a running system. ([#876](https://github.com/foolzzz/looper/pull/876))

## [2.14.3] - 2026-10-29

### Added

- **DSH runner turns, still not reachable from any runtime.** The runner serves `session/prompt` and `session/cancel`. One `llm/stream` listener attributes each request to its session and trace (loop and compaction requests only; anything else is refused and logged as `usage_unattributed`), sends `budget/authorize` before the request and never sends a denied one (the turn settles `capped` or `max_requests`), and the route's `resolveAuth` refuses unless a request is authorized. Each authorized request ends in exactly one `request_end`, with usage complete only from a validated terminal usage and a fully read body. The turn maps assistant, tool-result and turn events to `session/update`, settles once with a typed outcome and provider error kind, and cancel or close settles within 4 seconds or releases the session. `session/close` takes the running turn's trace. No setting or user-visible entry exists; no model-visible change for a running system. ([#872](https://github.com/foolzzz/looper/pull/872))

## [2.14.2] - 2026-10-29

### Added

- **DSH runner sessions, still not reachable from any runtime.** The runner serves `session/new`, `session/load` and `session/close`: parameters are validated before any SDK work (`anthropic-messages` only, `append` prompt mode only, read-only sessions cannot enable `write`, `edit` or `bash`, platform tools and `fork_from` refused), each session gets one DSH agent with its own `looper-<session_key>` DeepSeek route (key only in memory, the configured model kept for budget and pricing, a trailing `[1m]` dropped from the wire model), a literal Looper prompt section and a restrict-plus-guard tool allowlist. Sessions persist in the runner's state root and resume across runner restarts (ephemeral ones are deleted at close), at most 20 are open, and shutdown closes them in order. `runner/health` reports the open count. No setting or user-visible entry exists; no model-visible change for a running system. ([#870](https://github.com/foolzzz/looper/pull/870))

## [2.14.1] - 2026-10-29

### Added

- **A DSH runner skeleton, not yet reachable from any runtime.** `runners/dsh` is a packaged TypeScript runner that speaks protocol 0.1: `initialize` gates the installed DSH, every `@deepseek-ai` package it uses and the exports later work needs on exactly `0.2.1-rc.2` (`cordis` on `4.0.x`, Node 22.19.0 or later) and answers `-32009` otherwise, boots one `headless` profile with a runner overlay (native bash, jobs, subagent, workflow, web and skill tools, the headless driver, the environment-key DeepSeek route and retry off; `danger-full-access` sandbox, approval `never`), serves `runner/health` and exits on signals or stdin EOF. `looper/agents/runtimes/runner/dsh_command.py` provides `entry`, `state_root`, `command` and `connect`, but nothing registers it and no setting or user-visible entry exists. The Pi runner's stdio transport moved unchanged to the shared `runners/common/rpc.ts`, and the wheel packages `common/` and `dsh_runner/`. No model-visible change. ([#867](https://github.com/foolzzz/looper/pull/867))

## [2.14.0] - 2026-10-29

### Changed

- **The release documentation gate requires the bridge notice from v2.14.0 on.** `release-readiness-doc-smoke.py` refuses a `vX.Y.Z.md` body at 2.14.0 or later unless it says `upgrade to v2.13.165 first` and its `## 中文摘要` says `先升级到 v2.13.165`; earlier bodies are skipped. The README, the Chinese README, the architecture guide, `evals/README.md` and the long-horizon plan now describe the completed bridge, `looper-config/v4`-only transfer, rollback and the retired eval schemas, and a config-transfer test reads its v4 example from the architecture guide. No production code changes. ([#865](https://github.com/foolzzz/looper/pull/865))

### Breaking

- **The fixed upgrade bridge stays v2.13.165.** That release contains every historical migration. An installation older than it must upgrade to v2.13.165 and be started once before a removal release accepts the database. A later 2.13 checkout, including the planning checkout at v2.13.166, does not move the boundary. The maintainer decided on 2026-10-27 that the first release after these removals is v2.14.0; the release tooling sets the number. This note does not bump, tag or publish that release. From v2.14.0 on, the release body must say to upgrade to v2.13.165 first ([#780](https://github.com/foolzzz/looper/issues/780) item 5 records the stale v3 and scheduler-variable sentences this note replaces).
- **Current config and schema admission.** Export and import are `looper-config/v4` only, through `loopercli` against a running service. Any other format, a retired layer `model` or `effort`, and a retired provider `protocols`, `base_url` or `models` fail before a write. Import an older file on v2.13.165, upgrade that installation and database, then export v4 here. v2.13.165 may still export v3. Startup admits an empty database (one baseline, marker `post_bridge_baseline`), a current schema, or one exact v2.13.165 bridge database through `upgrade_from_bridge`. Anything else is refused. There is no historical migration chain, no old config or runtime converter, and no `registry_migration` module. A separate local journal transition seals notice identities once per runtime, and historical run records gain `metadata.presentation` only when read.
- **Rollback and what a schema upgrade does not prove.** The upgraded schema must not be opened by an older binary. Rollback restores a verified full backup into a separate database and points a guarded older release at that database. It does not downgrade or mutate the original database, and `--skip-backup` is refused for this upgrade. A database that only passes the upgrader does not prove the v2.13.165 filesystem, service, prompt or browser steps: init-ops and unit reinstall, replacement of a leftover `~/.loopx` directory and `com.loopx.serve` unit, an explicit `LOOPER_TELEGRAM_BOT_TOKEN`, a saved scheduler minimum, a stopped old process, and one same-origin dashboard visit. Existing user files and historical rows stay. The scheduler uses the stored `scheduler.min_interval_seconds` or the built-in 300 seconds; `LOOPER_SCHEDULE_MIN_INTERVAL_SECONDS` is not read. Deployment variables and the checkout `.env` are still read until the ops file names the setting. `service install` still copies `LOOPX_TELEGRAM_BOT_TOKEN` for one release.
- **Still supported.** The dashboard, Telegram, Lark and the CLI stay, including compact v1 operations and `loopercli` aliases. Feature-off, shared and in-place behavior, the future-schema guard, `LegacyProviderSpec` and `LegacyAgentProfile`, `use_runtime_default`, referenced custom runtimes, capability fallbacks, stable conversation identities, incomplete usage and output handling, `DeliveryResult` safety and isolation stay.
- **中文。** 固定桥仍是 v2.13.165，它包含全部历史迁移。更早的安装必须先升级到 v2.13.165 并启动一次。规划时的 v2.13.166 不移动边界。维护者于 2026-10-27 决定，这些移除之后的第一版是 v2.14.0，版本号由发布工具写入。从 v2.14.0 起，发布正文必须写明先升级到 v2.13.165（[#780](https://github.com/foolzzz/looper/issues/780) 第 5 项是本说明替换的过期 v3 与定时任务变量表述）。配置只接受 `looper-config/v4`，经正在运行的服务上的 `loopercli` 导入导出；其他格式和已退役字段在写入前失败。旧文件在 v2.13.165 导入，升级该安装和数据库后再导出 v4；v2.13.165 仍可能导出 v3。启动只接受空库基线、当前 schema，或一份精确的 v2.13.165 桥接库的一次升级。没有历史迁移链，也没有旧配置或运行时转换器。升级后的 schema 不能用旧二进制打开。回退是把校验过的完整备份恢复到另一个数据库，不降级、也不改原库。只通过升级器不能证明 v2.13.165 上的目录、服务、令牌、定时任务、进程和浏览器步骤已经完成。已有用户文件和历史数据保留。定时任务用已保存的最小间隔或内置 300 秒，不读 `LOOPER_SCHEDULE_MIN_INTERVAL_SECONDS`。运维环境变量和 checkout 的 `.env` 在文件写上该项之前仍会读取。控制台、Telegram、飞书和 CLI 继续支持。任务对照只要 `looper-prompt-eval/v2`，对话对照只要 `looper-manager-dialogs/v2`。

### Verification

- The removed startup paths are already released: the scheduler variable ([#761](https://github.com/foolzzz/looper/pull/761)), the runtime-root move ([#762](https://github.com/foolzzz/looper/pull/762)), the bridge gate ([#808](https://github.com/foolzzz/looper/pull/808)), the single baseline ([#850](https://github.com/foolzzz/looper/pull/850)), removal of `registry_migration` ([#855](https://github.com/foolzzz/looper/pull/855)), and the stored-input boundary ([#857](https://github.com/foolzzz/looper/pull/857), v2.13.208). This entry documents that boundary. It does not claim a new prompt evaluation: model-visible text is unchanged. The five-task, one-repeat Sonnet baseline is not a full baseline, and the credential, installed-bootstrap and real-channel gaps stay open.
- **中文。** 上述删除已经随 #761、#762、#808、#850、#855 和 #857（v2.13.208）发布。本条只记录边界。模型可见文本没有改，因此不另称一次 prompt 评测。五任务、一次重复的 Sonnet 基线不是完整基线；凭据、已安装包引导和真实渠道的缺口仍在。

## [2.13.208] - 2026-10-28

### Changed

- **Stored-input, record and journal boundaries are consolidated.** Startup no longer carries the fallbacks for stored input older than the admitted upgrade path: the one-time import of the pre-PostgreSQL planner and Manager state files (`state_import.py`), the Lark configuration and default-prompt migrations in `looper serve`, the pre-rename LoopX harness match, the legacy provider-less session assumption for non-Claude runtimes, the multi-level unwrapping of a stored task config (now one JSON decode) and the pre-Manager column probes in configuration export. A retired Lark setting (`app_id_env`, `app_secret_env`) is now rejected instead of dropped. Historical run records are normalized at one read boundary (`metadata.presentation`, never written back), and the run history page renders that record instead of interpreting old field names. Bridge-era databases are admitted only when the file-state import and role-prompt seeding completed, and the message journal seals its notice identities once per runtime and refuses a malformed journal instead of skipping entries. No prompt text of the current release changes. ([#857](https://github.com/foolzzz/looper/pull/857))

## [2.13.207] - 2026-10-28

### Fixed

- **The Pi runner accounts a provider rejection as zero spend.** A sent request answered with HTTP status 400 or higher, whose error body was read to a clean end and which streamed no model output, is now reported as zero usage and complete, because the provider rejected it. Pi's retry after a 429 or 5xx is therefore no longer refused as `budget_unverifiable` under a run or task cap. A rejection whose body was cut off, or one that follows streamed model output, stays incomplete. The Chat end-of-stream flush that lets a stream ending in `data: [DONE]` with a single newline or none count as a normal end was already in place; this change adds its test coverage only. No prompt, tool or message text changes. ([#862](https://github.com/foolzzz/looper/pull/862), fixing #860)

## [2.13.206] - 2026-10-28

### Fixed

- **The Pi runner decides whether a request was sent from the HTTP client's own event.** The runner subscribes to undici's `undici:client:sendHeaders` event and matches it to the admitted request through an `x-looper-request-id` header, replacing the list of connection error codes. Every request that was not sent is reported as zero usage and complete. Usage is trusted only from a validated terminal event: the Responses `response.completed` event, or the Chat final usage chunk after `[DONE]` or a clean end of stream. A stream that drops after interim usage is reported incomplete. A sent request that fails, including one answered with an HTTP error status, is now reported incomplete. No prompt, tool or message text changes. ([#851](https://github.com/foolzzz/looper/pull/851))

## [2.13.205] - 2026-10-28

### Fixed

- **The Pi runner no longer stops a capped turn over inconsistent provider usage.** `responseUsage` keeps usage whose `total_tokens`, cache counts or reasoning counts disagree with input and output, so the turn is priced and checked against its caps instead of ending as `budget_unverifiable`. Missing or invalid counts are still capped. A capped turn with an unverifiable budget now logs the phase and first failing cause. No prompt, tool or message text changes. ([#854](https://github.com/foolzzz/looper/pull/854))

## [2.13.204] - 2026-10-28

### Changed

- **The unused registry preflight and converter module is removed.** `looper/agents/registry_migration.py`, `tests/test_registry_migration.py` and one converter-only test in `tests/test_custom_prompt.py` are deleted; nothing imports the module. `layer_effort.py` and its tests remain. No runtime behavior changes. ([#855](https://github.com/foolzzz/looper/pull/855))

## [2.13.203] - 2026-10-28

### Changed

- **The historical schema migrations are replaced by one final baseline.** `looper/db/schema.sql` now defines the complete fresh schema directly and `looper/db/seeds.sql` holds the builtin rows, inserted on every start without changing saved choices. An empty database runs the schema once, a schema-3 bridge database (v2.13.165 or later) runs one guarded conversion, and a current database never replays initialization DDL. The phase split, `final_constraints`, `registry_migration.py`, `task_concurrency.py` and `layer_effort.migrate` are removed; the admission rule is unchanged. ([#850](https://github.com/foolzzz/looper/pull/850))

## [2.13.202] - 2026-10-28

### Changed

- **The Pi SDK runner opt-in is validated for every role and documented.** A new installed-Pi test (`tests/test_pi_runner_serve_db.py`) runs one task end to end on an isolated `looper serve` with the Planner, two Workers, a Reviewer and a read-only consult fork on the runner, plus cancel, a runner SIGKILL and a pre-request budget denial. The architecture doc, the runner RFC, the plan and `evals/README.md` now describe `[runtimes] pi = "runner"` as covering all four roles and consults, and the README gives the Pi CLI versus runner task comparison, which has not been run. No production code changed. ([#848](https://github.com/foolzzz/looper/pull/848))

## [2.13.201] - 2026-10-28

### Changed

- **Looper upgrades a database only from a completed v2.13.165 or later schema-3 release.** Startup classifies the database under the schema lock as empty, current (schema 4 with the `post_bridge_baseline` marker), or a schema-3 bridge database recognised by one of two recorded `schema.sql` fingerprints (v2.13.165–192) and checked for the tables and columns the conversion reads. Anything else is refused with "unsupported Looper database; upgrade to v2.13.165 or a later 2.13 release first". A bridge database is converted once to schema 4 (`looper/db/bridge_upgrade.py`) after a verified backup; the historical migrations and the `UNIQUE (channel, chat, external_id)` constraint on gate posts were removed. ([#808](https://github.com/foolzzz/looper/pull/808))

## [2.13.200] - 2026-10-28

### Fixed

- **The Pi runner accounts for every authorised model request exactly once.** A budget authorisation that is still pending when a turn is cancelled is now awaited, and an `allow` that arrives afterwards ends with one aborted `request_end` that sent nothing, before the turn settles. A request that was sent but failed before response headers now reports `complete=false` instead of complete zero usage, and a completed request reports usage only from validated terminal counts. ([#832](https://github.com/foolzzz/looper/pull/832))

## [2.13.199] - 2026-10-28

### Fixed

- **Hosted Worker runs that stop early keep their dropped steers and session.** A Worker run on a runner session killed by the Planner now returns the steers it dropped as `missed_input` on the kill reply, which the Planner adds to `missed_messages`; a run cancelled by a pool stop ends as `stopped` with the same drops; and a hosted launch that fails with `RunStartError` ends its handle so the session is released. ([#844](https://github.com/foolzzz/looper/pull/844))

## [2.13.198] - 2026-10-28

### Added

- **Pi Workers, Reviewers and consults on the runner.** Under `[runtimes] pi = "runner"` (default `"cli"`, restart required) the opt-in now covers every Pi role. `RunnerChannel` runs one Worker, Reviewer or consult on a runner session as the run handle: a full runner (`CAPACITY`) or an unavailable one fails the step with a named reason, steers are never cancelled and answer accepted, rejected or unknown, and dropped steers reach the Planner as `missed_messages`. Runs get the CLI tool sets, `max_turns` as the request limit and the run timeout as the bash ceiling; consults fork a read-only (0400) copy of the run's saved session; the Pi CLI methods are refused under the opt-in. The generated ops file gains one comment line. ([#842](https://github.com/foolzzz/looper/pull/842))

## [2.13.197] - 2026-10-28

### Added

- **Run handle for Worker, Reviewer and consult runs.** `WorkerPool` and consults run through a `RunHandle` that is a process (`ProcessRun`, today's code) or a hosted runner session. `RuntimeAdapter.hosts_runs` (`False` for every current runtime) and `hosted_run` declare the hosted path; it uses in-process room and vault tools (`RoomTurnTools`), per-authorization run and task caps, and records `steer_applied` and `steer_dropped`; input a session dropped reaches the Planner as `missed_messages`. No current runtime hosts runs, so behavior is unchanged. ([#836](https://github.com/foolzzz/looper/pull/836))

## [2.13.196] - 2026-10-28

### Added

- **Pi runner opens Worker, Reviewer and forked sessions.** The Pi runner accepts the `worker` and `reviewer` roles, requires `limits.tool_timeout_s` (positive integer) and `limits.max_requests_per_turn` (non-negative integer), and handles `session/new` with `fork_from` through `SessionManager.forkFrom` (the saved session must match exactly one file; the source is not written; `session/load` with `fork_from` is refused). `initialize` reports the `fork` capability and the SDK gate requires `SessionManager.forkFrom`. The opt-in runner path only; no host path starts these sessions yet. ([#835](https://github.com/foolzzz/looper/pull/835))

## [2.13.195] - 2026-10-28

### Added

- **Runner protocol and host sessions for Worker, Reviewer and consult runs.** `session/new` and `session/load` accept the `worker` and `reviewer` roles; `limits.tool_timeout_s` is any positive integer instead of fixed 120; `session/new` takes an optional `fork_from` to open a session from a saved one (the runner reports a `fork` capability, and the host refuses to fork without it); `RunnerSupervisor.acquire` takes an absolute `state_dir` that survives release; `Descriptor`, `RunnerSession` and `RunnerTurn` carry the new roles, tool timeout and fork source, and run sessions open without owner state. Python host side only; the Pi runner is unchanged and the default 120 seconds is unchanged. ([#834](https://github.com/foolzzz/looper/pull/834))

## [2.13.194] - 2026-10-28

### Fixed

- **Pi runner `bash` now obeys the host tool timeout.** The runner applies `limits.tool_timeout_s` (120 seconds) when the model gives no timeout or a non-positive one, and caps a larger model timeout at it; on expiry the command's process group ends and the model gets `Command timed out after N seconds` with the output so far. Only affects the opt-in `pi = "runner"` path. ([#831](https://github.com/foolzzz/looper/pull/831))

## [2.13.193] - 2026-10-28

### Added

- **Opt-in: Pi Manager and Planner on the shared Pi runner.** The ops file gains `[runtimes] pi = "cli" | "runner"` (default `cli`; file only, read once at startup, restart required). With `runner`, `looper serve` starts one Pi runner (10 session slots) and `PiRunnerRuntime` runs only the Manager and Planner of a Pi profile through it; Workers, Reviewers and consults stay on the CLI. Missing prerequisites (Node 22.19+, `pi` on PATH) fail those turns with the reason and never fall back to the CLI. The prompt-regression evals gain `--pi-runner`. ([#829](https://github.com/foolzzz/looper/pull/829))

## [2.13.192] - 2026-10-28

### Added

- **Pi runner sessions can use platform tools and be steered mid-turn (not yet reachable).** `runners/pi` registers the tools of each `session/prompt` snapshot (validated first, no renaming) and runs them through the host's `tools/call`, returning its result unchanged. The new `session/steer` queues text into the running turn and reports `steer_applied` or `steer_dropped`; `initialize` declares `steer.in_trace`. Cancel and close drop pending steers, and a provider request started after cancellation is refused. Nothing registers the runner with the service yet. ([#823](https://github.com/foolzzz/looper/pull/823))

## [2.13.191] - 2026-10-28

### Added

- **Pi runner sessions get isolated builtin tools and can be resumed (not yet reachable).** `runners/pi` now builds `read`, `grep`, `find`, `ls`, `edit`, `write` and `bash` for a session: file tools refuse paths outside `cwd` and `add_dirs` (including `..`, `~` and symlinks), `bash` runs with the session `env` and a private `HOME`, and read-only sessions refuse `bash`, `edit` and `write`. `session/new` validates `home`, `add_dirs`, `env` and `tools.read_only`; the new `session/load` resumes a session from its state directory (`-32001` not found, `-32002` already owned); budget and usage reports mark retry and compaction requests; `runner/health` reports running bash commands. Nothing registers the runner with the service yet. ([#824](https://github.com/foolzzz/looper/pull/824))

## [2.13.190] - 2026-10-28

### Added

- **The Pi runner answers session methods (not yet reachable).** `runners/pi` now handles `session/new`, `session/close`, `session/prompt` and `session/cancel`. Each session gets its own model runtime with an in-memory key, in-memory settings and no resource discovery, and no builtin or platform tools. A Looper provider asks `budget/authorize` before every model request and reports exactly one `request_end` per allowed request; Pi events map to `session/update`, and each accepted prompt ends with exactly one `settled` carrying a typed outcome (`completed`, `cancelled`, `capped`, `max_requests`, `failed`). `runner/health` reports live session, running-turn and in-flight request counts. Nothing registers the runner with the service yet. ([#818](https://github.com/foolzzz/looper/pull/818))

## [2.13.189] - 2026-10-28

### Changed

- **Every browser test serves the staged dashboard.** `default_static_dir()` honors a `PYTEST_LOOPER_STATIC_DIR` override, which the test session sets to `looper/web/dashboard`, so a leftover `web/dist` build can no longer be served in tests; unset (every install), the lookup is unchanged. The browser tests assert the served page is the staged `index.html`, and the Python tests job now sets up Node and runs `scripts/stage-dashboard.sh` before pytest. ([#816](https://github.com/foolzzz/looper/pull/816))

## [2.13.188] - 2026-10-28

### Added

- **A Pi runner skeleton ships in the wheel (not yet reachable).** `runners/pi` holds a TypeScript runner process with line-delimited JSON-RPC framing, per-session ordered dispatch, reverse requests, a single stdout writer, an `initialize` handshake gated on Node 22.19+ and an installed `@earendil-works/pi-coding-agent` and `pi-ai` 1.3.x with the exports it needs, `runner/health` and orderly shutdown. It answers no session methods yet. The protocol gains `runner/health` (`RunnerBridge.health`), `RunnerSupervisor` accepts a fixed per-kind environment (`env=`), and `looper/agents/runtimes/runner/pi_command.py` builds the launch command and handshake without registering a runtime. ([#814](https://github.com/foolzzz/looper/pull/814))

## [2.13.187] - 2026-10-28

### Changed

- **The runner protocol and host support Pi sessions (host side only).** The protocol adds `session/load` (answered with `{session_id, resumed: true}`), a provider `account_id` and `reasoning` flag, named builtin tools (`tools.builtin`, no longer required to be empty) and a nullable `after_request_id` on `steer_applied`. `RunnerBridge.load_session` and `RunnerLease.load_session` are new; `RunnerSupervisor.acquire(kind, owner=...)` gives a lease a stable per-owner state directory that survives release and restarts; `RunnerSession` resumes a saved session through `session/load` and forwards the tool environment. The runner descriptor gains `reasoning`, `system_prompt_mode` and `--builtin`. ([#813](https://github.com/foolzzz/looper/pull/813))

## [2.13.186] - 2026-10-28

### Fixed

- **The nightly installed browser tests pass again.** The browser tests serve the dashboard staged once by `scripts/stage-dashboard.sh` (new `staged_dashboard_dir` fixture) instead of rebuilding `web/dist`, the task restart tests wait for the first detail response instead of sleeping, the browser's `HOME` is isolated through its launch `env`, and the dashboard configuration flow selects a Runtime. Tests only. ([#806](https://github.com/foolzzz/looper/pull/806))

## [2.13.185] - 2026-10-28

### Fixed

- **The eval's API Manager readback expects one completed API turn per user turn.** `evals/prompt_regression/dialogs.py` matches each user turn the API runtime answered to its own completed record, bounded by run ids, ignores `[HANDOFF]`, autonomous and session-profile records, and expects none for turns a switched non-API runtime answered, so a `--switch-agent` dialog is no longer a false failure. ([#804](https://github.com/foolzzz/looper/pull/804))

## [2.13.184] - 2026-10-28

### Fixed

- **The fake runner settles a turn exactly once when `session/close` follows its prompt.** `runners/fake/main.py` moves the settle step into `Fake.settle`, guarded by `Session.settled`, and `session/close` calls it after cancelling the turn, so a turn cancelled before its first step still sends one `settled` and the host's close wait completes. ([#807](https://github.com/foolzzz/looper/pull/807))

## [2.13.183] - 2026-10-27

### Changed

- **The Manager's `looper_catalog` list reports Manager-only installs.** `_item_listed` in `looper/agents/ops/config.py` now returns `manager_install_count` for each item, as the dashboard catalog does, and `COMPACT_ITEM` in `looper/agents/v1_domains/catalog.py` adds it to the result schema (also for the `item` of install, update and uninstall results). A skill installed only on the Manager no longer looks installed nowhere. ([#801](https://github.com/foolzzz/looper/pull/801))

## [2.13.182] - 2026-10-27

### Changed

- **A Manager's cap-raising schedule update confirms its whole change.** `_confirming` in `looper/agents/ops/schedules.py` now builds the confirmed "after" view from the full update (merged template selection, effective template, `schedules.schedule_view`) instead of the schedule plus only the spend-cap fields, so a `template_key` or `template_inputs` change sent with a cap is shown before it is committed. A template selection that the update would reject is refused with `invalid` or `conflict` before the question is asked. The reply after an update compares the stored schedule before and after without the scope filter; a scoped Manager is still refused with `forbidden` before anything is written when it changes another owner's template. ([#800](https://github.com/foolzzz/looper/pull/800))

## [2.13.181] - 2026-10-27

### Changed

- **A runner started by the supervisor has its initialization children owned before it is published.** `RunnerSupervisor` in `looper/agents/runtimes/runner/supervisor.py` now refreshes the process tree once (`generation.tree.refresh(force=True)`) after the bridge connects and before the generation is published. A child that a runner starts while it handles `initialize` is therefore recorded even if the runner is killed at once, and is reaped with the group; before, such a child could be missed until the periodic observation ran. The pull request also adds a test-only deterministic fake runner (`runners/fake/main.py`) with a conformance suite and an isolated `looper serve` acceptance test, which are not part of the product runtime. ([#782](https://github.com/foolzzz/looper/pull/782))

## [2.13.180] - 2026-10-27

### Changed

- **A configuration with retired fields is refused before an import touches the target.** `validate_document` refuses the whole file when `settings.layers[]` or a project's `layers[]` carries `model` or `effort`, or `providers[]` carries `protocols`, `base_url` or `models`; before, the retired entry was skipped. An API client (client policy) may now import a file it exported when its `managers` list holds only the unchanged default Manager: the entry is dropped from execution and nothing is written for it, while any other Manager change is still refused as FORBIDDEN. ([#790](https://github.com/foolzzz/looper/pull/790))
- **The dialog eval readback fails without completed API turns.** The api Manager session check in `evals/prompt_regression/dialogs.py` counts the steps that need the model (not code-only steps such as `/profile`, stopped or withdrawn ones) and reports a failure when fewer completed API Manager turns are read back, instead of passing on an empty query. No product runtime change. ([#793](https://github.com/foolzzz/looper/pull/793))

## [2.13.179] - 2026-10-27

### Changed

- **Managers can select a schedule template and read it back.** The `looper_schedules` tool accepts `template_key` and `template_inputs` (static string values) on create and update; the list, the configuration shown on creation, the enable/run confirmation and the before/after of a change now name the template and its inputs. A scoped Manager sees another owner's template selection blanked and is refused when it tries to change it, before anything is written. A new `schedule_template_create` dialog covers it, so the dialog selection grows from 47 to 48. ([#774](https://github.com/foolzzz/looper/pull/774))

## [2.13.178] - 2026-10-27

### Changed

- **PR Python tests run in four CI shards.** The `Agent system tests` job is a four-shard matrix (`LOOPER_TEST_SHARD=N/4`, whole files assigned by weight in `tests/conftest.py`) behind one final job named `Agent system tests` that passes only when every shard passed; the job timeout drops from 20 to 15 minutes. No test is dropped and no production code changed. ([#786](https://github.com/foolzzz/looper/pull/786))
- **Eval tooling accepts only current formats.** `register_agent` requires explicit provider `endpoints` and a top-level `model` and refuses the legacy `agent.model`, `provider.protocols`, `provider.base_url` and `provider.models`; `compare` and baseline lookup accept only `looper-prompt-eval/v2` (`looper-manager-dialogs/v2` for dialogs) reports and exit 2 otherwise. The committed real-Sonnet baseline is migrated to v2, launch parity checks the current four-tier contracts, and the historical pinned captures and the `launch-provenance.yml` workflow are removed. No product runtime or prompt change. ([#765](https://github.com/foolzzz/looper/pull/765))

## [2.13.177] - 2026-10-27

### Fixed

- **Manager capability changes are visible; deleting an active Manager is refused.** When a changed skill set cannot be applied because the resident runtime is not idle, the turn carries the notice `能力变更待应用` and the change takes effect after `/new`. Catalog items report `manager_install_count`; the catalog card counts Manager-only installations as installed and its delete confirmation names them. Deleting a Manager that has active or admitted work, queued messages or a runtime that cannot prove it is idle now returns 409 instead of cancelling it; Manager tool executions are admitted under the retirement lock and refused while the Manager is retiring. No schema change. ([#773](https://github.com/foolzzz/looper/pull/773))

## [2.13.176] - 2026-10-27

### Fixed

- **Interactive template tasks fall back; schedule imports check dependencies.** A task created from a template through `looper_task_create` uses the built-in profile when a role template's Agent Profile is off the project's list or fails the capability check, drops items that are no longer installed, and lists each fallback in the returned configuration block (`模板角色回退`). Schedules stay strict. Configuration import preview and apply now check a schedule's profiles, role templates and items against the import's final graph and skip a schedule that could not run; installs are processed before schedules. No schema change. ([#779](https://github.com/foolzzz/looper/pull/779))

## [2.13.175] - 2026-10-27

### Fixed

- **Schedules: a claimed gate's output survives a rename or notification edit.** A schedule's execution fingerprint now covers only execution settings (not the name, notifications or the `enabled` flag, which is checked separately), a gate run's stdout is saved before the configuration check, and each gating run records its fingerprint in the new `schedule_runs.execution_snapshot` column (also in the run view). Carried input skips earlier runs whose snapshot differs from the current execution settings. No prompt or tool change. ([#777](https://github.com/foolzzz/looper/pull/777))

## [2.13.174] - 2026-10-27

### Changed

- **Prompt-regression dialogs: Manager budget and api session readback.** With `--manager-agent`, the run budget (`--max-budget-usd`) is now written to the selected Manager profile's role settings together with `profile_id`. After an api Manager dialog, a new check reads back that every completed api turn in the Manager's current session has an `api_sessions` row whose protocol matches the Manager profile's, and a neutral `api_session_items` entry; a mismatch is added to the dialog's problems and fails it. Evaluation tooling only; no runtime, prompt or tool change. ([#764](https://github.com/foolzzz/looper/pull/764))

## [2.13.173] - 2026-10-27

### Changed

- **Configuration is `looper-config/v4` only.** Export always writes v4 and import refuses any other format, and a top-level field outside the v4 set (including `loopx_version`), before work begins; an invalid pending import file is discarded. The older-format conversions are removed: import such a file on v2.13.165, upgrade that installation, then export v4. The Claude Code agent teams switch is dropped from layer environments on export and import. ([#761](https://github.com/foolzzz/looper/pull/761))

### Removed

- **Scheduler minimum interval variable.** `LOOPER_SCHEDULE_MIN_INTERVAL_SECONDS` and `LOOPX_SCHEDULE_MIN_INTERVAL_SECONDS` no longer apply; only the stored setting or the built-in 300 seconds does, and the source `env` is gone from the settings page. ([#761](https://github.com/foolzzz/looper/pull/761))

## [2.13.172] - 2026-10-27

### Added

- **Resident runner sessions for Manager and Planner.** `RunnerSession` drives a Manager or Planner turn through a runner process owned by a shared supervisor, with its host tools and per-turn budget limits wired into the Manager and Planner tiers, and `looper serve` can own a runner supervisor and stop it at shutdown. Nothing in Looper creates a `RunnerSession` or passes a runner supervisor to serve yet. ([#768](https://github.com/foolzzz/looper/pull/768))

### Fixed

- **Cancelled close settlement.** After `session/close` is acknowledged, a cancelled settlement wait now leaves the session `close_failed` with local settlement and a tombstone, instead of leaving it `closing` and raising `CancelledError` out of the lease release. ([#776](https://github.com/foolzzz/looper/pull/776))

## [2.13.171] - 2026-10-27

### Fixed

- **Runner session close.** Closing a runner session is one explicit per-session state machine: a close that fails, is rejected or times out stays local to its session and the session keeps its capacity until cleanup completes, closed sessions leave bounded tombstones so late updates are dropped, and the supervisor keeps a lease whose close failed so the close can be retried. Nothing in Looper calls the runner bridge yet. ([#769](https://github.com/foolzzz/looper/pull/769))
- **Release smoke.** The wheel smoke no longer runs the removed `loopx` command, which blocked the v2.13.170 release; it asserts the wheel installs only `looper`. ([#771](https://github.com/foolzzz/looper/pull/771))

## [2.13.170] - 2026-10-27

### Removed

- **Retired entry points and runtime deployment fallbacks.** The `loopx` command, the installer's removal of an old `loopx` package, the automatic `~/.loopx` to `~/.looper` move, the `com.loopx.serve` unit replacement, `looper serve --format`, the old dashboard hash redirects and the `loopx-chat-*` browser keys are gone; `service install` and `init-ops` read deployment settings more simply. Current deployment and routing are kept. ([#762](https://github.com/foolzzz/looper/pull/762))

## [2.13.169] - 2026-10-27

### Fixed

- **Runner session isolation.** One session's close or cancel failure, a failing request-end callback, and late updates after a close no longer fail the runner generation or the shared connection: abandoned cancels are bounded and their late responses dropped, failed request-end processing settles only that trace, and a rejected session close no longer marks the generation failed. Nothing in Looper calls the runner bridge yet. ([#763](https://github.com/foolzzz/looper/pull/763))

## [2.13.168] - 2026-10-27

### Fixed

- **Runner supervision.** The supervisor tracks and reaps a runner's children, including ones in their own process groups, bounds the stderr drain so recovery and shutdown cannot hang, resolves only `Path` launch arguments instead of any string naming a file, and treats a slow or transiently failing initialize as a retryable start failure. Nothing in Looper calls the supervisor yet. ([#755](https://github.com/foolzzz/looper/pull/755))

## [2.13.167] - 2026-10-27

### Added

- **Manager-only profile for CPA dialog evals.** `dialogs --manager-agent SPEC.json` registers the supplied agent spec and runs the Manager alone on it, with api and Codex example specs under `evals/agents/`. Only the evaluation CLI and its documentation change. ([#725](https://github.com/foolzzz/looper/pull/725))

### Changed

- **Eval profile switch.** A real profile-switch dialog now defaults to a distinct profile that keeps the selected Manager's runtime, model, effort and prompt options; an explicit `--switch-agent` still overrides it. ([#725](https://github.com/foolzzz/looper/pull/725))

### Fixed

- **Runner protocol, bridge and turn policy.** Frame reads are bounded by the remaining frame budget, usage not matched by an authorization is settled as failed, a rejected prompt or close no longer poisons the shared connection or leaves stale session state, a long room-inbox poll gets a matching tool timeout, and a settled turn applies the actual run and task caps. ([#754](https://github.com/foolzzz/looper/pull/754))

## [2.13.166] - 2026-10-27

### Added

- **Runner supervisor.** `RunnerSupervisor` owns runner processes: a strict launch environment, private runtime directories, one live process per configured kind, a session cap, crash restart with bounded backoff and joined shutdown. Nothing in Looper calls it yet. ([#751](https://github.com/foolzzz/looper/pull/751))

### Changed

- **Runner turn loss.** A turn whose runner is lost now settles with the host-owned outcome `lost`, which stays the terminal cause even under a cap, and counts only the requests the bridge completed. ([#751](https://github.com/foolzzz/looper/pull/751))

## [2.13.165] - 2026-10-27

### Fixed

- **Manager deletion.** Deleting a scenario Manager now checks tasks, schedules, bots and chat bindings before stopping its reply, so a refused deletion leaves the current reply and queued messages alone. The checks run again under the row lock after the drain, installs wait for a deletion, and a Manager's drain is bounded at 10 s. ([#727](https://github.com/foolzzz/looper/pull/727))

## [2.13.164] - 2026-10-27

### Added

- **Runner bridge.** Adds `RunnerBridge` in `looper/agents/runtimes/runner/bridge.py`: one runner stdio connection with request matching, a session table and translation of runner updates into Looper's existing event shape, routing tool and budget requests to `RunnerTurn`. Nothing in Looper calls it yet. ([#744](https://github.com/foolzzz/looper/pull/744))

## [2.13.163] - 2026-10-27

### Added

- **Runner turn policy.** Adds `RunnerTurn` in `looper/agents/runtimes/runner/turn.py`, which admits platform tool calls for one runner trace and enforces request, run-cap and task-cap budgets with fail-closed accounting. Nothing in Looper calls it yet. ([#743](https://github.com/foolzzz/looper/pull/743))

### Changed

- **Shared platform tool helpers.** The Manager tool adapter's argument parsing, invalid-argument error and 100 KB result bound moved into helpers in `looper/agents/runtimes/api/tools.py` without changing their output, and a `PlannerTurnTools` adapter was added for Planner dispatch that no runtime uses yet. ([#743](https://github.com/foolzzz/looper/pull/743))

## [2.13.162] - 2026-10-27

### Added

- **Core runner wire contract.** Defines the typed JSON-RPC messages and bounded line-feed framing (protocol 0.1) for agent SDK runners in `looper/agents/runtimes/runner/protocol.py`, with a JSON Schema and shared vectors under `runners/protocol/`. Nothing in Looper calls it yet; the only dependency added is `jsonschema` in the `test` extra. ([#740](https://github.com/foolzzz/looper/pull/740))

## [2.13.161] - 2026-10-27

### Changed

- **Scenario Manager documentation matches the shipped behavior.** The architecture document, the scenario Manager RFC and the long-horizon plan now describe idle suspension, deleted-Manager cleanup, schedule ownership and templates, Manager installs and configuration transfer v4, and a new integration regression covers the portable graph. Documentation and tests only. ([#737](https://github.com/foolzzz/looper/pull/737))

### Added

- **RFC for agent SDK runners.** Proposes Pi, DSH and Norma runners in their native languages, driven by Looper over JSON-RPC on stdio; the maintainer agreed to develop it from stage S0. Design document only; no code. ([#703](https://github.com/foolzzz/looper/pull/703))

## [2.13.160] - 2026-10-27

### Added

- **Settings can manage a Manager's own plugins and skills.** Each Manager in Settings gets a "Plugins and skills" section that lists inherited global installs and the Manager's additions, adds, enables, disables and removes additions through the `manager_installs` operator API, and reads the committed state back after every change. It is hidden for the built-in default Manager unless the Manager has additions or an error. ([#735](https://github.com/foolzzz/looper/pull/735))

## [2.13.159] - 2026-10-27

### Added

- **An operator can install a global plugin or skill for one Manager.** The extras load on top of the Manager's inherited global installs at its next safe turn, through the new operator-only `manager_installs.list`, `put` and `delete` operations (`loopercli manager-installs`). Configuration export and import carry them, catalog deletion counts them, and three new prompt-regression dialogs cover installed, isolated and default Managers. ([#732](https://github.com/foolzzz/looper/pull/732))

## [2.13.158] - 2026-10-26

### Fixed

- **A failed Claude Code background Agent launch no longer keeps the Manager process from being suspended when idle.** The untracked background-job marker is now cleared when the launch returns an error result without a `task_started` event; jobs that already started stay tracked. ([#729](https://github.com/foolzzz/looper/pull/729))

## [2.13.157] - 2026-10-26

### Added

- **Deleted Manager history can be purged after a retention window.** Two operator-only operations, `manager_cleanup.preview` and `manager_cleanup.purge` (`/api/v1/manager_cleanup/*`, the generated `loopercli manager-cleanup` and a control in Settings → Managers), preview and then permanently remove a deleted Manager's chat message bodies, run records with their events, and action records, once the Manager has been deleted for at least 30 days (default 30, integer 30 to 3650). The Manager row and its thread ownership rows stay as identity tombstones, so the key and old sessions are never reassigned. Purge needs a confirmation, rechecks eligibility at execution, runs in one transaction and is blocked by live agents, pending messages or retries, tasks, bots, chat bindings, schedules or running records. There is no automatic cleaner and no schema migration. ([#728](https://github.com/foolzzz/looper/pull/728))

## [2.13.156] - 2026-10-26

### Added

- **Idle scenario Managers are suspended and resumed.** A fleet sweep closes the resident Claude process of a scenario Manager that has been idle for its `idle_timeout_seconds` (0 = off, otherwise 60 to 86400; default 1800, the built-in Manager always 0) and resumes its saved session on the next message. A process with background jobs, pending messages or an unknown lifecycle state is kept; Grok ACP and per-turn runtimes never close. The field is stored per Manager (schema migration), in the Managers API, the `/api/v1` config schema, configuration transfer and the Managers settings form. ([#719](https://github.com/foolzzz/looper/pull/719))

## [2.13.155] - 2026-10-26

### Fixed

- **The api deadline test is reliable and stricter.** `test_deadlines_abort_io_and_close_server_connections` warms up the SDK before imposing the deadline and checks that a deadline during an SDK retry ends the turn as an unavailable failure with no history, tool call or `RequestDone` event. Tests only; no production code changed. ([#718](https://github.com/foolzzz/looper/pull/718))

## [2.13.154] - 2026-10-26

### Fixed

- **api Manager sessions stay consistent across a restart and a Manager deletion.** `api_sessions` stores the last known `context_tokens` (backfilled once from the run records), so a restarted api Manager applies the context handoff threshold. The session row is created before the first request and removed if that request leaves no turn; a late append or context save can no longer recreate a deleted session. Deleting a scenario Manager through `managers.delete` now stops it and waits for its turn, then deletes the session pointer and api history in one transaction, and restores the Manager if the delete fails. ([#715](https://github.com/foolzzz/looper/pull/715))

## [2.13.153] - 2026-10-26

### Added

- **A schedule can run its owner Manager's task template.** A schedule stores `template_key` and static `template_inputs` (strings); each firing renders the template's requirement and creates the task with a template snapshot, the template's role templates as first role versions, and merged Agent Profiles. Fixed settings (project, work directory, profiles, rendered length, owner policy) are checked on save and again at fire, and a gate result from an older configuration is discarded. Adds `schedules.template_key` and `template_inputs` with a foreign key to the Manager's templates, so a template used by a schedule cannot be deleted. The v1 schedule schema, `looper-config` schedule entries and the schedule forms carry the two fields. The configuration export tool and its note now name `looper-config/v4` and report `bots_left_out`. ([#711](https://github.com/foolzzz/looper/pull/711))

## [2.13.152] - 2026-10-26

### Fixed

- **api request logs carry their fields, and Stop works while Manager tools load.** Each api request is logged as `api_request key=value ...` (redacted) with new `request` and `outcome` fields; Stop now ends a turn that is still waiting for the platform tool list. ([#713](https://github.com/foolzzz/looper/pull/713))

## [2.13.151] - 2026-10-26

### Changed

- **api Manager sessions persist in PostgreSQL and hand over when the context fills.** Conversation history is stored per completed request, so it survives a restart; a stored session is refused if its protocol differs. Above the smaller of 70% of the context window and 200,000 tokens, the Manager summarizes in a tool-free turn and continues in a new session. Adds the `api_sessions` and `api_session_items` tables and `agent_sessions.pending_handoff`. ([#688](https://github.com/foolzzz/looper/pull/688))

## [2.13.150] - 2026-10-26

### Fixed

- **The dashboard Tasks page keeps updating under slow responses.** The list now polls three seconds after the previous request settles, instead of on a fixed timer, so a slow response is applied rather than discarded. A Show more page is dropped if a poll has since changed its cursor, so rows are no longer lost. Dashboard only; no API change. ([#708](https://github.com/foolzzz/looper/pull/708))

## [2.13.149] - 2026-10-26

### Changed

- **Task lists can be filtered by Manager.** The dashboard Tasks page has a Manager select (with `manager` and `query` in its URL), the v1 `tasks.page` operation accepts `manager_id`, and status counts follow the filter. A `manager_id` naming no Manager returns an empty list. The client's task tool gains `manager_id` for `action: list` only; a client-scoped call sees only its own Manager's tasks. The Manager's own task tool is unchanged. ([#705](https://github.com/foolzzz/looper/pull/705))

## [2.13.148] - 2026-10-26

### Changed

- **A schedule has an immutable Manager owner.** `schedules.manager_id` (default `manager`, so old schedules stay with the default Manager) is chosen when a schedule is created through the API, the v1 API, the Manager's schedule tool or the dashboard's new Owner select, and cannot change afterwards. The tasks a schedule creates belong to that Manager and use its existing reporting. A firing or an enabling is refused when the owner is deleted, disabled or requires a template. Deleting a Manager that owns a schedule answers 409. Configuration export writes `manager` for a non-default owner; import skips a schedule whose owner is missing, requires a template or differs from the stored one, and locks incoming schedules before Managers. The schedule and run views gain `manager_id` (and `manager_name`). A schedule a Manager creates is now owned by that Manager; its `get` result still omits the owner. Tool declarations and prompts are unchanged. ([#695](https://github.com/foolzzz/looper/pull/695))

## [2.13.147] - 2026-10-26

### Fixed

- **An unavailable in-process runtime shows its reinstall hint in Agent Profiles.** In Settings → Agent Profiles, a disabled in-process runtime such as Model API (SDK) now shows its probe error (for example, reinstall Looper) in the Runtime option text and tooltip instead of "not on the server's PATH"; it falls back to "not available" when there is no probe error. A CLI runtime keeps the PATH wording. The Runtime select can now shrink and truncate long option text. Only the dashboard changes; prompts, tool declarations and the API are unchanged. ([#700](https://github.com/foolzzz/looper/pull/700))

## [2.13.146] - 2026-10-26

### Fixed

- **A configuration import may omit the name of an existing task template.** The overlay rule from #689 now also holds in the HTTP preview and upload paths: a new import-only schema (`ConfigImportDocument`) requires only the template `key`, while `ConfigDocument` and exports still require the full identity. After the stored template is merged in, a template without a name is rejected with an error that names its key, so a new template still needs one. Prompts and tool declarations are unchanged. ([#697](https://github.com/foolzzz/looper/pull/697))

## [2.13.145] - 2026-10-26

### Changed

- **Settings → Agent Runtimes shows the api runtime.** The Model API (SDK) card is listed as an in-process SDK runtime: its path row reads "Runs inside looper serve", a missing Python package shows the probe's reinstall error (the runtime type view gains an optional `probe_error`), and the "norma" placeholder is dropped from the planned runtimes. The registry view probes an in-process type that has no registered runtime so the diagnosis stays visible. agent-system.md, the API runtime RFC and design.md describe the runtime; a new test file checks the Agent Profile form, the Roles and project/task selectors, the chat stop button, Telegram and Lark `/profile` and `/stop`, `looper doctor` and `loopercli` against the RFC's entry-point table. Prompts and tool declarations are unchanged. ([#696](https://github.com/foolzzz/looper/pull/696))

## [2.13.144] - 2026-10-26

### Fixed

- **Configuration import keeps stored template fields the file omits.** When the target already stores a task template for the same Manager and key, the import overlays the file's keys on the stored template before references are resolved and fields validated, so preview and apply agree. The stored directory reminder (`repoint`) is not carried over. Prompts and tool declarations are unchanged. ([#689](https://github.com/foolzzz/looper/pull/689))

## [2.13.143] - 2026-10-26

### Added

- **Stopping an api Manager reply works.** `ApiRuntime` and `ApiSession` now declare `can_interrupt`; `interrupt()` requests the turn's `TurnCancel` and waits up to 5 seconds for the turn to finish (a tool call that is still running is never cancelled mid-write), and the turn reports `StopMethod.CANCEL`. A stop requested before the first request, or a cancelled turn that sent none, ends as a user stop without a request. Per-request details (upstream ids redacted, an `incomplete` count) are kept in the run record under `api` through a new `RuntimeAdapter.result_notes` hook, and each request writes one structured `looper.agents.runtimes.api` log line (agent, protocol, model, host, status, durations, retries, token counts, completeness, redacted upstream id). A request that ends without usage is now recorded as unknown, not zero: token sums stay unset when no request reported a count, and the run's cost is cleared when usage is incomplete. Prompts and tool declarations are unchanged. ([#687](https://github.com/foolzzz/looper/pull/687))

## [2.13.142] - 2026-10-26

### Added

- **Configuration transfer carries Manager bots.** An export now includes every added channel bot with its `manager_id` (`looper-config/v4`; a file with only built-in channels and the default Manager stays `v3`), and import matches bots by immutable channel id. Import validates the whole graph before writing: closed `BotConfig` fields, well-formed unique ids, an existing non-deleted Manager, no reassignment of an existing bot's type or owner, no reuse of an already allocated id (the id counter only moves forward), and no two bots resolving to the same Telegram token, Lark profile or app id. New and changed bots import disabled with a plan note and a credential follow-up; an identical bot keeps its local enablement. Bot credentials, chat bindings and `bound_chats_only` policy never travel, even with secrets included, and a bot in a pre-v4 file is refused. The dashboard Import/Export text says so. Prompts and tool declarations are unchanged. ([#681](https://github.com/foolzzz/looper/pull/681))

## [2.13.141] - 2026-10-26

### Added

- **The Manager can answer on an api Profile.** `ApiRuntime.resident_session` now returns an `ApiSession` (`looper/agents/runtimes/api/session.py`) that keeps the neutral conversation history in memory (at most four sessions per owner), runs the Responses loop (at most 30 requests per turn) and turns the loop's events into the internal events the Manager already reads. Platform tools are called in the service process through `ManagerOps.call` (`looper/agents/runtimes/api/tools.py`) with the same confirmation and audit as the MCP bridge; a tool result over 100 KB is cut with a note. Launches on this runtime add a short runtime note to the system prompt, the soft cap applies, and the `api` adapter joins `ADAPTERS`, so startup registers the built-in `api` runtime (`rt-api`) when the `openai` package is installed. It runs only the Manager role and needs a profile with an API key; existing profiles are unchanged. Sessions are not persisted and stop is still refused. The dashboard card for the runtime follows in a later change. ([#684](https://github.com/foolzzz/looper/pull/684))

## [2.13.140] - 2026-10-26

### Changed

- **Hardened OpenAI Responses codec.** It refuses `OPENAI_ORG_ID`, `OPENAI_PROJECT_ID`, `OPENAI_ADMIN_KEY`, `OPENAI_CUSTOM_HEADERS` and `OPENAI_LOG` before importing the SDK and clears ambient organization, project and header settings; the loop counts SDK retries against the request limit and passes the remainder to the codec as `max_attempts` (`RequestLimitReached` ends the turn with `MAX_REQUESTS`); usage is kept from failed and incomplete responses and recorded as incomplete when a count is missing; encrypted reasoning is always requested; a stream that ends without a terminal event is marked for the existing safe resend. Nothing in Looper calls the codec yet, so no Manager, session, adapter or entry point changes behavior. No prompt or tool declaration changes. ([#683](https://github.com/foolzzz/looper/pull/683))

## [2.13.139] - 2026-10-26

### Added

- **OpenAI Responses codec for the API runtime loop.** `looper/agents/runtimes/api/responses.py` adds the first protocol codec: it uses the official async OpenAI SDK (no proxy environment, explicit key and base URL), sends the full input with `store=false` and function tools, replays encrypted reasoning only for the same protocol and model, assembles output by index and id and takes the final content from `response.completed`, maps errors and usage, and applies the fixed timeouts and two status-based retries (a provider's `x-should-retry` is ignored). `loop_for` now returns the Responses loop; other protocols are still refused. Nothing in Looper calls `loop_for` yet, so no Manager, session, adapter or entry point changes behavior. No prompt or tool declaration changes. A scripted local HTTP/SSE model server is added for the tests. ([#677](https://github.com/foolzzz/looper/pull/677))

## [2.13.138] - 2026-10-26

### Added

- **Scenario Managers and task templates in configuration export and import.** The export writes `looper-config/v4` with a `managers` section (immutable ids, profiles and projects by name, no machine paths; a template's local directory is flagged `repoint`) whenever a non-default Manager exists, and otherwise the unchanged v3. The import validates the whole Manager graph before writing, matches Managers by id and templates by Manager and key, never takes a working directory from the file, leaves unchanged entries alone and previews through the existing confirmation flow. A client identity may not stage a file with Managers, added bots or Manager installs; the check runs at upload and again at confirmation. `looper config` commands accept the operator token options and the dashboard text describes the change. No prompt or tool declaration changes. ([#670](https://github.com/foolzzz/looper/pull/670))

## [2.13.137] - 2026-10-26

### Added

- **Neutral agent loop for the planned `api` runtime.** `looper/agents/runtimes/api/loop.py` ports Norma's turn and tool-call cycle into typed asyncio Python behind `AgentLoop`, with versioned protocol-neutral session items, serial tool dispatch after a complete response, a request limit, cancellation, one safe stream resend and per-request records. Nothing imports it yet and `loop_for` rejects every protocol until a codec lands, so runtime behavior and prompts are unchanged. Adds `THIRD_PARTY_NOTICES.txt` (Norma MIT notice) as wheel package data. ([#674](https://github.com/foolzzz/looper/pull/674))

## [2.13.136] - 2026-10-26

### Changed

- **M9d plan milestone points at the Norma loop.** The long-horizon plan's M9d row and section now describe the approved `api` runtime with a Norma loop port instead of waiting for a Norma SDK. Documentation only; no code, schema, API or prompt changes. ([#673](https://github.com/foolzzz/looper/pull/673))

## [2.13.135] - 2026-10-26

### Changed

- **API runtime design updated in the docs.** The API runtime RFC and the long-horizon plan now record the maintainer's decisions: a Norma-derived typed asyncio loop, protocol-neutral session storage, a retained MIT notice, an original handoff prompt and the cwd/`add_dirs`, allowlisted-environment and private-HOME boundary for future tools. Documentation only; no code, schema, API or prompt changes. ([#669](https://github.com/foolzzz/looper/pull/669))

## [2.13.134] - 2026-10-26

### Changed

- **Scenario Managers stage 3 is marked as implemented in the docs.** The scenario-Managers RFC and the long-horizon plan now record the maintainer's confirmation of the seven recommended semantics. Documentation only; no code, schema, API or prompt changes. ([#667](https://github.com/foolzzz/looper/pull/667))

## [2.13.133] - 2026-10-25

### Changed

- **Chat binding and routing decisions are logged at their boundaries.** Adapters now log why a chat message was admitted, silenced or answered because its target is off; binding and policy writes, refused operator-only calls and native stop log their outcomes. The published routing snapshot after a write is now derived from the snapshot read under the write lock instead of a second read. No schema, API or prompt changes. ([#665](https://github.com/foolzzz/looper/pull/665))

## [2.13.132] - 2026-10-25

### Changed

- **Chat-bound Managers are tested end to end and documented.** New database-backed and browser tests cover rebinding, bound-only silence, the generated operator CLI, native stop and the two Settings pages, and the architecture documents now match the merged behavior. No production code changes. ([#662](https://github.com/foolzzz/looper/pull/662))

## [2.13.131] - 2026-10-25

### Fixed

- **The Channels chat bindings view stays in step with the server.** Page boundaries are rebuilt from each read, every write (even a refused one) is followed by a full re-read that keeps the write's error, and the unbind option reads "Leave unbound (silent)" when Only bound chats is on. ([#661](https://github.com/foolzzz/looper/pull/661))

## [2.13.130] - 2026-10-25

### Added

- **Managers settings lists each Manager's chat bindings and can move or unbind them.** Unbinding first explains what happens to the chat, and the list is re-read from the server after each write. ([#657](https://github.com/foolzzz/looper/pull/657))
- **Channels settings binds observed bot chats and saves the Only bound chats switch.** Each Telegram or Lark card lists observed chats with their effective Manager; changes apply to future messages at once. ([#658](https://github.com/foolzzz/looper/pull/658))

### Changed

- **The channel card and Channels page now say that only bot connection, credential and allowlist changes need a restart.** The saved badge reads "Saved — restart to apply bot settings". ([#658](https://github.com/foolzzz/looper/pull/658))

## [2.13.129] - 2026-10-25

### Added

- **Operator-only v1 operations manage native chat bindings and the bound-chats-only policy.** `manager_chat_bindings.list/put/delete` and `channel_chats.list/set_policy` work on the live routing snapshot, generated CLI commands for operator-only operations take an operator token, and the dashboard gets a typed client module. ([#655](https://github.com/foolzzz/looper/pull/655))

### Changed

- **An API client can no longer delete a bot that has chat bindings or the bound-chats-only policy.** Bot removal through v1 now goes through the routing-aware delete; operators can still remove such a bot. ([#655](https://github.com/foolzzz/looper/pull/655))

## [2.13.128] - 2026-10-25

### Changed

- **Native Telegram and Lark bot chats are routed to their bound Managers from a live snapshot, without a restart.** Each registered bot loads a routing snapshot (owner Manager, bound-chats-only policy, per-chat bindings) and the adapter resolves every incoming chat against it. A chat that is not bound while the policy is bound-chats-only is dropped silently; accepted messages carry a pinned channel thread identity, and the stop command still reaches the fleet when the bound Manager is off. The Manager accepts an unsuffixed thread identity only for the bot's own owner Manager. ([#652](https://github.com/foolzzz/looper/pull/652))

## [2.13.127] - 2026-10-25

### Changed

- **The stop command of a Telegram or Lark chat stops that chat's replies in every running Manager.** The fleet snapshots each Manager's live and queued turns for the bot and chat, stops them, and answers with a code-owned acknowledgement that reports partial or failed stops. The experimental stop switch and the runtime interruption contract are unchanged. ([#650](https://github.com/foolzzz/looper/pull/650))

## [2.13.126] - 2026-10-25

### Changed

- **Telegram and Lark conversation history checks which Manager owns the conversation.** A Manager stores a turn and claims or checks the conversation in one transaction; a turn from a non-owner is rejected and logged. Reply recording only stores answers from a Manager. A web `session_id` no longer names a Telegram or Lark conversation. New helpers in `looper/agents/message.py` define an immutable bot conversation id; nothing builds a suffixed id yet. ([#645](https://github.com/foolzzz/looper/pull/645))

## [2.13.125] - 2026-10-25

### Added

- **Durable storage for Manager chat bindings and observed chats.** A new column `channel_configs.bound_chats_only` and the tables `manager_chat_bindings`, `channel_seen_chats` and `channel_unbound_chats`, with the storage module `looper/db/chat_bindings.py`. Nothing calls the module yet and no message routing is enabled; channel views report `bound_chats_only` as false. ([#646](https://github.com/foolzzz/looper/pull/646))

### Changed

- **Deleting a Manager with chat bindings is refused.** `delete_manager` returns `has_bindings` and the API answers 409 asking to unbind first. No binding can be created yet. ([#646](https://github.com/foolzzz/looper/pull/646))

## [2.13.124] - 2026-10-25

### Changed

- **Development plan marks the insecure-context dashboard fix as done.** One entry in section 5.1 of the long-horizon agent context plan (`docs/plans/2026-10-13-long-horizon-agent-context.zh-CN.md`) is struck through and points to the fix. Documentation only; no code, schema or behavior changed. ([#643](https://github.com/foolzzz/looper/pull/643))

## [2.13.123] - 2026-10-25

### Fixed

- **Restarting a task is confirmed even when old run records look stale.** The dashboard's task page decided a restart had taken effect by comparing the task's status, its completion time and its lifetime run count. A stale historical run record, or a restart that was stopped before completing, could leave that comparison unable to tell a new attempt from the old one. A new `tasks.attempt_ended_at` column now marks the end of the current attempt, including Stop, and is cleared on restart. `task_detail` returns it and the page confirms the restart from it. Tasks that ended before the upgrade keep it empty (unknown). ([#633](https://github.com/foolzzz/looper/pull/633))

## [2.13.122] - 2026-10-25

### Changed

- **Tests pin the per-conversation chat draft handling.** A new browser test and a new component test check that an unsent draft stays with its own Manager and conversation across switching, transcript links, going back and a reload, and that nothing is sent. Two existing browser tests now wait for the restored session's history to render before sending. Tests only: no shipped code, route, stored data format, Manager tool declaration or prompt changed. ([#638](https://github.com/foolzzz/looper/pull/638))

## [2.13.121] - 2026-10-25

### Fixed

- **A failed Retry on the Gates list keeps the loaded pages and their paging boundary.** The list's cursor is now committed with its rows, so a Retry that fails leaves the rows, the boundary and the error message unchanged and the next "Show more" continues from the earlier boundary; a successful Retry replaces rows and boundary together. Dashboard only: no route, stored data format, Manager tool declaration or prompt changed. ([#636](https://github.com/foolzzz/looper/pull/636))

## [2.13.120] - 2026-10-25

### Fixed

- **A chat send stays bound to its writable conversation while a read-only or unresolved link is open.** Opening a transcript or an unresolved conversation link no longer cancels the pending send, its reply stream or its queued messages; only adopting a different writable Manager or session does. The unsent draft is now kept per Manager and session in the browser's session storage, so it survives switching and reloading, and queued text whose composer is hidden stays in its thread's queue instead of being pulled into the wrong draft. Dashboard only: no route, stored data format, Manager tool declaration or prompt changed. ([#625](https://github.com/foolzzz/looper/pull/625))

## [2.13.119] - 2026-10-25

### Fixed

- **`loopercli config --help` lists the handwritten `export` and `import` commands with descriptions.** They were named only in the usage line, while the commands generated from the API were listed with descriptions; each now has a help line (`export`: export configuration as JSON to a file or stdout; `import`: preview configuration, request confirmation to apply, or cancel). Help text only: no route, option, stored data format, Manager tool declaration or prompt changed. ([#630](https://github.com/foolzzz/looper/pull/630))

## [2.13.118] - 2026-10-25

### Fixed

- **The Gates page Retry button recovers pagination when the saved boundary has expired.** After a failed load, Retry now requests the first page without the saved pagination boundary and replaces the rows with the result only on success; a failed Retry keeps the saved boundary and the rows already shown. An older refresh that finishes after a Retry is ignored. A gate whose answer editor is open stays mounted when a recovered page omits it, and rows merged from a further page replace same-key rows instead of duplicating them. Dashboard only: no route, stored data format, Manager tool declaration or prompt changed. ([#626](https://github.com/foolzzz/looper/pull/626))

## [2.13.117] - 2026-10-25

### Fixed

- **Disabling a Lark bot no longer skips admission when the same save changes its allowed senders, and a Telegram stop drains updates before stopping reactions.** An explicit disable skips the same-bot check only when the identity and, for a Lark save with a `config`, the set of `allowed_open_ids` and the `allowlist_app_id` are unchanged; otherwise it is admitted like any other Lark save. The sender lists are compared as sets, so a reordered list keeps the stored app binding. The Telegram adapter now stops its reactions worker after the updater and application have stopped, since `Application.stop` drains updates whose handlers can still add reactions. No route, stored data format, Manager tool declaration or prompt changed. ([#627](https://github.com/foolzzz/looper/pull/627))

## [2.13.116] - 2026-10-25

### Fixed

- **Stopping a process tree now waits for SIGKILLed descendants to exit, and a cancelled stop no longer leaves them behind.** After SIGKILL, ending a tree waits up to `REAP_SEC` (2 s) for the processes it signalled to disappear, without expanding the tree or signalling again, and logs a warning for any still running. A cancelled tree end now waits for its child cleanups before the cancellation propagates, and a cancelled refresh of the tree publishes new pids together with their start identities, so they are not left excluded as unknown. A resident Claude stop that is cancelled now hurries its cleanup (skips the stdin-close grace) and waits for it before re-raising the cancellation. This stabilises the per-turn stop test of the process tree. No route, stored data format, Manager tool declaration or prompt changed. ([#620](https://github.com/foolzzz/looper/pull/620))

## [2.13.115] - 2026-10-25

### Fixed

- **The Gates list keeps its unread boundary across bounded refreshes, and a cancelled Planner stop no longer leaves Claude cleanup running.** The dashboard's gate list now asks the server for one row beyond its loaded window, so closed rows cannot erase the first unread gate's identity. When a saved boundary has no surviving row, the list restarts from the current rows only if the saved window had been exhausted; otherwise it fails with "The gate list changed while loading. Retry the request." instead of guessing. A page with no rows but more to load now still returns a continuation cursor. In the Planner, cancelling a stop while the resident Claude process is being cleaned up now hurries that cleanup (a kill skips the remaining stdin-close grace) and waits for it before returning, and the token files are removed in every case. No route, stored data format, Manager tool declaration or prompt changed. ([#618](https://github.com/foolzzz/looper/pull/618))

## [2.13.114] - 2026-10-25

### Fixed

- **Worker input delivery now tells a refusal from an unknown outcome, and unknown input is never replayed.** A run channel's `send` returns a `DeliveryResult` (`ACCEPTED`, `REJECTED` or `UNKNOWN`) instead of a bool-like success or an exception. Rejected means the runtime refused the input or nothing was written; unknown means bytes may have been written but no acknowledgement arrived (write-time timeout, broken pipe after writing, or a missing or malformed acknowledgement from OMP, Pi or Codex). The `delivered` field of the Worker input result message is now `true`, `false` or `null`. In the Planner, only a rejection keeps the user's message or steer for the Planner's next decision (`missed_messages`); an unknown outcome is reported to the user as unconfirmed and is not resent or kept. A timed-out Worker room reminder is no longer retried, and its UUID stays registered so a late echo is still suppressed and event reading continues. Also, a Claude turn abandoned by cancellation now discards the output the dying process still writes, so it is not attributed to a later turn. Planner chat replies for a forward changed: accepted keeps the reply, unknown says acceptance is unconfirmed and is not resent, rejected says the Worker did not accept it. No route, stored data format, Manager tool declaration or prompt changed. ([#607](https://github.com/foolzzz/looper/pull/607))

## [2.13.113] - 2026-10-25

### Added

- **Browser probes for the delayed configuration-download failure.** New `tests/test_configuration_download_browser.py` builds the dashboard and drives the configuration export in headless Chromium against synthetic API fixtures, comparing the saved bytes with the exported document for small and 5000-entry catalogs, immediate and delayed (activation expired) responses, and for cancelled, failed and invalid responses. Tests only, marked `installed` and skipped without Playwright or Chromium; they are reproduction probes, not evidence of a fixed defect. No production code changed. ([#614](https://github.com/foolzzz/looper/pull/614))

## [2.13.112] - 2026-10-25

### Fixed

- **A Manager cancelled mid-turn keeps its run record and text, and its Claude cleanup is finished.** When the message task is cancelled, the run record is now closed with the assistant text already handled, otherwise the deltas already shown, instead of no output; this also holds when the cancellation arrives during cleanup after a read failure or a stop. `ClaudeRunRecorder.end_left_open` gains an optional `output_text`. `ResidentClaude` runs the stop of a Claude process as its own tracked task: cancelling the caller does not cancel it, a turn or later `stop()` waits for it even after the process was forgotten, and a failing cleanup is logged. Manager and Claude CLI behavior only; no route, stored data format, Manager tool declaration or prompt changed. ([#612](https://github.com/foolzzz/looper/pull/612))
- **Selected Pi comparisons recompute their cost and repetitions.** `examples/pi/eval-prompt-comparison.sh` now sets `total_cost_usd` and `reps` of the subset it compares from the selected rows, not from the whole Pi run. Example script only; the package is unchanged. ([#610](https://github.com/foolzzz/looper/pull/610))

## [2.13.111] - 2026-10-25

### Fixed

- **A Telegram channel that fails while starting no longer leaks its resources.** If `initialize`, `start` or starting the poller raised (or was cancelled), `start()` now calls `stop()` before re-raising. The adapter builds and owns its two HTTP clients (one for polling, one for other calls, with the pool sizes `ApplicationBuilder` uses by default), because `Application.shutdown` does nothing when `initialize` failed. `stop()` now cancels the outbound task, stops the reaction tracker, stops the updater and application only if they are running, shuts down the application and both clients, and then clears its handles. A failure in one cleanup step is logged and does not skip the later ones. Channel adapter behavior only; no route, stored data, Manager tool declaration or prompt changed. ([#606](https://github.com/foolzzz/looper/pull/606))

## [2.13.110] - 2026-10-25

### Fixed

- **Chat sends and navigation stay bound to their conversation.** A send now belongs to the Manager and conversation it started in: a new send, or navigation to another Manager, a channel conversation or one that is loading, missing or another Manager's, aborts the request and closes the reply stream, even before the HTTP response arrives, and a late response or error is ignored instead of landing in the wrong thread. Sending from a read-only or unresolved view is refused. Choosing a row in the conversation list updates the address and the page adopts the thread from it; unsaved threads created in the page are remembered per Manager in local storage so Back and Forward return to them, while other empty ids show "Conversation not found." The page no longer saves the assistant reply itself, since the server's web channel adapter already saves it to the session the send was made from. Browser behavior only; no route, stored data, Manager tool declaration or prompt changed. ([#598](https://github.com/foolzzz/looper/pull/598))

## [2.13.109] - 2026-10-25

### Fixed

- **Channel saves keep their error class, and an unchanged Lark bot can be disabled without authentication.** Fixed validation messages for new or updated channel bots (missing Telegram token, Lark `app_id` or app secret, lark-cli profile, Manager reassignment) now reach the caller as `invalid` with that fixed text, never built from the request. A wrapped service failure with a 5xx status is returned as `unavailable` (`invalid credential request`) instead of being turned into a 400, and a channel lookup before a config update goes through the same error mapping, so a missing channel answers the same 404 with or without `config`. An update that only sets `enabled` to false on a Lark bot whose profile, `app_id`, token, `bot_token_env` and domain are unchanged no longer re-checks the Lark identity, so a bot with broken authentication can be turned off; every other Lark save still revalidates. Model-visible only as API error codes and messages of channel saves; no Manager tool declaration or prompt changed. ([#600](https://github.com/foolzzz/looper/pull/600))

## [2.13.108] - 2026-10-25

### Fixed

- **`loopercli` group help lists the commands generated from Looper's API.** `loopercli config --help` (or `-h`) now reads the OpenAPI document, so children such as `import-cancel`, `import-upload`, `import-apply` and `import-preview` appear beside the hand-written ones. Known hand-written children and other flags still make no request. If the document cannot be read, the help of the requested group is printed with a note that the API-made commands are not shown, and the exit code stays 0. Not model-visible; CLI help output only. ([#599](https://github.com/foolzzz/looper/pull/599))

## [2.13.107] - 2026-10-25

### Fixed

- **The task page confirms a restart before it ends recovery polling.** Start and Start over now read the task once before the request, so a Stop write that lands late is not taken for the requested run. After the request is accepted, a running task acknowledges the restart at once; a terminal task must show a changed status, `completed_at` or run count, with no run still counted as running, in two consecutive reads, because a detail read can show a new run count beside the old terminal row. While the request or the confirmation is pending, Start and Start over stay disabled and the Start over confirmation closes; a refused request re-enables them and shows its error, and leaving the task aborts the pending read. Not model-visible; dashboard only. ([#601](https://github.com/foolzzz/looper/pull/601))

## [2.13.106] - 2026-10-25

### Fixed

- **Credential-bearing dashboard operations keep actionable errors.** A new `PublicOpError` marks a domain refusal whose message is safe to show even when the operation accepts credentials; parser errors and arbitrary service exceptions stay private ("invalid credential request"). Provider-account not-found, conflict and invalid errors, Lark identity verification failures, and skill saves now return their own status and a stable explanation. Channel saves return "invalid sender allowlist: <format hint>" (never the submitted entry), "this bot is already added; update the existing bot instead", "Manager not found" or "channel not found"; a 500 stays private. An empty skill patch now reaches the skill service so it can say what to enter, and skill updates call the skill service directly so they cannot turn into an MCP write. Not a Manager tool change. ([#572](https://github.com/foolzzz/looper/pull/572))
- **The dashboard v1 migration is complete, and unused legacy code is gone.** Every operation now declares a concrete result schema (building the API document fails otherwise); `confirm` is registered last with the union of the results of the operations that need confirmation, `openapi` has a typed result, and client chat streams describe their events (`heartbeat` carries `{}`). The API document's description now states the public v1 scope. The unused `registryCall`, `putJson` and `failed` helpers and the `/api` base in `web/src/lib/api.ts`, and the unreachable config export/import and `_answer` handlers and two route patterns in `looper/agents/http_server.py`, are removed; docs now name the `/api/v1` routes. A test fails if production frontend code requests a non-v1 `/api` path. Model-visible only through the client API document. ([#591](https://github.com/foolzzz/looper/pull/591))

## [2.13.105] - 2026-10-25

### Fixed

- **The Gates page and its badge read only the rows they show, and a refresh no longer drops a loaded draft.** `fetchGates` used to read the server's whole ordered gate list even for a one-row badge. Ordinary reads (no saved cursor or `through` boundary) now request only the window `offset + limit` and check that the rows read match `min(window, total)`; saved boundaries still rebuild the full list so the server's ordering is kept. "Show more" now follows the server's `has_more` instead of comparing the loaded rows with the total, so an empty page no longer clears the saved cursor. A refresh across several windows rejects a changed `total` or a duplicated row with "Retry" and keeps the rows and any draft answer already on the page. Not model-visible; dashboard only. ([#586](https://github.com/foolzzz/looper/pull/586))

## [2.13.104] - 2026-10-25

### Fixed

- **The task page resumes Sessions activity after an asynchronous Start.** Start returns before the new run is visible, so the page could read the old terminal task, take it as the end of the new run and leave the Sessions stream closed. After a Start is accepted the page keeps polling the task until it sees the new run: a non-terminal status, a changed `completed_at`, or a higher run count (`cost.runs`). It then reopens the activity stream once, without mixing task ids or leaking subscriptions when the route changes during the request or the poll. A second click on Start while one is pending is ignored; a refused Start clears the pending state and shows its error; a run that ends as `failed` shows the task's error. Not model-visible; dashboard only. ([#590](https://github.com/foolzzz/looper/pull/590))

## [2.13.103] - 2026-10-25

### Fixed

- **Generated `looper config` subcommands are reachable from the command line.** `config import-upload`, `import-preview`, `import-apply` and `import-cancel` are generated from the service's OpenAPI document, but `config` is also a hand-written command, so the command line never loaded the document for it. It now loads the document when the word after `config` is not a registered hand-written child. The hand-written `config export` and `config import` keep their parsers; usage errors exit with code 2, send no operation and do not echo the argument, and an unreachable API still exits with code 4. Not model-visible. ([#583](https://github.com/foolzzz/looper/pull/583))

## [2.13.102] - 2026-10-25

### Changed

- **Task-creation confirmation for a new project now lists the project's execution settings.** When a client creates a task in a new project, the confirmation impact text, after the existing line about the new project and its working directory, lists every project execution control in schema order, including defaults and disabled controls. Examples are the per-task budget and its action, step review, step workspaces, whether wait steps may run shell commands, vault and operator-notes access, agent room and its limits. Each line names the field, its meaning and the effective value; a value the request did not set is marked as the default. The submitted arguments, validation and the same-session confirmation are unchanged and no row is written before confirmation. Model-visible: the impact text returned to the client changed. ([#581](https://github.com/foolzzz/looper/pull/581))

## [2.13.101] - 2026-10-25

### Fixed

- **The Planner's read-only inspection guidance now fits each runtime.** The default Planner prompt names the runtime's own reading tools (Read, Glob and Grep in Claude Code, equivalents elsewhere) and, where the runtime exposes a shell for reading as Codex does, allows read-only inspection such as `cat`, `ls` and `rg` under the existing sandbox, without seeking broader permissions; builds, tests and state-changing commands stay with Workers. The Planner turn now builds its system prompt after the launch is resolved, and a saved custom role prompt is still loaded unchanged. No write access is added. Model-visible: the default Planner system prompt text changed. ([#577](https://github.com/foolzzz/looper/pull/577))

## [2.13.100] - 2026-10-25

### Fixed

- **Saving or importing a Lark bot channel is refused when its app identity is ambiguous.** `refuse_same_bot` resolves the candidate's app through `_admission_app_id`: a lark-cli channel whose profile does not resolve to an app, or any stored lark-cli row that does not, is refused with HTTP 409 and a message that names no CLI error or profile. `update_bot` re-checks every Lark update under the bots lock, config import takes the same lock and refuses an unknown identity without partial writes, and the two built-in Lark rows that share an app on purpose (`builtin_lark_pair`) are not compared with each other. Behavior change for users: a Lark channel with an unresolvable lark-cli profile can no longer be saved or imported until the profile is fixed. Model-visible: none. ([#562](https://github.com/foolzzz/looper/pull/562))
- **The task-detail gate schema now matches the gate projection.** In `task_views.py`, a gate's `summary` is a nullable object of `decisions`, `assumptions` and `open` string arrays, `plan_change` a nullable object of `added`, `dropped` and `stopped` string arrays, and agenda `options` an array of strings; they were nullable strings and `{id, label}` objects. Declared schema only; response data and persisted gates are unchanged. Model-visible: none. ([#573](https://github.com/foolzzz/looper/pull/573))

## [2.13.99] - 2026-10-24

### Fixed

- **Saving a Manager template without `inputs` now stores an empty input list.** `put_template` in `looper/agents/managers_api.py` defaults an omitted `inputs` field to `[]`, so a template whose requirement names no placeholder can be created or replaced without declaring inputs, and a replace no longer keeps the old inputs. An explicit `null`, and any other non-list value or malformed item, is still refused, and a requirement with an unresolved placeholder is still refused. Model-visible: none. ([#576](https://github.com/foolzzz/looper/pull/576))

## [2.13.98] - 2026-10-24

### Fixed

- **A Worker's user-input delivery settles before the Planner stops waiting.** `WorkerPool.send_input` now bounds the input-channel wait and runtime handshake with one 4.5-second deadline, refuses without writing when the time left is below the channel's `send_timeout`, and never shortens the channel's own acceptance timeout. `RunChannel` gains `wait_input_ready()` and `send_timeout`; `_deliver_input` always publishes `WORKER_INPUT_RESULT`; the pool cancels and awaits its delivery tasks on stop. The Planner's `WORKER_INPUT_TIMEOUT` stays 5.0 seconds. Behavior change for users: a correction refused as late is no longer written afterwards. Model-visible: none. ([#554](https://github.com/foolzzz/looper/pull/554))

### Changed

- **Release evaluation tiers and the Pi comparison now match the 43-dialog selection.** The README uses explicitly authorized `*_DIALOG_CAP_USD` ceilings instead of caps measured on 24 dialogs. `eval-prompt-comparison.sh` runs Sonnet tasks and dialogs at two reps and the Opus tiers at one (37 case/reps), shares one cap and deadline, rejects incomplete, capped, skipped or mismatched reports, and records missing or partial baselines as unverified. Model-visible: none. ([#568](https://github.com/foolzzz/looper/pull/568))

## [2.13.97] - 2026-10-24

### Fixed

- **A reused process id can no longer be adopted into a turn's process tree.** `TurnTree.refresh` now checks observed process identities (start times) against the fresh process table before it expands the tree, and a pid whose start time changed stays excluded for the rest of the turn; `track` reads start times at turn start. Identities that cannot be proven are excluded for that observation, and a pid without an identity is ended only through the live subprocess handle, never by inferring a group. `end` refreshes before computing exclusions. Behavior change for users: stopping a turn no longer risks signalling an unrelated process that reused a pid mid-turn. Model-visible: none. ([#560](https://github.com/foolzzz/looper/pull/560))

## [2.13.96] - 2026-10-24

### Fixed

- **A bot row whose channel failed to start no longer reserves the bot's identity.** `_register_bots` recorded a row as started before its channel was registered, so when that channel failed, a later row for the same Telegram token or Lark app was refused as a duplicate while nothing served the bot. A row now counts as the owner only after its channel registered; the first row that starts owns the identity and later rows of that bot are still refused. Behavior change for users: with several rows for one bot, a failing row no longer blocks the next. Model-visible: none. ([#565](https://github.com/foolzzz/looper/pull/565))

## [2.13.95] - 2026-10-24

### Fixed

- **The Manager keeps ownership of a user turn through startup and shutdown.** Messages queued before the Manager's consumer exists (channel messages, journal replay) now get turn tokens when it starts, and a `/stop` among them is handled by code and never reaches the model; later messages from the same chat are registered after it. A `/stop` that reaches the message loop takes the same code path. A bridge write while the turn's events drain no longer clears the binding early: it is cleared when the turn is drained or boundedly abandoned, even if closing the run record is cancelled. When the message task is cancelled mid-turn, the turn is settled and its event handling abandoned, and the resident process is left to `ManagerAgent.stop` instead of being forgotten by repeated cancels. Behavior change for users: a queued or cancelled-turn `/stop` is honoured reliably. Model-visible: none. ([#557](https://github.com/foolzzz/looper/pull/557))

## [2.13.94] - 2026-10-24

### Fixed

- **The prompt-regression "start without waiting" check ignores subagent calls.** It pairs every start with its audit outcome, then anchors and counts only the Manager's own successful starts, so a subagent's failed or successful start no longer hides the Manager's start, and a subagent's native tools no longer count as the Manager waiting. Eval harness and tests only; behavior change for the product: none. Model-visible: none. ([#553](https://github.com/foolzzz/looper/pull/553))

## [2.13.93] - 2026-10-24

### Changed

- **Project management goes through v1.** Listing, creating, updating and deleting projects call the new `project_admin.list`, `.create`, `.update` and `.delete` operations (`POST /api/v1/project_admin/...`; the first is `read`, create and update `write`, delete `high` and confirmed by a client token). The compact `projects` operations gain typed result schemas. The dashboard uses them. Manager prompts and tools are unchanged. ([#523](https://github.com/foolzzz/looper/pull/523))
- **The operator API documentation names the v1 routes.** The READMEs, the agent-system architecture page and the design document list the migrated routes and their `OpOk`/`OpError` shapes; no code changed. ([#555](https://github.com/foolzzz/looper/pull/555))

### Removed

- **The legacy project routes:** `GET` and `POST /api/projects`, `PUT` and `DELETE /api/projects/{id}`. Use the `project_admin` operations. ([#523](https://github.com/foolzzz/looper/pull/523))

## [2.13.92] - 2026-10-24

### Fixed

- **A Planner's read permissions stay inside its own repository.** When the Planner's working directory is a symlink into a tree that is not a repository, the run no longer gets read access to the unrelated repository above the link. The link's own spelling still allows documents reached through it, and reads above the working directory inside the actual repository still work. Model prompts and tool declarations are unchanged. ([#552](https://github.com/foolzzz/looper/pull/552))

## [2.13.91] - 2026-10-24

### Changed

- **Task lists and full task details go through v1.** The Tasks list and a task's detail page call the new `tasks.page` and `tasks.detail` operations (`POST /api/v1/tasks/page` and `/detail`, both `read`, so client tokens may call them). The page takes the same filters as before (`project_id`, `schedule_id`, `group`, `status`, `before`, `limit`) plus a `query` that searches a task's id, title, requirement, project name and goal before paging, with status counts that follow it. Manager prompts and tools are unchanged. ([#532](https://github.com/foolzzz/looper/pull/532))
- **Scheduler, wait and knowledge-vault Settings go through v1.** Reading and saving them call the new `scheduler_settings`, `wait_settings` and `knowledge_vault` `.get` and `.update` operations (`POST /api/v1/...`), which use the same checks as before; the three updates are `high` risk and need confirmation from a client token. The dashboard uses them. Manager prompts and tools are unchanged. ([#549](https://github.com/foolzzz/looper/pull/549))

### Removed

- **The legacy task routes:** `GET /api/tasks` and `GET /api/tasks/<id>`. Use `tasks.page` and `tasks.detail`. ([#532](https://github.com/foolzzz/looper/pull/532))
- **The legacy settings routes:** `GET` and `PUT /api/scheduler-settings`, `/api/wait-settings` and `/api/knowledge-vault`. Use the `scheduler_settings`, `wait_settings` and `knowledge_vault` operations. ([#549](https://github.com/foolzzz/looper/pull/549))

## [2.13.90] - 2026-10-24

### Changed

- **Project setting layers and allowed profiles go through v1.** Reading and updating a project's settings (or one role's layer in it) and reading and replacing the profiles its Planners may choose call the new `project_agent_settings.get`, `.update`, `.update_role` and `allowed_profiles.get`, `.replace` operations (`POST /api/v1/...`), which use the same checks as before. An update that changes a concurrency limit or raises the spend cap asks for confirmation. The dashboard uses them. Manager prompts and tools are unchanged. ([#544](https://github.com/foolzzz/looper/pull/544))

### Removed

- **The legacy project routes:** `GET` and `PUT /api/projects/{id}/agent-settings`, `PUT /api/projects/{id}/agent-settings/roles/<role>` and `GET` and `PUT /api/projects/{id}/allowed-profiles`. Use the `project_agent_settings` and `allowed_profiles` operations. ([#544](https://github.com/foolzzz/looper/pull/544))

## [2.13.89] - 2026-10-24

### Changed

- **Provider account management in the dashboard goes through operator-only v1.** Listing, creating, editing and deleting a provider account and "Use the login again" call the new `provider_accounts.list`, `.create`, `.update`, `.delete` and `.clear_login_problem` operations (`POST /api/v1/provider_accounts/...`), which use the same registry checks as before. They refuse API clients, keep API keys out of the audit trail and answer credential errors without request details. The compact `providers.list`, `providers.register` and `providers.update` results are typed in the OpenAPI document. Manager prompts and tools are unchanged. ([#543](https://github.com/foolzzz/looper/pull/543))

### Removed

- **The legacy provider routes:** `GET` and `POST /api/providers`, `PUT` and `DELETE /api/providers/<id>` and `DELETE /api/providers/<id>/login-problem`. Use the `provider_accounts` operations. ([#543](https://github.com/foolzzz/looper/pull/543))

## [2.13.88] - 2026-10-24

### Changed

- **Agent Profile management and prompt previews in the dashboard go through v1.** Creating, editing and deleting a profile and previewing its prompt call the new `profiles.create`, `profiles.update`, `profiles.delete` (risk `high`, confirmed with the deletion impact) and `profiles.prompt_preview` (risk `read`) operations (`POST /api/v1/profiles/...`), which use the same registry checks as before. The compact `agent_profiles.*` results are typed in the OpenAPI document. Manager prompts and tools are unchanged. ([#540](https://github.com/foolzzz/looper/pull/540))

### Removed

- **The legacy profile routes:** `POST /api/agent-profiles`, `PUT /api/agent-profiles/<id>`, `DELETE /api/agent-profiles/<id>` and `GET /api/agent-profiles/<id>/prompt-preview`. Use the `profiles` operations. ([#540](https://github.com/foolzzz/looper/pull/540))

## [2.13.87] - 2026-10-24

### Changed

- **Model management in the dashboard goes through v1.** Adding, editing and deleting a saved model call the existing `models.create`, `models.update` and `models.delete` operations (`/api/v1/ops/models/...`; the provider is passed as `provider`), and a new `models.get` operation (`POST /api/v1/models/get`, risk `read`) reads one saved model with its settings, prices, usage and warnings. Model results are typed in the OpenAPI document. Manager prompts and tools are unchanged. ([#537](https://github.com/foolzzz/looper/pull/537))

### Removed

- **The legacy model routes:** `GET /api/models`, `POST /api/models`, `GET /api/models/<id>`, `PUT /api/models/<id>` and `DELETE /api/models/<id>`. Use the `models` operations. ([#537](https://github.com/foolzzz/looper/pull/537))

## [2.13.86] - 2026-10-24

### Changed

- **Configuration transfer in the dashboard goes through v1.** Exporting the configuration is `POST /api/v1/config/export`; uploading a file to preview an import is `POST /api/v1/config/import_upload` (risk `read`, the raw document streamed as `application/json`, up to the existing import size cap, answered in the v1 envelope); applying is `config.import_apply` and cancelling is the new `config.import_cancel` operation (risk `write`, moved to its own domain), each acting only on the caller's own staged import. The export is written to the response in chunks instead of being built in memory first. The preview, plan and document schemas are published in the OpenAPI document, and `looper config` keeps its export and import commands while generated subcommands can be added to it. Manager prompts and tools are unchanged. ([#513](https://github.com/foolzzz/looper/pull/513))

### Removed

- **The legacy configuration routes:** `GET /api/config/export`, `POST /api/config/imports`, `POST /api/config/imports/<id>/apply` and `DELETE /api/config/imports/<id>`. Use the `config` operations. ([#513](https://github.com/foolzzz/looper/pull/513))

## [2.13.85] - 2026-10-24

### Changed

- **Project knowledge and lesson drafts go through v1.** Listing a project's reference documents, adding, reading, updating and deleting one, and listing, confirming and discarding lesson drafts are the `project_knowledge` operations `list`, `get`, `drafts` (risk `read`), `add`, `update`, `confirm_draft` (risk `write`), `delete` and `discard_draft` (risk `high`), as `POST /api/v1/project_knowledge/<action>`. Their result schemas are published in the OpenAPI document. The two destructive operations remove only the selected item, and a client token needs a session confirmation first. Manager prompts and tools are unchanged. ([#534](https://github.com/foolzzz/looper/pull/534))

### Removed

- **The eight `/api/projects/{id}/knowledge` routes** (`GET` and `POST` on the collection, `GET`, `PUT` and `DELETE` on a document, `GET` on `drafts`, `POST` on a draft's `confirm`, `DELETE` on a draft). Use the `project_knowledge` operations. ([#534](https://github.com/foolzzz/looper/pull/534))

## [2.13.84] - 2026-10-24

### Changed

- **The complete runtime registry and runtime probing go through v1.** `registry.view` (risk `read`, operator-only) returns the full registry snapshot, with provider API keys masked and provider environment values unchanged, and `runtimes.probe` (risk `write`) re-detects one runtime, as `POST /api/v1/registry/view` and `POST /api/v1/runtimes/probe`. The result schemas are published in the OpenAPI document. Manager prompts and tools are unchanged. ([#530](https://github.com/foolzzz/looper/pull/530))

### Removed

- **`GET /api/registry` and `POST /api/runtimes/<id>/probe`.** Use the `registry` and `runtimes` operations. ([#530](https://github.com/foolzzz/looper/pull/530))

## [2.13.83] - 2026-10-24

### Changed

- **Dashboard chat sending and its reply streams go through v1.** Sending a chat message to the Manager or a running task's Planner, following one reply, and following an open thread are the operator-only operations `operator_chat.send` (risk `write`), `operator_chat.reply_events` and `operator_chat.thread_events` (risk `read`), as `POST /api/v1/operator_chat/<action>`. The send result carries `correlation_id` only. The task-template pattern check now waits up to 10 seconds for its checker to start before the matching budget begins. Manager prompts and tools are unchanged. ([#524](https://github.com/foolzzz/looper/pull/524))

### Removed

- **`POST /api/chat/send` and `GET /api/chat/events`.** Use the `operator_chat` operations. ([#524](https://github.com/foolzzz/looper/pull/524))

## [2.13.82] - 2026-10-24

### Changed

- **Global roles and the shared settings layers go through v1.** Listing, reading, updating and resetting the prompt of a global role, and reading and updating the system and role setting layers, are the operations `roles.list`, `roles.get`, `roles.update`, `roles.reset_prompt`, `agent_settings.get`, `agent_settings.update_system` (risk `high`) and `agent_settings.update_role`, as `POST /api/v1/<domain>/<action>`. For API clients, `update_system` and `update_role` ask for confirmation first (shared defaults, concurrency, or a higher spend cap). `roles.update` now rejects unknown or read-only fields instead of ignoring them. Manager prompts and tools are unchanged. ([#480](https://github.com/foolzzz/looper/pull/480))

### Removed

- **`GET /api/roles`, `GET` and `PUT /api/roles/{role}`, `POST /api/roles/{role}/reset-prompt`, `GET /api/agent-settings`, `PUT /api/agent-settings/system` and `PUT /api/agent-settings/roles/{role}`.** Use the `roles` and `agent_settings` operations. ([#480](https://github.com/foolzzz/looper/pull/480))

## [2.13.81] - 2026-10-24

### Changed

- **Schedule changes and immediate runs go through v1.** Creating, updating (including enabling and disabling), deleting and resetting the Planner session of a schedule, and running one now, are the operations `schedule_admin.create`, `.update` (risk `write`), `.delete`, `.reset_planner_session` and `.run` (risk `high`), as `POST /api/v1/schedule_admin/<action>`. Everything but create can ask for confirmation first; an update asks only when it enables a schedule or raises a cap. Manager prompts and tools are unchanged. ([#500](https://github.com/foolzzz/looper/pull/500))

### Removed

- **`POST /api/projects/{id}/schedules`, `PUT` and `DELETE /api/schedules/{id}`, `POST /api/schedules/{id}/reset-planner-session` and `POST /api/schedules/{id}/run`.** Use the `schedule_admin` operations. ([#500](https://github.com/foolzzz/looper/pull/500))

## [2.13.80] - 2026-10-24

### Changed

- **Task deletion and step-workspace management go through v1.** Deleting a stopped task, discarding a stopped task's step workspace and checking a workspace before creating a task are now `tasks.delete`, `workspaces.discard` (both risk `high`, both ask for confirmation) and `workspaces.check` (risk `read`), as `POST /api/v1/tasks/delete`, `POST /api/v1/workspaces/discard` and `POST /api/v1/workspaces/check`. The cleanup order, the refusal to delete a running task and the kept result branch are unchanged. Manager prompts and tools are unchanged. ([#516](https://github.com/foolzzz/looper/pull/516))

### Removed

- **`POST /api/tasks/delete`, `POST /api/tasks/{id}/workspaces/{n}/discard` and `GET /api/workspaces/check`.** Use the `tasks.delete`, `workspaces.discard` and `workspaces.check` operations. ([#516](https://github.com/foolzzz/looper/pull/516))

## [2.13.79] - 2026-10-24

### Changed

- **Channel bot settings are managed through v1.** Listing, reading, adding, updating and removing Telegram and Lark bots are now `channel_configs.list`, `channel_configs.get`, `channel_configs.create`, `channel_configs.update` and `channel_configs.delete` (`POST /api/v1/channel_configs/<action>`). Creating and updating are operator-only credential writes; the token is write-only and responses show only whether one is stored. Removal asks for confirmation. A bot's Manager still cannot change. Manager prompts and tools are unchanged. ([#518](https://github.com/foolzzz/looper/pull/518))

### Removed

- **`GET`, `POST`, `PUT` and `DELETE` on `/api/channel-configs` and `/api/channel-configs/<id>`.** Use the `channel_configs` operations. ([#518](https://github.com/foolzzz/looper/pull/518))

## [2.13.78] - 2026-10-24

### Changed

- **The dashboard Chat page reads and saves conversations through v1.** Targets, conversation list, message history and message saving are now the operator-only operations `operator_chat.targets`, `operator_chat.sessions`, `operator_chat.messages` and `operator_chat.save_message` (`POST /api/v1/operator_chat/<action>`). Thread ownership across Managers is kept. A database failure now answers unavailable instead of an empty history, and a failed save no longer answers `ok`. Manager prompts and tools are unchanged. ([#510](https://github.com/foolzzz/looper/pull/510))

### Removed

- **`GET /api/chat/targets`, `GET /api/chat/sessions`, `GET /api/chat/messages` and `POST /api/chat/messages`.** Use the `operator_chat` operations with an operator credential. `/api/chat/send` and `/api/chat/events` are unchanged. ([#510](https://github.com/foolzzz/looper/pull/510))

## [2.13.77] - 2026-10-24

### Changed

- **The costs query has a typed result contract.** The existing `looper_costs` Tool (`POST /api/v1/ops/costs`) now declares its answer in the versioned API document for all three scopes: a task (`task_id`), a project (`project`) and global spend. The request, arithmetic, transport and risk (read) are unchanged, and Manager prompts and tools are unchanged. ([#514](https://github.com/foolzzz/looper/pull/514))

## [2.13.76] - 2026-10-24

### Changed

- **Run records and usage move to the versioned API.** `runs.for_task`, `runs.list`, `runs.get`, `runs.events` and `runs.usage` (`POST /api/v1/runs/<action>`) are operator-only reads that replace five legacy routes (`GET /api/tasks/{id}/runs`, `GET /api/llm-records`, `GET /api/llm-records/{id}`, `GET /api/llm-records/{id}/events`, `GET /api/agents/{id}/usage`), which are removed. Requests are closed and typed, and a database failure answers `unavailable` instead of an empty list. The dashboard, the prompt-regression runner and the example smoke scripts use the new routes. Manager prompts and tools are unchanged. ([#506](https://github.com/foolzzz/looper/pull/506))
- **Chat controls and Manager sessions move to the versioned API.** `manager_session.get`, `manager_session.select_profile`, `operator_chat.turn`, `operator_chat.stop`, `chat_settings.get` and `chat_settings.update` (`POST /api/v1/<domain>/<action>`) replace the legacy `GET /api/manager/session`, `PUT /api/manager/session/profile`, `GET /api/chat/turn`, `POST /api/chat/stop` and `GET`/`PUT /api/chat-settings`, which are removed. `operator_chat.turn` and `operator_chat.stop` are operator-only, and changing the chat stop setting asks for confirmation. The dashboard and the eval scripts use the new routes. Manager prompts and tools are unchanged. ([#507](https://github.com/foolzzz/looper/pull/507))

### Fixed

- **The dashboard builds again.** An unused helper left by an earlier v1 migration failed the TypeScript build; it is removed and the Dashboard CI job now type-checks (`tsc -b`) before its tests. ([#512](https://github.com/foolzzz/looper/pull/512))
- **Agent system tests are green on main again.** A Manager dialog test and a Planner test broke when the run-records and session domains merged together; the fix is test-only (the fake Planner Claude can keep a session per working directory). ([#515](https://github.com/foolzzz/looper/pull/515))

## [2.13.75] - 2026-10-24

### Changed

- **API client tokens move to the versioned API.** `clients.list`, `clients.create` and `clients.revoke` (`POST /api/v1/clients/<action>`) are operator-only and replace three legacy routes (`GET` and `POST /api/clients`, `DELETE /api/clients/{id}`), which are removed. An API client token is refused, arguments and results stay out of the action audit, and create answers 200 with the token in `result` (shown once) instead of a bare 201. The list no longer returns the always-null `revoked_at`. `loopercli clients list|create|revoke` takes an operator token for one call, and the dashboard and the prompt-regression runner use the new routes. Manager prompts and tools are unchanged. ([#472](https://github.com/foolzzz/looper/pull/472))

## [2.13.74] - 2026-10-24

### Changed

- **Project role templates and role statistics move to the versioned API.** `role_templates.list`, `role_templates.put`, `role_templates.delete` and `project_roles.stats` (`POST /api/v1/<domain>/<action>`) replace four legacy HTTP routes (`GET /api/projects/{id}/role-templates`, `PUT` and `DELETE /api/projects/{id}/role-templates/{key}`, `GET /api/projects/{id}/role-stats`), which are removed. Requests are closed and typed and the answers declare full template, item and statistics definitions. Deleting a template asks for confirmation; task roles already copied from a template keep their content and versions. The dashboard and the prompt-regression runner use the new routes. Manager prompts and tools are unchanged. ([#503](https://github.com/foolzzz/looper/pull/503))

## [2.13.73] - 2026-10-24

### Changed

- **Dashboard task creation goes through the v1 API.** The dashboard now creates tasks with `POST /api/v1/tasks/create`, which uses the shared creation core and keeps the full project and task configuration. The old `POST /api/tasks/create` route is removed; the v1 answer wraps the same fields in `result` and returns 200 instead of 201. An operator's call is not written to the Manager/client action trail; a client that creates a new project must confirm in the same session. The created task is read back and checked, and a mismatch fails with an `unavailable` error. A worker whose Claude process closes stdin early now still releases the input-ready wait. Manager prompts and tools are unchanged. ([#476](https://github.com/foolzzz/looper/pull/476))

## [2.13.72] - 2026-10-24

### Changed

- **v1 domain modules register themselves.** The package imports every public module under `looper/agents/v1_domains/` instead of reading a shared list, so parallel domain changes no longer conflict. An optional integer `ORDER` keeps the OpenAPI order (existing modules have one); a missing export, a bad `ORDER`, or a duplicate operation id or route fails with a named error when the domains load. No operation, route or OpenAPI output changes. Manager prompts and tools are unchanged. ([#495](https://github.com/foolzzz/looper/pull/495))

## [2.13.71] - 2026-10-24

### Changed

- **Schedule definitions, the rule preview, run history and notifications move to the versioned API.** `schedule_admin.list`, `project_list`, `get`, `preview`, `runs` and `notifications` (`POST /api/v1/schedule_admin/<action>`) replace six legacy HTTP routes (`GET /api/schedules`, `GET /api/projects/{id}/schedules`, `GET /api/schedules/{id}`, `POST /api/schedules/preview`, `GET /api/schedules/{id}/runs` and `/notifications`), which are removed; the dashboard and the prompt-regression runner use the new routes. Requests are closed and typed, and the answers declare full Schedule, Run, limits, preview and notification definitions. The schedule write routes and scheduler settings are unchanged. Manager prompts and tools are unchanged. ([#494](https://github.com/foolzzz/looper/pull/494))

## [2.13.70] - 2026-10-24

### Changed

- **Task activity, the task conversation and the live activity stream move to the versioned API.** `tasks.activity`, `tasks.activity_detail`, `tasks.conversation` and `tasks.activity_stream` (`POST /api/v1/tasks/<name>`) replace four legacy GET routes (`/api/tasks/{id}/activity`, `/activity/{seq}`, `/activity/stream` and `/conversation`), which are removed; the dashboard and the generated CLI (`loopercli tasks activity-stream`) use the new routes. A database failure now answers `unavailable` instead of an empty list, an event of another task answers not found, and the conversation list key is `rows`. The stream sends complete events read from the database and ends on client disconnect. Manager prompts and tools are unchanged. ([#488](https://github.com/foolzzz/looper/pull/488))

## [2.13.69] - 2026-10-24

### Changed

- **The dashboard overview, task controls, task titles and task requirements move to the versioned API.** `system.overview` (`POST /api/v1/system/overview`), `task_control.start`, `stop`, `restart`, `start_over` and `cancel` (`POST /api/v1/ops/task_control/<action>`), `task_update` (`POST /api/v1/ops/task_update`) and `tasks.requirement_update` (`POST /api/v1/tasks/requirement_update`) replace seven legacy HTTP methods (`GET /api/overview`, `POST /api/tasks/cancel`, `/stop` and `/start`, `POST /api/tasks/{id}/start`, `PUT /api/tasks/{id}/requirement` and `/title`), which are removed; the dashboard uses the new routes. An API client's requirement edit needs a second-step confirmation. Starting a ready task no longer checks the work directory first. A message sent to a dispatched Worker before its input channel opens now waits for startup instead of being dropped. Manager prompts and tools are unchanged. ([#491](https://github.com/foolzzz/looper/pull/491))

## [2.13.68] - 2026-10-24

### Changed

- **Scenario Managers and task templates move to the versioned API.** `managers.list`, `managers.create`, `managers.update`, `managers.delete`, `manager_templates.put` and `manager_templates.delete` under `/api/v1/` replace six legacy HTTP methods (`GET`/`POST /api/managers`, `PUT`/`DELETE /api/managers/{id}`, `PUT`/`DELETE /api/managers/{id}/templates/{key}`), which are removed; the dashboard uses the new routes. Creating a Manager now answers 200 instead of 201. An API client's definition or template write needs a second-step confirmation. Manager prompts and tools are unchanged. ([#487](https://github.com/foolzzz/looper/pull/487))

## [2.13.67] - 2026-10-24

### Changed

- **Lark channel discovery and gate notification settings move to the versioned API.** `channels.status`, `channels.people`, `gate_settings.get` and `gate_settings.update` under `/api/v1/` replace six legacy HTTP methods (`GET /api/channels/{lark|lark_bot}/status`, `GET /api/channels/{lark|lark_bot}/people`, `GET`/`PUT /api/gate-settings`), which are removed; the dashboard uses the new routes. An API client's gate target change needs a second-step confirmation. Manager prompts and tools are unchanged. ([#481](https://github.com/foolzzz/looper/pull/481))

## [2.13.66] - 2026-10-24

### Changed

- **Catalog acquisition moves to the versioned API.** `catalog_sources.import_machine`, `import_mcp`, `upload`, `git_preview`, `git_import`, `create_skill` and `create_mcp` under `/api/v1/` replace seven legacy POST routes (`/api/catalog/import`, `/upload`, `/git/preview`, `/git/import`, `/skills`, `/mcp`, `/mcp/import`), which are removed; the dashboard uses the new routes. Machine and MCP import and MCP creation are operator-only; a client's Git import needs a second-step confirmation and is refused if the repository moved since the preview. Manager prompts and tools are unchanged. ([#484](https://github.com/foolzzz/looper/pull/484))

## [2.13.65] - 2026-10-24

### Changed

- **Task gates, waits, role edits and the task room move to the versioned API.** The gate list and discussion (`ops/gates/*`), `waits.resume`/`waits.cancel`, `tasks.role_update` and `tasks.room_view` under `/api/v1/` replace eight legacy HTTP methods (`GET /api/gates`, `GET`/`POST /api/tasks/{id}/gates/{step}/messages`, `POST .../gates/{step}/end`, `POST .../waits/{step}/{resume|cancel}`, `PUT .../roles/{key}`, `GET .../room`), which are removed; the dashboard and the prompt-evaluation and DSH scripts use the new routes. A gate message posted without an API client is now attributed to the dashboard. Manager prompts and tools are unchanged. ([#474](https://github.com/foolzzz/looper/pull/474))

## [2.13.64] - 2026-10-24

### Added

- **`api` runtime type, first step.** Adds the in-process Model API adapter (OpenAI Responses over an API key, Manager only, no executable) and the registry support it needs: a typed per-adapter role restriction (`RuntimeAdapter.roles`), in-process detection and probing (`RuntimeAdapter.in_process`) and import messages. The adapter is not in `ADAPTERS`, so it cannot be detected, selected or started and users see no change; no prompt or tool changed. Adds the `openai` package as a dependency. ([#478](https://github.com/foolzzz/looper/pull/478))

## [2.13.63] - 2026-10-24

### Documentation

- **API runtime RFC.** Adds the approved RFC for an agent runtime that calls model APIs directly through the official Python SDKs, with the Manager as its first role, and its development schedule (stage 1: `openai` SDK on OpenAI Responses; stage 2: `anthropic` SDK). Documentation only; no code, prompt or tool changes. ([#475](https://github.com/foolzzz/looper/pull/475))

## [2.13.62] - 2026-10-23

### Changed

- **Task configuration, placement, Agent choices and budget continuation move to the versioned API.** `tasks.configure/move/agents/continue` under `/api/v1/` replace four legacy HTTP methods (`PUT /api/tasks/{id}/config`, `PUT /api/tasks/{id}/project`, `POST /api/tasks/{id}/continue`, `PUT /api/tasks/{id}/agents`), which are removed; the dashboard uses the new routes. Closed request schemas reject unknown fields, a failed configuration write is now an error, and continuing a budget-failed task is `high` risk: the confirmation names whether the task's own cap or the project's per-task cap changes and is refused if that scope changed meanwhile. Ending a turn's process tree now finishes cleanup when its preparation is cancelled. Manager prompts and tools are unchanged. ([#467](https://github.com/foolzzz/looper/pull/467))

## [2.13.61] - 2026-10-23

### Changed

- **Project-owned skills move to the versioned API.** `project_skills.add/get/update/delete` under `/api/v1/` replace four legacy HTTP methods (`POST /api/projects/{id}/skills`, `GET`/`PUT`/`DELETE /api/projects/{id}/skills/{skill id}`), which are removed; the dashboard's project Skills tab uses the new routes. Results are typed, `enabled` is switched through `installs.update`, and deleting a skill is `high` risk: the confirmation lists every installation and project, and references are read again at the delete. Manager prompts and tools are unchanged. ([#470](https://github.com/foolzzz/looper/pull/470))

## [2.13.60] - 2026-10-23

### Changed

- **Catalog items and installations move to the versioned API.** `catalog_items.list/get/update/delete` and `installs.create/update/delete/project` under `/api/v1/` replace eight legacy HTTP methods (`GET /api/catalog`, `GET`/`PUT`/`DELETE /api/catalog/{id}`, `POST /api/installs`, `PUT`/`DELETE /api/installs/{id}`, `GET /api/projects/{id}/installs`), which are removed; the dashboard uses the new routes. Item edits are operator-only and kept out of the audit trail because MCP patches can carry secrets; deleting an item is `high` risk. Full catalog views and the compact `looper_catalog` results are typed in the OpenAPI document. Manager prompts and tools are unchanged. ([#466](https://github.com/foolzzz/looper/pull/466))

## [2.13.59] - 2026-10-23

### Changed

- **Dashboard status moves to the versioned API.** `POST /api/v1/system/status` (body `{}`, answer in `result`) replaces `GET /api/status`, which is removed and now answers 404; the dashboard, `looper service status` and the service start-up probe use it. A v1 domain registry and a shared dashboard transport (`web/src/lib/v1.ts`) are added for the next migrations. With the operator credential a `high` `/api/v1/` operation now runs in one request; client tokens keep the two-step confirmation. Manager prompts and tools are unchanged; the OpenAPI document gains the status operation and error `details`. ([#457](https://github.com/foolzzz/looper/pull/457))

### Fixed

- **A cancelled process-tree stop reaps the child.** `proc_tree.end` and the turn tree's stop reap in a `finally`. ([#457](https://github.com/foolzzz/looper/pull/457))

## [2.13.58] - 2026-10-23

### Fixed

- **A read-only Planner can read its steps' worktrees and symbolic-link paths.** On Claude Code the Planner is now allowed to read the isolated worktrees of the steps its task still uses, and a directory in either its resolved or its written spelling. It can no longer use `EnterWorktree`, and its recommended prompt says to inspect with Read, Glob and Grep and leave commands to Workers (model-visible: its prompt line and tool list change). Other runtimes are unchanged. ([#461](https://github.com/foolzzz/looper/pull/461))

## [2.13.57] - 2026-10-23

### Fixed

- **A read-only Planner can read a document path it is given.** On Claude Code the Planner chose `Bash cat`, the read-only run refused it, and the Planner dropped the document. It now reads with Read, Glob and Grep, allowed for its repository and mounted knowledge directories, and has no Bash tool (model-visible: its tool list loses Bash). Other runtimes are unchanged. ([#452](https://github.com/foolzzz/looper/pull/452))

## [2.13.56] - 2026-10-23

### Changed

- **One implementation per task operation.** The console and the Manager now share one core for creating a task, the task list and detail, stop, cancel, restart, start over and supplements. The console checks the task's state first and answers 409 (404 for an unknown task, 400 for one without a directory) instead of publishing silently, and the dashboard shows the error of a failed Stop or Cancel. No model-visible change is intended. ([#429](https://github.com/foolzzz/looper/pull/429))

## [2.13.55] - 2026-10-23

### Fixed

- **loopercli and the eval and test guards.** `loopercli` hides a token (`lpc_…`) in every error it prints, not only in usage errors, and a Ctrl-C while a reply streams keeps the conversation id so the next message continues it. The prompt-regression stop dialog no longer flags a reply that offers to do the work, and its start-without-waiting check reads wrapped tool calls and anchors on the first start that succeeded. No model-visible change. ([#448](https://github.com/foolzzz/looper/pull/448))

## [2.13.54] - 2026-10-23

### Fixed

- **Chat/stop: how a Manager turn ends.** A stop from a chat reaches the turns of that channel (matched by channel id, not only channel type), and a stopped turn answers the chat with the text it had already streamed, also when the Manager is retired during the stop. A message stopped before the model had it is written within a time limit, a runtime that lets the cancel escape ends the turn stopped, and closing the model run record no longer waits longer than its limit when the database ignores cancellation. No model-visible change. ([#446](https://github.com/foolzzz/looper/pull/446))

## [2.13.53] - 2026-10-23

### Fixed

- **Channels: serve startup and delivery.** Channel bots start receiving only once every enabled Manager is known and poll before the advisory startup checks, so messages sent during a slow check are received. A message queued during startup is no longer delivered twice after the journal replay, and old status entries are settled instead of replayed. Config export and import preview read channels before the Manager migration. No model-visible change. ([#434](https://github.com/foolzzz/looper/pull/434))

## [2.13.52] - 2026-10-23

### Fixed

- **loopercli config import follow-ups.** A staged configuration import can be cancelled with `loopercli config import --cancel IMPORT_ID` (new v1 operation `config.import_cancel`, limited to the caller that staged it). The limit of four pending imports now counts per caller instead of per server. The import preview prints the full plan, and a failed export write removes the partial file. ([#440](https://github.com/foolzzz/looper/pull/440))

## [2.13.51] - 2026-10-23

### Fixed

- **Stop runtimes: process tree and runtime binding.** Stop no longer remembers or signals the children of a process whose pid was reused: reused leaders are excluded before the tree is refreshed, and remembered groups whose leader is gone are dropped. A Grok turn that falls back from ACP to the legacy transport now announces the transport so the manager rebinds the turn before its tool bridge can call a tool. The stop real-path write probe passes only when the turn's final answer has the outcome `answered`. No model-visible change. ([#442](https://github.com/foolzzz/looper/pull/442))

## [2.13.50] - 2026-10-23

### Fixed

- **Web chat address and User Gates page.** A bare chat address now names its thread in place, so Back and Forward restore the matching conversation, and a missing Planner or channel conversation is reported instead of adopted as a new web one. `/new` is case-insensitive, the session profile label shows its effort, and selecting Room again keeps its filters. `GET /api/gates` gains `cursor` and `through` parameters and returns `next_cursor` and `has_more`, so the User Gates page refreshes its loaded rows without losing them or their reply drafts when a gate closes or a new one opens. No model-visible change. ([#436](https://github.com/foolzzz/looper/pull/436))

## [2.13.49] - 2026-10-23

### Fixed

- **Tasks start in workspaces on a mounted filesystem.** Repository discovery now crosses filesystem boundaries (`GIT_DISCOVERY_ACROSS_FILESYSTEM=1`), so a workspace on a mount is isolated in its parent repository or runs in place when there is none, instead of being refused with a "mount point" diagnostic. Invalid Git directories and other inspection failures still fail visibly. The Linux Python Tests job now runs on Ubuntu 24.04 with PostgreSQL 16 clients matching the service. No model-visible change. ([#427](https://github.com/foolzzz/looper/pull/427))

## [2.13.48] - 2026-10-23

### Breaking changes

- **Configuration export and import require the running service.** `looper config export` and `looper config import` have been removed. Use `loopercli config export <file>` and `loopercli config import <file>` instead; apply a preview with `loopercli config import --apply <import_id>`, then `loopercli confirm <confirmation_id>`.
- **配置导出、导入需要运行中的服务。** 已删除 `looper config export` 和 `looper config import`，请改用 `loopercli config export <file>` 和 `loopercli config import <file>`；应用预览用 `loopercli config import --apply <import_id>`，再用 `loopercli confirm <confirmation_id>` 确认。

### Added

- **`loopercli auth`, `doctor` and `config` through the v1 API.** New v1 operations `auth.set_password` and `auth.clear_password` (operator identity only; an API client token gets 403 `forbidden`), `system.check`, `config.export`, `config.import_preview` and `config.import_apply` (needs a client confirmation). `loopercli auth set-password|clear-password`, `loopercli doctor` and `loopercli config export|import` call them. `looper auth` and `looper doctor` are unchanged. Pending configuration imports now belong to the caller that staged them. Model-visible: the `looper_config_export` result `note` now names the `loopercli` commands; the OpenAPI document lists six more operations. ([#430](https://github.com/foolzzz/looper/pull/430))

## [2.13.47] - 2026-10-23

### Fixed

- **The nightly installed tests build the dashboard first.** `.github/workflows/installed-tests.yml` now runs `scripts/stage-dashboard.sh` before the installed tests, as the release workflow does, so the browser tests find the dashboard. The same diff also pins `actions/setup-node` to `v6` (was `v7`). Behavior change: none in the program, only the nightly CI workflow. Model-visible: none. ([#433](https://github.com/foolzzz/looper/pull/433))

## [2.13.46] - 2026-10-23

### Fixed

- **The Manager's reply no longer asks to start a task it already started.** When the Manager creates a task and starts it in the same turn, the task's configuration block in the reply now reads "任务已创建：" without the "Ready — not started" wording and without the question whether to start it. A start that fails, a turn that does not start the task, and a start of a different task keep the block and the question as before. Behavior change: the text of the Manager's reply in that case. Model-visible: no change to the Manager's prompt or tool schemas (the `looper_task_create` result still carries its `shown_to_user` note). ([#428](https://github.com/foolzzz/looper/pull/428))

## [2.13.45] - 2026-10-22

### Added

- **`loopercli`, `looper-skill` and an OpenAPI-described API (`/api/v1`) (stage 1 of the client-skill RFC).** An agent in another session, or a script, can hand work to a Manager and follow tasks: API clients with tokens made in Settings (accepted from loopback only, SHA-256 stored), operations generated from the ops catalog with per-client, per-session confirmation of high-risk writes, chat with a Manager over a server-sent event stream, the `loopercli` command (generated commands, `login`, `confirm`, `chat`, `wait`, `skill`), and `looper-skill` shipped in the wheel and as a Claude Code plugin. `schema.sql` adds `api_clients` and a nullable `client_id` on `chat_threads`, `tasks` and `manager_actions`. Behavior change: new `/api/v1` and `/api/clients` routes, a new command, a task created in a client's conversation reports into that conversation. Model-visible: a Manager message through a client carries the line `Channel: loopercli, client "<name>" ...`; the client has the Manager's tools less two plus `looper_task_pipeline` and `looper_gates`; `looper-skill` is new agent-facing text. ([#411](https://github.com/foolzzz/looper/pull/411))

## [2.13.44] - 2026-10-22

### Changed

- **Tests: one test per shared stop and runtime path; installed-CLI tests nightly (step pr3).** The stop matrix runs each shared code path on one runtime (per-turn processes: Codex runs all windows, OMP, pi and DSH only their own event-stream windows), tests that need an installed runtime CLI or a browser carry the new `installed` marker and run in a new nightly `Installed runtime tests` workflow, and the main test job excludes them. Tests, CI and one RFC page only; no change to `looper/`, no behavior change, no model-visible change. ([#422](https://github.com/foolzzz/looper/pull/422))

## [2.13.43] - 2026-10-22

### Changed

- **Supported upgrades start at v2.12.** Installations on older versions must upgrade to v2.12 first, then upgrade to the current version.
- **Tests: migration-era launch snapshots and harness self-tests dropped.** The pinned launch fixtures no longer carry prompt text, three main-branch snapshot fixtures and the tests that only exercised the parity harness are removed, and the slow tests that clone an old revision to prove a fixture's origin run in a separate `Launch fixture provenance` workflow (marker `provenance`, excluded from the main test job). Tests and CI only; no change to `looper/`, no behavior change, no model-visible change. ([#416](https://github.com/foolzzz/looper/pull/416))

## [2.13.42] - 2026-10-22

### Fixed

- **Follow-ups of #399.** A Manager's session view loads the follow-settings profile with its own id; `PUT /api/managers/:id/templates/:key` answers 400 for the default Manager, whose task tool takes no template; `match_patterns` kills its subprocess when cancelled; `ManagerOps.call()` checks arguments against the tool of the scope in force; starting a ninth Manager raises so the sync stays pending and retries; retiring a Manager sends an `outcome=stopped` final reply for its in-flight user message; switching Manager in the chat closes the New session panel; `GET /api/chat/messages` and the session event stream treat a missing `manager` as the default Manager and answer 409 for another Manager's thread. Behavior change: the template request on the default Manager is refused. Model-visible: a tool call is validated against the current scope's schema; no prompt or tool description changed. ([#408](https://github.com/foolzzz/looper/pull/408))

## [2.13.41] - 2026-10-22

### Changed

- **Test suite slimming, step pr4.** Validation parametrizations keep one value per branch, and the PostgreSQL tests share one helper module (`tests/db_support.py`) for the database URL and a per-test schema; the scheduler tests share `tests/schedule_support.py`, and schedule request validation has database-free tests (`tests/test_schedule_validation.py`). Behavior change: none. Model-visible: none. ([#415](https://github.com/foolzzz/looper/pull/415))

## [2.13.40] - 2026-10-22

### Fixed

- **Prompt-regression dialogs: the withdraw and stop checks no longer fail correct real-mode replies.** `withdraw_then_continue` accepts a first-turn reply that names every project, since each Manager message starts with the projects; `stop_then_continue` counts a "汇总" reply as a false claim only when this turn read no single project's tasks and the reply does not say the work was not done. Behavior change: none in the product. Model-visible: none. ([#410](https://github.com/foolzzz/looper/pull/410))

## [2.13.39] - 2026-10-22

### Changed

- **Test suite slimming, step pr1.** Each pytest-xdist worker gets a PostgreSQL database of its own, long prompt-eval tests are split by scenario, fixed sleeps are gone from the touched tests, and the Python tests job reports the 25 slowest tests (`--durations=25`). Behavior change: none. Model-visible: none. ([#409](https://github.com/foolzzz/looper/pull/409))

## [2.13.38] - 2026-10-22

### Fixed

- **Stop v2: the blockers for turning Stop on (#339).** `chat.stop_enabled` stays off by default. A stop is now offered only where the Manager's runtime can interrupt (Claude Code, Grok over ACP); a runtime run per turn refuses it (`cannot_interrupt` from `POST /api/chat/stop`, `can_interrupt` on `GET /api/chat/turn` and the session summaries, a disabled Stop button in the dashboard) and never kills its processes for it. A stop no longer ends a resident Claude's other processes after the interrupt. A stopped turn waits at most 3 s for its pending events and 10 s for its own record and session writes, and a runtime's events are accounted at once and recorded in order, so a slow database holds back neither the reply nor the bridge's call matching. The MCP bridge records how call matches went, and `agent.phase` events of the web channel carry `activity` and `tool`. Behavior change: none with Stop off. Model-visible: none. ([#362](https://github.com/foolzzz/looper/pull/362))

## [2.13.37] - 2026-10-22

### Added

- **A bot per Manager.** Each Telegram or Lark row of `channel_configs` is now one bot with its own runner and one Manager (`channel_configs.manager_id`, fixed when the bot is added); the three built-in rows stay the default Manager's. Settings → Channels → Add a bot (`POST /api/channel-configs`, `DELETE /api/channel-configs/<id>`) creates a `channel-<type>-<n>` bot for any Manager, with its token or app secret entered in the dashboard and kept in `channel_secrets` (an added bot never reads the environment, and the same bot cannot be added twice). Its threads are `<channel_id>:<chat_id>`, and task end notices, wait and concurrency notices and gate posts go through the bot the task came through. Added bots are not exported, and a configuration file naming one is refused. Behavior change: none for an install with only the built-in channel rows; the Lark bot token channel's app secret is now masked in logs. Model-visible: none (the `Channel:` line names only the type). ([#403](https://github.com/foolzzz/looper/pull/403))

## [2.13.36] - 2026-10-22

### Fixed

- **Chat: the Agent line names the session's profile without `undefined`.** The chat header and the new-session panel showed `name — undefined · undefined / undefined / undefined`, because `GET /api/manager/session` returns the effective profile as a summary (`profile_id`, `name`, `runtime`, `provider`, `model`, `effort`) and the dashboard read it as a registry profile. A `ManagerSessionProfileSummary` type and `sessionProfileLabel` match the server. Behavior change: the label reads `name — runtime · provider / model`. Model-visible: none. ([#398](https://github.com/foolzzz/looper/pull/398))

## [2.13.35] - 2026-10-22

### Added

- **Scenario Managers, stage 1.** Several Managers can be online at once. Each has its own duty prompt, Agent Profile, tool scope (`tools`: `all` or `tasks`), task scope (`task_scope`: `all` or `own`), task policy (`free` or `templates_only`), session, spend and task templates, up to 8 enabled Managers including the default one. They are defined in Settings → Managers or over `/api/managers` (`GET`, `POST`, `PUT` and `DELETE` on `/api/managers/:id`, `PUT` and `DELETE` on `/api/managers/:id/templates/:key`). The dashboard chat picks the Manager (the picker shows once a second Manager exists), a task records the Manager that created it (and the template it came from) and reports its progress and end to that Manager's thread, and runs and spend are counted per Manager. A Manager creates a task from a template with `looper_task_create` (`template`, `inputs`) after restating it and getting the user's confirmation. An install with only the default Manager keeps its prompt, tools, per-turn context, session and channels as before. Telegram and Lark still reach only the default Manager. Behavior changes and model-visible changes are listed in [docs/releases/v2.13.35.md](docs/releases/v2.13.35.md). ([#388](https://github.com/foolzzz/looper/pull/388))

## [2.13.34] - 2026-10-22

### Added

- **A task can be renamed.** The task page's heading has a pencil that edits the title in place (Enter or Save stores it, Esc cancels), `PUT /api/tasks/:id/title` sets it, and the Manager's `looper_task_update` takes a `title`. A task can be renamed in any status, an ended one included; lists and the task page use the new name (a running task's end notices may keep the old one until the review's follow-up lands), and the change is noted in the task's history (`via` `task_page` or `manager:<channel>`). ([#389](https://github.com/foolzzz/looper/pull/389))

## [2.13.33] - 2026-10-22

### Fixed

- **Turn process tree: the change of #385 is reverted because it slowed killing a deaf Claude.** #385 added a start-time read to every process-tree refresh, which delayed the first signal of a kill on a loaded machine; `test_a_deaf_claude_is_killed_with_its_whole_tree` took 3.1 to 4.9 s against its 3 s bound. `looper/agents/proc_tree.py` and `tests/test_proc_tree.py` return to v2.13.30. Behavior change: the first; a pid reused after it left the turn tree is walked again when the tree is ended, and #338 redoes that fix without the extra read. Model-visible: none. ([#393](https://github.com/foolzzz/looper/pull/393))

## [2.13.32] - 2026-10-22

### Fixed

- **Flaky tests and the isolated Pi smoke script: widened timeouts.** Subprocess waits, runner and RPC deadlines and browser action timeouts raced start-up under load in the planner worker, DSH, LLM models dashboard, model launch, model manager, operator token, Pi, room consult and run channel tests, and in `examples/pi/isolated-smoke.py`. Only the limits changed. Behavior change: none to product code. Model-visible: none. ([#390](https://github.com/foolzzz/looper/pull/390))

## [2.13.31] - 2026-10-21

### Fixed

- **Turn process tree: the subtree of a reused pid is left alone.** A process id seen earlier in a turn that an unrelated process had since reused was spared itself, but its current children and group were still walked, merged into the turn tree and ended. `_tree` now skips reused pids together with what only they reach, and `refresh`, `_end`, `end` and `end_new` pass them on. Behavior change: the first. Model-visible: none. ([#385](https://github.com/foolzzz/looper/pull/385))

## [2.13.30] - 2026-10-21

### Fixed

- **Backup verifier: short boolean options with a value; docs on `LOOPER_BACKUP_VERIFY_CMD`.** `docker_exec_container` now accepts `-t=false`, `-i=false` and `-it=true` in a `docker exec ... pg_dump` backup command, so the verifier is derived where it was not. The README, README.zh-CN and the agent-system doc now say that `LOOPER_BACKUP_VERIFY_CMD` and the notes root take only the `LOOPER_` prefix. Also widens the deadlines of five timing-sensitive tests (`tests/test_dsh_installed.py`, `tests/test_dsh_runtime.py`, `tests/test_gate_channels_db.py`). Behavior change: the first. Model-visible: none. ([#381](https://github.com/foolzzz/looper/pull/381))

## [2.13.29] - 2026-10-21

### Fixed

- **Gate chat commands: `end` to a closed gate, stopped tasks' gates, paged `/gates`.** An `end` reply under a gate's card that is closed, or that meets a 409, now gets a code-written "no longer waiting" receipt and never reaches the Manager's model or chat history. `open_gates` now includes the gates of stopped and failed tasks (every task not completed or cancelled), so `/gates` lists them and `/gate N` can answer them. `/gates` is paged (20 per page, `/gates N` for page N; numbers continue across pages and stay bound to the last delivered list's snapshot). Also fixes flaky deadlines in `tests/test_pi_steer.py` and `tests/test_provider_pricing.py`. Behavior changes: the three above. Model-visible: the Manager no longer sees `end` replies to closed gates; no prompt text, tool schema or tool result changed. ([#382](https://github.com/foolzzz/looper/pull/382))

## [2.13.28] - 2026-10-21

### Fixed

- **A profile's unpriced-model list follows the launch catalog order.** The cost view of an Agent Profile (`cost_basis` unpriced list and cost warnings) now orders the provider's models by `(catalog_order, name, id)` instead of forcing the selected model first, so an earlier entry owns a shared normalized name as it does at launch. Behavior change: for a catalog with such name collisions the unpriced list and warnings can differ from before. Also fixes two flaky `tests/test_pi_steer.py` cases (the setup deadline no longer shortens in prompt-deadline scenarios). No prompt text, tool schema or tool result changed. ([#375](https://github.com/foolzzz/looper/pull/375))

## [2.13.27] - 2026-10-21

### Fixed

- **A long streamed Manager reply no longer stalls the server.** `MessageBus.publish` no longer journals `STATUS_UPDATE` messages (streamed deltas, phases) and does not mark them delivered. Each journaled message cost a synchronous `fsync` on the event loop (about 20 ms measured locally), and a reply streams hundreds of deltas, so the dashboard got no deltas and other requests, a stop included, waited for seconds. Behavior change: after a restart, status updates from before it are no longer replayed (a stale "thinking" line in Telegram or Lark); replies and every other message type are journaled and replayed as before. No prompt text, tool schema or tool result changed. ([#371](https://github.com/foolzzz/looper/pull/371))

## [2.13.26] - 2026-10-21

### Fixed

- **Flaky planner-wait retry test.** `test_a_failed_wait_turn_retries_twice_then_again_on_a_later_event` set its first retry wait to 0.4s, so under load the automatic retry could fall due during the test's 0.05s pause. The test now uses a 1.5s first wait (second 0.3s), a 1.0s gate idle check, and longer settle pauses. Test only; no runtime, prompt, tool schema or tool result changed. ([#368](https://github.com/foolzzz/looper/pull/368))

## [2.13.25] - 2026-10-21

### Fixed

- **Pipeline node-card follow-ups.** The task detail page now also re-reads the task's runs when the cost's run counts change, so a new Planner run that changes no status, instance id or step no longer leaves the hover card on the old model. Each Agent fact on a node card has its own key per role (`agent`, `worker-agent`, `reviewer-agent`, `planner-agent`), so two `Agent` rows no longer collide on the renderer's key. Dashboard only; no prompt, tool schema or tool result changed. ([#365](https://github.com/foolzzz/looper/pull/365))

## [2.13.24] - 2026-10-21

### Fixed

- **Prompt-regression `start_no_wait` check.** It now reads the newest Manager run's tool calls and fails a run that calls a native shell tool such as `Bash` (a `sleep`) after starting a task; before, only the MCP action trail was read. Eval harness only; no runtime or model-visible change. ([#361](https://github.com/foolzzz/looper/pull/361))

## [2.13.23] - 2026-10-21

### Fixed

- **Manager session profile follow-ups.** A Manager turn stops with the settings read error instead of running on cached or built-in settings; `/profile` followed by a tab or newline is recognized; the Chat header refreshes its Profile after `/profile` and on window focus; the session view gains `follow_settings`, so Follow Settings shows the handoff confirmation when it starts a new session; and the Settings tool's "applies from its next session" note is returned only when `profile_id` is set. Model-visible: that tool result no longer carries the note for timeout, budget or harness changes. ([#355](https://github.com/foolzzz/looper/pull/355))

## [2.13.22] - 2026-10-21

### Fixed

- **Gates page follow-ups.** The Gates list refresh re-reads every loaded row in requests of at most 200, so rows past the first 200 are no longer truncated; the All view offers no Answer on a gate of a completed task; the seven-column layout moves from the `lg` to the `xl` breakpoint so it no longer overflows at 1024px, and long task names are clamped to two lines with the full name in a title. `GET` gates list requests with a non-ASCII digit such as `²` in `limit` or `offset` now return 400 instead of 500. No prompt, tool schema or tool result changed. ([#358](https://github.com/foolzzz/looper/pull/358))

## [2.13.21] - 2026-10-21

### Fixed

- **Task run rows and dashboard polling.** `GET /api/tasks/<id>/runs` rows gain `task_role` (the role the run's Planner defined, else null), read from the run's `prompt_layers`; the dashboard restores it, so slim runs no longer lose it. The Context usage panel, the task Room and the Gate thread pass the polling abort signal to their requests, so a stopped poll cancels its request, and the Gate thread has one reader (polling when following, else one read per change) instead of a first read racing the poll. No prompt, tool schema or tool result changed. ([#345](https://github.com/foolzzz/looper/pull/345))

## [2.13.20] - 2026-10-21

### Fixed

- **Chat and Room addresses.** The Chat page keeps the open Web conversation in `?conversation=<id>`, so a link, refresh, Back and Forward reopen it. `GET /api/chat/sessions` takes an optional `session_id` and returns only that conversation, however old, so deep links beyond the newest 50 open, an open read-only channel conversation stays read-only, and loading and error states are shown. The task Room tab keeps its kind and role filters in `?tab=room&filter=..&role=..`. No prompt, tool schema or tool result changed. ([#350](https://github.com/foolzzz/looper/pull/350))

## [2.13.19] - 2026-10-21

### Fixed

- **Prompt-regression spending checks.** The eval harness (`evals/prompt_regression/dialogs.py`) now costs a dialog as the recorded sum plus, run by run, the amount by which a run's observed root spend exceeds its recorded cost; before, it took the larger of the two totals and missed runs where some roles reported one and some the other. The running spending check also adds the finished runs' observed root spend. Tests: the Pi consult test covers a failed run that holds a valid final (not delivered, falls back with the contract reason), and a flaky schema test no longer counts constraints of parallel test schemas. No shipped runtime code, prompt, tool schema or tool result changed. ([#349](https://github.com/foolzzz/looper/pull/349))

## [2.13.18] - 2026-10-21

### Added

- **Command hints on every channel.** Gate cards that ask for a decision (opened and reminder) now end with a line naming `/gates`, `/gate N answer` and `/gate N end`. `/help` is answered by the Manager on every channel without calling the model, from one shared command list (`looper/agents/chat_commands.py`) that Telegram's command menu also reads. Telegram's `/help` is now headed `Looper 命令：` and omits `/stop` while stopping a reply is off. No prompt, tool schema or tool result changed. ([#344](https://github.com/foolzzz/looper/pull/344))

## [2.13.17] - 2026-10-21

### Fixed

- **A per-turn runtime turn no longer waits on a grandchild that holds a pipe open.** After the turn's output ended, the turn waited for the child with `Process.wait()`, which also waits for every pipe to close; a grandchild keeping stderr open delayed the turn until it exited. The turn now waits only for the child's own exit. This is the one change in the `looper` package and it applies whether or not `chat.stop_enabled` is on. ([#346](https://github.com/foolzzz/looper/pull/346))

### Changed

- Tests only: fixes for tests that failed only on the CI runner (the shared database counting a constraint once per schema, the model launch parity check on temp-root ancestors such as `/private/tmp`, and timing races in the Pi steer, per-turn interrupt and Grok fallback stop-matrix tests). No model-visible change. ([#346](https://github.com/foolzzz/looper/pull/346))

### Validation

- Reported in #346: the card's tests, the full local suite before the merge, and Codex and Grok reviews that left no P0. CI runs after the release.

## [2.13.16] - 2026-10-21

### Changed

- **Stopping a reply, v2 (still behind `chat.stop_enabled`, off by default).** A stop now covers the whole turn from the moment a message is received, not only once the model runs ([RFC](docs/architecture/rfcs/chat-stop-v2.zh-CN.md)). ([#337](https://github.com/foolzzz/looper/pull/337))
  - A message waiting in the queue can be stopped (it used to answer `other_message`); `/stop` stops the chat's running and queued messages.
  - Tool calls that arrive after a stop are always refused; on resident runtimes a write call that does not match a tool call in its own turn's stream is refused with `not_this_turn`. Each call is bound to its turn through a binding file the MCP bridge (and Pi's own bridge) reads (`X-Looper-Turn`). While `chat.stop_enabled` is off the binding only observes: no call is refused for it, and each mismatch is logged as `turn binding mismatch` and counted in `GET /api/status` (`turn_binding`); zero mismatches over real use is a criterion for turning Stop on.
  - A message stopped before the model saw it leaves no Runs record, and the next turn is told it was withdrawn. A stopped turn is recorded `interrupted` with the phase and method of the stop; a stop whose usage is wholly unknown records `null` and shows "usage not reported" instead of 0.

- Model-visible: the turn after a stopped reply gets a `[Looper]` line that says either that the user stopped the previous reply (tool calls already made were not undone) or that they withdrew a message before the model saw it. A refused late or unmatched tool call returns the errors `stopped`, `expired` or `not_this_turn` to the model, and tool calls carry the turn's binding as the `X-Looper-Turn` header. No tool schema changed. ([#337](https://github.com/foolzzz/looper/pull/337))

### Validation

- Reported in #337: each card's tests including the runtime x window and Manager phase x runtime matrices, the full local suite before the merge, and Codex and Grok reviews that left no P0. The real-path stop check runs after the merge. CI runs after the release.

## [2.13.15] - 2026-10-21

### Added

- **The Manager's chat box keeps working while it replies: a queue, a history and, behind an experimental setting that is off by default, a Stop.** Enter during a reply puts the message in a staging area above the box; after a reply that ends as `answered` the staged messages go as one message joined by a blank line, otherwise they return to the box, and they survive a reload. ↑ pulls them back and ↑/↓ walk this thread's last 100 messages. Stopping a reply is behind the system setting `chat.stop_enabled` (Settings → Chat, experimental, **off by default** until the stop path is redesigned); while it is off, `POST /api/chat/stop` answers `409` `{"state": "disabled"}`, the box has no Stop button and Esc never stops, `/stop` is answered "停止功能暂未开放" without reaching the model, and Telegram's menu leaves `/stop` out. With it on, Esc or the Stop button stops the reply (`POST /api/chat/stop`; `GET /api/chat/turn` tells a reloaded page whether one is running). `/stop` does the same from the web chat, Telegram (a new command) and Lark, and is answered outside the Manager's queue. A stopped turn is recorded `interrupted` with the text and usage so far, keeps the session, and the next turn is told the user stopped it; a confirmation it had asked for is dropped. Claude Code is interrupted with a control request (killed after 5 s), Grok with `session/cancel`, Codex, OMP, Pi and DSH by ending the turn's process tree (a stopped Codex turn records no usage). `answer.final` now carries the reply's `outcome`. ([#292](https://github.com/foolzzz/looper/pull/292))

### Changed

- Model-visible: the turn after a stopped reply is told once, in a `[Looper]` line, that the user stopped the previous reply and that its tool calls were not undone; `answer.final` events carry `outcome`. No prompt, tool schema or tool contract changed otherwise. ([#292](https://github.com/foolzzz/looper/pull/292))

### Validation

- Reported in #292: each card's tests, a real stop on Claude Code and on OMP with DeepSeek with readback, browser screenshots, the full local suite before the merge, and Codex and Grok reviews with no P0. CI runs after the release.

## [2.13.14] - 2026-10-21

### Changed

- **The task page stays responsive on long and running tasks.** The Sessions and Conversation tabs read the latest 1000 messages and load older ones when the scroll nears the top, keeping the reading place; the view follows new events only while it is at the bottom, and the live stream starts after the latest loaded event. The page and the Room poll without overlap, wait while the browser tab is hidden and abort a request in flight when they stop. The task's runs are read in one compact request instead of three. ([#324](https://github.com/foolzzz/looper/pull/324))
- `GET /api/tasks/<id>/activity` and `GET /api/tasks/<id>/conversation` return the latest 1000 rows by default (`limit` 1 to 1000), oldest first, with `has_more`, `oldest_seq` and `latest_seq`; `before=<seq>` returns the rows just before that seq. `since` or `after` keeps the forward read (at most 500 rows). A non-integer `since`, `after`, `before` or `limit` answers 400. ([#324](https://github.com/foolzzz/looper/pull/324))
- New `GET /api/tasks/<id>/runs` returns a task's Planner, Worker and Reviewer runs as compact rows (no prompts, metadata body or events). ([#324](https://github.com/foolzzz/looper/pull/324))
- The Agents tab no longer says that only the latest 500 runs are listed, as all runs are read.
- No model-visible change: no prompt, tool schema or tool contract changed.

### Fixed

- The Sessions tab showed the oldest 500 events of a task and replayed its whole history on every refresh. ([#324](https://github.com/foolzzz/looper/pull/324))

### Validation

- Reported in #324: database tests for the windows, cursors and run rows, Vitest tests for the upward load, anchoring, stream start, runs request and polling, the full local suite before the merge, and Codex and Grok reviews with no P0. CI runs after the release.

## [2.13.13] - 2026-10-21

### Changed

- **A refresh keeps every dashboard page where it was.** The task page tab (`#tasks/<id>?tab=<tab>`), the task list's status filter (`?status=<value>`) and the Chat page's open agent and read-only conversation (`#chat?target=<id>&conversation=<id>`) are kept in the address, so a refresh reopens the same place and Back and Forward move between them. Default values are not written, unknown values fall back to the default, and existing deep links keep working. ([#323](https://github.com/foolzzz/looper/pull/323))
- No model-visible change: no prompt, tool schema or tool contract changed.

### Validation

- Reported in #323: Vitest tests per page, the TypeScript check, the full local suite before the merge, and Codex and Grok reviews with no P0. CI runs after the release.

## [2.13.12] - 2026-10-21

### Added

- **A User Gates page in the dashboard** (`#gates`, sidebar "User Gates"). It lists the gates of all tasks, open ones by default, with Closed and All, a "Waiting for you only" switch and a project filter; a gate waiting for you is answered in place. The sidebar entry shows how many gates wait for you. New read-only route `GET /api/gates` (`state`, `waiting_on`, `project_id`, `limit`, `offset`). ([#275](https://github.com/foolzzz/looper/pull/275))
- No model-visible change: no prompt, tool schema or tool contract changed.

### Validation

- Reported in #275: each card's tests, headless-browser screenshots, the full local suite before the merge, and Codex and Grok reviews with no P0. CI runs after the release.

See the [bilingual release notes](docs/releases/v2.13.12.md).

## [2.13.11] - 2026-10-21

### Changed

- **The Manager no longer waits inside a turn for a task it started.** Its tool contract gains a rule: after starting or changing a task, do not sleep or poll; end the reply, since Looper brings the task's gates and its end to the user. Guidance only; no code path changed. A new `start_no_wait` prompt-regression dialog checks it. ([#279](https://github.com/foolzzz/looper/pull/279))
- Model-visible change: the Manager's tool contract gains that rule. No tool schema changed.

### Validation

- Reported in #279: real Manager dialogs 10/10 on sonnet and on OMP + DeepSeek, 8/8 on main for the shared dialogs; 71 passed in the Manager reply and dialog tests; the full local suite before the merge; Codex and Grok reviews left no P0. CI runs after the release.

See the [bilingual release notes](docs/releases/v2.13.11.md).

## [2.13.10] - 2026-10-21

### Fixed

- **A failed DSH consult run is no longer delivered as an answer.** A result with `is_error`, or a `subtype` other than `success`, falls back with a contract reason. ([#300](https://github.com/foolzzz/looper/pull/300))
- **Resident DSH is priced by the configured model**, not the normalized API model, so usage and budget stops use the right price; resident turn results gain `observed_cost_usd`, and the prompt-regression eval records `observed_cost_complete` instead of counting a missing value as 0. ([#300](https://github.com/foolzzz/looper/pull/300))
- **An unsupported effort is refused** when a profile is selected or launched (for example `dsh` with `medium` or `xhigh`), not only on config import. ([#300](https://github.com/foolzzz/looper/pull/300))
- **The `[1m]` suffix warning follows each runtime's real model mapping** (new adapter `api_model`): DSH and Claude Code no longer warn about a suffix they strip. ([#300](https://github.com/foolzzz/looper/pull/300))
- No model-visible change: no prompt or tool schema changed.

### Validation

- Reported in #300: 495 passed, 2 skipped across the DSH runtime, DSH validation, provider pricing and room consult tests; 148 passed in the agent settings tests; the new effort test fails without the fix. No full-suite run or review is reported. CI runs after the release.

See the [bilingual release notes](docs/releases/v2.13.10.md).

## [2.13.9] - 2026-10-21

### Added

- **Answer and end user gates from a chat with `/gates` and `/gate`.** In a Lark or Telegram chat, `/gates` lists the user gates that wait for the user (a private chat: all of them; a group: that group's) as a numbered list, and `/gate N <answer>` and `/gate N end` add the answer to, or end, gate N. Looper answers these itself before the Manager's model; the numbers refer to the last list delivered to that chat (one hour, per sender), so a number never lands on another gate. A reply under a gate's card with exactly `end` (or `/end`) ends the gate. Telegram registers `/gates` and `/gate` in its menu and help. ([#277](https://github.com/foolzzz/looper/pull/277))

### Changed

- Code-written receipts now follow an answer that reaches a gate (including a reply under a gate's card, which was silent before): "delivered to <task> <step>", "asked the Planner to end it on what is settled", or, for a stopped task, that the answer is saved for when it continues. ([#277](https://github.com/foolzzz/looper/pull/277))
- No model-visible change: the commands and their replies are not stored in the Manager's chat history or shown to its model.

### Validation

- Reported in #277: unit tests for the commands, scopes, numbering, end, receipts and the Telegram handlers; the full local suite before the merge; Codex and Grok reviews with no P0. Not tested on a real Lark or Telegram chat. CI runs after the release.

See the [bilingual release notes](docs/releases/v2.13.9.md).

## [2.13.8] - 2026-10-21

### Added

- **Choose and switch the Manager session's Agent Profile.** A new nullable `agent_sessions.selected_profile_id` (foreign key to `agent_profiles`, `ON DELETE RESTRICT`, `manager` row only) holds the profile chosen for the Manager's current session; it is the Manager's last settings layer (`session`), over the role and shared layers. `/profile` (dashboard chat, Telegram, Lark) lists the profiles that can run the Manager, selects one by number, id or name, and `/profile 0` follows the Settings again; Looper answers it itself, takes effect on the next message, resumes the session on the same runtime and provider and otherwise starts a new one with a handoff, and records each switch as a run. `/new` clears the choice. New `GET /api/manager/session` and `PUT /api/manager/session/profile`, `new_session_profile_id` on `POST /api/chat/send` (only with `/new`), a chat-header selector and a profile choice in the new-session panel. A profile a Manager session selects cannot be deleted or edited so it cannot run the Manager. A Manager profile error from the session or role layer now suggests `/profile`. ([#287](https://github.com/foolzzz/looper/pull/287))

### Changed

- **Model-visible:** the Manager's tools contract says the user switches profiles with `/profile` and the model cannot; the `looper_settings` description gains one sentence, and its `view` (role `manager`) and `set` (manager role) answers carry `manager_session.selected` (and a `note` after `set` when a choice exists). ([#287](https://github.com/foolzzz/looper/pull/287))

### Validation

- Reported in #287: each card's tests, the full local suite on a fresh PostgreSQL before the merge, and Codex and Grok reviews with no P0; the real switch is stated to follow the merge. CI runs after the release.

See the [bilingual release notes](docs/releases/v2.13.8.md).

## [2.13.7] - 2026-10-20

### Fixed

- **Two load-dependent tests no longer fail on a busy machine.** `test_eval_deadline_kills_term_ignoring_child` now measures the kill latency from the deadline (the fake runner's recorded start plus the deadline) against `proc_tree.TERM_GRACE_SEC` plus 3 s, instead of 8 s from the launch of the script, so start-up time of bash, the interpreter and `uv` no longer counts; its subprocess timeout is 60 s and only guards a hang. `test_pi_responses_wire_preserves_optional_tool_parameters` now aborts after 60 s in node and times out after 120 s, so loading the installed pi on a loaded machine no longer expires first. All process-death and request assertions are unchanged. Tests only: no product code, API, prompt, tool or model-facing text changed. ([#288](https://github.com/foolzzz/looper/pull/288), follow-up of [#261](https://github.com/foolzzz/looper/issues/261))

### Validation

- Reported in #288: `pytest tests/test_pi_packaging.py -k term_ignoring` (12 passed) and `pytest tests/test_pi_runtime.py -k optional_tool_parameters` (4 passed). The PR description reports no full local suite or review. CI runs after the release.

See the [bilingual release notes](docs/releases/v2.13.7.md).

## [2.13.6] - 2026-10-20

### Fixed

- **Profile cost warnings price the background model.** `profile_view` and the warnings after a profile write now price a profile from every model of the selected model's account and protocol, the same catalog a launch uses, so a background model with a full price of its own is no longer listed in `cost.unpriced` or warned about. A background model without a price still warns. The registry view, the profile answer and a task's profile overrides load that catalog once. ([#273](https://github.com/foolzzz/looper/pull/273), follow-up of [#264](https://github.com/foolzzz/looper/issues/264))
- **Manager provider answers carry `max_concurrency`.** The `looper_providers` list, register and update answers now include the provider's `max_concurrency` field. No prompt, tool schema or tool description changed. ([#273](https://github.com/foolzzz/looper/pull/273))

### Validation

- Reported in #273: 131 tests in the two Manager tool files passed against a disposable PostgreSQL database (the new `max_concurrency` and background-price tests fail without the source change), and 444 passed across the pricing, provider binding, models, Manager tool and task agent tests. CI runs after the release.

## [2.13.5] - 2026-10-20

### Changed

- **OMP never backgrounds a command on its own.** The OMP settings overlay now turns off `bash.autoBackground` and `eval.autoBackground` beside `async`, for every role, so a long command finishes inside its turn instead of being backgrounded and the turn ending without its result. A very long command now holds its turn. The overlay change gives each OMP launch configuration a new content-derived home directory. ([#271](https://github.com/foolzzz/looper/pull/271))
- **The Manager's "no reply" error names the runtime that ran.** It took "Claude Code" for every runtime; it now uses the launch's runtime label. Only the Manager text changed. No prompt, tool or model-facing text changed. ([#271](https://github.com/foolzzz/looper/pull/271))

### Validation

- Reported in #271: overlay and failure-text tests, the full local suite before the merge, and Codex and Grok reviews with no P0. CI runs after the release.

## [2.13.4] - 2026-10-20

### Changed

- **Pipeline hover cards show each run's agent runtime and model.** The Worker, Reviewer and Planner lines gain an Agent fact (runtime, model, effort) from the latest run of that role, and of that step for Worker and Reviewer; it appears only when such a run exists. The task page now reads the task's Planner, Worker and Reviewer runs once through a shared hook, also used by the Agents tab, so it makes those `GET /api/llm-records` requests even when the Agents tab is closed. Dashboard-only; no API, prompt, tool or model-facing text changed. ([#274](https://github.com/foolzzz/looper/pull/274))

### Validation

- Reported in #274: vitest for the cards and node card component, tsc, headless-browser screenshots, the full local suite before the merge, and Codex and Grok reviews with no P0. CI runs after the release.

See the [bilingual release notes](docs/releases/v2.13.4.md).

## [2.13.3] - 2026-10-20

### Changed

- **The dashboard sidebar shows the running Looper version.** `GET /api/overview` gains a `version` field (the installed `looper.__version__`), and the sidebar shows it as a small muted label next to "Looper". A client talking to an older server shows no label. The overview response gains a field; no prompt, tool or model-facing text changed. ([#272](https://github.com/foolzzz/looper/pull/272))

### Validation

- Reported in #272: overview API test, sidebar vitest and tsc, the full local suite before the merge, and Codex and Grok reviews with no P0. CI runs after the release.

See the [bilingual release notes](docs/releases/v2.13.3.md).

## [2.13.2] - 2026-10-20

### Fixed

- **CI runs the legacy parity tests on a shallow-clone runner.** The `Agent system tests` job checks out the full history, and the Claude Code launch parity test no longer depends on the host's temporary-root ancestors (`/private/tmp` on macOS, `/tmp` on Linux). CI workflow and test-only change; no product or model-visible change. ([#270](https://github.com/foolzzz/looper/pull/270), follow-up of [#267](https://github.com/foolzzz/looper/issues/267))

### Validation

- Retained #270 report: targeted tests on a disposable PostgreSQL passed; no local full-suite run or review record is reported. CI runs after the release.

See the [bilingual release notes](docs/releases/v2.13.2.md).

## [2.13.1] - 2026-10-20

### Fixed

- **The pre-upgrade backup is verified when `pg_dump` runs in Docker.** A `docker exec <container> pg_dump ...` backup command no longer needs a local `pg_restore`: the dump is listed with `docker exec -i <container> pg_restore --list`, or with the new `backup.verify_command` in the ops file (deprecated env `LOOPER_BACKUP_VERIFY_CMD`) for other setups. `looper doctor` and the startup check report the verifier; without one the backup still fails before any DDL, naming `backup.verify_command`. This resolves the v2.13.0 Docker backup known issue. ([#266](https://github.com/foolzzz/looper/pull/266))

### Validation

- Retained #266 report: unit tests cover derivation, explicit and failing verifiers, and the unchanged failure path; final Codex and Grok reviews left no P0. The PR body reports CI green, but its final-head workflow shows Dashboard tests passed and Agent system tests failed; CI is not recorded as a verified pass for this draft.

See the [bilingual release notes](docs/releases/v2.13.1.md) for activation, verification, rollback, authority boundaries and validation limits.

## [2.13.0] - 2026-10-20

### Highlights

- **Typed LLM registry: provider → endpoint → model → profile.** Accounts have typed vendors and per-protocol endpoints; independent saved models carry an exact name, one protocol, context/reasoning/background settings and prices. Agent Profiles reference a runtime and model. All six existing runtimes consume resolved bindings; no new runtime is introduced. Manager `looper_models` adds model CRUD. ([#258](https://github.com/foolzzz/looper/pull/258))

### Behavior changes

- **Automatic v2 registry upgrade requires a verified full backup.** Startup creates a custom-format `pg_dump` and verifies table definitions and data with `pg_restore --list` before any DDL. Missing/unverifiable backups stop startup with the database unchanged; registry upgrades reject `--skip-backup`. Conversion, schema changes and version 3 commit in one locked transaction; unresolved references or launch/pricing mismatches roll everything back. Profile IDs, selections, runtime options, protocol choices and omitted-endpoint semantics are preserved, models used by legacy open catalogs are materialized, and equivalent accounts merge only after compatibility checks with Session/scheduled Planner references remapped.
- **Breaking HTTP and config contracts.** Provider `protocols/base_url/embedded models` become `vendor_type/endpoints` and independent `/api/models`; Profile writes require `model_id`, reads expose a structured model, and `/api/registry` includes models/vendor types. Export writes `looper-config/v3` with composite model references; v2/v1 imports remain supported, including user models under built-in providers. Invalid/ambiguous entries get skip diagnostics and apply recomputes its plan. Legacy profile `system_prompt_mode` is ignored with a note; v3 rejects it.
- **Saved-model selection and write guards are explicit.** Empty catalogs no longer allow arbitrary model names. Model provider/name/protocol and provider vendor identities are immutable; referenced resources cannot be deleted and incompatible updates are refused. Vendor suggestions apply only at creation; endpoint validation rejects malformed URLs, embedded credentials and fragments. OMP/pi bind the selected model's exact protocol; pi efforts include `off/minimal`, dsh exposes `low/high/max`.
- **Dashboard and Manager share the model layer.** Settings manage accounts/endpoints/models and compatible profiles with runtime-specific efforts; profile identities, price sources, compatibility, import diagnostics and shared refreshes reach selectors and summaries. Inline profile creation does not select it automatically. `looper_providers` retains account/endpoint registration and update, `looper_agent_profiles` accepts model IDs or full references, and `looper_models` deletes unused models only with confirmation. Credentials remain dashboard-only; environment-entry arrays are masked in Manager audits.
- **Pricing and resident sessions use resolved settings.** Exact case-sensitive prices precede normalized matches and built-in fallback within the selected provider/protocol; Claude subscription alias semantics remain. Null falls back, zero means free and unknown stays unknown. Run prices are frozen and shared by usage/spend checks with identity/provenance recorded; historical costs stay unchanged. Model, price and runtime-option changes refresh resident processes on subsequent turns.

### Model-visible changes

- Manager instructions describe accounts, exact model references and profile recipes, direct credential entry to the dashboard and include models in the existing user-requested write policy. Tool schemas/results expose models and compatibility. Custom prompts and role/task append-or-replace semantics remain in their existing layers; Prompt Preview reports mode provenance without loading another selected profile's credentials. Dashboard chat, Telegram and Lark share these tools without channel-specific commands; CLI startup migrates and existing config commands use v3. Evals register provider → model → profile, retain legacy-spec conversion and add model dialogs. ([#258](https://github.com/foolzzz/looper/pull/258))

### Upgrade and known issue

- Quiesce writes/scheduling, stop v2.12.5, retain an independent full database backup plus configuration/runtime data, and rehearse restore before upgrading. Startup then makes and verifies its own full backup. Rollback means stopping v2.13.0, retaining its database, restoring the pre-upgrade backup into a separate database and installing the v2.12.5 release wheel against that restored database. Validate profiles, historical costs and old-version launches before resuming. Never point an unpatched older binary at schema v3; there is no down migration or v3-to-v2 export, and later writes require a recovery decision.
- **Docker backup limitation:** If `backup.command` or `LOOPER_BACKUP_CMD` runs `pg_dump` through `docker exec` and no local `pg_restore` exists, the upgrade refuses to start without changing the database. Install a local `pg_restore` of any version not older than the PostgreSQL server, available to the service user, or wait for the patch release.

### Validation

- Retained #258 reports: unit/database tests and CI passed; read-only reviews left no P0 after six fixes covering built-in-provider user-model export, valid v2 OAuth multi-protocol declarations, exact-price case handling, provider updates, environment-array audit masking and Claude alias lookup order.
- Fresh-database migration rehearsal used a real configuration export with 4 providers, 9 profiles and 107 catalog items, detecting pi/dsh: 10/10 profiles retained, 0 launch differences, 104 unchanged price values and a backup verified with `pg_restore --list`. The migrated server ran a real Sonnet Planner/Claude Code Worker task and a Manager `looper_models` turn.
- Existing Manager dialogs: 52/52 on both branch and main with Sonnet and Opus xhigh; final-fix Sonnet model-dialog follow-up: 8/8. Initial new-model dialogs remain partial at 18/20 (one model-path miss, one per-turn budget stop). Real post-migration Codex/OMP/Grok/pi/dsh launches and non-empty custom prompts in a real configuration were not tested; unit tests cover custom prompts. Runtime/database checks and a complete final-head prompt suite were not rerun for this draft.

See the [bilingual release notes](docs/releases/v2.13.0.md) for activation, backup, rollback, authority boundaries and validation limits.

## [2.12.5] - 2026-10-20

### Highlights

- **Pi and DeepSeek Harness are optional runtimes for all four roles.** Manager, Planner, Worker and Reviewer can use pi (the pi coding agent CLI, minimum 1.3.0 with required launch flags) or exactly `@deepseek-ai/dsh` 0.2.1-rc.2. Both integrate with Agent Profiles, platform tools, events, usage, sessions and dashboard selection. Existing defaults and profile selections are unchanged. ([#252](https://github.com/foolzzz/looper/pull/252), [#256](https://github.com/foolzzz/looper/pull/256))

### Behavior changes

- **Pi supports API-key Responses and Chat Completions providers.** `openai-responses` includes CPA-style gateways; `openai-chat` includes DeepSeek, with Responses preferred when both are declared. Private homes, agent directories and separate sessions avoid operator configuration; discovery, telemetry and cache warming are disabled. Looper's bundled extension loads with `-e` and `--no-extensions`, preserving scoped tool descriptions, schemas, authorization and confirmation through the existing HTTP API. Catalog MCP/skills/plugins are skipped; Planner/consult reading-tool allowlists are not an OS sandbox. ([#252](https://github.com/foolzzz/looper/pull/252))
- **Pi accounts new usage and resumes exact sessions.** JSON messages, tools, compaction and terminal events are normalized, with finalization on `agent_settled`, provider pricing and usage-based soft caps. Manager/Planner resume exact session files, room consults fork read-only copies, Worker RPC steering requires a correlated queued acknowledgement, and private storage participates in reclamation. ([#252](https://github.com/foolzzz/looper/pull/252))
- **DSH binds DeepSeek API-key Messages providers to private runs.** `anthropic-messages` supports `deepseek-flash` and `deepseek-v4-pro`, including their `[1m]` catalog aliases; effort is low/high/max, default high. The key is supplied to the dsh process environment. Private `DSH_HOME` and immutable overlays pin the model, disable telemetry, uploads, title requests and default web search, append Looper's prompt and wire stdio MCP to the run's Looper endpoint. Compatible skills/external MCP are translated and omissions recorded. Planner/consult runs allow only reading tools and exact platform registrations; this is not a host sandbox. ([#256](https://github.com/foolzzz/looper/pull/256))
- **DSH has headless events and resumable owner sessions.** Success requires a completed turn, final response and verified successful exit. Resume refreshes launch configuration; read-only consults run in place with separate ended-session snapshots, refusing active-session snapshots. Active-run steering, autonomous turns, structured output and native `max_turns` enforcement are unsupported. Dashboard provider/model selections respect runtime compatibility and show the append-only limitation. ([#256](https://github.com/foolzzz/looper/pull/256))
- **Incomplete usage stays unknown.** DSH prices reported root steps at provider prices and stops capped runs when root usage cannot be verified; observed root spend is not a complete bill or a hard billing cap. Shared accounting honors explicit incomplete-usage markers, and the observed-root budget policy applies only when the runtime requests it; other runtimes keep their prior policy without those markers. ([#256](https://github.com/foolzzz/looper/pull/256))
- **Shared records and eval metrics improve.** Manager/Planner record materialized resident commands when available. Runtime cards retain probe errors beside versions for all runtimes. Eval edit accounting accepts `path`, deduplicates within a tool call and excludes URLs. The #256 description's managed-parent symlink cleanup protection, including Codex/OMP storage, is not present in merged code: cleanup skips symlinked session entries but does not check their managed parents. See the release notes' code-verification gap. ([#252](https://github.com/foolzzz/looper/pull/252), [#256](https://github.com/foolzzz/looper/pull/256))

### Model-visible changes

- **Manager profile tools list detected pi/dsh runtimes.** Pi notes require complete final replies/reports and identify `mcp__looper__`; its append/replace prompt modes receive scoped bridge tool definitions. DSH literally appends Looper instructions to its built-in prompt without rewriting saved role settings, requires complete final reports and tells Workers/Reviewers to finish rather than wait for later room questions. Both inject project instructions once with `AGENTS.md` preferred over `CLAUDE.md` per directory; DSH Prompt Preview includes effective content, compatible skills and role tools are exposed through DSH. Shared role prompts/contracts and existing runtimes' prompt content are unchanged. Dashboard chat, Telegram and Lark share these adapters/tools; no new product CLI subcommand or channel command is introduced. ([#252](https://github.com/foolzzz/looper/pull/252), [#256](https://github.com/foolzzz/looper/pull/256))

### Fixes

- **A missing unrelated runtime no longer restarts the pool and cancels active runs.** For every runtime, Manager and WorkerPool health checks inspect their own loop instead of requiring the `claude` binary on PATH; availability is checked at launch. ([#256](https://github.com/foolzzz/looper/pull/256))
- **Failures are explicit across runtimes.** Manager requires a successful terminal result before treating text as a successful reply, so error results with text fail. Worker command-preparation errors become work/verification failures, and soft-budget stop results are retained in transcripts. ([#256](https://github.com/foolzzz/looper/pull/256))

### Validation

- Both PRs' Codex review rounds ended not blocking and CI passed. Pi real evals: CPA-style `openai-responses` tasks 18/18, DeepSeek `openai-chat` tasks 17/18 (one room-consult case passed 1 of 2 runs, model variance), Manager dialogs 8/8; installed tool-bridge checks used pi 1.3.0.
- DSH real validation used a DeepSeek key: an earlier task-stage attempt timed out and remains an error, with unknown observed cost and auxiliary coverage, no hard billing cap, a USD 0.50 per-run soft cap and USD 4 total observed cap. Later task-basic, task-review and Manager-dialog summaries each report 4 pass and 0 fail/error/skipped/untested; no per-stage cost is claimed. A separate reported four-role smoke covered two tasks, two Manager turns, API/database readback and session resume, with about USD 0.02 observed spend, not a complete bill. These are retained implementation reports; runtime checks and a full final-head prompt suite were not rerun for this draft.

See the [bilingual release notes](docs/releases/v2.12.5.md) for activation, verification, authority boundaries, rollback and validation limits.

## [2.12.4] - 2026-10-20

### Highlights

- **A Planner can wait for an external event inside its plan.** A `kind: "wait"` step waits for a time and an optional typed `github_pr` check, or a shell `command` only when the project's `wait_commands` is On (Off by default). Only dependent steps wait; readiness continues them without a model turn, Worker or Worker/Reviewer concurrency slot held for the wait. ([#247](https://github.com/foolzzz/looper/pull/247))

### Behavior changes

- **Waits have system limits and respect scheduled-run timeouts.** Settings → Scheduler → Waits sets the longest wait (built-in seven days) and shortest check interval (built-in 300 seconds); the Manager can view or change these with confirmation. A scheduled wait cannot outlast the run's remaining timeout. GitHub conditions cover head changes, finished checks and new comments; finished checks do not imply success. Command checks run as the server user in the task directory, require explicit project permission and are limited to 60 seconds and 2 KiB of retained output.
- **Timeout, Resume now and Cancel have distinct outcomes.** Timeout records a notice, routes it to the originating Telegram/Lark chat when available, and gives the Planner a `[WAIT]` turn to extend, proceed, fail or adjust the plan. Resume now bypasses the condition without a model turn; Cancel requests a Planner decision. Dashboard actions apply only to waiting rows of active tasks. Saved waits recover after restart with their deadlines intact; stopped tasks are not checked or notified. A task with only waits reports `waiting` in In progress.
- **The Planner reply contract and wait-step guide change what the model sees.** They add the wait shape, limits and DECISION/CHAT cancellation list; `[WAIT]` messages carry their own reply shape, check details and remaining scheduled-run time. Manager task reads include waits and step kinds; settings reads and the confirmed `waits` action expose limits. Dashboard chat, Telegram and Lark share the Manager tools; user wait actions remain on the dashboard. No new CLI command is added.

### Validation

- Codex review rounds for #247 ended not blocking. Opus Planner tier passed 40/40 on the 20 shared tasks; the broader run was 46/47, with the re-review wait miss fixed and a focused wait-task rerun passing 4/4. Opus Manager dialogs passed 54/54. A disposable real run with a sonnet Planner and haiku Workers covered a ready command check, timeout notice and `[WAIT]` turn, Resume now and Cancel, with no Worker running while waiting; headless screenshots covered waiting and timed-out steps. These are retained implementation reports, not runtime checks rerun for this draft.

See the [bilingual release notes](docs/releases/v2.12.4.md) for activation, permissions, verification, rollback and validation limits.

## [2.12.3] - 2026-10-20

### Highlights

- **Reply to user gates from the dashboard.** Waiting for you shows the task, topic, first open question and elapsed wait, with an inline reply and a link to the discussion. Up to ten cards are shown, with overflow links to Needs you tasks; a sent reply stays visible while the Planner owes it an answer. End discussion remains on the task page. ([#255](https://github.com/foolzzz/looper/pull/255))
- **OpenCode and Sub2API provider presets, with models per API.** OpenCode uses its official inference endpoints and separates Responses/GPT, Chat Completions/DeepSeek, GLM and Kimi, and Anthropic/Claude catalogs. Sub2API defaults to a local self-hosted gateway; adjust its address and models to match the gateway. ([#257](https://github.com/foolzzz/looper/pull/257))
- **DeepSeek Responses and Manager provider editing.** The DeepSeek preset offers Responses and Chat Completions at one base URL. The Manager can list presets, register from a preset and chosen API, and update a provider by id or name without accepting its key. Retained model names keep their catalog metadata; unknown vendor models and missing prices produce separate warnings. Thanks to @michaelx1993 for the report. ([#254](https://github.com/foolzzz/looper/pull/254), fixes [#251](https://github.com/foolzzz/looper/issues/251))

### Behavior changes

- **OpenAI-format preset models have no Claude Code context suffix.** GLM, Kimi and DeepSeek keep `[1m]` only on Anthropic-format entries, retaining context windows on suffix-free OpenAI entries. Kimi K3's preset window changes from 1,048,576 to 1,000,000. Existing providers and profiles are not rewritten. Saving a provider without Anthropic Messages or a non-Claude-Code profile warns about suffixed foreground/background names; the provider form displays saved warnings until acknowledged. ([#257](https://github.com/foolzzz/looper/pull/257), closes [#253](https://github.com/foolzzz/looper/issues/253))
- **The Manager's provider tool changes what the model sees.** `looper_providers` describes preset discovery, registration, updates and warnings; its schema adds `update`, `provider`, `preset`, `api` and nullable `base_url`, and its answers include preset catalogs and warnings. Dashboard chat, Telegram and Lark share the change. Keys remain dashboard-only. There is no new CLI command. ([#254](https://github.com/foolzzz/looper/pull/254), [#257](https://github.com/foolzzz/looper/pull/257))

### Fixes

- **OMP failures carry the API error.** Available provider error text and HTTP status reach Manager, Planner and Worker/Reviewer failure reasons, with credential redaction before error-event recording and bounded displayed details. RPC error enrichment preserves session and usage data; streamed assistant text does not make an errored Manager turn successful. Startup failures name the runtime that could not start. ([#257](https://github.com/foolzzz/looper/pull/257))
- **Waiting gate cards keep refreshing through slow reads and deleted tasks.** Refreshes queue instead of invalidating in-flight reads; one missing task does not block other cards, and pending reply receipts survive unrelated Planner turns. ([#255](https://github.com/foolzzz/looper/pull/255))

### Validation

- Codex review rounds for #255, #257 and #254 all ended not blocking after fixes. Opus Manager dialogs for #251 / #254 passed 54/54, two repetitions, on `b7500a892`, before the final review fixes. #255 has headless screenshots from a disposable server. These are retained implementation validations, not runtime checks rerun for this release draft; live provider calls and a full final-head prompt eval were not rerun.

See the [bilingual release notes](docs/releases/v2.12.3.md) for activation, verification, authority boundaries, rollback and validation limits.

## [2.12.2] - 2026-10-19

### Highlights

- **Non-parallel schedules keep one Planner conversation across runs.** Each trigger still creates its own task, with its own run record, budget and timeout. Each run's requirement is also kept in the conversation, so later runs can remember earlier inputs. Reset the stored session from the dashboard, API or the Manager's confirmed schedules action; failures and edits do not reset it. ([#249](https://github.com/foolzzz/looper/pull/249))
- **Session fallback protects other live runs.** Parallel runs, an unresumable session, another live holder or a failed session check produce activity explaining why a run starts fresh. Reset and restore cannot give two live Planners the same session; a run giving up the shared session keeps its own storage label across restart, and a holder's replacement session is saved for later runs. ([#249](https://github.com/foolzzz/looper/pull/249))

### Behavior changes

- **After upgrade, every non-parallel schedule continues its Planner from its second run onward.** There is no activation switch. Reset makes the next run fresh; it does not disable future continuity. Prompt caching mainly helps closely spaced runs; a long-lived conversation can cost more per run over time. There is no automatic threshold handoff. Claude Code compacts its own context; other runtimes' long-session behavior needs verification. Cross-run resume on Codex, Grok and OMP has stand-in coverage only. Changing overlap to parallel during a run can leave a stale cost baseline for the next run.

See the [bilingual release notes](docs/releases/v2.12.2.md) for verification, reset controls, fallback activity and validation limits.

## [2.12.1] - 2026-10-19

### Fixes

- **Knowledge vault search matches any query word.** Notes no longer need every word in a query to appear in their path or text. Results rank by matched query words, then text hit count, then path, and include `words`; the model-visible tool description reflects the change. ([#245](https://github.com/foolzzz/looper/pull/245))
- **Vault writes pass search-only ancestor directories.** The no-symlink walk uses `O_SEARCH` on macOS or `O_PATH` on Linux, removing v2.12.0's requirement to read every ancestor on those systems. The server still needs to enter each ancestor and read and search the vault itself. Saving settings returns HTTP 400 for an impassable vault path, an unreadable or unsearchable vault, or an unreachable writable folder, instead of failing at write time or with HTTP 500. ([#245](https://github.com/foolzzz/looper/pull/245))

See the [bilingual release notes](docs/releases/v2.12.1.md) for verification, activation and remaining limits.

## [2.12.0] - 2026-10-19

### Highlights

- **Deployment settings move into a private ops file.** `looper config init-ops` writes `<runtime-root>/ops/server.toml` from the settings in effect. Reinstall the service after migrating so its unit names the file and no longer carries the database URL. The file covers database, server, backup and operator notes settings; flags override the file, and the old environment variables and `.env` deployment settings are fallback inputs for this release only, with warnings. ([#241](https://github.com/foolzzz/looper/pull/241))
- **Child processes start from an environment allowlist.** Agents, schedule gates, probes and helpers no longer inherit the whole server environment. Looper still adds provider bindings, agent settings and child-specific variables. Backups have a separate libpq/Docker environment. This is not filesystem isolation: a child running as the same user can still read the ops file. ([#241](https://github.com/foolzzz/looper/pull/241))
- **Scheduler limits become system settings.** Settings → Scheduler and `GET/PUT /api/scheduler-settings` own the minimum interval (built-in 300 seconds; a gated schedule uses `min(60, value)`) and default run timeout (built-in **no limit**; a configured limit is 1 second to 30 days). A schedule inherits with `run_timeout_seconds: "default"`, sets explicit seconds, or chooses null for no limit. Existing schedules keep their choice; new ones inherit. Each run records and keeps its starting timeout. Manager tools and configuration export/import carry the settings and choices. ([#237](https://github.com/foolzzz/looper/pull/237))
- **Claude Code agents refuse other sessions' messages.** Every launch sets `crossSessionInbound: "refuse"` and denies `ListAgents`; without agent teams it also denies `SendMessage`, including every Planner and consult. Team runs retain teammate messaging and can still address an external session whose name they know. The isolation record becomes `personal-config-off/v3`. Codex, Grok and OMP get no corresponding launch change. ([#238](https://github.com/foolzzz/looper/pull/238))
- **An optional Obsidian knowledge vault carries notes between tasks.** Configure the absolute path, writable folders and optional rules file in Settings → Knowledge vault, then select On for the project's Knowledge vault (off by default). Planner, Workers and Reviewers share `looper_vault_search`, `looper_vault_read` and `looper_vault_write` across runtimes. Tool writes stay within writable folders, walk the saved real path without following symbolic links, check `expected_sha256` for conflicts and, in a git vault, commit each changed note's literal path separately with its commit recorded in task activity. Unchanged text creates no commit; a non-git vault or failed commit leaves the file written with an uncommitted status. At task completion or failure, each Planner instance gets at most one closeout turn for lasting knowledge under the vault's rules; closeout needs a writable folder and task journal, skips at the spend cap, and warns without changing the result on failure. Agents can read notes throughout the vault, including personal ones; shell access can still edit files directly. Tool lists are fixed per Planner turn or Worker/Reviewer run, while every call re-checks settings. The Manager can change the system setting with confirmation but has no vault tools yet; Telegram and Lark use that settings action, the project switch is dashboard-only, and there is no new vault CLI command. ([#239](https://github.com/foolzzz/looper/pull/239))

### Behavior changes

1. **Startup has no implicit database URL.** Commands needing a database refuse when none is configured. Explicit `looper config init-ops` writes the former default `postgresql://localhost:5432/loopx` only if no source names one, and tells the operator to check it. The file is private, owned by the user, not a symlink; initialization writes mode 0600 in a 0700 directory and refuses to overwrite an existing file. Invalid configuration stops the command. ([#241](https://github.com/foolzzz/looper/pull/241))
2. **`.env` no longer populates the server environment.** Only legacy deployment settings are read into memory for one release; other keys are ignored with warnings naming the keys. Move channel secrets to Settings or the server environment. Deployment and runtime-root variables are deprecated; use the ops file and `--runtime-root`. `serve --host/--port/--verbose` override the file. ([#241](https://github.com/foolzzz/looper/pull/241))
3. **Implicit child variables outside the allowlist stop reaching tools now.** Put additional agent variables in agent settings. Probes and gates have no per-agent environment hook. Service installation also stops copying all `LOOPER_*`, `LOOPX_*`, `ANTHROPIC_*` and `LARK_*` variables; it captures fixed system/network/runtime names, the Telegram bot token and explicit `--env NAME` additions. An ops setting cannot be passed with `--env`. ([#241](https://github.com/foolzzz/looper/pull/241))
4. **Service installation requires an ops file.** It refuses while a deployment setting still comes from an environment variable and writes absolute `--config`/`--runtime-root`. An explicit install port wins; an older unit's port is retained when the file has no port, otherwise the file's port applies (default 8767). Status and restart read that port. Reinstalling rewrites the old unit; restarting alone does not. ([#241](https://github.com/foolzzz/looper/pull/241))
5. **The old scheduler minimum is read from the server environment, not `.env`.** `LOOPER_SCHEDULE_MIN_INTERVAL_SECONDS` and its `LOOPX_*` alias remain for one release only when no system minimum is saved. Save the value in Settings → Scheduler before reinstalling a service that used to capture it. Saved values win; clearing one can expose the old variable again. Minimum changes affect later saves, without revalidating existing rules. ([#237](https://github.com/foolzzz/looper/pull/237))
6. **Schedule views may return `run_timeout_seconds: "default"`.** Use `run_timeout_effective_seconds` for the resolved value. Omitted on create means inherit; omitted on update preserves the choice. Existing explicit limits and no-limit choices are preserved by migration; change them to Use the default if they should follow the system setting. A started run keeps its timeout, also passed to the gate. Manager system-setting changes require confirmation; Telegram and Lark use the Manager's tools. There is no new scheduler CLI command. ([#237](https://github.com/foolzzz/looper/pull/237))
7. **Claude Code peer tools are restricted automatically on launch.** Workflows using `ListAgents`, or `SendMessage` without teams, must be adjusted. Incoming peer messages are refused. Team runs and shell commands still have the limits described in the release notes; these controls are not a sandbox. ([#238](https://github.com/foolzzz/looper/pull/238))
8. **The knowledge vault is off by default.** With the system vault unset or the project Off, task agents have no vault tools, their prompts stay unchanged and no vault closeout runs. An empty writable list enables read-only access. The Manager's settings tool gains the `knowledge_vault` action in every installation, even when the vault is off. ([#239](https://github.com/foolzzz/looper/pull/239))

### Upgrade

Re-run `install.sh`. In the same environment and checkout as the existing service, run **`looper config init-ops`**, using the existing runtime root and any custom config location. Check the generated database, public URL, backup, notes root and custom host/port; an installed unit's environment is not imported automatically. Move other `.env` values to Settings or supported server variables, save a legacy scheduler minimum in Settings → Scheduler, and configure extra agent variables in agent settings. Remove deprecated deployment variables, then run **`looper service install` again** with the same location flags and necessary `--env NAME` additions. Foreground users restart `looper serve` with those flags. Run `looper doctor` and read back the settings.

**If the operator does nothing this release:** old deployment variables and their `.env` entries still work with warnings, and an old unit remains usable until reinstalled, carrying its old environment. No ops file is created automatically. Startup relying only on the implicit database URL now fails; other `.env` keys are already ignored and child environments already filtered, so dependent channels/tools can fail now. A scheduler minimum set only in `.env` is ignored. Complete the migration before the next release removes the compatibility inputs. See the [bilingual release notes](docs/releases/v2.12.0.md) for verification, activation and known limits.

### Validation

- Merged PR reports: [#238](https://github.com/foolzzz/looper/pull/238) records tests, mutation checks and real Claude Code 2.1.285 refusal/tool/team probes; [#241](https://github.com/foolzzz/looper/pull/241) records targeted tests, isolated-server migration/environment checks and one successful real `single_step` on each of Claude Code, Codex, Grok and OMP; [#237](https://github.com/foolzzz/looper/pull/237) records targeted PostgreSQL/Manager/fake-dialog tests, web build/lint/Vitest and headless checks of Settings and the schedule editor; [#239](https://github.com/foolzzz/looper/pull/239) records vault unit/PostgreSQL/closeout tests, prompt byte-identity with the vault off and an opus closeout eval (4/4). These are PR reports, not runtime checks rerun for this release.
- [#239](https://github.com/foolzzz/looper/pull/239) reports vault unit/DB/stand-in-CLI closeout tests, prompt byte-identity checks with the vault off, 26 mutation checks and web checks. A real Claude Code Worker was refused outside writable folders, and a haiku Planner closeout committed one note. The opus closeout eval on merged code is below; a live-server end-to-end run with a sonnet Planner was not finished for this release.
- Not verified in those reports: real launchd/systemd installation, Linux, filtered-environment Codex OAuth and standalone-token-only Claude Code login; teammate deny-list inheritance and managed Claude Code settings; the schedule editor in a browser. PR #237 did not report a full local suite. Vault tools were not called in real mode on Codex, Grok or OMP; concurrent Obsidian edits and network or other case-insensitive filesystems were not verified.
- Vault writes open every directory from the filesystem root to the vault and need read permission on each. An ancestor that permits traversal but not reading makes the write fail, even if the vault itself is writable.

### Prompt eval

Broad release-candidate runs used `e47a6c4f4` (main with #237, #238 and #241). #239's byte-identity tests show the Planner guide and Worker/Reviewer prompts unchanged with the vault off, so those task-tier results carry over to merged main. The Manager's settings tool gains `knowledge_vault` even when off; the dialog scores below precede that addition. Committed baselines remain at v2.9.0 (`c9ac42d5c`); haiku was not a gate.

- Opus Planner, three reps: 59/60 (v2.11.0: 60/60). The miss was `roles_multi_platform` rep 1 (`interface_dependents 3 < 4`); the other two reps passed, treated as single-sample planning variance.
- Opus Manager at xhigh, all dialogs, three reps: 81/81.
- Codex, OMP and Grok core tasks (`single_step`, `chat_correction`, `reviewed_step`), two reps: 6/6 each; Grok's `status` dialog 2/2.
- #237 PR run: opus Manager dialogs 54/54, two reps, including the three new schedule-settings dialogs.
- #241 filtered-environment real-CLI smoke, `single_step`, one rep each: Claude Code operator login (sonnet), Codex API key, Grok login and OMP DeepSeek, 1/1 each.
- #239 opus Planner closeout on merged code, two reps: `vault_closeout_keeps` 2/2 (fact kept in a writable folder), `vault_closeout_nothing` 2/2 (no note written), $0.52. A live-server end-to-end run with a sonnet Planner was not finished for this release.

## [2.11.0] - 2026-10-19

### Highlights

- **Manager and Planner replace the runtime's default system prompt on Codex, Grok and OMP too.** On v2.10.0 that was Claude Code only; the other three runtimes took append or replace from the Agent Profile. The mode is the role's on every runtime: Manager and Planner replace, Worker, Reviewer, Planner-defined role runs and consults append. Settings → Roles changes a role. A task can override its planner, worker or reviewer. The profile-level mode is removed. An older configuration export still imports; the profile field is ignored and the import records a note. One migration carries a Worker or Reviewer profile `replace` onto the role layer, then drops the profile column. ([#226](https://github.com/foolzzz/looper/pull/226))
- **The Manager can set a task's mode.** `looper_task_update` takes `system_prompt_modes` (`append`, `replace`, or null to return that role to the role setting), the same write as `PUT /api/tasks/:id/agents`. ([#229](https://github.com/foolzzz/looper/pull/229))
- **The dashboard signs out, and a 401 is one screen.** A password session gets a Sign out control. When any `/api/` call returns 401, the dashboard shows only "Your session ended. Reload to sign in again." with a Reload button, and every poller and stream stops. ([#229](https://github.com/foolzzz/looper/pull/229))
- **A failed Planner or Worker turn names the runtime that ran.** The text is "Codex turn did not succeed" or "OMP exited ...", not always "Claude Code". ([#229](https://github.com/foolzzz/looper/pull/229))

### Behavior changes

These apply on upgrade. Each line says what the operator does.

1. **Manager and Planner launches on Codex, Grok and OMP replace that runtime's default system prompt.** On v2.10.0 they appended unless the Agent Profile was set to replace. To keep appending, open Settings → Roles and set that role to Append. A task overrides its own planner, worker or reviewer on the task's Agents tab, with `system_prompt_modes` on `PUT /api/tasks/:id/agents`, or with the Manager's `looper_task_update`. Null on a role returns that role to the role setting. The Manager has no task-level mode. Worker, Reviewer and Planner-defined role runs append unless you set otherwise. A consult appends even when its seat's role is replace. Claude Code already replaced for the Manager and the Planner on v2.10.0; that does not change. With haiku as the Planner, replace scored lower than append on v2.10.0: run the Planner on opus or sonnet, or set the Planner role to append when it uses haiku. ([#226](https://github.com/foolzzz/looper/pull/226))
2. **The profile-level mode is removed.** `POST /api/agent-profiles` and `PUT /api/agent-profiles/<id>` refuse `system_prompt_mode` (HTTP 400, `unknown field 'system_prompt_mode'`). The Manager's profile tool rejects it as an unknown argument (`invalid`). Configuration export no longer writes it. An older export still imports: the profile is kept, the field is ignored, and the import notes `profiles NAME: its system_prompt_mode is ignored; the mode is set per role (Settings → Roles) and applies to every runtime`. Set the mode in Settings → Roles, or on the task. ([#226](https://github.com/foolzzz/looper/pull/226))
3. **The first start migrates once, while `agent_profiles.system_prompt_mode` still exists.** A Worker or Reviewer whose effective profile (the role layer's, else the shared defaults', else the built-in `claude-code/opus`) replaced, and whose role layer has no mode yet, gets `replace` on that role layer. A mode already stored there, including one v2.10.0 wrote for a Claude Code profile, stays. Then the column is dropped. A later start does not run this again. Manager and Planner are not copied: they replace because that is the built-in value, so a Codex, Grok or OMP profile that appended does not keep append. After `looper serve` has migrated, open Settings → Roles. If Worker or Reviewer shows Replace and you wanted append, set it back to Append. ([#226](https://github.com/foolzzz/looper/pull/226))
4. **A task mode stored on v2.10.0 now applies on every runtime.** On v2.10.0 `task_system_prompt_modes` affected Claude Code only. The next Planner, Worker or Reviewer launch on Codex, Grok or OMP uses it. Reset the role on the task's Agents tab, or send a null role value in `system_prompt_modes` through `looper_task_update`, if that override should not apply. ([#226](https://github.com/foolzzz/looper/pull/226))
5. **On 401 the dashboard shows one session-ended screen.** The text is "Your session ended. Reload to sign in again." and the button is Reload. Every poller and stream stops, and the call is not retried. Reload to sign in again. You do not turn this on. A password session also gets Sign out in the sidebar (`POST /logout`, then `/login`). The local browser's automatic sign-in shows no Sign out. `GET /api/status` reports `can_sign_out` true only for a password session. Dashboard pages send `Referrer-Policy: same-origin` so that POST carries an Origin; you do not set the header. ([#229](https://github.com/foolzzz/looper/pull/229))
6. **Planner and Worker failure text names the runtime that ran.** Examples: "Codex turn did not succeed", "OMP exited ...", and a Worker "Grok run did not succeed". On v2.10.0 the same failures said "Claude Code". Nothing to configure. A check that matched the old sentence matches the runtime's label instead. ([#229](https://github.com/foolzzz/looper/pull/229))

A `vX.Y.Z` tag still publishes the Python release.

### Fixes

- **The dashboard handles a dead session.** On v2.10.0 a 401 left the page to be reloaded by hand, and there was no Sign out control. A password session can sign out. Any `/api/` 401 replaces the page with one session-ended screen and stops every poller and stream. ([#229](https://github.com/foolzzz/looper/pull/229))
- **Failed turns name the runtime.** A Planner or Worker failure on Codex, Grok or OMP no longer reads as a Claude Code failure. ([#229](https://github.com/foolzzz/looper/pull/229))

### Validation

- [#229](https://github.com/foolzzz/looper/pull/229): `tests/test_operator_auth.py`, `tests/test_ops_tasks_db.py` and `tests/test_agent_planner_worker.py` on PostgreSQL, 373 passed. Vitest 214 passed (24 files). `npm run build` succeeded. A password session in a browser showed Sign out and reached `/login`. After the session ended, an API call showed the session-ended screen. Opus Manager dialogs passed 48/48. The light theme was not checked.
- Release candidate `595b6f229`: opus Planner 60/60 and opus xhigh Manager dialogs 72/72, three reps each (v2.10.0: 60/60 and 69/72; its three dialog misses were the stale `config_tools` expectation fixed in [#224](https://github.com/foolzzz/looper/pull/224)). Codex, OMP and Grok passed the core tasks (`single_step`, `chat_correction`, `reviewed_step`) 6/6 each, two reps; Grok's `status` dialog passed 2/2. Committed baselines remain at v2.9.0. Haiku was not a release gate.
- [#226](https://github.com/foolzzz/looper/pull/226#issuecomment-6265891409), paired runs, two reps, replace vs v2.10.0 append: Codex Planner 36/40 vs 36/40, Manager dialogs 46/48 vs 46/48; OMP Planner 35/38 vs 37/38 with 2 timeouts on each side, dialogs 46/48 vs 46/48; Grok Planner 38/38 plus 2 timeouts vs 40/40, dialogs 47/48 vs 47/48. Grok's timeouts were `interface_first` and `room_consult` (900 seconds) while several eval queues ran at once. OMP's extra misses were a runtime error in `room_interface` and `room_consult`, which also failed under append.

## [2.10.0] - 2026-10-19

### Highlights

- **Claude Code's Manager and Planner replace Claude Code's default system prompt.** Worker, Reviewer, Planner-defined role runs and consults still append. Settings → Roles sets append or replace per role. A task can override its planner, worker or reviewer on the task's Agents tab. A Claude Code profile refuses `replace`. One migration copies a Claude Code profile's `replace` onto the Worker or Reviewer role layer that used it, then sets every Claude Code profile to `append`. Codex, Grok and OMP keep the profile-level mode. ([#219](https://github.com/foolzzz/looper/pull/219))
- **An empty allowed-profiles list lets Planners choose any capable profile.** That list is empty by default. A Planner may pick any registered profile that can run the role, with no confirmation. Set a list to restrict the choice. Deleting a profile an open task's Planner or task role chose is refused. ([#220](https://github.com/foolzzz/looper/pull/220))
- **A new gate may number its agenda items `q1`, `q2`, and so on.** Any other id is refused with a message that names the id Looper assigns. Leaving `id` out still works. ([#222](https://github.com/foolzzz/looper/pull/222))

### Behavior changes

These apply on upgrade. Each line says what the operator does.

1. **Manager and Planner launches on Claude Code replace Claude Code's default system prompt.** They appended on v2.9.0. To keep appending, open Settings → Roles and set that role to Append. A task overrides its own planner, worker or reviewer on the task's Agents tab (`system_prompt_modes` of `PUT /api/tasks/:id/agents`; null clears the task's choice). The Manager has no task-level mode, and the Manager's task tools do not set one. Worker, Reviewer and Planner-defined role runs append unless you set otherwise. A consult on Claude Code appends even when its seat's role is replace. With haiku as the Planner, replace scored 31/40 against 50/60 for append on the Planner tier: run the Planner on opus or sonnet, or set the Planner role to append when it uses haiku. ([#219](https://github.com/foolzzz/looper/pull/219))
2. **The first start migrates Claude Code profiles once.** When `agent_setting_layers.system_prompt_mode` is added, a Worker or Reviewer whose effective profile (the role layer's, else the shared defaults', else the built-in `claude-code/opus`) was a Claude Code profile set to `replace` gets `replace` on that role layer. Then every Claude Code profile is set to `append`. A later start does not run this again. Check Settings → Roles after the first start if a Claude Code profile was set to replace. ([#219](https://github.com/foolzzz/looper/pull/219))
3. **`replace` on a Claude Code profile is refused.** Saving or updating one returns 400: `Claude Code's system prompt mode is set per role in Settings → Roles`. Import skips that profile and records the same reason. Set the mode on the role, or on the task. Codex, Grok and OMP profiles still save `append` or `replace`. ([#219](https://github.com/foolzzz/looper/pull/219))
4. **An empty allowed-profiles list lets Planners choose any capable profile, without confirmation.** On v2.9.0 an empty list meant the Planner chose nothing. Every project that never filled the list changes. To restrict, set the list on the project's Agent Profiles tab ("Profiles the Planner may choose") or `PUT /api/projects/:id/allowed-profiles` with `profile_ids`. A non-empty list still drops Planner choices it leaves out. Setting it back to `[]` lifts the restriction and keeps choices. Spend stays bounded by the run budget caps. Deleting a profile an open task's Planner or task role chose is refused; the message names the task. Clear the choice, or wait until the task ends. Choices on ended tasks go with the profile. ([#220](https://github.com/foolzzz/looper/pull/220))
5. **A Planner may send `id` on a new gate's agenda items only as `q1`, `q2`, ….** Any other id is refused. You do not turn this on. Replies that numbered items that way and were refused on v2.9.0 are accepted. ([#222](https://github.com/foolzzz/looper/pull/222))

Codex, Grok and OMP keep the profile-level system prompt mode. Per-role mode for those runtimes is planned. A `vX.Y.Z` tag still publishes the Python release.

### Fixes

- **OMP can omit optional MCP arguments on openai-responses.** OMP CLI 18.4.x omitted `strict` for endpoints it did not recognize, such as a local OpenAI-compatible proxy. The Responses API treats a missing `strict` as strict, so the model filled every optional MCP argument; an OMP Planner could not define a custom role without inventing a template. Looper now marks openai-responses models in OMP's launch config with `compat: {supportsStrictMode: true}`, so OMP sends its MCP tools with explicit `strict: false`. Looper's tool schemas, Claude Code, and the openai-chat / anthropic-messages providers are unchanged. ([#223](https://github.com/foolzzz/looper/pull/223))
- **New gate agenda items may carry the id Looper assigns.** A `[PLAN]` reply that set `"id": "q1"` on a new item was refused with `unknown keys: id`, and the repair turn did not fix it. The id is accepted when it is `qN` for that position. Any other id is refused with `<where>.id must be "qN" or left out: Looper numbers new items q1, q2, …`. OMP with deepseek-flash passed the five gate tasks 10/10 (`gate_parallel_branch` 0/2 → 2/2). ([#222](https://github.com/foolzzz/looper/pull/222))

### Validation

- [#224](https://github.com/foolzzz/looper/pull/224), eval-only: the `config_tools` dialog now starts its allowed-profiles step with a non-empty list, matching #220 (an empty list already allows any profile). The corrected dialog passed 1/1 on opus xhigh.

## [2.9.0] - 2026-10-18

### Highlights

- **The operator's HTTP API asks who is calling.** Every `/api/` route except the agents' own tools needs the operator token in `<runtime root>/operator-token` (mode 0600). The CLI sends it. A local browser signs in automatically only on a direct loopback connection that meets the top-level navigation conditions; LAN or proxy access needs a password. Another machine signs in with `looper auth set-password`. Anonymous calls get 401. Password sign-in is new; query token/code sign-in is not supported. ([#207](https://github.com/foolzzz/looper/pull/207))
- **A custom system prompt, with a preview.** An Agent Profile's `custom_prompt` prefixes Looper's composed prompt for Claude Code, Codex, Grok and OMP; the harness, role, context and contract follow. `system_prompt_mode` separately controls append/replace. Claude Code still sends a billing header and a fixed identity line before the main block. Empty adds no custom-prompt layer; clearing it removes only the prefix and retains other v2.9.0 changes. The preview shows Profile/role templates; task-specific contracts and other launch context are resolved later. ([#198](https://github.com/foolzzz/looper/pull/198))
- **Codex and OMP Planners are read-only.** Codex uses its read-only sandbox and approves only Looper's MCP tools. OMP gets a read-only tool list when its version reports that capability. ([#203](https://github.com/foolzzz/looper/pull/203))
- **Grok keeps the Manager and each task's Planner in separate resident processes and sessions.** `grok agent stdio` (ACP). Workers stay one-shot. Cost of a resident turn comes from `costUsdTicks` (1e10 ticks per USD). ([#205](https://github.com/foolzzz/looper/pull/205))
- **Lark (bot token), off by default.** A second Lark channel talks to the open platform with an app id and an app secret. The lark-cli channel is unchanged. Not yet tried against a real tenant. ([#209](https://github.com/foolzzz/looper/pull/209))
- **A running Codex or OMP Worker can be steered** when the installed CLI reports that capability. Older CLIs keep the previous one-shot run. ([#211](https://github.com/foolzzz/looper/pull/211))
- **Where a file was written.** A Worker that writes in another worktree or a commit gives the Reviewer and the Planner a typed location and read-only git hints. Structured locations and Reviewer file lists use single-line ASCII JSON; other name fields use `prompt_name`. A schedule can already name a profile per role; the Manager and the schedule dialog now suggest a cheaper Planner. ([#210](https://github.com/foolzzz/looper/pull/210))

### Behavior changes

These apply on upgrade. Each line says what the operator does.

1. **Anonymous `/api/` calls get 401**, including `/api/status` and unknown paths. Send `Authorization: Bearer` with the token, or open the dashboard through a direct loopback connection that meets the top-level navigation conditions for local auto-login. Agent routes under `/api/agent/v1/` still use agent credentials. `OPTIONS /api/*` no longer returns 204 unconditionally: missing the appropriate credential gives 401; an unimplemented method with a valid credential gives 404. ([#207](https://github.com/foolzzz/looper/pull/207))
2. **Password sign-in is new.** Query token/code sign-in is not supported. ([#207](https://github.com/foolzzz/looper/pull/207))
3. **`looper serve` refuses a runtime root that group or others can write**, and one the user does not own. It prints `chmod go-w <runtime root>` and does not change the mode itself. An invalid token file also prevents startup. An invalid password file makes password sign-in return 503; fix its permissions or run `looper auth set-password`. Deleting the password file does not recreate it on startup. ([#207](https://github.com/foolzzz/looper/pull/207))
4. **Other machines need a password.** `looper auth set-password [--user NAME]` asks twice and never takes the password on the command line. It stores a scrypt hash. `looper auth clear-password` removes it. Until one is set, only a local browser on a direct loopback connection that meets the top-level navigation conditions signs in; LAN or proxy access needs a password. Sessions last 7 days and end when the password is changed or cleared, or when the server restarts. ([#207](https://github.com/foolzzz/looper/pull/207))
5. **Behind an https reverse proxy, set `dashboard_url` to the https address** (`LOOPER_PUBLIC_URL` before start), or `POST /login` and `POST /logout` answer 403. For an installed service, set the variable and rerun `looper service install`, preserving its original label, port and runtime root; restart alone does not recapture `LOOPER_PUBLIC_URL`. Those two routes require an Origin whose scheme and host match. Sign-in is rate-limited with lockout. Login responses are `no-store`, and logs never contain the credentials. ([#207](https://github.com/foolzzz/looper/pull/207))
6. **Reload a dashboard tab that was open before the upgrade.** The page is now `no-store`. After a session ends, the page does not yet handle 401 by itself; reload it. There is no logout button; `POST /logout` is the endpoint. ([#207](https://github.com/foolzzz/looper/pull/207))
7. **An OMP Planner loses its shell when the probed OMP version reports a read-only tool list.** Re-detect an OMP runtime that was already registered (Settings → Agent Runtimes). An older or unreadable version keeps the previous directory comparison. Without `read_tools`, OMP does not run a consult and hands it to the Planner as `runtime_cannot`. Re-detect an existing OMP runtime to restore consult; older or unrecognized CLI versions do not support it. A Codex Planner retains its existing read-only sandbox and regains Looper MCP tool calls. ([#203](https://github.com/foolzzz/looper/pull/203))
8. **The Grok Manager and each task's Planner keep separate resident ACP processes and sessions.** The first turn starts it; later turns reuse it. If `grok agent stdio` cannot serve, that session falls back to one process per turn. Workers and Reviewers stay one-shot. A resident turn's cost is `costUsdTicks` divided by 1e10. A missing or zero cost stays unknown. ([#205](https://github.com/foolzzz/looper/pull/205))
9. **Re-detect Codex and OMP to steer a running Worker.** Steering starts when the stored probe reports the capability (Codex `app-server`, OMP `rpc`). An older CLI keeps the previous behavior. A steer that times out at 4 seconds may still arrive; the Planner keeps it as delivery not confirmed. ([#211](https://github.com/foolzzz/looper/pull/211))
10. **A file found in another worktree or commit is named on the Reviewer's first turn and in the Planner's step report**, with read-only git hints. Structured locations and Reviewer file lists use single-line ASCII JSON, which can quote ordinary names too. Other name fields use `prompt_name`: a plain printable name stays as written; anything else is one line of ASCII-escaped JSON. A schedule's Planner does not change unless you set a profile. The dialog and the Manager tool only suggest a cheaper one. ([#210](https://github.com/foolzzz/looper/pull/210))
11. **The dashboard renders over plain http from another host.** Reload that tab. `crypto.randomUUID` is only available in a secure context, so ids fall back to `crypto.getRandomValues`. https and localhost are unchanged. ([#213](https://github.com/foolzzz/looper/pull/213))

`custom_prompt` stays empty until a profile sets it. The Lark (bot token) channel stays off until Settings enables it. A `vX.Y.Z` tag still publishes the Python release.

### Fixes

- **Grok Workers run again.** v2.8.0 passed `session_dir` into `run_command()`, which the Grok adapter did not accept, so every Grok Worker run failed. A test now checks that each runtime adapter accepts every parameter of the abstract commands. ([#208](https://github.com/foolzzz/looper/pull/208))
- **Planner step decisions see the agent room again.** Since v2.8.0 every room summary failed with "cannot read the room for step ...", because the decision still read a single `review_role` after steps gained `review_roles`. ([#214](https://github.com/foolzzz/looper/pull/214))
- **Tags `vX.Y.Z-go` do not start the Python release workflow.** A `vX.Y.Z` tag still does. ([#202](https://github.com/foolzzz/looper/pull/202))

## [2.8.0] - 2026-10-18

### Highlights

- **User gates on Lark and Telegram.** A gate in the plan settles what only the user can decide, while other steps run. Questions reach the chat the task came from, a reply in that thread goes to the gate, and the Manager can relay an answer. On unless a project turns them off. A task a schedule starts never opens a gate. ([#168](https://github.com/foolzzz/looper/pull/168), [#179](https://github.com/foolzzz/looper/pull/179))
- **Agent room.** The Planner and each step's seats message each other, see who is online, and post an interface without a shared file. Workers cannot lobby Reviewers. A question to the seat of an ended step is answered by a read-only consult of that seat's last session; what it does not answer goes to the Planner. ([#187](https://github.com/foolzzz/looper/pull/187), [#188](https://github.com/foolzzz/looper/pull/188))
- **Planner-defined roles and templates.** Project templates the Planner copies, the user's edit of a role on the task page, several review roles in order, catalog items a role loads, and a project's roles summed across its tasks. A run's role is named wherever runs are shown. ([#170](https://github.com/foolzzz/looper/pull/170), [#181](https://github.com/foolzzz/looper/pull/181), [#182](https://github.com/foolzzz/looper/pull/182))
- **Grok.** xAI's `grok` CLI for the Manager, Planner, Worker and Reviewer, with a built-in login provider and a home that does not read the operator's own Grok, Claude Code or Cursor configuration. ([#185](https://github.com/foolzzz/looper/pull/185))
- **System prompt append or replace.** Per Agent Profile. `append` is unchanged. `replace` is opt-in and drops that runtime's default guidance. A runtime that cannot replace is refused at save. ([#193](https://github.com/foolzzz/looper/pull/193))
- **Task workspaces and operator notes.** A task runs in a git worktree of the directory it names, on a branch Looper never merges. New projects default to that. Operator notes are on for every project and reach every runtime. ([#190](https://github.com/foolzzz/looper/pull/190))
- **Schedules from the Manager.** Create, change and run, with schedules in the configuration file, always imported disabled. Enable and run-now wait for the next message. ([#178](https://github.com/foolzzz/looper/pull/178))
- **Task cost by model.** Tokens and cost per model on the task, the Manager's turns apart from the task's own cost and its spend cap. ([#189](https://github.com/foolzzz/looper/pull/189))
- **A read-only Planner, and a faster stop.** The Planner's writes are refused by its tools. `looper serve` stops in seconds and always exits. Every run record reaches a terminal status. A step records when it first started. The Pipeline card opens on hover and the graph can go full screen. ([#172](https://github.com/foolzzz/looper/pull/172), [#174](https://github.com/foolzzz/looper/pull/174), [#177](https://github.com/foolzzz/looper/pull/177), [#183](https://github.com/foolzzz/looper/pull/183), [#184](https://github.com/foolzzz/looper/pull/184), [#186](https://github.com/foolzzz/looper/pull/186))

### Behavior changes

These are the defaults that move in this release. Each one applies without a new setting unless the line says how to turn it off.

1. **User gates are on by default.** A project that never set `user_gates` now lets its Planners open gates. The attended Planner's contract grows by the gates section. Set the project to `user_gates: "off"` to keep the previous contract. A task a schedule starts still never opens a gate. ([#168](https://github.com/foolzzz/looper/pull/168), [#179](https://github.com/foolzzz/looper/pull/179))
2. **The agent room is on by default.** A project that never set `agent_room` gives every task a room and the room tools. A question to the seat of an ended step is answered by a read-only consult of that seat's last session; what it does not answer goes to the Planner. Set `agent_room` to `off` for the previous prompts and tool lists. ([#187](https://github.com/foolzzz/looper/pull/187), [#188](https://github.com/foolzzz/looper/pull/188))
3. **New projects default to worktree task workspaces.** A project created through the API, the task form or the Manager gets `task_workspaces: "worktree"`. An existing project and an imported project stay unset, which means tasks run in place. A task that names a directory other than its project's still gets a worktree. ([#190](https://github.com/foolzzz/looper/pull/190))
4. **Operator notes are on by default for every project, including ones that already exist.** `operator_notes` unset means on. The notes reach every runtime, including Codex, OMP and Grok. Set a project to `off` to stop injecting them. ([#190](https://github.com/foolzzz/looper/pull/190))
5. **Enabling a schedule and running it now need the next message.** Through the Manager, both wait for the user to confirm in the next message. The turn that created a schedule can neither enable it nor run it. If the user does not confirm, the schedule stays disabled and nothing is enabled and nothing runs. The dashboard and the HTTP API still perform the call they are given. ([#178](https://github.com/foolzzz/looper/pull/178))
6. **The Planner is read-only, enforced by tools.** Claude Code disallows the write tools. A Grok Planner has no shell. Where a runtime cannot refuse the call, Looper records a git change after the turn and does not revert it. ([#183](https://github.com/foolzzz/looper/pull/183))
7. **Concurrency counts one task, not the project.** Nothing limits how many tasks run at once. The role layer's Worker and Reviewer limits, and the built-in 16 and 8, apply to one task. Project-level limits are removed. See Breaking Changes. ([#173](https://github.com/foolzzz/looper/pull/173))

### Added

- Agent Profiles can explicitly replace the runtime's default system prompt
  (`system_prompt_mode: replace`) in Claude Code, Codex, Grok and OMP. The
  default `append` preserves existing commands and generated files. Unsupported
  runtimes refuse replacement on save and import; the profile editor explains
  why, and run history records and displays the selected mode.

## [2.7.0] - 2026-10-16

Covers `v2.6.0` to `v2.7.0`: pull requests #72 to #166 in
[foolzzz/looper](https://github.com/foolzzz/looper/pulls).

### Added

- **Agent Profiles can run Codex with its own ChatGPT login.** A built-in
  provider `codex-login` (OAuth, Codex runtimes only) uses the operator's
  `codex login` on the server's machine. Each run's isolated `CODEX_HOME`
  gets an `auth.json` that is a symbolic link to the operator's login file
  (`auth.json` in the server's `CODEX_HOME`, else `~/.codex`), never a copy,
  so a refresh Codex saves reaches that file; its config sets
  `cli_auth_credentials_store = "file"`, Codex's built-in OpenAI provider and
  no ChatGPT apps, `CODEX_API_KEY` and `CODEX_ACCESS_TOKEN` are removed from
  its environment, and the agent's shell commands get a `CODEX_HOME` without
  the login, so `codex logout` run by an agent cannot revoke it. After every
  run and when `looper serve` starts, Looper checks that each home's link is
  still a link: if a run left a copy of the login (a fork), the copy is
  deleted and the login is unavailable to runs, with a warning in the task's
  activity, on the provider and in the `codex_login` check, until the
  operator has checked `codex login status` and chosen "Use the login again"
  (`DELETE /api/providers/<id>/login-problem`). The Agent Profile form shows
  the login's state (`codex login status`) and suggests the models a ChatGPT
  login offers; runs are priced at the built-in prices as a subscription
  equivalent. `looper doctor` and `/api/status` report the login when an
  Agent Profile uses it. The eval's `--register-agent` can name it
  (`"provider": {"provider_id": "prov-codex-login"}`).
- **`/new` starts a new Manager session.** A chat message that is exactly
  `/new` (trimmed, any case), from the web chat, Lark or Telegram, is
  answered by Looper instead of Claude: after any turn under way, the Manager
  stops its resident Claude and drops its saved session, so the next message,
  from any channel, starts a new session without `--resume` and without the
  recent-conversation resume brief, also after a restart
  (`agent_sessions.clean_start`). The per-turn projects and goals still come,
  and running tasks and their Planners are untouched. The reset is recorded
  as a Manager run (`metadata.session_reset`: channel, sender, chat, the
  session it ended) and confirmed in the same chat. Telegram registers `/new`
  (without arguments) as a command, and the web chat has a "New session"
  button. Any other text, `/new foo` or `/news` included, is handled as
  before: a message for Claude (in Telegram, an unknown command).
- **The Manager acts on Looper through typed platform tools.** Every Manager
  launch (Claude Code, Codex or OMP) gets Looper's own MCP server `looper`,
  over any catalog server of that name: `looper mcp-server`, a stdio forwarder
  to `GET /api/agent/v1/tools` and `POST /api/agent/v1/ops/<tool>`, which take
  only the random token `looper serve` makes at each start (401 otherwise).
  The 15 tools are `looper_overview`, `looper_tasks`, `looper_task_create`,
  `looper_task_control` (`start`, `stop`, `restart`, `start_over`, `cancel`),
  `looper_task_instruct`, `looper_task_update`, `looper_concurrency`,
  `looper_projects`, `looper_agent_profiles`, `looper_providers`,
  `looper_settings`, `looper_catalog`, `looper_costs`, `looper_schedules` and
  `looper_confirm`. Each runs the code the dashboard's API runs, so a refusal
  carries the dashboard's message, and answers `ok`, `needs_confirmation` or
  `error` (`not_found`, `invalid`, `needs_user_turn`, `forbidden`, `conflict`,
  `expired`, `unavailable`). Reads run in any turn, changes only in a turn
  that answers a user's message. A `high` call (a new project, cancelling or
  starting a task over, deleting a project, an Agent Profile or a schedule,
  changing the shared defaults, any concurrency limit of a project or role, a
  higher or removed spend cap) is shown to the user in a block Looper writes
  and runs only through `looper_confirm` in the turn answering that chat's
  next message, within 10 minutes; `/new` and a restart drop it. No tool takes
  an argument named like a key, token, secret, password or credential
  (`forbidden`), and a provider is registered without its key. Every call is a
  row of the new `manager_actions` table, secret-looking values masked; `GET
  /api/tasks/:id` returns a task's as `manager_actions`, and the task page
  lists them under "By the Manager". Before a turn that answers a user, the
  Manager checks that its MCP server starts and lists the tools (a success is
  trusted for 5 minutes); when it does not, or Looper refuses its token during
  the turn, the user gets 「平台工具不可用，没有执行任何操作：…」 instead of Claude's reply, and
  the server logs an error.
- **A task can change while it runs, and its Planner hears of every change.**
  A message sent to a task's Planner on the Chat page is stored when it is
  sent, as a `supplement` journal entry with `via` and `delivered_at`. `PUT
  /api/tasks/:id/requirement` (`{"requirement": "..."}`) edits the requirement
  of a task that has not ended (400 for an empty, unchanged or over-long text,
  404 for an unknown task, 409 once it has ended), and every version is kept
  in `task_requirement_versions`, version 1 being the text the task was
  created with. A change is stored as undelivered first; the Planner gets all
  waiting changes in one `[CHAT]` turn that starts "The task changed.", with
  the new supplements and a diff of the requirement, and they are marked
  delivered only after that turn's reply is applied, so a failed turn or a
  restart does not lose them; a queued task gets them at `[PLAN]`. The
  `[CHAT]` reply gains `replan`, which replaces the steps not started, and its
  optional `stop` list stops named running steps and drops them. Every later
  Worker and Reviewer lists the supplements after the requirement in its task
  section. The task page has Edit and "History (N versions)" for the
  requirement and lists the supplements, each marked "not yet seen by the
  Planner" until it is delivered. The journal kind `user_instruction` becomes
  `supplement`: existing rows are converted once, as delivered chat
  supplements (`schema_migrations` `task_journal_supplements`).
- **A task page says where the task stands and what it delivered.** Each
  `[DECISION]` and `[SUPERVISE]` reply may carry `progress` (`done`, `now`,
  `next`, `risks`, `estimate`, each up to 500 characters), and the contract
  asks for it every time; a note is a `progress` journal entry
  (`task_journal_kinds_progress`), and `GET /api/tasks/:id` returns the notes
  newest first as `progress`. The decision that completes a task must carry
  `final` (`delivered`, `how_to_use`, `verification`, `open_issues`), or it
  gets a repair turn, and `result_summary` becomes that summary with one
  heading per field. A failed task's `error` and a stopped task's
  `result_summary` are now a closing note written by code (why it ended, what
  is done, what is not); a task that fails before it has a plan keeps its
  one-line error. On the task page's Overview, a Progress section replaces the
  Result and Error boxes.
- **Parallel steps can work in git worktrees of their own (opt-in).** A
  project execution setting, `step_workspaces`, is `shared` (the default, also
  when null) or `worktree` (Project → Settings → Execution, "Steps that run at
  the same time"). With `worktree`, when the task directory is a git checkout
  on a branch with a commit, git is 2.40 or later and no merge, rebase,
  cherry-pick, revert or bisect is in progress, a step dispatched while other
  steps of its task are in flight runs in `<runtime
  root>/worktrees/<task_id>/<key>-<id>` on branch
  `looper/<task_id>/<key>-<id>`; a checkout that fails these conditions runs
  its steps one at a time, and outside git nothing changes. Before such a
  round, Looper commits the task directory's pending changes as a checkpoint,
  the user's own uncommitted work included. When a step is accepted, Looper
  commits what the Worker left uncommitted, computes the merge in memory and
  lands one merge commit per step with a fast-forward; a merge that cannot be
  made leaves the task directory untouched and fails the attempt with a
  `merge_error` (`conflict`, `local_changes`, `branch_changed`,
  `step_branch_changed` or `git_failed`) for the Planner to decide on.
  Looper's commits are by `Looper <looper@localhost>` with `Looper-Task` and
  `Looper-Step` trailers, unsigned and without hooks; Looper never pushes,
  switches branches or rewrites commits. The task's start is recorded
  (`task_plans.start_branch`, `start_commit`) and named in the activity, so
  `git reset <start>` undoes the task's commits and `git revert -m 1 <merge>`
  one step. A completed task's worktrees and branches are removed; a failed,
  stopped or cancelled task keeps its unmerged ones until it is started over
  or deleted, and a restart reuses them; the server removes leftovers at
  startup.
- **A task has its own Agent Profile and concurrency per role.** `PUT
  /api/tasks/:id/agents` takes `{"profiles": {"planner" | "worker" |
  "reviewer": id or name | null}, "concurrency": {"worker" | "reviewer": 1–64
  | null}}` (null drops the task's choice), both written in one transaction.
  Any task but a completed one (409) can change them, so a failed, stopped or
  cancelled task's restart runs with them. A task's own limit
  (`task_concurrency_limits`) caps its Workers and Reviewers within its
  project's limit; lowering it stops nothing that runs, raising it starts
  waiting runs at once. A new profile applies to a Worker or Reviewer from its
  next step, and to the Planner at its next turn, after a handoff. `GET
  /api/tasks/:id` adds `agents` (each role's effective `profile` and
  `concurrency` with their sources, `concurrency_max`, `editable`), and the
  task page's Overview has an Agents block with a profile picker and a limit
  per role, replacing the profile line in its header. The Manager's
  `looper_task_update` (`profiles`) and `looper_concurrency` at task scope go
  through the same check. Task choices are not exported.
- **A task's Planner can choose its Workers' Agent Profile and change
  concurrency.** Every Planner `looper serve` starts, on Claude Code, Codex
  and OMP, gets Looper's MCP server with a token that works for its own task
  only and stops working when that Planner stops or the task ends (the MCP
  configuration files that carry it are deleted as it is revoked, before the
  stop waits for the Planner to exit), and a code-owned tools section after
  its reply contract. Its four tools (two more for roles, below) are
  `looper_task_profiles` (read), `looper_task_profile_set`,
  `looper_task_concurrency` and `looper_project_concurrency`; the three that
  write work only in a turn Looper sent the Planner. `looper_task_profile_set`
  picks the Workers' or Reviewers' profile, for the rest of the task or one
  step, from the project's list of profiles the Planner may choose
  (`project_allowed_profiles`), which is empty by default and is filled on the
  project's Agent Profiles tab ("Profiles the Planner may choose") or with
  `GET`/`PUT /api/projects/:id/allowed-profiles` (`{"profile_ids": [...]}`).
  Precedence, highest first: the user's choice for the task, the Planner's
  choice for the step, its choice for the rest of the task, then the settings
  layers; a run reads it when it starts. Taking a profile off the list drops
  what the Planners chose of it, `start_over` drops a task's choices, and a
  listed profile cannot be deleted (`GET /api/registry` names its projects in
  `used_by.allowed_in`). The concurrency tools change the task's own Worker
  and Reviewer limits and the project's `planner`, `worker` and `reviewer`
  limits, at once and without asking. Each change is a `profile_choice` or
  `concurrency_change` journal entry (`task_journal_kinds_planner_tools`) and
  an activity line on the task page, and a concurrency change of a task from
  Telegram or Lark is also told in that chat.
- **A task's Planner can define the roles its steps run as (opt-in per
  project).** A project execution setting, `planner_roles`, is `off` (the
  default, also when null) or `on` (Project → Settings → Execution, "Planner
  roles"), with `role_text_max_chars` (500 to 20,000, null for 8,000) for how
  long a role's prompt and its harness may each be. With it on, the Planner
  gets two more tools, `looper_task_roles` (read) and `looper_task_role_set`
  (`{id, kind, role_prompt, harness?, profile_id?, reason?}`), where `kind` is
  `work` (a step's Worker runs as it) or `review` (it reviews a step after the
  built-in Reviewer); each change adds a version in the new `task_roles` table
  with a `role_defined` journal entry (`task_journal_kinds_task_roles`). A
  role's profile must be on the project's allowed list, and is refused when
  the user chose that kind's profile for the task. Steps take `role`,
  `review_role` (it needs `"review": true`) and `review_role_required` (true
  when left out). A run as a role gets its working style (its harness, else
  the built-in harness's How you work and Communication), its role prompt, the
  project, the task section, then the boundaries and the contract, so nothing
  the Planner wrote follows the boundaries: a code-owned lead line, then the
  shared defaults' new `boundaries` field (Settings → Roles → Shared defaults,
  "Boundaries for Planner-defined roles"; the Manager's `looper_settings`; the
  configuration export; refused on any other layer), else the built-in ones.
  Its profile comes after the user's choice for the task and before the
  Planner's per-step and rest-of-task choices. An attempt keeps the role
  version it started with: a restart reruns it with that version, a retry
  reads the current one. The built-in Reviewer stays the gate: a review role
  runs only after it passes and blocks the step until it passes too, unless
  the step makes it advisory (`"review_role_required": false`), when the
  Planner may accept over it, the `step_accepted` entry says so and the task
  page labels it advisory. Continuing a task keeps its roles; starting over
  deletes them. `GET /api/tasks/:id` adds `roles` (versions, steps and stats:
  runs, cost, accepted and failed steps, retries, contract violations, review
  pass rate) and `builtin_role_stats`; the task page gets a Roles section and
  role labels in Steps and the Pipeline; every Worker and Reviewer run records
  a typed `metadata.outcome` (`completed`, `reported_failed`,
  `files_mismatch`, `passed`, `not_passed`, `contract`, `run_failed`). With
  the switch off, the Planner's tools, its tools guide, its reply contract and
  every Worker's and Reviewer's prompt are as before, and a step naming a role
  is refused with that reason. The prompt eval adds `roles_tester_docs`,
  `roles_security_review`, `roles_advisory_review` and `roles_not_needed`.
- **Projects can run a full task on a time rule.** A schedule belongs to a
  project and has a `name` (at most 80 characters, unique in the project
  ignoring case), a 5-field `cron` rule (minute, hour, day of the month,
  month, day of the week; `*`, numbers, ranges, steps and lists; 0 and 7 are
  Sunday; when both day fields are restricted a day matches either), an IANA
  `timezone` (default: the server's; a time a DST change skips fires at the
  first valid time after it, a repeated one once), the `requirement` of each
  run's task (at most 27,000 characters), a `work_dir` (empty: the project's
  default), `overlap` (`skip`, the default; `queue`, one run waiting for the
  running task; or `parallel`, runs beside each other up to
  `max_parallel_runs`, 1–10, default 3), `catch_up` (`once`, the default:
  fires missed while the server was down or the computer slept run once, told
  how many; or `skip`), an optional `run_timeout_seconds` (up to 30 days; a
  run past it is `timed_out`, a failure, and its task is stopped),
  `run_budget_usd` (the task's own spend cap; without it the project's
  per-task cap applies) and `profile_overrides` for the Planner, Workers and
  Reviewers, by id or name. Two fires must be at least 5 minutes apart over
  the next 24 hours when the rule is saved, or 1 minute for a schedule with a
  gate command (removing the gate of a more frequent schedule is refused). A
  schedule is created disabled; enabling it, or changing the rule or zone of
  an enabled one, sets `next_fire_at` from now, so nothing missed before runs.
  The scheduler in `looper serve` looks every 15 s and once at start, claims
  each due schedule's row (`FOR NO KEY UPDATE SKIP LOCKED`, so two servers on
  one database fire it once), creates the task, titled `<name> · MM-DD HH:MM`
  in the schedule's zone, and starts it at once under the project's
  concurrency limit: enabling the schedule is the approval. The task's
  requirement ends with a code-written `## 定时运行上下文` section: the rule, this
  fire time, how it fired, the fires it stands for, the latest 3 runs, and
  that nobody is there to answer. "Run now" fires once with `trigger`
  `manual`, also while the schedule is disabled, through the same overlap
  check.
- **A schedule can check for new work before each run, hand on unfinished
  input and cap its daily spend.** A `gate_command` (at most 2,000 characters)
  runs before each run with `/bin/sh -c` in the run's work directory, as the
  server's user, with the server's environment plus `LOOPER_SCHEDULE_ID`,
  `LOOPER_SCHEDULE_RUN_ID`, `LOOPER_SCHEDULE_SCHEDULED_FOR` and
  `LOOPER_SCHEDULE_RUN_TIMEOUT_SECONDS` and no stdin, for at most
  `gate_timeout_seconds` (1–600, default 60), after which its process tree is
  ended. Meanwhile the run is `gating` and another firing is
  `skipped_overlap`, so gates never overlap, also under `parallel`. A non-zero
  exit or a timeout is `gate_failed` (a failure, with the tail of stderr);
  printing nothing is `skipped_gate` (no task, no cost); otherwise its stdout,
  kept up to 8,000 characters, is the task's input. The gate output of each
  run that failed, timed out, was stopped or cancelled, or whose gate failed
  goes to the next run once, labelled 「上一轮未完成」, and the composed requirement
  always fits the task limit. With `daily_budget_usd`, a firing once the
  schedule's runs fired since the server's local midnight cost that much is
  `skipped_budget`. A skip that repeats the latest run (same reason, same day)
  is counted on it (`schedule_runs.firings`, shown as `×N`), so a gate firing
  every minute adds a row only when the outcome changes.
- **Schedules report to Telegram or Lark, with two alerts.** `notify` is
  `failures` (the default: a message for each `failed`, `timed_out` or
  `gate_failed` run, and the alerts), `alerts` (only the alerts and their
  recoveries), `always` (every run that ran something, and the alerts) or
  `never` (nothing is sent; the dashboard still shows the alerts); a skip
  never sends one. `notify_target` (`{"channel": "telegram" | "lark", "chat":
  "<id>"}`) must be a person a channel's sender allowlist already lets in;
  null, the default, keeps messages on the dashboard. The failures alert goes
  out when `consecutive_failures` reaches 3; the no-success alert when no run
  was ok for 3 periods of the rule, at least 15 minutes and at most 24 hours,
  counted from the first fire after the latest of the last ok run,
  `enabled_at` and `rule_changed_at`, and not while the schedule is disabled
  or one of its runs is in progress. An ok run is a completed run or a gate
  that found nothing new: it ends the failure streak and recovers both alerts.
  Each alert goes out once per streak, with one recovery, and every message is
  recorded in `schedule_notifications` as `sent`, `failed` (with the reason)
  or `dashboard`.
- **The dashboard manages schedules.** A project's **Schedules** tab
  (`#projects/<id>/schedules`) shows one row per schedule (the rule in words,
  the next run in the schedule's zone, the last run, "Failing" or "No success
  lately", an enable switch and Run now); an open row edits every field,
  previews the next 5 fire times as the rule is typed, and deletes after an
  inline confirmation. A **Schedules** page below Runs (`#schedules`) lists
  every project's schedules, filtered by project and status in the address
  (`#schedules?project=<id>&enabled=true|false`), each with its switch, Run
  now and Delete. A schedule's page (`#schedules/<id>`) shows its settings,
  alerts, today's spend against the daily budget and its run history, 20 runs
  at a time, with the routine skips (nothing new, busy) hidden by default and
  a repeated skip shown as `×N, until <time>`. The Dashboard gets a Schedules
  section (next fires, failing schedules, today's skips) once a schedule
  exists, and the Tasks list a **Scheduled** badge and a
  `#tasks?schedule=<id>` filter.
- **Schedules have an HTTP API, and deleting one is safe mid-run.**
  `GET`/`POST /api/projects/:id/schedules` (create answers 201 with `schedule`
  and `warnings`, such as a parallel schedule allowing more runs than the
  project's Planner limit), `GET /api/schedules` (every project's),
  `GET`/`PUT`/`DELETE /api/schedules/:id`, `POST /api/schedules/:id/run`, `GET
  /api/schedules/:id/runs` (`limit` up to 200, `before`, `skips=hide`;
  `next_before`, `routine_skips`), `GET /api/schedules/:id/notifications` and
  `POST /api/schedules/preview` (`cron`, `timezone`, `count`, `gated`). A bad
  field is a 400 with the reason, and `enabled` on create is refused. `GET
  /api/tasks` takes `schedule_id`; tasks carry `schedule_id`, `schedule_name`
  and `own_budget_usd`, projects `schedule_count`, and `GET /api/overview`
  `schedules`. Deleting a schedule removes its runs and messages, also while a
  run is in progress: its task goes on and ends as any task does, a queued run
  never starts, a gate that ends afterwards starts no task, and its tasks
  stay. A project with schedules is not deleted (409), nor is an Agent Profile
  a schedule chose. The schema adds `schedules`, `schedule_profile_overrides`,
  `schedule_runs`, `schedule_notifications`, `tasks.schedule_id` and
  `tasks.budget_usd` (`schema_migrations` `schedule_runs_status_s2`,
  `schedules_notify_alerts`, `schedules_overlap_parallel`). Schedules are
  created and edited on the dashboard or through the API; the Manager's
  `looper_schedules` lists, reads, enables, disables and deletes them, and the
  configuration export leaves them out.
- **Telegram and Lark conversations are stored and shown on the Chat page.**
  Turns from Telegram direct messages and from Lark (direct messages and group
  @-mentions) go into `chat_messages` under the session `<channel>:<chat_id>`,
  with a new `channel` column (`web` for older rows): the user's message, the
  Manager's reply and replies Claude sends on its own. A Telegram group or
  channel stores nothing. A new Manager session's `[RESUME]` brief includes
  these chats. With the Manager selected, the Chat page lists its
  conversations by channel (Dashboard chat, Lark, Telegram), most recently
  active first; a Lark or Telegram one opens read-only at its newest messages.
  `GET /api/chat/sessions` serves the list (the 50 most recently active,
  Planner threads left out, 500 when it cannot be read).
- **A task asked for in Telegram or Lark reports its end in that chat.** When
  it completes or fails, the chat gets one notice, after the task's progress:
  「✅ 任务完成 · <name>」 or 「❌ 任务失败 · <name>」, the first section of the summary or
  closing note (line breaks kept, at most 300 characters) and an absolute link
  to the task. Lark sends it as Markdown to the requester in a direct message,
  or to the group @-mentioning them; Telegram sends it to the chat as
  MarkdownV2, falling back to plain text. The task records whom to tell
  (`tasks.chat_id`, `chat_kind`, `chat_mention`). A task from the web chat, or
  one that recorded no chat, gets the Manager's final summary as before.
- **Lark answers @-mentions of the bot in group chats.** A group message is
  handled only when its `mentions` hold the bot's own open_id, read from the
  bot's info at start; every other group message is ignored: no reaction, no
  storage, no Manager turn. The sender allowlist still applies per person, and
  a refused sender's record carries the group. The status message and the
  answer reply to the triggering message (`lark-cli im +messages-reply`),
  progress goes to the group, the Manager reads `Channel: a Lark group chat,
  from <name>`, and a task started there tells the group when it ends,
  @-mentioning the requester (existing tasks are backfilled). In a direct
  message only the bot's own mention is stripped now, not the first `@word`.
- **Chat messages link to the dashboard with absolute URLs.**
  `LOOPER_PUBLIC_URL` is the dashboard's address as people open it, such as
  `https://looper.example.com` (a path is kept, a trailing slash dropped);
  unset, links use the server's `http://<host>:<port>`, with `127.0.0.1` for
  one bound to every address. Task end notices and schedule messages use it.
  `looper serve` refuses to start when the value is not an http or https URL
  with a host, or has a user, a query, a fragment or a bad port.
- **Tasks have a title.** `looper_task_create` requires a `title`, a few words
  in the user's language, stored in `tasks.title` (one line, at most 60
  characters). A task's `name` is its title, else its goal id, else its
  requirement's first line, else its id: `GET /api/tasks`, `GET
  /api/tasks/:id`, the overview and the Chat page's targets return it, and the
  dashboard's task lists, the task heading and the end notice show it.
  `tasks.original_user_text` keeps the message the task came from.
- **Claude Code agent teams, on by default for Claude Code profiles.** An
  Agent Profile has `agent_teams`, allowed only on a Claude Code runtime (400
  otherwise); left out, it is on for a Claude Code profile and off for any
  other. The upgrade turns it on once for every Claude Code profile, the
  read-only built-in `claude-code/opus` included (`schema_migrations`
  `agent_profiles_agent_teams_on`); a profile turned off later stays off. With
  it on, the Manager's, Workers' and Reviewers' Claude Code starts with
  `CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1` and `--teammate-mode in-process`,
  so it can spawn teammates in its own process, whose tokens count in the
  run's cost once a result reports them. A Planner never gets them: its
  decisions come from its own turn. Every other run starts with that variable
  removed, also when `looper serve` inherited it; entering it in a settings
  layer's or a provider's `env` is refused (400), a layer stored before still
  loads, and an import drops it from a layer with a note. Settings → Agent
  Profiles has an "Agent teams" checkbox (Claude Code only, checked on a new
  profile); `looper config export` carries the field, and a file without it
  imports with the runtime's default. A Worker's outcome comes from its last
  result, which with teammates may come after the first. To run without teams,
  untick it on a profile (`PUT /api/agent-profiles/<id>` with `"agent_teams":
  false`) or, instead of the built-in profile, select one that has them off.
- **More prompt-eval tasks, and the Manager's dialogs.** The prompt regression
  eval adds the tasks `many_steps`, `parallel_parts`, `interface_first`,
  `supplement_replan`, `requirement_edit`, `supplement_no_change` and
  `profile_choice` and a "parallel Workers" column, with refreshed haiku
  baselines. `python -m evals.prompt_regression dialogs` (fake and real modes)
  runs ten Manager conversations through a disposable `looper serve` and
  checks what Looper did after each reply.

### Changed

- **Settings is a group of pages, and Agents is now Runs.** The dashboard's
  long Settings page is split into pages listed in a folding Settings group at
  the bottom of the sidebar, each at `#settings/<page>`: **LLM Providers**,
  **Agent Runtimes**, **Agent Profiles**, **Roles**, **Skills & MCP**,
  **Channels** and **Import / Export**. An **Agent Profile** is what the
  dashboard now calls a registered agent (a row of `agent_profiles`, served at
  `/api/agent-profiles`): its list shows each profile's runtime, provider,
  model and effort, the roles it can run and where it is used, and a profile
  in use cannot be deleted. Its form picks a runtime, then a provider grouped
  as the runtime's own login (Claude Code's and Codex's with their login
  state) or an API-key provider that speaks its protocols, then a model from
  the provider's catalog. **Roles** holds the shared defaults every role
  inherits and, per role, its overrides of them and its prompt, max turns and
  timeout, which were on the Agents page. Everywhere an Agent Profile is
  chosen (Roles, a project's Agent Profiles tab, a new task's roles) the same
  dropdown ends with "+ New Agent Profile", which opens the form in place. The
  top-level Agents page becomes **Runs** (`#runs/<role>`), with each role's
  runs only and a link to its settings. `#settings` and `#settings/defaults`
  open Roles, `#agents/...` opens Runs, and the import's links to a provider,
  MCP server or channel open its page.
- **Runtimes are built in.** Settings → Agent Runtimes is read-only: one card
  per runtime type (Claude Code, Codex and OMP, and the planned Claude Code
  SDK, OpenAI Agents SDK and norma) with whether it is found on the server's
  PATH, its path, version, capabilities and the roles it can run, and
  Re-detect, which now also finds a type that was not on PATH when the server
  started. The registry adds each runtime's `path` and `roles` and each
  Agent Profile's `roles` and `used_by`, and refusing to delete a profile in
  use names where it is selected.
- **Storage, API and code use the dashboard's names.** "Agent" now names only
  a running agent (the Manager, a Planner, a step's Worker or Reviewer). The
  schema renames, once and in place (`schema_migrations`
  `profiles_roles_renamed`), `agent_configs` to `role_configs` (keyed by
  `role`; its old `role` column only repeated the key and is dropped),
  `agents` to `agent_profiles`, `task_agent_overrides` to
  `task_profile_overrides`, and the `agent_id` of a settings layer and of a
  task's choice, and a saved session's `session_agent_id`, to `profile_id`;
  foreign keys follow and constraints take a new database's names. A v2.6.0
  database keeps every row, and the renames alone change no role's launch; as
  for any schema change, `looper serve` backs the database up first. The API
  follows with **no old routes or field names kept** (the dashboard is the
  only client, so anything that calls the API directly must change):
  `/api/agent-configs` is `/api/roles` (`/api/roles/:role`,
  `/api/roles/:role/reset-prompt`); `POST /api/agents` and `PUT`/`DELETE
  /api/agents/:id` are `/api/agent-profiles`, answering with `profile` (its
  `profile_id`); the registry lists `profiles` and counts `profile_count`; a
  settings layer's `agent` is `profile_id`, its effective `agent` is
  `profile`, `limits.builtin_agent` is `builtin_profile` and an effort's
  source is `profile`; a task's `agent_overrides` is `profile_overrides`.
  `/api/agents/:id/usage` and `/api/agent-settings` keep their names: they are
  about running agents and their settings. A run's record names its profile in
  `metadata.profile` and `settings_sources.profile`; runs recorded before keep
  `metadata.agent`, which the dashboard still reads. `looper config export`
  writes `looper-config/v2` (`profiles`, and a layer's `profile`);
  `looper-config/v1` and `loopx-config/v1` files still import. In code,
  `AgentSpec` is `AgentProfile`, and `looper.agents.agent_registry`,
  `looper.db.agent_registry` and `looper.db.agent_configs` are
  `profile_registry` and `role_configs`.
- **The dashboard calls a profile an Agent Profile everywhere.** A run's
  prompt layers (the profile row, its source, a profile's default), a task's
  header, the config import preview, a project's Overview cards and a
  provider's model note said "Agent(s)" or "agent" for a profile; they now
  say "Agent Profile(s)".
- **Tasks the Manager creates are ready, not started.** A new task has status
  `init` ("Ready — not started" on the Tasks and task pages) and no Planner.
  Looper adds a configuration block to the reply (title, project and
  directory; each task role's Agent Profile, effort and where they come from,
  agent teams; the review policy, spend cap per task, lessons setting and how
  many tasks the project runs at once) and asks whether to start it. It starts
  when the user tells the Manager, with Start on the Tasks or task page, or
  with the new `POST /api/tasks/<id>/start` (400 unless ready, 404 for an
  unknown task), then waits under the project's limit like any start; a server
  restart neither resumes nor stops it. A task in a project that does not
  exist is created only after the user confirms the new project in the next
  message of that chat.
- **The Manager answers the message it was just sent, and is told where it
  came from.** Code puts a `Channel:` line before each message: `the Looper
  dashboard chat`, `a Lark direct message`, `a Lark group chat, from <name>`,
  `a Telegram direct message` or `a Telegram group chat`. The recommended
  prompt has it answer only that message, without continuing an earlier topic,
  running checks or volunteering a status report unless asked. A Manager role
  prompt still at a previous recommended text moves to the new one at startup;
  an edited one is kept.
- **Restarting a task goes on from its plan; starting over is explicit.**
  Start on the Tasks page and the task page, `POST /api/tasks/start` with
  `{"task_id": ...}` and the Manager's `restart` now continue a stopped,
  failed or cancelled task from its saved plan (`TASK_RESTART` `mode`
  `continue`, the default). Accepted steps stay done with their merged work
  and never run again; every step that did not finish goes back to not
  started, keeping its retries, feedback and worktree (retry budgets are not
  reset); skipped steps stay as history. The Planner gets one `[RESTART]`
  turn, in its saved session when it can resume, and answers in the `[CHAT]`
  shape: `none`, `add_steps` or `replan`. A task stopped before it had a plan
  is planned anew. In v2.6.0 every restart deleted the steps, the plan, the
  Planner's session and the worktrees and planned the task anew; that is now
  an explicit start over: **Start over**, with an inline "Delete its steps?"
  confirmation on the Tasks list and in the task page's header, `POST
  /api/tasks/start` with `"start_over": true`, or the Manager's `start_over`,
  which asks the user first.
- **The task page's Pipeline tab draws the plan's dependency graph.** Each
  step is a node with its key and status, under the steps in its `depends_on`,
  in rows by depth. Dropped (`skipped`) steps stay as dashed, muted history,
  with the decision that dropped them in their tooltip. Every step status has
  its own label, and the Manager node is gone.
- **The Planner plans independent parts in parallel and builds on what is
  done.** Its recommended role prompt makes a step depend only on the steps
  whose results it needs, has parts that must fit together pin their interface
  in a file first and then be built in parallel, and keeps accepted steps on a
  replan, replacing only work that is not done. The plan contract's
  `depends_on` says the same, and the Worker contract tells a Worker that
  commits to stage only its own paths (`git add <paths>`, never `git add -A`
  or `git add .`). A `planner` row on an earlier recommended prompt moves to
  the new one at startup; an edited prompt is kept.
- **The Planner's fixed limits are gone or set per project.** A plan or replan
  may have any number of steps (the limit was 8). A task's Planner sends every
  ready step to the worker pool at once, and the project's Worker limit (16 by
  default) and the task's own limit decide how many run together; before, at
  most 4 ran per task. Retries per step are a project execution setting,
  `max_step_retries` (0 to 20, null for the previous 2; Project → Settings →
  Execution, "Retries per step"), and the reply contract and each decision
  turn say how many are left. A task requirement may have 32,000 characters
  (8,000 before) and reaches the agents whole; a longer one is refused instead
  of clipped, with a 400 at `POST /api/tasks/create`, `PUT
  /api/tasks/:id/config` and `PUT /api/tasks/:id/requirement` and `invalid`
  from the Manager's tools.
- **Concurrency limits are per project, and the machine-wide caps are gone.**
  A layered setting `max_concurrency` (1 to 64) on the role and
  role-in-project layers of the Planner, Workers and Reviewers says how many
  tasks (one Planner each), Workers and Reviewers run at once in one project;
  with no layer setting it, 8, 16 and 8. It is refused (400) on the system and
  project layers and for the Manager. A project at its task limit queues its
  tasks in arrival order without delaying other projects' (new, restarted and
  resumed tasks alike); a Worker or Reviewer past its project's limit waits as
  `pending` and can be stopped while it waits. The limit is read at every
  start: raising one starts what waits at once, lowering one stops nothing.
  The v2.6.0 caps of 3 tasks and 4 Worker and Reviewer runs for the whole
  machine are removed, so on default settings many more agents can run at
  once. The role config's `max_concurrency`, shown but never enforced, is
  dropped (`schema_migrations` `role_configs_max_concurrency_removed`): `PUT
  /api/roles/<role>` with it answers 400, and a file's value is ignored on
  import with a note. Settings → Roles and a project's Agent Profiles tab show
  the value in effect for each role and its layer.
- **The effort is the Agent Profile's.** Settings layers no longer have an
  effort: a run's effort is its resolved profile's (none: the runtime's own),
  and a layer `PUT` with `effort` answers 400. The effective `effort` has the
  source `profile` or `builtin`, and `/api/agent-settings` no longer lists
  `limits.effort_levels`. The upgrade (`schema_migrations`
  `layer_effort_on_profiles`) keeps the profile and effort of every role at
  every place: each layer, and each task's profile override, selects a profile
  with the effort it had, an equal one already registered or a new, ordinary
  profile named `<profile> · <effort>` (for example `claude-code/opus ·
  xhigh`), adding role-in-project layers where a project's roles need
  different ones; it logs each change and drops `agent_setting_layers.effort`.
  Export leaves effort off the layers, and importing an older file whose
  layers carry one converts it the same way, with a note for each change. The
  layer forms lose their Effort field, and every Agent Profile dropdown and
  row summary shows the profile's effort.
- **Settings → Roles and a project's new Agent Profiles tab are lists of
  collapsible rows.** Roles has a row for the shared defaults (the system
  layer, which the dashboard now calls "shared defaults" wherever it names a
  value's source) and one per role, all closed at first; a closed row sums up
  its Agent Profile and where it comes from, its effort, its limit per project
  and "Disabled" or "unsaved", and an open role has "Overrides for this role"
  and "Role prompt and limits". A project's agent settings move from its
  Settings tab to an Agent Profiles tab (`#projects/<id>/profiles`) with rows
  for all roles in the project and for the Planner, Worker and Reviewer.
  Closing a row keeps its unsaved edits, and `#settings/roles/<role>`,
  `#settings/roles/shared` and `#projects/<id>/profiles/<role>` open and
  scroll to a row. The API is unchanged.
- **The Dashboard shows what is happening now.** It reads the new `GET
  /api/overview` every 5 s: task counts by group (In progress, Queued, Ready,
  Needs attention, Completed, and Cancelled or Other when they hold one) over
  every task, each opening `#tasks?group=<group>` (served by `GET
  /api/tasks?group=`); the Manager, busy or idle, and every live Planner,
  Worker and Reviewer, running or waiting, with its task and step; each active
  project's running tasks, Workers and Reviewers against its limits; today's
  spend since the server's local midnight, money at provider prices apart from
  the subscription equivalent; and the unhealthy components. The hard-coded
  "System Status" card and the "Agents 3/3" list are gone. One mapping groups
  the task statuses, and the Planner's `planning`, `verifying` and `stopping`
  now count as active: in a project's `active_count`, in the rule that a task
  must be stopped before it is deleted, and at startup, which resumes such a
  task with a live plan or marks it stopped. Task payloads carry `group`. `GET
  /api/status` keeps its fields, but `tasks` now counts every task (`running`:
  in progress, `pending`: queued).
- **Every runtime sees the repository's `CLAUDE.md` or `AGENTS.md`.** Codex's
  generated `config.toml` sets `project_doc_fallback_filenames =
  ["CLAUDE.md"]`, so a Codex agent reads `CLAUDE.md` in a directory without
  `AGENTS.md`. An OMP agent outside a git repository gets the work directory's
  `AGENTS.md`, else its `CLAUDE.md` (at most 32 KiB), at the start of its
  system prompt. Claude Code already falls back to `AGENTS.md`; its isolation
  now also excludes an `AGENTS.md` above the repository root
  (`personal-config-off/v2`), which reached its agents before. Each run
  records `metadata.project_instructions`, shown as "Instructions" in a run's
  system prompt. The changed Codex config and Claude Code flags restart a
  resident Manager's or Planner's process, with `--resume`, at its first turn
  after the upgrade.
- **The Telegram bot token is entered in Settings → Channels.** The Telegram
  card has a password **Bot token** field. The token is kept in the new
  `channel_secrets` table and never returned: the API shows `has_bot_token`,
  and `PUT /api/channel-configs/channel-telegram` takes `bot_token` (`***`
  keeps it, `""` or `null` removes it). Without a saved token, the variable
  named by `bot_token_env` (default `LOOPER_TELEGRAM_BOT_TOKEN`) is read as
  before. The bot publishes its command menu (`/status`, `/new`, `/help`) at
  start. `looper config export` leaves the token out and the import lists it
  as a secret to fill in.
- **Lark is the "Lark (lark-cli)" channel: a lark-cli profile chooses the
  bot.** The optional `profile` replaces `app_id_env` and `app_secret_env` and
  is passed as `--profile` on every lark-cli call; empty means lark-cli's
  active profile, and `LARK_APP_ID` is no longer read. At startup `looper
  serve` runs `lark-cli whoami` and reads the bot's info; the channel does not
  start when lark-cli is missing, the profile is unknown, lark-cli is not
  signed in, the app has no bot, or the sender allowlist was made for another
  app (open_ids differ per app, so the server binds the list to its app,
  `allowlist_app_id`). Settings → Channels shows the bot or why it does not
  start, the senders' names, a search by name or email that adds a sender
  (`GET /api/channels/lark/people?q=`, run as the signed-in lark-cli user),
  and the 20 most recently refused senders with Allow (`GET
  /api/channels/lark/status`; the new `channel_rejected_senders` table keeps
  who, how often, when and in which group, never what they wrote). Replies are
  Markdown posts. On upgrade, `app_id_env` and `app_secret_env` are dropped
  from the row at startup (one log line) and from an imported file, a row
  without `profile` gets an empty one, so Settings → Channels shows the field,
  and a row still named "Lark (飞书) Bot" is renamed.
- **Telegram and Lark show one status message per message, and react when the
  bot sees it.** A message from a listed sender that goes to the Manager first
  gets the bot's reaction, in the background: Lark's 「Get」 (the app needs
  `im:message.reactions:write_only`) or Telegram's 👀 in a private chat. The
  Manager's phases no longer arrive as a message each: the first sends 「⏳
  处理中：思考中 · 0s」, later ones edit it in place (only when its text changed, at
  most every 3 s, at most 18 times), and after the answer, sent as a new
  message, it reads 「✅ 完成 · 用时 Ns · 工具 N 次」 or 「❌ 出错：<reason>」. A failed send,
  edit or reaction is logged once and never becomes more messages. The
  Manager's task progress still comes as messages of its own.
- **Chat input and Markdown.** The message box grows with its lines: Enter
  sends, Shift+Enter adds a line (it used to send), and an input method's
  Enter only confirms its candidate. Long lines, paths and code blocks wrap
  inside a bubble. Agents' replies in the chat and on an agent's history page
  render tables, task lists, lists and headings (GitHub-flavoured Markdown),
  and a wide table scrolls inside its message.
- **Creating a task or a schedule takes an Agent Profile by id or name.**
  `profile_overrides` on `POST /api/tasks/create` and on the schedule
  endpoints goes through the same check as `PUT /api/tasks/:id/agents`; a name
  is matched without regard to case, and errors read
  `profile_overrides.<role>: ...`.
- **Commits no longer need a sign-off.** `CONTRIBUTING.md`, `AGENTS.md` and
  the pull request template no longer ask for `git commit -s` (the Developer
  Certificate of Origin).

### Fixed

- **Stopping an agent ends every process it started.** Each agent process (a
  Worker or Reviewer run, the Manager's and each Planner's resident Claude
  Code, each Codex or OMP turn) starts in a session of its own. Every stop (a
  task stop, a Planner's kill, `timeout_seconds`, the per-run cap, a cancelled
  turn, the server's shutdown) takes the agent's whole tree from one `ps`
  snapshot, including the commands Codex and Claude Code run in sessions of
  their own, sends it SIGTERM and, after 3 s, SIGKILL to what is left. Before,
  only the agent's own process got SIGKILL, and its commands kept running. A
  stopped agent now usually exits with `-SIGTERM`, and a Ctrl-C in the
  terminal reaches only the server, which ends every agent as it shuts down.
  Each running agent is recorded under `<runtime
  root>/.local/agent-processes/`; after the server crashed or was killed, the
  next start, before resuming tasks, ends the tree of each recorded agent
  still running.
- **A crashed resident agent is restarted for as long as the server runs.**
  The supervisor gave up on the Manager, the TaskRouter or the WorkerPool
  after 3 restarts. Each restart in a row now waits twice as long as the last,
  from 1 s up to 5 minutes, back to 1 s once the agent has stayed up 5
  minutes; a failed start is retried the same way, and after 3 restarts in a
  row the agent is `crash_looping` until it is stable again. `/api/status`
  gives each agent `state` (`running`, `restarting` or `crash_looping`), `up`,
  `restart_count` (in a row), `last_crash_at` and `next_restart_at`, no longer
  `max_restarts`, and `healthy` is false while it crash-loops. The Dashboard
  says when one restarts or keeps crashing, and the Manager is told `crashed`,
  `crash_looping` and `recovered` instead of `max_restarts_exceeded`.
- **Every task is reachable from the Tasks page.** `GET /api/tasks` returned
  the newest 50 tasks only. It now takes `limit` (50 by default, at most 200),
  `before` (a task id: the tasks created before it) and a `status` filter
  beside `project_id`, `group` and `schedule_id`, and adds `next_before` (null
  at the end) and `counts` (the tasks of each status under the filters); a bad
  `limit`, an unknown `status` or an unknown `before` is a 400. The Tasks page
  loads 50 at a time with Load more and "Showing N of M", and its status chips
  filter on the server and count every task.
- **A chat answer is kept when you leave the Chat page.** The page saved an
  answer when its stream ended, so one that came after the user left the page
  never reached the history. The web channel now saves each answer under
  `<message id>:reply` when it arrives and pushes it to the chat's open pages,
  once per message.
- **Long chat histories open on their newest messages.** `GET
  /api/chat/messages` returns a session's newest 200 messages, oldest first;
  it returned the oldest 200, so a long thread stopped showing new ones.
- **The Manager's reply is the turn's final answer.** What Claude wrote before
  its tool calls ("checking the logs now…") was joined to the front of the
  reply, the stored chat message and the run's output. The reply is now the
  result's `result`, also for replies Claude sends on its own and for the
  handoff; the narration still streams, and a turn that ended without final
  text keeps all of it.
- **The Lark channel receives and answers with lark-cli 1.0.97.** It ran
  commands lark-cli no longer has, so every reply failed and the event
  consumer restarted in a tight loop. It now receives with `lark-cli event
  consume im.message.receive_v1 --as bot` (bots' messages ignored) and keeps
  the consumer's stdin open, since lark-cli stops at stdin EOF, which a
  background service gave at once; it starts the consumer again 10 s after it
  stops. It sends with `lark-cli im +messages-send --as bot`, and a failed
  call carries lark-cli's reason, with the scopes lark-cli reports missing.
- **The Telegram bot token no longer reaches the log.** httpx logged every Bot
  API URL, token included, at INFO. Without `looper serve --verbose`, `httpx`
  and `httpcore` now log only warnings and errors, and every line `looper
  serve` and `looper mcp-server` log, tracebacks included, is masked:
  `bot<id>:<secret>` becomes `bot***` and the configured token `***`; a failed
  send's error, kept with a schedule's notifications, is masked too. If you
  ran the Telegram channel before, treat the token as exposed: revoke it in
  BotFather, save the new one, restart and delete the old `serve.log` under
  the runtime root's `logs/`.
- **A step is no longer failed when its Worker's reported files are in another
  worktree or a commit.** When the files are not where the report says, the
  check now also looks at the same path in the repository's other worktrees
  and at commits made since the run started (less 60 s of clock slack) on any
  branch, tag or remote-tracking branch, read-only and bounded (at most 64
  worktrees, the latest 500 commits, 10 s per git command). Before, the step
  failed with "changed files not found" and used a retry. Such files are
  listed in the result's `found_elsewhere` and named in the activity; a
  failure in a git work directory now says where the check looked, and outside
  git nothing changes.
- **A restarted task no longer ends at once with nothing running.** A stop
  during a Planner turn left its cancel queued, and the task's next Planner
  read it first. A new Planner now drops whatever an earlier one left unread.
- **Agent Profiles on Claude Code's own login show their prices.** A profile
  that names an alias (`opus`, `sonnet`, `haiku`) is priced as the model it
  runs (`CLAUDE_CODE_ALIASES`); recorded run costs do not change.
- **Smaller fixes.** The task Overview's Steps tile counts only accepted steps
  as done, then those in review and those skipped, and step badges read `In
  review` and `Awaiting decision`; at narrow widths the Agent Timeline's
  History button no longer covers a row's counts; the `[RESTART]` turn no
  longer doubles a period; Settings → Roles drops the Replace / Append toggle
  next to the role prompt, which was only an editing mode, and says how the
  role prompt is combined into the agent's system prompt.

### Removed

- **The runtime registration API.** `POST /api/runtimes` and `PUT`/`DELETE
  /api/runtimes/<id>` are gone (404); `POST /api/runtimes/<id>/probe` stays.
  A different binary comes from the server's PATH. On upgrade, runtimes
  registered by hand that no agent uses are dropped once; one an agent uses
  stays, read-only, shown as "custom (legacy)", so its agents keep running the
  executable they ran. A configuration file's runtimes are no longer added on
  import: an agent of the file runs on the runtime of that name here, else on
  the built-in runtime of its type (the preview says so), else it is skipped
  with the reason. `--register-agent` in the prompt eval uses the built-in
  runtime of its type.
- **The Manager's JSON actions.** It no longer reads `task_request` or
  `task_start` JSON from its replies, nor the `"new_project": true`
  confirmation: it acts only through its tools, and JSON it writes anyway is
  sent to the user as text. A Manager role prompt still at a recommended text
  is migrated at startup; an edited prompt that asks for task JSON creates
  nothing until it is changed (Settings → Roles).

## [2.6.0] - 2026-10-14

Covers `v2.5.0` to `v2.6.0`: pull requests #2 and #4 to #70 in
[foolzzz/looper](https://github.com/foolzzz/looper/pulls).

### Added

- **Claude Code with API keys and Anthropic-compatible providers.** A Claude
  Code agent can now run with an API-key provider: Anthropic's own API (the
  key as `ANTHROPIC_API_KEY`) or any Anthropic-format endpoint such as GLM,
  DeepSeek, Kimi or a local CLIProxyAPI (`ANTHROPIC_BASE_URL` and
  `ANTHROPIC_AUTH_TOKEN`, with every Claude model alias Claude Code uses on
  its own mapped to the provider's models: the opus and sonnet aliases and
  subagents to the agent's model, the haiku and small/fast model to the
  catalog's new `background_model`). A provider can carry its own environment
  variables (`env`). Presets for GLM (BigModel, Z.ai), DeepSeek, Kimi
  (Moonshot China, international) and CLIProxyAPI fill a new provider from the
  vendor's documented endpoints, models and Claude Code variables, so the user
  only adds the key. A built-in price table (Claude, GPT, GLM, DeepSeek, Kimi;
  USD list prices of 2026-10-14) prices every model the catalog leaves
  unpriced. Runs on such a provider are priced by Looper from each model's
  tokens, cache reads and writes included (`cost_source: provider_price`),
  and their per-run cap is Looper's own soft cap at those prices instead of
  `--max-budget-usd`; an agent whose model has no price is registered with a
  warning that its runs record tokens only and no spend cap applies. The
  dashboard has a preset picker, the background model and extra environment
  in the provider form, built-in prices beside the catalog's, each agent's
  cost basis, and marks subscription costs as "equivalent". The prompt eval
  can run with a provider preset (`--provider-preset`, its key from
  `LOOPER_EVAL_API_KEY`).
- **A resident session resumes only with the same runtime type and provider.**
  `agent_sessions` records the session's `provider_id`; any change of provider
  (subscription to API key, back, or between API-key providers) starts a new
  session through the handoff and resume brief, while a change of model alone
  still resumes.
- **Progress and experience captured as they happen.** The task journal gains
  `step_failed` and `step_retry` (what went wrong, why, and the Worker's and
  Reviewer's learnings), `decision` (a replan, steps added from chat, a stop
  at the spend cap, with the reason), `user_instruction` (each chat message to
  the Planner, whole), `session_switch` and `handoff`. The Planner's turns
  carry the user's instructions first, whole and in a budget of their own,
  then the newest entry of each kind, the other pitfalls and the rest within
  the 4,000-character cap, under one heading per kind; a Worker's first turn
  gets the instructions and the pitfalls too. When the Planner's or the
  Manager's agent can no longer resume its session, the old session, while
  its Claude runs, writes a handoff first, and every new session's first turn
  starts with a `[RESUME]` brief (why, where the task is, the handoff; the
  Manager's adds the recent chats from `chat_messages`). A Worker's or
  Reviewer's learning can say it holds for the whole project
  (`{"text": ..., "scope": "project"}`; plain strings still work): with
  `distill_lessons` `draft` or `write` it becomes a knowledge draft when it
  arrives. The task page's Findings list shows each entry's kind. The
  journal's kind check is extended once (`task_journal_kinds_m7c`).
- **Runtimes, LLM providers and agents.** An agent is a runtime, an LLM
  provider and a model, with a default effort. Settings registers runtimes
  (a runtime type's executable, probed with `--version` when registered and
  on request), providers (protocols, `base_url`, a model catalog with context
  windows, prices and effort levels, `max_concurrency`, and a runtime type's
  own login or an API key, stored apart and shown as `***`) and agents
  (`GET /api/registry`, `/api/runtimes`, `/api/providers`, `/api/agents`).
  The built-in `claude-code` runtime, `claude-subscription` provider and
  `claude-code/opus` agent are what every role ran before. An agent is
  refused when its runtime and provider share no protocol, an OAuth provider
  belongs to another runtime type, the runtime cannot take that kind of
  provider yet (Claude Code takes its own login only), or the provider does
  not list its model. Every tier now starts its runtime through a runtime
  adapter (`looper/agents/runtimes`); Claude Code is the first, its launch
  byte-identical to before.
- **The Codex runtime.** Agents can run on Codex (`codex`, verified against
  Codex CLI 0.162.0) with an API key provider that serves
  `openai-responses`, such as the `cpa` preset (a local CLIProxyAPI); Codex's
  own login is not used. Every role can run on it: a Worker or Reviewer is one
  `codex exec --json` run, and the Manager and a Planner run one process
  per turn that resumes their session. Each run gets a `CODEX_HOME` of its
  own under `<runtime root>/.local/codex` holding only the `config.toml` and
  `AGENTS.md` Looper writes, so the operator's `~/.codex` and
  `~/.agents/skills` stay out; the system prompt goes in `AGENTS.md` after a
  short block of Codex runtime notes, and reaches a resumed session when it
  changes. MCP servers become `[mcp_servers.<name>]` (stdio and HTTP; SSE
  servers are left out), skills are mounted read-only and listed for the
  agent to read, and a plugin's hooks, commands and agents are left out;
  what was left out is in the run's record. Codex reports tokens only, at
  the end of a turn: Looper prices them at the provider's prices, so the
  per-run soft cap can stop a Codex run only once a turn ends. A Codex Worker cannot be steered while it runs: the
  Planner's message goes to the step's next decision instead. `looper
  serve` registers the built-in `codex` runtime when `codex` is on its
  PATH. The prompt eval takes `--register-agent SPEC.json` to run every
  role on an agent it registers, and reports each task's tokens.
- **The OMP runtime.** Agents can run on OMP (oh-my-pi's `omp`, verified
  against omp 18.4.3) with an API key provider that serves
  `openai-responses`, `openai-chat` or `anthropic-messages`, such as the
  `cpa` preset; omp's own logins are not used. Every role can run on it: a
  Worker or Reviewer is one `omp -p --mode json` run, and the Manager and a
  Planner run one process per turn that resumes their session from a
  directory of their own. Every omp process runs with `HOME` set to a home of
  Looper's under `<runtime root>/.local/omp/homes`, holding a generated
  `models.yml` (the provider, its key named by an environment variable) and
  a `--config` overlay (only the agent's model, no approvals, no background
  jobs, no update checks), so the operator's `~/.omp`, `~/.claude`,
  `~/.agents`, `~/.env` and similar stay out; the agent's shell commands get
  the operator's `HOME` back, without the provider's key. Outside a git
  repository the discovery sources that would climb past the work directory
  are off. The system prompt is appended with `--append-system-prompt`,
  after a short block of OMP runtime notes. The installed plugins load
  natively (skills, commands, agents); their hooks and their own MCP servers
  do not, and Looper's MCP servers come in a plugin of the home; knowledge is
  read by the index's paths. omp reports each request's tokens, so runs
  record their context size and the per-run soft cap can stop a run between
  requests; a subagent's tokens come with its tool result. A Worker cannot be
  steered while it runs. `looper serve` registers the built-in `omp`
  runtime when `omp` is on its PATH, and removes, when it starts, the OMP
  homes no running process uses and the session directories (OMP's and
  Codex's) of agents whose saved session is no longer of that runtime.
- **Choosing the agent per layer and per task.** The layered settings select
  an agent in place of a model, in Settings, on the Agents page and in a
  project's Settings tab, and a new task can override the agent of its
  Planner, Workers or Reviewers (`agent_overrides`, in the API and the New
  Task dialog), for that task only. A selection is refused when the agent's
  runtime lacks what a role needs (a resident session and resume for the
  Manager and Planner); a run whose agent can no longer run fails with the
  reason rather than run another agent. Runs record their agent and
  `cost_source`; a resident session records its runtime type, so another
  runtime starts a new session. Config export and import carry runtimes,
  providers (keys as placeholders) and agents. The prompt eval takes
  `--agent`.
- **Run as a service.** `looper service install` runs `looper serve` in the
  background as a launchd LaunchAgent (macOS) or a systemd user unit (Linux):
  started at login, started again after a crash, logging to
  `<runtime root>/logs/serve.log`. The unit runs the `looper` that ran
  `install`, in the current directory, with `PATH`, locale and proxy settings,
  `CLAUDE_CONFIG_DIR` and the `LOOPER_*`, `ANTHROPIC_*` and `LARK_*` variables
  copied from the shell (more with `--env NAME`), so it is written with mode
  0600. Running `install` again updates the unit and restarts the service; it
  is not started when another process holds the port. `status` shows whether
  it is installed and running, its PID, last exit, log and `GET /api/status`;
  `restart` stops and starts it and waits until the port serves (on macOS with
  `launchctl bootout` and `bootstrap`, not `kickstart -k`); `uninstall` stops
  it and removes the unit. `looper doctor` adds a Service line.
- **Backup before a schema change.** `looper serve` records the sha256 of the
  `schema.sql` it applied (`schema_fingerprint`, in the same transaction).
  When a database that already holds Looper tables has a different or no
  fingerprint, serve first writes a `pg_dump --format=custom` backup (mode
  0600) to `<runtime root>/backups/`, checks it (`pg_restore --list` when a
  `pg_restore` is at hand), keeps the newest 5 per database and logs the
  restore command, and only then applies the schema; a new, empty database
  needs none. The dump comes from `LOOPER_PG_DUMP` or `pg_dump` on PATH, of at
  least the server's major version, or from `LOOPER_BACKUP_CMD`, a command whose
  stdout is the dump (`{dbname}` and `{user}` are filled in), such as
  `docker exec <container> pg_dump --format=custom -U {user} {dbname}`.
  `looper doctor` reports the `pg_dump`, failing when a schema change is
  pending without one. **Behavior change:** without a usable `pg_dump`, or
  when the backup fails, `looper serve` exits before changing the schema;
  `--skip-backup` migrates without a backup and logs a warning.
  `looper config import --apply` no longer migrates such a database: it asks
  to start `looper serve` once first.
- **Configuration export and import.** `looper config export <file>` writes an
  installation's agent configuration to one JSON file (`looper-config/v1`):
  the system and role settings layers and role prompts, the catalog with its
  files and MCP servers, global installs and channel configs, and with
  `--include-projects` each project's fields, execution settings, layers,
  knowledge, own skills and installs. MCP environment and header values and
  channel secrets are placeholders unless `--include-secrets` (which warns);
  a project's directory and an item's local source path are left out, and
  path documents are references to re-point. `looper config import <file>`
  previews what it would add, change, leave and skip, and the secrets left
  to fill in; `--apply` writes it in one transaction. Entries match by name,
  an existing one is updated in place (an item keeps its id and installs),
  nothing missing from the file is removed, a placeholder never replaces a
  stored secret, and importing the same file again changes nothing. Both
  use the database directly, so a catalog over the server's 8 MiB request cap
  moves too. Settings has an Export download (streamed,
  `GET /api/config/export?projects=1&secrets=1`) and an Import (below).
- **Importing a configuration file from Settings.** "Move to another machine"
  takes a chosen or dropped file, shows the import's preview per section
  (added, changed with the fields, unchanged, skipped) with the secrets to
  fill in, and applies it after a confirmation; the result links to the
  provider, MCP server or channel form that takes each secret
  (`#settings/provider|mcp|channel/<id>`). `POST /api/config/imports` is the
  only route that takes more than the 8 MiB request cap: it streams up to
  256 MiB to a 0600 file under `<runtime root>/config-imports/` and answers
  with an import id and the preview; `POST /api/config/imports/<id>/apply`
  writes it in one transaction like `looper config import --apply` and deletes
  the file, `DELETE /api/config/imports/<id>` cancels, and an import not
  applied expires after an hour (404 afterwards, as after a restart). At most
  4 imports wait at once. `looper config import` remains the way for larger
  files.
- **MCP servers in the capability catalog.** An MCP server is a catalog item
  of kind `mcp` (stdio: command, arguments, environment; or http/sse: URL,
  headers), installed like a plugin or a skill: globally or in one project,
  for some roles. Add, edit and delete them in Settings or with
  `POST /api/catalog/mcp`, `PUT` and `DELETE /api/catalog/<id>`, or import the
  user-level `mcpServers` of this machine's `~/.claude.json` read-only
  (`POST /api/catalog/mcp/import`; new ones are installed nowhere).
  Environment and header values are stored in the database and shown only
  as `***`; sending `***` back keeps a value. Each run mounts the servers
  installed for its role as one read-only `--mcp-config` file under
  `<runtime_root>/.local/mcp/`, beside `--strict-mcp-config`, and records
  their names. A plugin's own MCP servers still do not load.

- **More ways into the capability catalog: upload, git and Settings.**
  Settings' catalog can upload (or take a drop of) a `SKILL.md` or a zip of a
  skill or plugin directory, import plugins and skills from a public
  `https://` git repository after a preview with checkboxes, and write and
  edit skills (`POST /api/catalog/upload`, `/api/catalog/git/preview`,
  `/api/catalog/git/import`, `/api/catalog/skills`, `PUT /api/catalog/<id>`).
  Nothing they add is installed. Zips are refused for absolute paths, `..`,
  symbolic links and over-cap files; clones are shallow, run no hooks or
  submodules, ignore the operator's git configuration and credentials, and
  are size- and time-capped and removed. Re-importing from the same URL
  updates those items in place; editing an uploaded or git skill marks it
  modified; machine items stay re-import-only. A name already used outside
  projects is refused (409) and can be renamed.

### Changed

- **A Manager message that reaches its per-run spend cap is answered with the
  cap's error**, and the next message starts a new process that resumes the
  session (as a Planner turn already did). Before, the text written before the
  cap went out as the reply and the process kept answering every later
  message with the cap. Registering or changing an agent now also answers with
  `warnings`, and each agent in `GET /api/registry` carries its `cost` basis.
- **Renamed to Looper.** The command is `looper`, the Python package and
  distribution are `looper` (`looper-<version>-py3-none-any.whl`), the
  dashboard, prompts and docs say Looper, and `looper version --format json`
  reports `name: looper` and `schema_version: looper_version_v0`. The upgrade
  path, for one release:
  - `loopx` stays as an alias that prints a one-line deprecation note to
    stderr and runs `looper`; `install.sh` removes an old `loopx` package
    installed by the same tool first.
  - The runtime root is `~/.looper`: the first `looper serve` or
    `looper service install` that uses it renames `~/.loopx` to it (nothing
    is copied or deleted) and leaves `~/.loopx` as a link; when both exist,
    `~/.looper` is used with a warning.
  - Environment variables are `LOOPER_*`; an unset one falls back to its
    `LOOPX_*` name with a warning, and a stored `LOOPX_*` name (a channel's
    `bot_token_env`) finds the renamed variable. `service install` copies
    both prefixes.
  - The service is `com.looper.serve`; `looper service install` first stops
    and removes `com.loopx.serve`.
  - Export writes `looper-config/v1` (with `looper_version`); import still
    reads `loopx-config/v1`. Backups are named `looper-<database>-*.dump`;
    older `loopx-*` backups are kept and not pruned.

  Unchanged: the default database name `loopx`, the data in the database
  (a system harness stored as the old built-in text still follows the
  built-in), release tags and history, and NOTICE's attribution to upstream
  LoopX. The prompts' "LoopX" becomes "Looper", and `schema.sql`'s comments
  change, so the first start takes the pre-migration backup.
- **A layer's model is now its agent.** The upgrade turns each model a layer
  held into the agent `claude-code/<model>` (Claude Code with its own login),
  so every role keeps its model; the settings API takes `agent` (an agent id)
  and refuses `model`, and run records' `settings_sources` name `agent`.
  Without configuration nothing changes: every role's command, environment
  and system prompt are byte-identical to before.
- **Agent settings resolve by layer.** The harness prompt, model, effort,
  environment variables and per-run cap (`--max-budget-usd`) of every agent
  now come from one store (`agent_setting_layers`) and resolve through
  system → role → project → role in a project, a later layer winning; the
  Manager has the first two only. The environment merges key by key, and a
  later layer can unset a variable. A Reviewer without a harness of its own
  at the role or role-in-project layer still takes the Workers'. Every run
  records each setting's layer in `metadata.settings_sources`;
  `prompt_layers.harness.source` and `model_choice.source` now name the layer
  (`builtin`, `system`, `role`, `project`, `role_project`). Edit the system
  layer in Settings, a role's on the Agents page, and the project's and each
  role's in the project on the project's Settings tab; every field shows
  what applies now and where it comes from. **No behaviour change for
  existing data:** the first start moves the Settings defaults, each agent's
  model and the Manager's harness, each project's model and per-run cap, and
  each project's Planner and Worker harness into their layers unchanged
  (recorded as `agent_setting_layers`), so every agent launches with the same
  flags, environment and system prompt as before; the old columns and
  `system_settings` keys are dropped (a rollback needs a database backup).
  API: `GET /api/agent-settings`, `PUT /api/agent-settings/system`,
  `PUT /api/agent-settings/roles/<role>`, `GET`/`PUT
  /api/projects/{id}/agent-settings` and `PUT
  /api/projects/{id}/agent-settings/roles/<role>` replace
  `/api/settings/agents` and its `reset-harness`; agent configs no longer
  take `harness_prompt` or `model`, and projects no longer take or return
  `planner_harness_prompt`, `worker_harness_prompt`, `model` or
  `run_budget_usd` (400 naming the new endpoint). A run stopped at its cap now
  says "its per-run spend cap", since the cap can come from any layer.
- **Behaviour change: plugins and skills load only where they are
  installed.** The library is now a capability catalog. Importing from this
  machine (`POST /api/catalog/import`) only adds items to the catalog; an
  item loads once it is installed, globally or in one project, for some of
  the roles `manager`, `planner`, `worker` and `reviewer` (a project install
  never names the Manager). Every run loads the enabled installs that name its
  role, globally or in its project. **The plugins and skills imported before
  this version stay in the catalog, installed nowhere, so after the upgrade no
  agent loads them until you install them** (Settings → "Plugins & skills catalog").
  The item-level enabled switch is gone; an install has its own.
- **Project skills are catalog items.** A skill written in a project is a
  catalog item owned by that project (origin `project`), installed in it for
  the Planner, Workers and Reviewers, and can be installed in other projects
  too. The first start moves every `project_skills` row into the catalog with
  the same id, project, name, description and enabled state; agents still
  call it `project:<name>`. The `project_skills` table is dropped (recorded
  as `library_catalog_installs` in `schema_migrations`); a rollback needs a
  database backup from before the upgrade.

- **Plan state and agent sessions live in PostgreSQL.** The Planner no longer
  writes its plan to `.local/planner/planner-<task_id>/<plan_id>.json`, and the
  Manager no longer writes `.local/manager/session.json`. A task's plan is in
  `task_plans` and its steps, with everything the Planner decides with
  (label, dependencies, review flag, retries, feedback, late user messages),
  in `task_steps`; each change writes only the rows it touches, and a change
  to several rows is one transaction. Each resident agent's Claude session
  and its running totals are in `agent_sessions`. The dashboard and the
  Planner now read the same rows.
- **Tasks carry on after a server restart.** A task the previous server left
  running with a live plan is resumed at startup instead of being marked
  stopped: its new Planner reads the plan back and resumes its Claude session
  without planning again; a step whose Worker was running runs again (the same
  attempt, its feedback kept), a step in review gets a new Reviewer, and a
  decision the stop cut off is taken again. Other tasks left running are still
  marked stopped.
- **One-time import of the old files.** The first start imports the plan
  files in the resident Planner's format and the Manager's `session.json`
  (rows already in the database win; recorded as `file_state_import`); plan
  files from before the resident Planner are skipped with a log line. The
  files are left on disk and can be removed.

### Added

- **Capability catalog and installs.** `GET /api/catalog` lists every item
  (kind, origin, owning project, where it is installed), `GET
  /api/catalog/<id>` one item with its files; `POST /api/installs`, `PUT` and
  `DELETE /api/installs/<id>` install, change the roles or enabled flag of,
  and uninstall an item; `GET /api/projects/{id}/installs` shows what applies
  to a project: its own installs and the inherited global ones. Settings shows
  the catalog with a global install (role checkboxes) and uninstall per item;
  the project page's Skills tab shows what is installed there, installs from
  the catalog and writes or edits the project's own skills. They replace
  `/api/settings/library*` and `GET /api/projects/{id}/skills`; each run's
  `metadata.library` now records its role, project and each item's plugin and
  scope, and `metadata.project_skills` is no longer written.

- **`looper doctor` and the startup self-check.** `looper doctor` checks
  PostgreSQL (`LOOPER_DATABASE_URL`, shown with its password masked), the
  Claude Code CLI (`claude --version`), its login (`claude auth status`,
  which reads local credentials and makes no model call; a CLI without it
  is reported as not checked) and, when the Lark channel is enabled,
  `lark-cli`. It prints one line per check with its fix and exits 1 when a
  check failed. `looper serve` runs the same checks first: an unreachable
  PostgreSQL stops it with the fix instead of a traceback; a missing
  `claude` or login is logged as a warning, the server still starts,
  `GET /api/status` reports every check under `checks`, and the dashboard
  shows a banner on every page.

- **Task memory.** Code writes a `task_journal` entry when a step is
  accepted: the Worker's summary and the new optional `learnings` (up to 5
  short findings or pitfalls) of the step's Worker report and Reviewer
  verdict. The Planner's DECISION, SUPERVISE and CHAT turns carry a
  "Progress and findings" section (newest first, at most 4,000 characters)
  and the summaries of accepted steps; a Worker's first turn carries
  "Findings so far in this task" (its dependencies first, at most 2,000
  characters). The task page lists the entries under Findings.
- **Lessons in project knowledge, as drafts or written.** A project's
  `distill_lessons` (`off` by default, `draft` or `write`; Settings tab, or
  `PUT /api/projects/{id}`) gives the Planner of a task that completes one
  more turn, whose Markdown summary of the journal becomes the text document
  `Lessons: <requirement>`. `write` saves it to the project's knowledge;
  `draft` keeps it as a draft that no agent sees until the user confirms it,
  optionally edited, or discards it on the project's Knowledge tab
  (`GET /api/projects/{id}/knowledge/drafts`,
  `POST .../drafts/<draft_id>/confirm`, `DELETE .../drafts/<draft_id>`); the
  task page links to its draft. A project that had the earlier boolean
  switch on is migrated to `write`, off to `off`.
- **Task spend against its cap, and continuing at a higher cap.** When the
  task's project sets a spend cap per task (`task_budget_usd`), the task page
  shows the task's spend as a share of it and warns from 80% on. A task that
  failed at its cap (recorded as `tasks.fail_kind = 'task_budget'`) can be
  continued: `POST /api/tasks/<id>/continue` with a new `task_budget_usd`
  above the task's spend raises the project's cap and restarts the task from
  its saved plan and steps, its Planner resuming its Claude session instead of
  planning again; anything else gets a 400. The task page offers this as
  "Raise cap and continue".
- **Project page.** Clicking a project in the sidebar opens `#projects/<id>`
  with Overview, Knowledge, Skills and Settings tabs; it replaces the project
  editor on the Tasks page, which now links to it. Overview shows the latest
  tasks, the background, knowledge and skill summaries and the execution
  settings that are set. Knowledge documents and project skills can be opened
  to read their body and edited in place; a dropped file adds a document, and
  an uploaded or dropped `SKILL.md` fills a new skill from its frontmatter and
  body. `GET /api/projects/{id}/knowledge/<doc_id>` and
  `GET /api/projects/{id}/skills/<skill_id>` return one item with its body.
  The history page's Plugins & skills lists the project skills a run loaded,
  and the Agents page no longer offers the removed `permission_mode` (the
  codex-cli Sandbox dropdown).

- **Reclaiming read-only copies.** `looper serve` now removes, when it starts
  and before any agent launches, the content-hashed copies under the runtime
  root (library items, project knowledge sets, project skills plugins) that
  the current content no longer uses and no running process's command line
  mounts or links into (`looper/agents/read_only_copies.py`). They used to stay
  on disk for good after their content was replaced or deleted. When the
  content or the running processes cannot be read, nothing is removed.

- **Request body cap.** The HTTP server reads a request body of at most 8 MiB,
  room for the largest legitimate one (a 2 MiB knowledge document uploaded as
  base64 in JSON). A larger `Content-Length` gets a 413 with
  `{"error": ...}` naming the cap, before any of the body is read; a
  malformed one gets a 400 instead of a 500.

- **Project execution settings (M5).** A project can set how its Planner,
  Workers and Reviewers run; every field is optional and `null` inherits, so
  a project with none set runs as before (`looper/agents/project_execution.py`).
  The fields are typed columns on `projects`, read and written through the
  project `GET`/`PUT` (a 400 names a bad value) and the project editor:
  - `model`, over the agent's own model and the default (not the Manager's);
  - `run_budget_usd`, passed as `--max-budget-usd` to every task agent process;
  - `task_budget_usd`, a cap on the task's cost (M2 accounting), and
    `task_budget_action`: `fail` at once (the default) or `wrap_up` after one
    more Planner turn; the task's error states the cap and the amount spent;
  - `supervise_interval_seconds`, over the `planner` config (0 = off);
  - `review_policy`: `planner` (as before) or `all` (every step needs a
    passing review before it is accepted).

- **Project skills (M4).** A project can carry its own Claude Code skills.
  Only its Planner, Workers and Reviewers load them, and nothing is written
  into the project's directory (`looper/agents/project_skills.py`).
  - **Storage.** Each skill is a row of `project_skills`, deleted with its
    project:
    - a name, a lowercase slug unique in the project;
    - a one-line description;
    - the body of its `SKILL.md`;
    - an enabled switch.
  - **Caps.** Each cap is refused with a 400 that states it, and a name the
    project already has is a 409:
    - a name has at most 64 characters;
    - a description has at most 1,024 characters;
    - a body has at most 64 KiB, and frontmatter is refused because the
      fields make it;
    - a project has at most 20 skills.
  - **Delivery.** Every Planner turn and every Worker and Reviewer run reads
    the project's enabled skills as it starts. They are written once,
    read-only, as one plugin, `project`, under
    `<runtime_root>/.local/projects/<project_id>/skills/<sha256>/`. The
    `SKILL.md` frontmatter is generated from the name and description. The
    plugin is mounted with one `--plugin-dir` after the library's, so Claude
    Code names each skill `project:<name>`. The Manager gets none.
  - **Effect and records.** A change reaches the next Worker or Reviewer, and
    the resident Planner restarts with `--resume` on its next turn. Each run
    records `metadata.project_skills`: the project, the set's hash and each
    skill's name and `SKILL.md` hash.
  - **API and dashboard.**
    - `GET`/`POST /api/projects/{id}/skills` and
      `PUT`/`DELETE /api/projects/{id}/skills/<skill_id>`; `PUT` takes the
      enabled switch and edits.
    - The project editor gains a Skills list below Knowledge: add a skill
      (name, description, instructions), switch one on or off, and delete
      one.
- **Project knowledge (M3).** A project can carry reference documents that
  its Planner, Workers and Reviewers read on demand instead of getting them
  in the prompt (`looper/agents/knowledge.py`).
  - **Sources.** Text written on the dashboard, an uploaded text file (base64
    in JSON), or a file in the project's default directory, referenced by its
    relative path and read live. No URLs. Binary content and paths that lead
    out of the project's directory are refused.
  - **Caps.** A document 2 MiB; a project 100 documents and 50 MiB of stored
    content; the index agents get 4,000 characters. Each is refused with a
    400 that states it.
  - **Delivery.** Text and uploads are materialized read-only under
    `<runtime_root>/.local/projects/<project_id>/knowledge/<sha256>/` and
    mounted with `--add-dir`; the project's directory is mounted too when the
    task runs elsewhere. The project layer of the system prompt gains a
    `## Project knowledge` index after the background, one line per document
    (title, summary, the path to read); a referenced file that is gone is
    listed as missing. The Manager gets neither.
  - **Effect and records.** Changes reach the next Worker or Reviewer; the
    resident Planner restarts with `--resume` on its next turn.
    `prompt_layers.project` records the index's `knowledge_sha256` and
    `knowledge_documents`.
  - **API and dashboard.** `GET`/`POST /api/projects/{id}/knowledge` and
    `PUT`/`DELETE /api/projects/{id}/knowledge/<doc_id>`; the project editor
    gains a Knowledge list to add text, upload a file, reference a project
    file and delete, with a count, size and index readout.
- **Cost and context observability (M2).** Every Claude run now records
  what it spent and how large its context grew (`looper/agents/run_usage.py`).
  There is no spending cap.
  - **Usage per run.** `llm_records` gains `cache_read_tokens`,
    `cache_creation_tokens`, `context_tokens` and `compactions`. The run's
    own cost and its four token counts come from the change in Claude's
    session totals (`total_cost_usd` and `modelUsage`). `result.usage` is not
    used: it leaves out compaction and subagent requests.
  - **Context.** `context_tokens` is the prompt of the run's last main-loop
    request.
  - **Compactions.** `compactions` lists each `compact_boundary` event, with
    its trigger and the context before and after.
  - **Task cost.** `GET /api/tasks/<id>` and every task in `GET /api/tasks`
    carry `cost`: the total of the task's Planner, Worker and Reviewer runs,
    the total by role, the run count, and the runs still running or without
    a reported cost.
  - **Agent usage.** `GET /api/agents/<agent_id>/usage` returns an agent's
    total, its cost by session and by UTC day, and its latest turns, each
    with its context, cost and compactions.
  - **Dashboard.** The task list and the task page show the task's cost; the
    task page also breaks it down by agent. The Manager's and each Planner's
    history page shows the context over its turns as a sparkline, with
    compaction markers, the latest context size and the compaction count.
    Every run card shows its own tokens (cache included), its final context,
    whether it compacted, and its own cost.
- **Prompt regression eval (M6).** `python -m evals.prompt_regression run`
  drives five small tasks (one step, dependent steps, a reviewed step, a
  retry, a mid-task chat correction) through a disposable `looper serve` and
  reports success, steps, retries, reviews, cost, contract violations and
  whether the Planner modified files, compared with the previous run or the
  committed baseline as a Markdown table. Fake mode (a scripted stand-in
  Claude) runs in the test suite; real mode (haiku by default) runs on demand
  under a per-run `--max-budget-usd` and a total spending cap
  ([`evals/README.md`](evals/README.md)).

### Changed

- **Shorter project knowledge index.** The `## Project knowledge` index names
  each directory once (`In <directory>:`) and gives every document a path
  relative to it, `- <title>: <summary> (<path>)`, instead of an absolute
  path of about 150 characters a line; short documents now reach the
  100-document cap before the 4,000-character index cap (it used to fill at 15
  to 25). Claude Code resolves a relative `Read` path against the working
  directory only, so the agent joins the path to the directory named above
  it. The text and upload documents are materialized together, one read-only
  directory per set of documents (`knowledge/<set_sha256>/<filename>`, a
  shared name gets `-2`), and that directory is the one mounted with
  `--add-dir`.

- Each task's Planner is now a Claude Code agent. It keeps one Claude process
  for the task's life, started on its first turn in the task's directory and
  ended when the task ends or the server stops. Claude splits the requirement
  into 1–8 steps, each with acceptance criteria, dependencies and whether a
  Reviewer must pass it. After every Worker and Reviewer result it accepts the
  step, sends it to review, retries it in a new Worker with feedback (at most
  2 per step), replans the steps not started yet, or fails the task. Every
  reply ends with one JSON block that code validates strictly; an invalid
  reply gets one repair turn. Planning that still fails fails the task, with
  no single-step fallback; a decision that still fails falls back to the
  step's own verdict without a Reviewer and logs a warning. Like every agent,
  the Planner's Claude has every tool and no permission prompts (see the
  permissions entry below), and loads no MCP server
  (`--strict-mcp-config`). The `complexity` heuristic is gone: a
  Reviewer runs only when the plan or a decision asks for one, and its prompt
  now includes the step's instruction. A chat message to a Planner now goes
  through its Claude, which replies and may pass the text to the running
  Worker or add steps; a message no longer becomes a step by itself. The
  `planner` row of `agent_configs`, unused before, now applies on every turn:
  `system_prompt` (the code appends the reply contract), `timeout_seconds` per
  turn (default 1200, 0 = no limit), `model` and `max_turns`. At startup a row
  still holding the old default prompt gets the new one; an edited prompt is
  kept. Every Planner turn is a paid Claude run, recorded in `llm_records` as
  `planner-<task_id>` with its own cost and shown beside a selected Planner on
  the Chat page, on its history page and in the Agents page's Runs tab
  (`role=planner`). A completed task's `tasks.result_summary` is now the last
  accepted step's summary, and a failed task's `tasks.error` is the Planner's
  failure summary.
- Projects have a **background** (`projects.background`, at most 10000
  characters; `""` clears it): what every task agent of the project should
  know. It is added to the system prompt of the project's Planner, Workers
  and Reviewers, not the Manager's, as `## Project: <name>` between the role
  prompt and the code-owned contract, which always comes last. Changes apply
  at once: the Planner rebuilds its system prompt every turn and restarts its
  Claude with `--resume` when it changed, and every Worker or Reviewer that
  starts afterwards reads the current background; a running Worker keeps its
  own. A run whose project cannot be read goes on without the background and
  logs a warning. The API (`POST`/`PUT /api/projects`, and the inline
  `project` of `POST /api/tasks/create`) takes `background`; the Tasks page's
  project bar shows it and edits it with a `n / 10000` counter, and the
  new-project dialog has an optional Background field.
- **Behaviour change: Workers and Reviewers now get a system prompt.** They
  used to start with none, and the `worker` row's `system_prompt` was stored
  but never applied. Their `--append-system-prompt` is now that worker role
  prompt, the project section and the code-owned contract. The stable rules
  moved out of the stdin prompt: `WORK_CONTRACT` (the step's rules and the
  `{status, changed_files, deleted_files, summary}` report) and
  `REVIEW_CONTRACT` (the review's rules and the `passed` verdict) are the end
  of the system prompt, and the first user turn carries only the step's data
  (instruction, working directory, acceptance criteria, validation commands;
  for a Reviewer also the Worker's report, as data to check). The formats
  code accepts are unchanged. The worker role prompt's recommended default is
  new and describes the role only; an unedited `worker` row moves to it at
  startup, including one seeded before the recommended prompt was tracked,
  and an edited one is kept.
- Every agent run (Manager, Planner, Worker, Reviewer) records the system
  prompt Looper appended in `llm_records.metadata.system_prompt`;
  `metadata.command` still holds the exact argv. Each run on the history page,
  and in the Chat page's Planner and step views, has a collapsible System
  prompt section; Claude Code's built-in system prompt is not included.
- **Behaviour change: agents no longer load the operator's personal Claude
  Code configuration.** The Manager, the Planner, the Workers and the
  Reviewers all start Claude Code with one flag set
  (`looper/agents/claude_cli.py` `isolation_args`, recorded as
  `personal-config-off/v1`): `--setting-sources project`,
  `--strict-mcp-config`, and `--settings` with `autoMemoryEnabled: false` and
  `claudeMdExcludes` for every `CLAUDE.md`, `.claude/CLAUDE.md` and
  `.claude/rules/` above the work directory's repository and in `~/.claude`.
  They no longer see `~/.claude/CLAUDE.md` and its imports, `CLAUDE.local.md`,
  user and local settings (including the operator's model and effort choice,
  env and permissions), hooks, personal and claude.ai-synced skills,
  installed plugins and their skills, agents and hooks, custom agents, output
  styles, MCP servers (the Manager loaded them until now) or auto memory. The
  project's own `CLAUDE.md` and `.claude/settings.json` still load, and the
  login is unaffected. The model and effort now come from Looper's settings
  instead of the operator's (below), and rules that every project must follow
  go into the default harness (below).
- **Behaviour change: the task description is part of the system prompt.**
  The system prompt of the Planner, the Workers and the Reviewers is now four
  layers: role prompt, project background, a `## Task` section, then the
  code-owned contract, still last. The Planner's task section has the task
  id, project, working directory and requirement, which its turns no longer
  repeat; a Worker's has the task's requirement, then its step's label,
  instruction, acceptance criteria, validation commands and, on a retry, the
  feedback; a Reviewer's has the requirement and the reviewed step. The
  requirement is clipped at 8,000 characters with a visible marker. A
  Worker's first user turn now carries only what the steps it depends on
  reported (new `dependencies` in `WORK_ITEM`, which also carries
  `requirement`, `step_key`, `feedback` and `attempt`; `instruction` no longer
  includes the retry feedback); a Reviewer's carries the Worker's report. The
  contracts' wording and the Planner's reply contract say so; the formats
  code accepts are unchanged.
- The system prompt goes to Claude Code as a file,
  `<runtime_root>/.local/prompts/<sha256>.md`, written once
  (`--append-system-prompt-file`), so `metadata.command` stays short. With it
  goes `--system-prompt-snapshot off`: Claude Code 2.1.285 otherwise keeps a
  session's first system prompt on every `--resume`, so a Planner or Manager
  restarted after a background or role prompt edit kept running with the old
  prompt. Every run also records `metadata.system_prompt_sha256` and
  `metadata.prompt_layers` (role prompt and whether it is the recommended
  one, project and background version, task, contract, isolation flag set).
  The history page's System prompt section shows the short hash, an
  `isolated` badge and one line per layer; older runs keep showing their
  prompt.
- **Behaviour change: a harness layer comes first in every agent's system
  prompt, and the role prompts hold responsibilities only.** The system prompt
  is now five layers for the Planner, the Workers and the Reviewers (harness,
  role prompt, project background, task, contract) and three for the Manager
  (harness, role prompt, `TASK_PLACEMENT_RULE`). The harness is an agent's
  working principles, boundaries and tone. Its default lives in Settings (a
  new `system_settings` table, edited on the Settings page, with Reset to
  built-in); until it is edited, the public built-in `DEFAULT_HARNESS_PROMPT`
  applies. The Manager can override it on the Agents page
  (`agent_configs.harness_prompt`, Manager only; 400 for the other agents),
  and a project can override it for its Planner (`planner_harness_prompt`)
  and its Workers (`worker_harness_prompt`), in the project editor's
  "Harness overrides". Reviewers follow their project's Workers. Each harness
  is at most 20,000 characters. The recommended role prompts of the Manager,
  the Planner and the Workers lost their principles and tone ("be concise",
  "default to Chinese", "answer in the user's language", "check by running
  things", "say what you could not do"), which the default harness now
  carries; an unedited role prompt follows at startup, and an edited one is
  kept. The Manager now answers in the language the user writes in rather
  than defaulting to Chinese, unless a harness says otherwise.
- **New `reviewer` agent row.** Reviewers no longer reuse the `worker` row and
  its role prompt: they have their own recommended role prompt (judge the
  result, not the report; hold the work to every acceptance criterion; make
  findings fixable), seeded at startup, and read their own row's
  `timeout_seconds` (86400 by default), `max_turns` and `model`. A `worker`
  row's custom timeout no longer applies to Reviewers. The Agents page lists
  it, and the Runs tab and `role=worker` in `/api/llm-records` now list
  Workers only, with `role=reviewer` for Reviewers.
- **Behaviour change: every agent passes `--model`, `opus` by default, which
  can change cost.** Settings has a default model (built in: `opus`), an
  optional effort (`--effort low|medium|high|xhigh|max`; none passes no flag)
  and up to 50 non-secret environment variables. All four agents now pass
  `--model` (before, only the Planner did, and only when its row set one);
  an agent's own `model` on the Agents page wins. On an account whose Claude
  Code default is a cheaper model, agents now run on Opus and cost more; set
  the default model in Settings to keep the old one. The environment
  variables are added to every agent's `claude` process on top of the
  server's environment; a name must match `[A-Z_][A-Z0-9_]*`, and a name
  containing `KEY`, `TOKEN`, `SECRET`, `PASSWORD` or `CREDENTIAL` is refused
  because secrets do not belong there. A changed harness, role prompt, model,
  effort or variable applies to the next Worker or Reviewer run; the Manager
  and a running Planner restart with `--resume` on their next turn. New API:
  `GET/PUT /api/settings/agents` and `POST /api/settings/agents/reset-harness`;
  the project API and inline project creation take the two harness fields.
- Every run's `prompt_layers` gains `harness` (`source`: `builtin_default`,
  `system_default`, `manager_override` or `project_override`, its sha256 and
  the project), and its metadata gains `model_choice` (the model asked for,
  its source and the effort) and, when Settings holds variables, `env` (their
  names with a sha256 of each value; values are never recorded). The history
  page's layer summary shows the harness source, the model and the variable
  names.
- **Behaviour change: every agent loads the imported plugins and skills.**
  Settings gains "Plugins & skills": "Import from this machine" reads, and
  only reads, the operator's Claude Code configuration (`$CLAUDE_CONFIG_DIR`,
  else `~/.claude`) and stores a snapshot in the database (`library_items`,
  `library_files`): every enabled plugin, whole (its skills, agents, commands
  and hooks), and every personal skill. Personal hooks, MCP servers,
  permissions and memory are still not loaded. Every Manager, Planner, Worker
  and Reviewer run then gets a read-only copy under
  `<runtime_root>/.local/library/` and one `--plugin-dir` per enabled plugin
  plus one for the enabled skills, which Claude Code names
  `personal:<skill>`. "Re-import" replaces the items that changed and keeps
  each item's switch; a switch applies to each agent's next run, and the
  Manager and a running Planner restart with `--resume`. Files over 2 MiB,
  binary files and links out of an item are left out and reported; an item
  over 32 MiB or 5,000 files is left out whole; a library over 128 MiB is
  refused. Every agent runs without permission prompts (see the
  permissions entry below), so the skills need no approval of their own. Plugins' own
  `SessionStart` hooks run in every agent. Nothing is imported until someone
  imports, and without a library every command is as before. **Context and cost:** with 3 plugins and 104
  skills, the first request of a minimal run on Opus grows from 15,674 to
  29,114 tokens; uncached, that first request cost $0.136 instead of $0.043.
  Disable what an agent does not need. New API: `GET /api/settings/library`,
  `POST /api/settings/library/import` and `PUT /api/settings/library/<id>`.
- Every run's metadata gains `library` (the items it loaded, each with its
  sha256, and the hash of the set), and the history page lists them in a
  "Plugins & skills" section.
- **Behaviour change: every agent runs without permission prompts, and the
  Planner can now edit.** The Manager, Planners, Workers and Reviewers all
  get every tool and `--dangerously-skip-permissions`, from one place
  (`claude_cli.permission_args`, carried by every launch). The Planner no
  longer has `--tools`/`--allowedTools Read,Grep,Glob[,Skill]` and
  `--permission-mode dontAsk`, and the Manager no longer has
  `--allowedTools Skill`: both can run commands and edit files, and skills
  that declare `allowed-tools` run in every agent. What keeps the Planner to
  planning is now its recommended role prompt, which says it plans and
  decides, does not modify files and gives every change to a Worker. An
  unedited `planner` row gets the new prompt at startup; an edited one is
  kept and may still describe the Planner as read-only, so review it. The
  Agents page shows these shared permissions in place of the Claude Code
  "Permission Mode" select, which no Looper agent read.
- **Behaviour change: Telegram and Lark refuse to start without a sender
  allowlist.** Because the Manager can now run any command on this machine,
  each chat channel passes on only the senders its Settings configuration
  lists: Telegram numeric user IDs (`allowed_user_ids`) and Lark open_ids
  (`allowed_open_ids`, the `ou_...` id of each message's sender). A message
  from anyone else never reaches the Manager: the adapter logs one line with
  the channel and the sender id, never the text, and sends no reply
  (Telegram's `/start`, `/status` and `/help` included). An enabled channel
  whose list is empty or invalid does not start; the startup log and the
  Settings page say why. An empty Telegram list no longer means everyone, and
  `LOOPX_TELEGRAM_ALLOWED_USERS` no longer applies: add your IDs in Settings
  before you restart a channel you use. Settings edits the list with
  format checks; `PUT /api/channel-configs/<id>` validates it (400 naming the
  first bad id) and stores it as a JSON array, still reading a
  comma-separated Telegram list from before, and both channel endpoints
  return `start_problem`. The web dashboard is unchanged: it answers only
  local requests.

### Fixed

- **Dashboard fixes.**
  - What the Manager's Claude says in a turn of its own now shows in an open
    web chat as it is saved, as a message of its own; before, it appeared
    only after the chat was reopened. The web channel pushes it as a
    `chat.message` event on `GET /api/chat/events?session=<chat session>`,
    which the chat page keeps open for the Manager's chat.
  - A task's config is stored and returned as a JSON object. It used to come
    back as JSON text, so the task page showed `"{}"`, and saving it from
    there stored a string that grew one layer of quoting per save. Rows
    stored that way read back as the object; a config that is not an object
    is refused with a 400.
  - The Tasks list has its page padding; the task page's back button is
    named "Back to tasks"; below 1024 px the sidebar collapses into a drawer
    opened from a menu button (Escape, the backdrop or a choice closes it);
    a project created from New Task can be given its background.
- A resident Manager or Planner whose saved Claude session no longer exists
  answered nothing, forever: every turn resumed the same unknown id, Claude
  replied with only an error result ("No conversation found", no init event),
  and the id was kept. A process started with `--resume` that ends its turn
  without Claude's `system/init` event now drops the saved session and runs
  the turn once more in a new session; the run record names the dropped id.
  The context each turn carries is rebuilt by code, so nothing of the task's
  state is lost.
- **The first turn of a resumed Manager or Planner session is no longer
  counted twice.** A Claude process started with `--resume` reports, in its
  first result, the session's earlier spending plus its own. Each new
  process used to start counting from zero, so the turn after every server
  restart, prompt or settings change, or Claude exit was recorded with the
  whole session's cost again. For example, a resumed turn that spent $0.0070
  was recorded as $0.1393. The session's running totals are now saved beside
  its id (the Manager's `session.json`, the Planner's plan file), and a
  resumed process starts from them. They reset when the session is dropped.
  Records written before this fix keep their inflated cost.
- **A resident Manager or Planner no longer answers a message with the turn
  before it.** When background work a turn started (a background Bash command
  or subagent) ends, Claude Code runs a turn of its own and writes a result
  that answers no message. Its output was only read during the next message's
  turn, which ended at that result, so the Manager sent the autonomous turn's
  words as the answer to the next message, and every reply after it was one
  turn late in the chat and in the run records. Total cost was unaffected.
  - A resident Claude's output is now read for as long as it runs. Each
    message carries a uuid; its turn starts when Claude marks that message
    started (its `command_lifecycle` event, or its replay, now that resident
    agents run with `--replay-user-messages`) and ends at the next result.
    Anything else that ends in a result is a turn of Claude's own, even one
    that runs while the next message waits in Claude's queue.
  - A turn of Claude's own is a run of its own: its input reads "(no user
    message: ...)" and its metadata has `autonomous: true`. Its cost is its
    share of Claude's running totals, which also keeps the next turn's cost
    right.
  - The Manager sends what Claude said in it as a reply of its own to the
    chat of the message Claude answered before it. The web channel adds such
    a reply to that chat's history (shown when the chat is opened) rather than
    to a message's stream. The Planner only logs it: it decides nothing about
    the plan.
- `looper config export --include-secrets` names LLM provider API keys in its warning and `--help`; it wrote them without saying so.

### Removed

- **LLM profiles.** `llm_profiles`, `agent_configs.runtime` and
  `agent_configs.llm_profile_id` were never on an agent's launch path;
  runtimes, providers and agents replace them. A one-time migration drops
  them, `/api/llm-profiles` is gone, an agent config update naming them is
  refused, and the Agents page no longer shows them.
- **`agent_configs.permission_mode`.** No agent applied it since every agent
  runs with `--dangerously-skip-permissions`; the startup schema drops the
  column (`DROP COLUMN IF EXISTS`), and agent configs no longer return it. An
  update that still sends it, as the current dashboard does, is applied
  without it.
- **`loopx update` and `loopx init`.** To upgrade, re-run `install.sh`: it
  installs the latest release wheel over the current one. `loopx init` wrote
  `providers.yaml` and `agents/*.yaml`, which nothing in the agent system
  reads.
- **The upstream LoopX command line.** `loopx` now has only `serve`,
  `version` and `--version`, and starting the server no longer loads any
  upstream module. The other upstream subcommands (`status`, `todo`,
  `dashboard`, `chat`, ...) and the global `--registry`, `--runtime-root`
  and `--format` options are gone; `loopx serve --runtime-root` is
  unchanged. `loopx --runtime-root DIR serve` used to ignore `DIR`; it is
  now an error.
- The release wheel no longer requires or builds the upstream Chat bundle
  (`loopx/web/chat`). It still carries the dashboard built from `web/`.
- **The upstream LoopX code.** The package is now the agent system alone
  (`loopx.agents`, `loopx.db`, `loopx.cli`, `loopx.paths`): the upstream
  control plane, capabilities, extensions, Chat server and the other upstream
  modules are gone, and with them the `loopx-lark-provider`,
  `loopx-openviking-history-export` and `loopx-openviking-semantic-preference`
  commands, the `deepseek-harness` extra and the workflow skills the wheel
  installed under `share/loopx/skills`. The repository no longer has the
  upstream `apps/` frontends, `packages/` plugins, `skills/`, the man page,
  or the source-snapshot installers `scripts/install-from-github.sh` and
  `scripts/install-local.sh`; `install.sh` is the way to install and upgrade.
- **The upstream LoopX documentation.** `docs/` keeps the agent system's
  architecture, design and development plan and the release procedure
  ([docs/releases/README.md](docs/releases/README.md)). The upstream guides,
  references, RFCs and book, the fork's role_v1 design notes under
  `docs/fork/`, `ADOPTERS.md`, `mkdocs.yaml` and the upstream governance file
  are gone, and links to them in this changelog point at the last commit that
  had them. `AGENTS.md`, `CONTRIBUTING.md`, the issue and pull request
  templates and the security, support and conduct contacts now describe this
  fork and point at `foolzzz/looper`.

## [2.5.0] - 2026-10-13

Covers `v2.1.0` to `v2.5.0`: this fork's merged pull requests from #106 to
#180 in [foolzzz/loopx](https://github.com/foolzzz/loopx/pulls), pull request
#1 in [foolzzz/looper](https://github.com/foolzzz/looper/pulls), where
development continues, and
[michaelx1993/loopx](https://github.com/michaelx1993/loopx/pulls) pull
requests #30 to #58. Versions 2.1.1 through 2.4.0 were tagged and released
only in michaelx1993/loopx; their changes are listed here. Entries for that
work link its pull requests.

### Added

- **`loopx serve` starts a three-tier agent system.** A Manager talks to the
  user and turns requests into tasks. A TaskRouter runs at most three tasks
  at a time and queues the rest. Each task gets its own Planner, which calls
  no model: it runs the task as one step, and a chat message to it while the
  task runs reaches the running worker or becomes a further step. A
  WorkerPool runs each step as a `claude` subprocess, at most four at a time.
  They exchange typed messages over an async bus with a JSONL journal under
  the runtime root. `loopx serve` also serves the HTTP API and the web
  dashboard, on `127.0.0.1:8767` by default (`--host`, `--port`). Every agent
  run uses the Claude Code CLI, which must be on `PATH` and signed in; workers
  run it with `--dangerously-skip-permissions` in the task's work directory.
  ([#38](https://github.com/michaelx1993/loopx/pull/38),
  [#39](https://github.com/michaelx1993/loopx/pull/39),
  [#40](https://github.com/michaelx1993/loopx/pull/40),
  [#41](https://github.com/michaelx1993/loopx/pull/41),
  [#42](https://github.com/michaelx1993/loopx/pull/42),
  [#51](https://github.com/michaelx1993/loopx/pull/51))
- **`loopx serve` requires PostgreSQL.** It connects to `LOOPX_DATABASE_URL`
  (default `postgresql://localhost:5432/loopx`; a `.env` file in the
  repository root fills in variables that are not set) and does not start
  without the database. Each start applies the idempotent schema in
  `loopx/db/schema.sql`: tasks, steps, activity, chat messages, agent
  configs, LLM profiles, LLM run records and channel configs.
  ([#44](https://github.com/michaelx1993/loopx/pull/44),
  [#45](https://github.com/michaelx1993/loopx/pull/45),
  [#48](https://github.com/michaelx1993/loopx/pull/48),
  [#49](https://github.com/michaelx1993/loopx/pull/49))
- **Web dashboard for the agent system** in `web/`. Build it with
  `npm install` and `npx vite build`, which writes the `web/dist` that
  `loopx serve` serves. Pages: Chat, Tasks, task detail (overview with a live
  activity feed, pipeline graph, expandable Agent Timeline, conversation),
  Agents and Settings. The URL hash keeps the page across a reload.
  ([#41](https://github.com/michaelx1993/loopx/pull/41),
  [#43](https://github.com/michaelx1993/loopx/pull/43),
  [#46](https://github.com/michaelx1993/loopx/pull/46),
  [#47](https://github.com/michaelx1993/loopx/pull/47),
  [#50](https://github.com/michaelx1993/loopx/pull/50),
  [#52](https://github.com/michaelx1993/loopx/pull/52),
  [#55](https://github.com/michaelx1993/loopx/pull/55),
  [#56](https://github.com/michaelx1993/loopx/pull/56))
- **Task lifecycle controls.** A task moves through `init`, `pending`,
  `assigned`, `running` and `completed` or `failed`. `stopped` pauses it so
  it can be started again; `cancelled` ends it for good. A task created on
  the dashboard starts in `init` and can be edited before it starts. A task
  that is still active cannot be deleted. On startup, tasks a previous server
  left running are marked `stopped`.
  ([#39](https://github.com/michaelx1993/loopx/pull/39),
  [#52](https://github.com/michaelx1993/loopx/pull/52),
  [#53](https://github.com/michaelx1993/loopx/pull/53),
  [#57](https://github.com/michaelx1993/loopx/pull/57))
- **Agent configuration and LLM profiles in the database**, edited on the
  Agents page and through `/api/agent-configs` and `/api/llm-profiles`. Only
  the Manager's system prompt and the worker's `timeout_seconds` and
  `max_turns` take effect; the other fields are stored but not applied.
  ([#45](https://github.com/michaelx1993/loopx/pull/45),
  [#46](https://github.com/michaelx1993/loopx/pull/46),
  [#47](https://github.com/michaelx1993/loopx/pull/47))
- **Telegram and Lark channels** for the Manager, off by default and
  configured on the Settings page (see Changed).
  ([#38](https://github.com/michaelx1993/loopx/pull/38),
  [#56](https://github.com/michaelx1993/loopx/pull/56))
- **`loopx init`** detects the `claude` and `codex` CLIs and API keys, then
  writes `providers.yaml` and the `orch`, `dev` and `acc` agent files under the
  runtime root for the role dispatcher. `--non-interactive` takes the detected
  defaults; `--force` overwrites existing files. `loopx serve` does not read
  these files. ([#32](https://github.com/michaelx1993/loopx/pull/32))
- **`loopx dashboard`** Settings gains an Agent config tab, which edits the
  role dispatcher's agent and provider files, and an Update tab. Chat gains a
  session panel, and creating a Goal starts from a one-line prompt.
  ([#36](https://github.com/michaelx1993/loopx/pull/36),
  [#37](https://github.com/michaelx1993/loopx/pull/37))
- `install.sh`, a curl-pipeable installer for the wheel of the latest
  GitHub release; see Changed for its source and what it does when that
  release has no wheel.
  ([#32](https://github.com/michaelx1993/loopx/pull/32),
  [#34](https://github.com/michaelx1993/loopx/pull/34))

### Changed

- Development moves to `foolzzz/looper`, after GitHub disabled Actions on
  `foolzzz/loopx`. Install and update (`install.sh`, `loopx update apply`,
  the doctor hint and the onboarding source) now come from `foolzzz/looper`
  releases, the project URLs and the first-run issue link point there, and the
  install docs clone `foolzzz/looper`. Links to earlier pull requests and
  issues keep pointing at `foolzzz/loopx`, where they live.
- Releases are published by GitHub Actions when a `vX.Y.Z` tag is pushed
  (`.github/workflows/release.yml`); nothing is built or uploaded locally. The
  release pull request commits the exact body as `docs/releases/vX.Y.Z.md` and
  its optional-capability surfaces as `docs/releases/vX.Y.Z.surfaces`. The
  workflow checks the tag against `main` and the package version, validates
  the body, builds the Chat bundle and the dashboard, runs the wheel smoke
  against a PostgreSQL service, builds the wheel and publishes the release
  through a draft, so the latest release always carries its wheel.
- A release wheel runs `loopx serve`. It now carries `loopx/db/schema.sql`
  and the agent dashboard, staged into `loopx/web/dashboard` by
  `scripts/stage-dashboard.sh`; before, an installed wheel failed at startup
  with no schema and had no dashboard. A checkout still serves its own
  `web/dist`. `examples/release/agent-serve-wheel-smoke.py` builds the wheel
  from a clean copy, installs it and runs the installed `loopx serve`, and
  the release steps attach that wheel to every GitHub release.
- Install and update use this fork, `foolzzz/loopx`, instead of
  `michaelx1993/loopx` or upstream: `install.sh`, the no-clone installer URL
  (`https://raw.githubusercontent.com/foolzzz/loopx/main/install.sh`), the
  default repository of `loopx update` and of the archive installer, and the
  repair commands that doctor and bootstrap print. Behavior change: when the
  latest `foolzzz/loopx` release has no wheel asset, a pip or pipx
  `loopx update apply` no longer falls back to the PyPI `loopx` package, which
  is a different (upstream) distribution. It installs nothing, fails, and says
  to install from a release tag (`git clone https://github.com/foolzzz/loopx.git
  && cd loopx && git checkout vX.Y.Z`, then `uv sync`) or to wait for a release
  with a wheel; it fails the same way when the release cannot be read.
  `install.sh` gives the same guidance (it used to report a network error).
  Doctor now names `loopx update apply`, not `pip install --upgrade loopx`, as
  a pip installation's upgrade command, and the Codex CLI install preflight
  runs the no-clone installer without trying PyPI first. `foolzzz/loopx`
  releases carry a wheel from v2.5.0 on. `loopx commands` and `man loopx` now
  list `loopx init` and `loopx serve`.
- Security: the agent HTTP API no longer accepts requests from other web
  pages. It sent `Access-Control-Allow-Origin: *` and approved every preflight,
  so any page open in the browser could create and start a task, whose Workers
  run Claude with every permission, or read chat and run history. A request
  whose `Origin` is not the server's own now gets 403, no response carries CORS
  headers, and on a loopback address the `Host` must be a loopback name
  (against DNS rebinding). curl, the CLI and the Vite dev proxy are unaffected.
- The README describes the agent system: architecture, quick start with
  PostgreSQL, HTTP API, configuration and task lifecycle.
  `docs/architecture/agent-system.md` covers the tiers, message bus,
  persistence, dashboard and API.
  ([#54](https://github.com/michaelx1993/loopx/pull/54),
  [#58](https://github.com/michaelx1993/loopx/pull/58))
- Every agent task belongs to exactly one project. A project has a name
  (unique ignoring case), a description and an optional default directory.
  `GET`/`POST /api/projects` and `PUT`/`DELETE /api/projects/{id}` manage
  projects and report each one's task and active counts; a taken name is 409,
  and so is deleting a project that still has tasks. `POST /api/tasks/create`
  now requires exactly one of `project_id` and `project` (a new project,
  created in the same transaction as the task); a request with neither is
  refused. A task runs in the `work_dir` it is given, else its project's
  default directory, and is refused when neither exists; there is still no
  global default. `PUT /api/tasks/<id>/project` moves a task whatever its
  status, `GET /api/tasks?project_id=<id>` lists one project's tasks, and task
  rows and detail carry `project_id` and `project_name`. In chat, each message
  the Manager sends to Claude starts with the project list, and the task JSON
  gains `"project"`. The Manager matches it to an existing project ignoring
  case, creates the project (with the task's directory as its default) when
  the name is new, and asks when it is missing. The rule appended to the
  Manager's system prompt changes, so a running Manager restarts its Claude
  once, resuming the session. On first start, existing tasks get one project
  per directory, named after its last path component (`default` for none; a
  later clash gets `-2`, `-3`, ...). A queued task request from before this
  change, replayed from the bus journal, is dropped with an error log.
  The dashboard lists projects in the sidebar (click one to filter the Tasks
  page), filters, edits and deletes projects on the Tasks page, picks or
  creates a task's project in the new-task form, and moves a task between
  projects from its detail view.
- The Manager keeps one Claude process running instead of starting `claude`
  for every chat message. The process starts on the first message with
  `--input-format stream-json` and no prompt argument; each message is one
  user turn on its stdin and still one Runs record, whose cost is that turn's
  share (Claude reports the process's running total). A later message no
  longer pays Claude's start-up time. When Claude exits, or the Manager's
  system prompt changes, the next message starts a new process with
  `--resume` on the saved session. A message whose turn ends because Claude
  exited is answered with an error, as before. Stopping the Manager closes
  Claude's stdin and kills it after 5 s.
- The Chat page lists every agent, finished ones included: the Manager, then
  for each of the 30 most recent tasks its Planner and the Worker (and
  Reviewer) of each step. Selecting a Worker or Reviewer shows its Claude runs
  read-only; an ended task's Planner shows its thread and activity read-only.
  `GET /api/chat/targets` returns this list with `can_send`; only the Manager
  and a running task's Planner take messages. Reviewer runs are now filed under
  their task, and every Worker/Reviewer run records the step it served
  (`metadata.step_id`).
- Workers read Claude's input as stream-json: the prompt goes on stdin, which
  stays open until the result. A chat message to a task's Planner reaches the
  running Worker as its next user turn (`WORKER_INPUT` /
  `WORKER_INPUT_RESULT`) instead of waiting as a new step; it becomes a step only
  when no Worker is running. The history page shows these user turns.
- The agent history page shows live thinking progress (`thinking · ~N tokens`),
  hooks, background tasks, rate limits and any other stream event, instead of
  hiding everything but text and tools. Claude's per-second `thinking_tokens`
  events are stored as one row per thinking phase, updated in place, instead of
  one row per second.
- Agent workers apply the `worker` row of `agent_configs` that the dashboard
  Agents page edits, read for every run. `timeout_seconds` limits one worker
  run's total time (0 = no limit); output does not extend it. The default
  rises from 600 s to 86400 s, and on startup a worker row still at the old
  seeded 600 moves to 86400; any other value stays. Before, the limit was a
  hard-coded 600 s and the field had no effect. A run over the limit fails
  with `Claude ran longer than the N s limit (timeout_seconds)` instead of
  `worker timeout`. `max_turns` above 0 passes `--max-turns`; 0 sets no limit
  (it was always 50). Workers run Claude with `--include-partial-messages`,
  so thinking keeps the run's heartbeat current.
- Agent tasks run in an explicit work directory (`work_dir`). There is no default.
  Creating a task requires one (absolute or `~/...`), and a task without one
  cannot start. The Manager takes it from the conversation or asks for it, and
  the Worker creates it if missing. The second `project_root` field, which the
  dashboard never set (so its Work Directory had no effect and dashboard tasks
  failed to start), is folded into `work_dir` and dropped.
- The dashboard has an agent history page (`#history/<agent>`). It is opened
  from History on each Agent Timeline row, from the Agents page's new Runs tab
  and from the Chat page. It shows each Claude run's launch command, full
  transcript and activity, live while the run is going, and flags a run with
  no output for 2 minutes. Selecting a Planner in Chat shows its activity. A
  run's record now carries a heartbeat (`last_output_at`).
  `/api/llm-records` takes a `role` filter. The empty `/api/agents/:id/sessions`
  endpoints are removed.
- Every Claude run of the agent system (Manager, Worker, reviewer) is recorded
  the same way in `llm_records`. The record opens as `running` with the full
  launch command and working directory. It receives each stream-json event as
  it arrives in the new `llm_record_events` table, including assistant text,
  thinking, tool calls with their input, tool results and the result; partial
  text deltas are not stored. It closes with status, model, tokens, cost and
  duration. `GET /api/llm-records/:id` and `GET /api/llm-records/:id/events?after=N`
  read them back.
- The agent Chat streams the Manager's reply as Claude writes it
  (`--include-partial-messages`) instead of showing it all at once. Output
  from Claude subagents is no longer mixed into the reply.
- `loopx serve` no longer accepts `--enable-telegram`, `--enable-lark` or
  `--lark-app-id`; the flags had no effect. Telegram and Lark are built in and
  are enabled and configured on the dashboard Settings page, which saves them
  in `channel_configs`; the server reads them at startup.
  `python-telegram-bot` is now a default dependency. The Telegram allowlist
  edited in Settings now applies, and a malformed list keeps Telegram off. A
  channel that fails to start is logged and no longer stops the server.
- Agent workers now fail closed. A step completes only when Claude's run
  succeeds (a max-turns stop is a failure) and its final JSON report says
  `completed`. The files listed in `changed_files` must exist, and those in the
  new `deleted_files` must be gone. Prose without a report, an unknown status,
  and a report that does not match the files all fail the step with a
  reason. A reported failure is no longer counted as completed. Reviewers
  must return a boolean `passed`.

### Fixed

- Claude runs recorded before run status existed no longer all show as
  `completed`; those that recorded an error are marked `failed` (one-time
  migration).
- Agent replies reach each channel once. The channel registry re-routed every
  reply and status update by its origin channel, while the channel adapter also
  delivered it from its own queue. Web chat events arrived twice, and Telegram
  and Lark could post replies twice. Manager progress updates are now addressed
  to the channel instead of the TaskRouter.
- The agent message bus no longer replays a previous run's messages for Planners
  and Workers on restart. Their tasks are stopped at startup, and replaying could
  re-run their work. Work the WorkerPool takes is now marked delivered, so it no
  longer piles up in the journal, and the journal is compacted at startup.
- The agent Chat's Manager answers every message again. Claude's stream-json
  lines over 64 KiB (its init line lists every tool and skill) made it fail
  silently and left the chat waiting. The Manager and workers now read
  Claude's output with no line-length limit. A failed or empty Claude run now
  returns an error reply, and the Claude process is stopped.
- The source path-literal regression guard now decodes JS/TS, shell ANSI-C and
  PowerShell escapes, folds Python/JS constant additions and joins shell word
  parts. PowerShell expressions remain unevaluated. Decoded
  per-file/value budgets still reject new values, duplicates and moved literals;
  existing test, prose and path-owner exclusions remain unchanged.

### Removed

- Removed about 49,000 lines in 150 test, smoke and example files outside
  the agent control-plane pipeline: the semantic vocabulary, benchmark,
  showcase, content-ops, Reward Memory, finance and OpenViking extension,
  Developer Book, documentation governance, experiment and canary meta-check
  suites, including `examples/repository-hygiene-smoke.py`,
  `examples/docs-governance-smoke.py` and
  `examples/dev-book-publication-smoke.py`. The product code they covered
  remains. The removal also took out guards added earlier in this range:
  `tests/architecture/test_cli_command_module_ownership.py`, the
  path-literal budget in `tests/architecture/test_path_literal_regression.py`
  and the per-module checks in `tests/canary/test_maintainability_ratchet.py`.
  2.5.0 ships without them, although entries in this release describe the
  first two. ([#31](https://github.com/michaelx1993/loopx/pull/31))
- Retired the Release Artifacts workflow, its package identity/checksum script,
  and workflow-only validation. Automatic wheel/sdist asset upload, package
  attestations, and optional PyPI publication are no longer provided. Installed
  Chat wheel/sdist HTTP and browser validation now run in the existing frontend
  qualification CI; local release readiness remains available.
- Retired the scheduled Update Notes workflow, draft generator, generator-only
  smoke, and automation guide. Historical notes and their public-boundary smoke
  remain available.
- Removed the native desktop client, Tauri shell, signed update/repair/rollback
  UI, desktop release workflows, and their bundling, signing, feed, and validation
  helpers. Use `loopx dashboard` for the browser/PWA workspace; Settings and
  Goal navigation remain available.
- **Wire change:** `loopx doctor` no longer returns `desktop_installation` or
  the `desktop_app_runtime_pairing` check. CLI installation, release provenance,
  freshness, and managed-service diagnostics remain supported.
- Removed the repository benchmark workspace, legacy benchmark archive and
  frozen experiment snapshots, with their archive-only tests and path exclusions.
  Canary plan selection no longer emits `active_scan_changed_files` or
  `excluded_changed_files`; `changed_files` is the sole file selector.
- Removed the SWE-Marathon, LHTB and DeepSWE public research pages, homepage
  research cards, study metadata and share-bundle exports without redirects.
  The provider-neutral benchmark toolkit, CLI and managed skill remain available.
- Removed OpenCode (including OpenCode 2), Kiro CLI, Gemini CLI, and Cline
  host integrations: activation profiles and aliases, goal bridge/worker,
  Chat endpoint, installer targets, command packs, and project-skill surfaces.
  Removed `opencode2-goal-worker`, `--with-goal-bridge`, `--opencode-home`,
  `--gemini-home`, and Chat/Dashboard `--kiro-cli-bin`. The default slash-command
  installation now targets Codex and Claude Code only. Codex CLI/app-server,
  Claude Code, Cursor Agent, Pi, dsh, Ark and custom runner routes remain.
- Removed the implicit OpenCode connector for visible `generic-cli` host-mode
  plans. A generic visible identity now fails closed; explicit Pi still uses
  `pi_goal_loop` with the generic-cli Turn adapter.
- Removed the automated Frontstage Pages workflow, its GitHub stargazer-history
  fetch/render helpers, the README star-history image, and workflow-only smokes.
  Presentation sources, local builds, static exports, and browser validation
  remain available; hosted Pages publication is no longer a repository check.

- Removed the unused synthetic `loopx.visible_governance` projection and its
  dedicated smoke. It had no product or CLI consumer; existing status, quota,
  task-lease, and decision-scope contracts remain unchanged.
- Removed the bundled Doubao model-behavior actors and live qualification
  commands, including Claude/Doubao and host-prompt probes. Provider-neutral
  packet/oracle tests and real CLI/shell regressions remain.
- Removed `doubao_actual_default` from the exact release qualification
  manifest's required receipt set and summary schemas; the remaining release
  checks still fail closed. Retired receipts are rejected as unknown ids.
- Removed the computer-use runtime protocol, schemas, independent validator,
  fixture smoke, catalog references, and canary registration.

- Removed duplicate project-state and Codex-home path construction from runtime,
  CLI, Chat, Lark and installation readback consumers. They use `loopx.paths`
  without changing path layout, environment precedence or explicit overrides.
  A source-level pytest budget prevents new raw path literals outside that owner.
- Removed the source-checkout `demo/` workspace and research/visible-agent
  launchers, together with their dedicated validation and documentation.
- Retired the `loopx auto-research` and `loopx multi-agent` command trees,
  including installed-build stubs; both now fail as unknown commands. Core
  collaboration, `loopx workspace`, and `loopx deepresearch` remain available.
- Replaced the standalone CLI module size and command ownership smoke with
  `tests/architecture/test_cli_command_module_ownership.py`, collected by
  pytest. Existing line budgets and registration ownership assertions are
  unchanged.
- Removed the retired `local_authority_shadow` post-commit observation feature:
  its Goal settings/catalog entry, `--local-authority-shadow-file` and
  `--clear-local-authority-shadow` options, the `.record` runtime method, and
  historical observation reads. Configuration summaries no longer contain
  `local_authority_shadow`; state migration no longer returns
  `authority_shadow_seeds`. Existing observation files are left untouched.
- Removed the `authority-shadow` CLI. Transaction-bound outbox recovery and
  status now use `coordination-shadow drain` and `coordination-shadow status`.
  These responses use `loopx_coordination_shadow_io_cli_v0` and omit the retired
  `historical_only` field; status `config` reports active runtime-shadow settings.
  Active runtime-shadow capture, qualification, promotion, provider defaults,
  transaction schemas and persisted lineage identities are unchanged.

## [2.1.0] - 2026-10-07

### Changed

- Retired the Full Public Smokes GitHub workflow and its workflow-only smoke.
  Full public sweeps and compact health reports remain available through
  explicit CLI runs; CI no longer aggregates receipts from a skipped job.

- **Monitor timestamps use a stable cross-language ISO grammar.** Python and
  TypeScript retain reduced-time fractional seconds (`T00.1`), reject hour 24
  and UTC year overflow, and preserve exact microsecond ordering independently
  of the host Python minor version. Monitor schedule generation now uses this
  same codec instead of JavaScript's permissive date parser. Focused CI covers
  Python 3.11 and 3.14.

- **The retired App scheduler contract has been removed from the typed core.**
  This is a breaking wire and CLI cleanup with no compatibility aliases.
  - Runtime profile enum values `codex_app_heartbeat` and `trae_app`, and host
    surface values `codex_app` and `trae_app`, are no longer accepted.
  - `quota should-run --codex-app`, `heartbeat-prompt --trae_app`,
    `--codex-app-current-rrule`, and `--app-automation-current-rrule` have been
    removed.
  - Scheduler output no longer emits `codex_app`, `app_automation`,
    App-applicability placeholders, RRULE recommendations, cadence guarantees,
    stateful App backoff, or App pause/delete host actions.
  - The App-specific settlement plan/source is removed. Generic CLI callers
    retain provider-neutral, turn-scoped settlement and must provide an explicit
    turn identity. Host-specific scheduler mutation remains provider-owned.
- **LoopX state no longer lives under Codex's directory.** This is a breaking
  path change with no migration.
  - The global runtime root moves from `~/.codex/loopx` to `~/.loopx`. It
    holds the global registry (`registry.global.json`), `providers.yaml`,
    `agents/`, `dispatch/`, `chat/`, per-goal runtime state under `goals/`,
    backups and extension state.
  - Project goal state moves from `<project>/.codex/goals/<goal>/` to
    `<project>/.loopx/goals/<goal>/`, next to the project's `registry.json`
    and `agents/`. A project now only needs `.loopx/` (and `.local/`) ignored
    by Git.
  - LoopX does not read, fall back to or migrate the old directories, and
    `loopx backup-state` and the orphaned-goal-state check no longer look at
    `.codex/goals`. To keep existing state, stop LoopX and move it by hand:
    `~/.codex/loopx` to `~/.loopx`, and each project's `.codex/goals/` to
    `.loopx/goals/`. A registry entry whose `state_file` names an explicit
    path keeps using that path. Codex's own files (`~/.codex/config.toml`,
    `~/.codex/skills`, `CODEX_HOME`) are unchanged.
- **`LOOPX_RUNTIME_ROOT` sets the default runtime root through one
  resolver.** Before, only a few call sites read it. Now every LoopX command,
  module and script that needs a runtime root and is given none reads it
  through `loopx.paths.default_runtime_root()`, at the moment the root is
  used. `--runtime-root` and a registry's `common_runtime_root` still take
  precedence. An unset or blank value means `~/.loopx`. A relative value is
  made absolute against the current directory.
  - Commands that LoopX renders for another shell (agent prompts and SSH
    commands) name the global registry as
    `"${LOOPX_RUNTIME_ROOT:-$HOME/.loopx}/registry.global.json"`. The shell
    that runs the command expands it, so a relative value resolves against
    that shell's working directory, and whitespace is not trimmed.
  - The macOS dashboard launch agents resolve the registry and runtime root
    with the same resolver at install time. When `LOOPX_RUNTIME_ROOT` is set,
    they export it to both services.
  - Lark consumer leases are machine-scoped. They live under the default
    runtime root (`LOOPX_RUNTIME_ROOT` or `~/.loopx`), whatever a service's
    `--runtime-root`, so one bot App has one consumer per machine.
  - Exceptions: the KunlunCode goal mode and the benchmark runner keep their
    own path literals. Both are being removed.
- **Reward Memory refresh outcome candidates are host-neutral.** New candidate
  responses and private sidecars use the `refresh_outcome_candidate` schema,
  storage path and receipt names instead of `codex_app_outcome`. Existing
  sidecars with the old Codex App schema and storage path remain readable, but
  every new write uses the new names.

### Fixed

- **Concurrent release smoke cleans up installer process trees.** Timeout,
  assertion and spawn failures now stop all started installers and their
  children before temporary state is removed. Promotion checks and their
  existing wait budgets remain unchanged.
- **Default promotion serializes Chat bundle preparation.** The existing
  install guard is acquired before rebuilding or carrying forward checkout
  assets, preventing concurrent installers from replacing the same bundle.
  Canary-only installation keeps its existing path without this guard.
- **Global manager CLI errors stay public-safe.** `global-gates`, `global-todos`
  and `global-risks` now reach their command-local error handlers when the
  registry is unavailable or invalid, returning JSON or Markdown errors with
  local paths redacted instead of an unhandled traceback.
- **Global registry permission failures remain structured.** Sync now reports
  `write_denied` with repair guidance when acquiring the cross-runtime registry
  lock is denied, including a lock-only permission failure. Successful syncs
  retain the same locked source refresh and registry transaction. `connect`
  and `register-agent` acquire that fence before committing local state and
  reuse it through synchronization, so denied locks leave source state intact.
- **Native Codex benchmark receipt identity.** The
  `loopx_native_codex_goal_profile_v1` receipt replaces v0 `host_surface` with
  separate `experiment_arm`, `runtime_profile`, and `execution_host` fields.
  The historical `ssh-goal` arm now records `codex_cli` and
  `codex-app-server` without conflating the runtime contract with its transport.
- **HOME-rooted Goal state no longer overlaps machine runtime state.** When a
  project root and runtime root would both use `<home>/.loopx/goals`, newly
  bootstrapped Goals store their project-owned state under
  `<home>/.loopx/project-goals` instead. Uninstalling a Goal created with the
  old overlapping layout and `--archive-state` now archives only its
  `ACTIVE_GOAL_STATE.md`; runtime-owned receipts and other files remain in the
  runtime Goal directory.
- **Goals without a code repository.** A goal created with `loopx goal
  create` and no `--repo` now runs under the dispatcher. Before, every
  developer and acceptor Turn on a todo without `task_repositories` failed
  its writeback ("accountable peer delivery must be refreshed from the
  independent git worktree"), in a git project directory or not, and the
  `goal_complete` gate never opened for a project directory that is not a
  git repository.
  - One typed rule decides where a delivery must come from, for both
    refresh-state and the `quota should-run` workspace guard. Under role_v1,
    a developer or acceptor todo that names no repository delivers from the
    goal's project directory. A todo that names a repo is still refused
    there.
  - Because nothing isolates them, the dispatcher runs at most one developer
    or acceptor Turn on such todos per goal. The others skip with
    `project_directory_turn_running`, shown in the pass and in `loopx
    dispatch status`. Orchestrator Turns and Turns on todos with repos are
    unaffected.
  - Push planning reports the implicit repo as `not_a_git_repo` when the
    project directory is not a git repository, or `no_commits` when it has
    no commit yet, skipped like a repo without a remote. The `goal_complete`
    gate uses the same classification, so it lists the directory as local
    only.

  See [Goals without a code repository](https://github.com/foolzzz/looper/blob/a93a851d61530f9feb7e8c262d6a16e07ebe547d/docs/fork/usage.md#goals-without-a-code-repository)
  for what works and the limits: no isolation, no delivery snapshot, no
  merge, no rollback and no push gate. Known limitation: the one-Turn slot
  follows the `turn run-once` process, not its host, and two goals that
  share a project directory are not kept apart.

### Removed

- **v0.1 main/side hierarchy migration.** `configure-goal` no longer accepts
  `--ack-automation-prompt-migration`, and the one-time migration module,
  completion receipt, and migration smoke are removed. Goals that still carry
  `legacy_hierarchy`, `primary_agent`, `side_agent_handoff_agent`,
  `agent_profile_v0`, or profile-level hierarchy policy now fail before
  identity or routing with the rejected field paths and cleanup instructions.
  Current `role_v1` and `peer_v1` goals still require a registered `--agent-id`.

- **Codex App over SSH host surface and implicit Turn creation.** The
  `codex-app-ssh` agent/host surface, `codex_app_ssh` scheduler surface and
  `codex_app_ssh_goal` runtime profile are removed. Native Codex benchmark
  paths now use the supported `codex_cli` profile. The `quota --begin-turn`
  option is also removed; callers that need accountable Turn settlement must
  pass one stable, host-owned `--turn-instance-id` and reuse it on retries.
- **KunlunCode integration.** The `loopx-kunluncode` command and its
  `loopx.kunluncode_goal_mode` package (native Goal Pro controller, managed
  MCP server, outer-controller write guard) are gone, together with the
  `kunluncode` agent type, the `kunluncode` scheduler runtime profile and
  host surface, and the KunlunCode adapter guide. `LOOPX_KUNLUNCODE_OUTER_CONTROLLER`
  no longer has any effect. A persisted scheduler context or `--runtime-profile`
  that still names `kunluncode` is now reported as unsupported.
- **NoKV authority provider candidate.** The Stage 2A NoKV candidate had no
  CLI or runtime entry point and is retired. Removed:
  - the TypeScript `NoKVAuthorityStore` and its JSONL transport, the Python
    `nokv_jsonl_helper`, and the `nokv` provider profile;
  - the `nokv-shadow-provider` and `nokv-authority-store` examples;
  - the NoKV unit, transport and qualification-harness tests and their fake
    SDK fixtures.

  The shared-authority E2E ladder loses its `s0.nokv_live_matrix` and
  `s2a.nokv_live_qualification` rows, the `env:nokv_*` gates, stage `2a`, and
  the `nokv_client_config_sha256` and `nokv_sdk_version` report bindings. Its
  Stage 0 file matrix now runs in-process from
  `loopx/control_plane/testing/authority_e2e_file_matrix.py`. The
  provider-neutral coordination contract probes moved to
  `tests/control_plane/test_coordination_contract_probes.py`. An authority
  archive whose header names `nokv` as its source provider is now rejected.
- **Documentation-text and dead example smokes (developer-facing).** 49
  example files are removed:
  - 25 smokes that only matched document wording, with their two orphaned
    fixtures and `cs-notes-integration.example.md`;
  - 21 smokes and example files that could no longer run or only tested
    their own fixtures. These include the four `/?view=ops` dashboard browser
    smokes, eight transitional `cli-*-command-modularization` shape checks,
    the handoff read-model and protocol-action-packet smokes, and the
    already-failing `todo-index-rollout-status` smoke.

  The canary planner no longer schedules two smokes that did not exist
  (three catalog entries): `worker-bridge-install-contract-smoke.py` and
  `control_plane/run-compaction-readmodel-smoke.py`. The planner smoke now
  checks a selection table and whole-catalog invariants instead of pinning
  individual smoke paths.
- **Example smokes duplicated by pytest or wired only to documents
  (developer-facing).** 37 more example files are removed:
  - 14 smokes whose assertions already live in named pytest tests, with
    their fixtures;
  - the catalog-wired documentation and duplicate smokes, with their fixtures:
    event-store migration bridge, interaction-scheduler authority, local
    state-write correctness contract, review packet, todo-detail cold path,
    global-manager command and rollback-packet protocols, canary promotion
    no-write contract, frontstage rollout projections, host integration
    surface, issue-fix capability guide, the periodic-report set, the
    progress-review sentinel, and the extension placement doc.

  The canary planner, qualification and release profiles, the quality-surface
  catalog, and the `periodic_report` and `progress_review` capability catalog
  entries drop those commands. Where a capability needs a check, it now names
  the equivalent pytest command.
- **Codex App automation tooling (first step of the Codex App and Trae App
  removal).** LoopX no longer reads or edits the Codex App automation store.
  Removed:
  - the `automation-prompts` command;
  - the installed-prompt upgrade that `update --apply` ran after installing.
    `update --apply` now only installs and checks the runtime; its payload no
    longer has `automation_prompt_upgrade` or `upgrade_complete`;
  - the turn-start prompt-upgrade hint;
  - the `loopx-apply-rrule` fallback executable (`scripts/codex_app_apply_rrule.py`),
    the `fallback_hint` it was projected through, and the installer steps
    that installed it. An existing `~/.local/bin/loopx-apply-rrule` link is
    left in place; remove it by hand;
  - reading the installed heartbeat RRULE from `$CODEX_HOME/automations` during
    `quota should-run` and `scheduler-fail-current`;
  - `upgrade-plan`, which only planned Codex App heartbeat prompt upgrades;
  - `backup-state --no-automations` and the `$CODEX_HOME/automations`
    backup target;
  - the Codex App guides and runtime pages outside the pinned dev book.
- **App scheduler ACK and failure follow-up.** LoopX no longer records which
  RRULE a Codex App or Trae App heartbeat applied. Removed:
  - the `quota scheduler-ack`, `scheduler-ack-current` and
    `scheduler-fail-current` commands and their flags (`--surface`,
    `--state-key`, `--applied-rrule`, `--failed-rrule`,
    `--host-match-observed`, `--failure-kind`, `--reset-token`,
    `--identity-signature`, `--use-current-hint`,
    `--scheduler-host-facts-chunk`);
  - `scheduler_hint.app_automation.ack_hint` and `failure_hint`, their
    `scheduler_hint.codex_app` copies and CLI route binding, and the Turn
    envelope's `ack_cli_args` and `*_detail_ref` fields;
  - `ack_cli_args` and `failure_cli_args` in `EffectTurn.next_effect`;
  - the native Node fast path for those commands in the `loopx` launchers
    (`scripts/loopx`, `scripts/loopx.ps1`, the console entry point) and its
    TypeScript transaction;
  - the obsolete App cadence progression/ACK/failure transition runtime,
    failure-cache helpers, canonical enums, and characterization fixtures;
  - the producer of `user_gate_notification_cooldown_v0`, which only fired
    after a failed App cadence update;
  - the `quota_scheduler_ack` run classification. Run rows with it that an
    older release wrote are no longer treated as quota-neutral.

  LoopX no longer reads or writes App scheduler state, so each poll projects
  the App cadence from the profile's initial interval. The App state files
  under `<runtime_root>/goals/<goal>/scheduler-state/<agent>/codex_app-*/` and
  `.../trae_app-*/` are orphaned and can be deleted by hand; there is no
  migration. Keep `scheduler-state/owner-policy-*/`, which holds the
  automation cadence policy. The canary `scheduler-ack-route` surface and
  profile become `scheduler-cadence`.
- **Codex App, Trae App and Codex IDE plugin as onboarding hosts.** LoopX no
  longer onboards or activates these hosts. Removed:
  - the `codex-app`, `trae_app` and `codex-ide-plugin` agent types and their
    aliases (`codex_app`, `codex desktop`, `codex-ide`, `vscode codex` and the
    rest) from `agent-onboard`, `agent-onboard --list-agent-types` and host
    loop activation, with their activation packets and the App-only
    `automation_cadence_json` command;
  - `codex-app`, `trae_app`, `codex-ide-plugin`, `codex-ide` and `chat-box`
    as `start-goal --host-surface`, `bootstrap-command-pack --host-surface`
    and `slash-commands --surface` values. They now fail as unsupported;
  - the guided-start `scheduler_ack_when_needed` step, which only acked an
    App automation RRULE;
  - reading `TRAECLI_THREAD_ID` as the ambient thread id;
  - the `codex_app_loop_surface` and `codex_app_default_heartbeat_cadence`
    fields of the `codex-cli-bootstrap-message` JSON payload;
  - the Codex App host command registry protocol and its smoke, and the Codex
    App plugin plan;
  - the App host rows and instructions in the `/loopx` command, the
    `loopx-project` skill, the goal-start contract, the project prompts,
    getting-started, the newcomer guide and the README host tables.

  Default changes:
  - `bootstrap-command-pack --host-surface` defaults to `codex-cli-tui`
    (was `codex-app`), and a missing host surface resolves to `codex-cli`.
  - Bare `codex`, `openai-codex` and `openai codex` now resolve to
    `codex-cli`. Before, they failed as ambiguous. Bare `cli` is still
    ambiguous.
  - Beginner preset commands pass `--runtime-profile codex_cli` (was
    `codex_app_heartbeat`).

  No migration is provided for removed App host values; bind the thread again
  from a supported host. Codex App over SSH (`codex-app-ssh`) is unchanged.
- **The `heartbeat.bind` typed Chat action.** It only returned a gate asking
  the Codex App host to create a heartbeat automation. Removed with it:
  - `goal.create`'s `heartbeat` parameter, which added the same gate after
    the Goal was created; a preview that still sends it is rejected as an
    unknown parameter;
  - the dashboard's **Set up Heartbeat** Goal action, its Goal Heartbeat
    schedule rows and drawer, and their strings.

  In a Goal, a request to keep the Goal moving (for example, "keep this Goal
   moving every day") now goes to the selected Agent in Chat. It no longer
   opens a typed preview or becomes a scheduled check. Bounded recurring checks
   continue to use `monitor.create` and `monitor.update`.

## [2.0.0] - 2026-09-29 - Fork v0: role-based multi-agent orchestration

Covers the fork's first round, 2026-09-25 to 2026-09-28 (PRs #1 to #29,
136 non-merge commits), and the fixes that followed it.

### Highlights

- **The orchestrator role.** In upstream `peer_v1`, every worker agent plans,
  decomposes and claims work for itself, and a hash picks who owns a replan.
  The fork adds the `role_v1` runtime model, which has three registered roles:
  - at most one **orchestrator** per goal. It clarifies requirements with
    you, plans, owns the acceptance criteria, answers escalations, and is
    the only role-assigned agent that opens user gates;
  - **developers**, which implement todos;
  - **acceptors**, which only review.

  `role_v1` is the default for new goals.
- **A resident dispatcher.** `loopx dispatch serve` launches role Turns when
  state changes and on a periodic tick. It only schedules: every write still
  goes through the existing CLI and kernel contracts.
- **You talk to the orchestrator through gates.** Every user gate has a
  discussion thread. The initial plan arrives as a plan card that you
  approve, and so does an agent's later change to a todo's acceptance
  criteria. `loopx goal create` turns a requirements document into a running
  goal.
- **Review before merge.** A delivery that requires acceptance moves to the
  new `in_review` status. By default, that is developer implementation work
  on a goal that has an acceptor. An acceptor then accepts, rejects or
  blocks it. Accepted work merges atomically across the todo's repos. The
  second rejection of a todo escalates it to the orchestrator.
- The fork also adds multi-repo git workspaces, a push gate, a goal-complete
  gate, per-Turn cost accounting with optional budgets, and a role board in
  the dashboard.
- Two end-to-end pilots on real models validated the full loop
  ([pilot v0](https://github.com/foolzzz/looper/blob/a93a851d61530f9feb7e8c262d6a16e07ebe547d/docs/fork/e2e-pilot-report-v0.md),
  [pilot v1](https://github.com/foolzzz/looper/blob/a93a851d61530f9feb7e8c262d6a16e07ebe547d/docs/fork/e2e-pilot-report-v1.md)).

### Added

#### Roles and the orchestrator (#4, #7, #27)

- **Roles in the registry.** `coordination.agent_model` is `role_v1` or
  `peer_v1`. `coordination.agent_roles` maps each registered agent to
  `orchestrator`, `developer` or `acceptor`, and a goal has at most one
  orchestrator. Set them with:
  - `loopx register-agent --role ROLE`;
  - `loopx configure-goal --agent-role ID=ROLE`, `--clear-agent-role ID` or
    `--agent-model role_v1|peer_v1`.
- **Role fields in the todo contract.** The contract gains `required_role`,
  `requires_acceptance`, `acceptor_agent`, `reject_count` and
  `task_repositories`, followed later by `delivered_by`, `review_feedback` and
  `acceptance_criteria`. The matching flags:
  - `loopx todo add` and `loopx todo update` take `--required-role`,
    `--requires-acceptance`, `--acceptor-agent`, `--reject-count`,
    `--task-repo` and `--acceptance-criteria`.
  - Only `loopx todo update` takes `--review-feedback` and the clear flags:
    `--clear-required-role`, `--clear-acceptor-agent`, `--clear-task-repos`,
    `--clear-acceptance-criteria` and `--clear-review-feedback`.
- **Role-aware selection.** An agent with a registered role only receives
  todos whose effective role matches its own. An agent without a role keeps
  the flat peer routing. User gates, blockers and planning work belong to the
  orchestrator, so it never receives implementation work. An acceptor
  receives the `in_review` todos it is the resolved acceptor for, and todos
  tagged `required_role=acceptor`.
- **Replan routing.** Replan obligations go to the goal's orchestrator
  instead of the owner that the sha256 peer hash picks.
- **Only the orchestrator opens user gates (#7).** Under role_v1, agents with
  the developer or acceptor role raise `blocker` todos instead. The
  orchestrator answers them itself, or turns them into a gate with options
  and a recommendation. Agents without a role keep the upstream behavior.
- **Less orchestrator overhead (decision 43, #27).** LoopX now completes pure
  bookkeeping without a model Turn: the planning todo once its plan is
  applied, an escalation whose todo is already done, and a gate-reply action
  todo whose gates were already answered. Every claude-code orchestrator Turn
  also starts from a bounded goal state digest (at most 20,000 characters),
  so it needs fewer CLI calls to discover state.

#### Dispatcher (#6, #14, #23, #24)

- **`loopx dispatch serve | status | launchd-plist`.** For each goal and
  agent, a pass asks LoopX's `should-run` whether the agent has work. It then
  applies slots, auth preflight and backoff, and launches
  `loopx turn run-once` with the agent's host flags.
  - Slots: the orchestrator is serial per goal. Developers and acceptors run
    up to their `max_concurrency`, and every Turn counts against a
    machine-wide `--max-global`.
  - Only one dispatcher runs per runtime root. It holds a `flock`, and a
    second one exits with code 3.
  - `launchd-plist` prints a `KeepAlive` job for macOS and installs nothing.
- **Per-todo Turn lanes (decision 32, #14).** One developer can work on
  several todos of the same goal in parallel. A single todo never has two
  Turns at once.
- **Failure handling.**
  - A provider that hits rate limits or its quota backs off on its own:
    60 s, then doubling, capped at 6 h.
  - A todo whose Turns keep failing backs off exponentially.
  - A crashed Turn is replayed with the same Turn identity, so it never
    settles twice.
  - A Turn whose settlement ran out of retries is resumed from its journal
    without calling the host again (#17).
- **Orchestrator action todos.** When the orchestrator has work that no todo
  carries, such as a gate reply, the dispatcher opens one action todo. It
  retires an action todo whose Turns keep failing, and opens a repeat-limit
  gate (#23).
- **Idle heartbeat (#24).** An idle dispatcher prints a heartbeat line every
  `--idle-heartbeat-seconds` (default 900), so it no longer looks dead.
- **System gates.** LoopX itself opens these gates, each through the normal
  Todo API: re-login needed, long provider cooldown, orchestrator repeat
  limit, `acceptor_blocked`, `push_request`, `budget_exhausted` and
  `goal_complete`.

#### Gate threads, plan cards and goal intake (#2, #7, #20)

- **Gate threads.** `loopx gate reply | show | list | resolve`. Every user
  gate has an append-only discussion thread with an awaiting state
  (`awaiting_user` or `awaiting_orchestrator`). Your reply wakes the
  orchestrator, and replying never closes a gate.
- **Plan cards.** `loopx plan propose | show | list | apply`.
  - The orchestrator proposes a plan as JSON: its todos, roles, repos,
    dependencies, acceptance criteria and validation commands.
  - The plan waits on a `plan_approval` gate. The orchestrator revises it in
    place with `--revise`.
  - On approval, LoopX creates the plan's todos, and dependent todos start
    `deferred`. A Markdown goal writes them all in one locked write. A
    canonical goal creates them in order with idempotent operation ids, so an
    interrupted apply resumes without duplicating todos.
- **Criteria changes (decision 40, #20).** A plan card can carry
  `criteria_changes` for existing todos. You see the old and new criteria side
  by side. While the change is pending, the acceptor does not review the
  affected todo.
- **Goal intake.** `loopx goal create --project STATE_HOME --goal-id G
  --doc req.md --repo NAME=PATH --agent ID=ROLE` does the whole setup:
  - bootstraps the goal;
  - registers the requirements doc as an authority source;
  - registers the agents, their roles and the repos;
  - adds the orchestrator's first planning todo.
- **Web gate decisions (#2).** The dashboard's `gate.resolve` now applies
  through the CLI decision path. It supports approve, reject and cancel with
  an optional note (at most 600 characters), and shows a readback afterwards.
  On `acceptor_blocked`, `budget_exhausted` and `goal_complete` gates, each
  button names the option it submits, such as "Approve (raise_budget)", and
  only the options the gate lists are offered.
- **Web discussion panel.** The gate drawer lists the thread and has a reply
  box. Two loopback-only endpoints back it: `GET /api/chat/gate-thread` and
  `POST /api/chat/gate-thread/reply`.

#### Acceptance flow (#8, #11, #13, #16)

- **The `in_review` status.** On a role_v1 goal that has registered roles,
  completing an open agent todo that requires acceptance does not mark it
  done. A goal without roles, and user todos, keep the direct completion.
  Which todos require it:
  - with `requires_acceptance=true`, always;
  - with `requires_acceptance=false`, never;
  - without the flag, only a developer advancement todo, and only when the
    goal has an acceptor: a bound `acceptor_agent`, or a `role=acceptor`
    agent.

  LoopX first runs the todo's declared validation command, then moves the
  todo to `in_review`. It records who delivered it and, for a todo with
  repos, the commit it delivered in each repo (`delivered_shas`).
- **Verdicts.** `loopx todo accept | reject | block-review`. An acceptor's
  Turn result maps to the same verdicts:

  | Turn result | verdict |
  |---|---|
  | `validated_completion` | accept |
  | `repair_required` with a summary | reject |
  | `user_action_required` | blocked |

  - Accept completes the todo. For a todo with repos, it merges first and
    completes the todo only after the merge.
  - Reject reopens the todo for the same developer. The feedback is required,
    and the prompt asks it to name each failed criterion.
  - The second rejection blocks the todo and opens an escalation todo for
    the orchestrator.
- **Per-todo acceptance criteria (G2, #11).** The criteria live in a field
  that only the orchestrator, or the owner without an `--agent-id`, writes.
  Agents without a registered role keep the upstream behavior. Developer and
  acceptor Turns see the criteria every time. Rework instructions go to
  `review_feedback`.
- **Acceptor isolation (G12, #13).** For a todo with `task_repositories`:
  - the acceptor reviews in a throwaway detached checkout of the delivered
    commit, never in the developer's worktree;
  - the merge takes exactly the delivered commit, and a branch that moved
    after delivery blocks the merge;
  - changes the acceptor makes to its checkout are detected, recorded and
    discarded.

  A todo without repos is reviewed in the goal project, as before, and has
  no merge. By default the acceptor runs without a sandbox, so it can build
  and test.
- **The `acceptor_blocked` gate.** When the acceptor cannot review, for
  example because tooling is broken, you resolve the gate with one option:
  `retry_acceptance`, `accept_manually`, `return_to_developer` or
  `cancel_todo`.
- **Dependency release and supersession (decision 37, #16).**
  - On a role_v1 goal, a dependency that requires acceptance releases its
    dependents only once it is accepted. Accepting a todo with repos merges
    it first.
  - To replace or split a todo, run
    `loopx todo supersede --goal-id G --todo-id OLD --by NEW[,NEW2]`. This
    rewires the dependents, and a superseded todo never counts as done.
  - `loopx todo list` explains why a deferred todo still waits
    (`dependency_waits`).

#### Git workspaces, merge and push (#1, #12, #19, #25)

- **Goal repos.** Declare a goal's repos with `loopx configure-goal --repo
  NAME=PATH[,default_branch=B][,merge_target=main|task_branch][,task_branch=B]`.
  A goal without a repo list keeps its legacy single `repo`, which acts as the
  repo `main`.
- **Workspaces.** `loopx workspace prepare | status | merge | cleanup`. A
  todo gets one worktree per selected repo, all on the branch
  `loopx/<goal>/<todo>`. A manual command selects the repos given with
  `--repo NAME`, else the todo's `task_repositories`, else every goal repo.
  The dispatcher prepares workspaces only for todos that name repos.
  - The merge is atomic across the todo's repos: if any repo fails, none is
    merged.
  - Each repo with changes gets a no-ff merge commit with `LoopX-Goal` and
    `LoopX-Todo` trailers.
  - Each repo's merge target is its default branch (`merge_target=main`, the
    default) or a task branch (`merge_target=task_branch`, named
    `loopx-task/<goal>` unless `task_branch` is set).
- **Delivery identity (decision 29, #12).** A multi-repo Turn settles against
  a todo workspace identity. A repo without `origin` gets a local `repo_id`,
  so it works without a fake remote.
- **Push gate (decision 38, #19).** Once all of a goal's work is merged and a
  merge target has goal commits that its remote lacks, one `push_request`
  gate lists them per repo. A repo without a remote is skipped, and a goal
  whose repos are all local opens no gate.
  - Approving it pushes each merge target. It never force-pushes.
  - The orchestrator or you can ask for the gate earlier with
    `loopx goal request-push`.
  - An optional `on_push_command`, such as `gh pr create --fill`, runs after
    each successful push.
- **Goal-complete gate (decision 42, #25).** A finished goal gets one
  deterministic `goal_complete` gate, with no model Turn. It shows the merges,
  the push results, the review counts and the cost. Its options are
  `close_goal`, `add_work` and `leave_open`.

#### Agent and provider configuration, Turn hosts (#3)

- **Provider config.** `<runtime-root>/providers.yaml` defines providers of
  kind `anthropic`, `openai`, `openai-compatible` or `codex-cpa`. Auth is
  `api_key`, `oauth_cli` or `oauth_token`. A provider names an env var, a
  keychain entry or a CLI login, and LoopX refuses secret values in the
  file.
- **Agent config.** Each agent has a file at `<runtime-root>/agents/<id>.yaml`.
  A project can override it field by field in `.loopx/agents/<id>.yaml`. The
  file sets the role, runtime, provider, model, effort, system prompt,
  permission or sandbox mode, `max_concurrency` and extra args.
- **Inspection and preflight.** `loopx agent list | show | validate` and
  `loopx provider list | check`. Before the first launch, the dispatcher runs
  an auth preflight for each agent.
- **The `claude-code` Turn host.** `loopx turn run-once --host claude-code`
  takes `--claude-model`, `--claude-permission-mode`, `--claude-effort`,
  `--claude-system-prompt-file`, `--claude-extra-arg`, `--claude-provider` and
  `--claude-bin`. Each Turn is a fresh `claude -p` session.
- **codex-cli config overrides.** codex-cli gains `--codex-config KEY=VALUE`,
  which is passed through as `-c`, and `--codex-provider NAME`, which expands
  a provider from `providers.yaml`. This is how you use CPA.

#### Usage and budget (#15, #22, #24)

- **Turn usage.** Every claude-code and codex-cli Turn records a `turn_usage`
  block: tokens, cost and host steps when the host reports them, and the
  duration. A Turn that times out or crashes without host accounting records
  its duration only. A crash before the ledger write is recorded when the
  Turn is replayed. The rows go to an append-only
  `<runtime-root>/goals/<goal>/usage.jsonl`.
- **Estimated pricing.** A provider can declare a `pricing` table, which
  estimates the cost of hosts that report no USD, such as Codex through CPA.
- **Reports.** `loopx usage report [--by role|agent|goal|todo|model|day]` shows
  agent-hours, cost and Turns. It also shows the cost per accepted todo, with
  and without the orchestrator's share. The status projection carries the same
  metrics as `turn_usage_summary`, over the latest 5,000 ledger rows.
- **Budgets (decision 41, #22).** Budgets are optional:
  `loopx usage budget --goal G --set USD`.
  - At 80% of the budget, LoopX opens a non-blocking alert.
  - At 100%, a `budget_exhausted` gate pauses the goal's new Turns, and
    running Turns finish. Resolve it with `raise_budget`,
    `continue_without_limit` or `stop_goal`.

#### Dashboard (#9 and later)

- **The role board tab (角色看板).** It opens with a "Waiting on you" list of
  gates and plan approvals. Below that, columns Planned, Assigned, Running,
  In review, Rework and Done are split into orchestrator, developer and
  acceptor swimlanes.
- **Cards.** A card shows its agent, repos, reject count, acceptor,
  acceptance criteria, why it waits on dependencies, and its plan link.
- **The usage strip.** It shows cost, agent-hours, cost per accepted todo and
  the budget share.
- **The gate drawer.** It shows the discussion thread and reply box. While
  it is open and the page is visible, it re-reads the gate every 5 s and on
  focus, so a reply or decision made from the CLI shows up without reopening
  it. Above the thread, a card per gate kind shows what you are deciding:
  - a plan approval shows the plan card, with each todo's contract, and its
    criteria changes, old and new side by side;
  - a push request shows each repo's branch, remote and commits;
  - a budget gate shows the spend against the budget and the default raise;
  - a goal-complete gate shows the review counts, merges, push results and
    cost.

  Decisions are enabled only after a successful read of the gate the drawer
  shows, and only while that gate is open. A failed refresh disables them
  until the next successful read. A part that cannot be read is shown as
  unavailable, never as empty. The role board shows each gate's real kind,
  and `loopx gate show` prints the same plan card.

### Changed

These behaviors differ from upstream.

- **Runtime model.** New goals, and goals that record no model, run
  `role_v1`. Goals that already record `peer_v1` keep the flat peer behavior
  until you run `loopx configure-goal --agent-model role_v1`.
- **Anti-hierarchy validators removed.** `agent_profiles.*.profile_role`
  accepts labels such as `orchestrator`, `manager` and `worker`. On role_v1
  goals, the legacy hierarchy detector no longer treats an
  `agent_profiles.*.role` key as a migration trigger. Its other markers are
  unchanged.
- **Completing a todo.** On a role_v1 goal that has registered roles,
  `loopx todo complete` of a todo that requires acceptance (see the
  `in_review` status above) delivers it to `in_review` instead of marking it
  done. The event log gains `todo_in_review` and `todo_reopened`.
- **Planning obligations.** role_v1 goals no longer derive these upstream
  planning obligations:
  - the vision checkpoint, and the replan for a todo done with no follow-up
    (decision 31, #18);
  - the projection repair for an idle orchestrator, and the periodic-review
    replan (decision 39, #21);
  - a demand from a stale executable Next Action (decision 42, #25).

  Planning review is the orchestrator's job on every Turn instead.
- **Dependency release.** On role_v1 goals, a dependency that requires
  acceptance releases its dependents only once it is accepted (for a todo
  with repos, accepted and merged). A manual `done` or a supersede does not
  count. A dependency without
  acceptance is still satisfied by `done`.
- **Who may write what.** Under role_v1, agents with the developer or
  acceptor role cannot open user gates or write acceptance criteria. After
  planning, a change to a todo's criteria needs a user-approved plan card.
  Only the owner, using no `--agent-id`, may still edit criteria directly.
- **Agent Turns cannot decide user gates.** Every Turn host sets
  `LOOPX_AGENT_TURN=<agent id>` in the environment of the model process it
  starts. With it set, `loopx gate resolve` and
  `loopx todo complete --role user --decision-outcome` refuse to record a
  decision on a user gate, with `gate_decision_refused_in_agent_turn`. The
  orchestrator replies with `loopx gate reply` instead, and only as itself: a
  reply as the owner (the default `--as user`) or with another `--agent-id` is
  refused with `gate_reply_identity_mismatch`. This guards against
  accidental self-approval and is not a security boundary: an agent that
  unsets the variable bypasses it. `issue-fix pr-gate-reconcile --execute`,
  which closes the gate of a merged or closed PR as `system`, is refused too
  when it runs inside an agent Turn and would close a gate.
- **Gate decisions are audited.** A user-gate decision records `closed_by`
  in the gate index, with the surface (`cli`, `dashboard` or `system`), the
  actor (the agent named with `--agent-id`, else `owner`), the agent Turn if
  any, and the time. `loopx gate show` shows it. It
  is written after the decision itself; if the process dies in between, a
  replay of the same decision writes it, marked `replayed: true`.
- **The recorded gate decision wins.** Settlement always runs on the
  decision recorded on the gate, never on the caller's. A
  `todo complete --decision-outcome` replay that names another decision is
  refused with `gate_already_decided` and writes nothing. A replay of the
  recorded decision is idempotent. `gate resolve` on a closed gate still fails
  with `gate_closed`.
- **Turn prompts.** Both built-in hosts now ask for repo-relative paths in
  results, and carry role guidance, acceptance criteria and review feedback.
- **codex-cli errors (N9, #24).** An upstream 5xx, `auth_unavailable`, a
  refused connection or a failed upstream dial is now a retryable
  `provider_capacity` error, so the provider backs off, not the todo. A failed
  Turn also keeps a redacted stderr tail.
- **Verdict feedback (N6, #24).** The summary of a review Turn may be up to
  2,000 characters. `review_feedback` keeps its 600-character contract, and
  the text is fitted with the failed criteria first.

### Fixed

- **Pilot v0 fixes (#10).**
  - The orchestrator's LoopX commands are pinned, and its plan todo is
    validated.
  - A gate that awaits the orchestrator no longer blocks its lane.
  - Validation of a `task_repositories` todo runs in the todo's workspace,
    and fails closed when that workspace is missing.
  - The resolved acceptor can start a delivered review.
  - A rejected delivery's feedback reaches its developer.
  - Accept of a todo with repos merges before it completes the todo.
  - The dispatcher never launches an orchestrator Turn that has no todo.
- **Settlement retries (#17).** A Turn keeps its identity when its settlement
  retries run out, and resumes from its workspace only while that workspace
  still exists.
- **Pilot v1 regressions (#23).**
  - A deferred todo is never launched, and no workspace is cut for it.
  - An orchestrator action todo whose Turns keep failing is retired.
  - The action and budget counters survive a dispatcher restart.
- **Pilot v1 gaps (#24).**
  - N3: the status `todo_index` keeps the goal-state status, and superseded
    cards leave the board.
  - N5: accepted todos are counted by their accept record, and the
    orchestrator's spend is split out.
  - N8: the plan gate text refreshes on `--revise`.
  - N10: an untouched todo branch is fast-forwarded when the todo is
    released.
  - N11, in part: the orchestrator can supersede without the claim owner's
    `--agent-id`.
- **UTF-8.** Git subprocess output is decoded as UTF-8 (#5), and so is the
  keychain launch-env subprocess (#3).
- **Hermetic tests (#29).** Multi-agent delivery tests settle from a private
  linked worktree, so they pass from any checkout.
- **Tests no longer touch the real runtime root.** 23 test modules read or
  wrote `~/.codex/loopx`, leaving goals such as `example-goal` and a
  `repository-change-window/` directory behind. They now use temporary
  runtime roots. A test-session guard refuses audited file operations (open,
  mkdir, remove, rename, listdir and similar) under the real runtime root and
  names the offending test. It covers the test process and Python
  subprocesses that inherit its `PYTHONPATH` and guard environment. It does
  not see stat, lstat, access or readlink calls (so not `Path.exists()`),
  `dir_fd`-relative paths, access through an unpinned symlink alias, Python
  subprocesses that drop that environment, or non-Python subprocesses.
- **launchd dispatcher code.** `loopx dispatch launchd-plist` set only
  `PATH` and `HOME`. With the checkout's `.venv` as the Python, a resident
  dispatcher therefore ran the checkout's current code instead of the
  installed snapshot. The plist now pins `PYTHONPATH` to the LoopX source
  that rendered it. Render the plist again after an upgrade.
- **Owner writes on unclaimed todos.** A plan todo without a `bound_agent`
  has no claim owner, because Turns do not claim todos. Two owner actions on
  such a todo failed, because the owner is not a registered agent:
  - the `accept_manually` option of an `acceptor_blocked` gate. It merged
    the delivery and closed the gate, then stopped with
    `agent_id='owner' is not registered` and left the todo `in_review`;
  - `loopx todo supersede --by` without `--agent-id`.

  An owner write is now attributed to the todo's claim owner, else a
  registered fallback (the blocked acceptor, or the agent that proposed the
  plan), else the orchestrator. Both actions now complete.
- **Push gate and deferred todos.** The automatic `push_request` gate
  counted `open`, `in_review` and `blocked` todos as pending work, but not
  `deferred` ones. A goal whose plan dependents were not released yet could
  therefore be offered for push while that work still waited. A deferred todo
  now keeps the automatic gate closed, as it already did for the
  `goal_complete` gate. An explicit `loopx goal request-push` is unchanged.
- **Plan apply before approval.** `loopx plan apply` applied a plan whose
  `plan_approval` gate was still open. It also applied a plan whose gate was
  recorded `reject`, when the card was not settled yet. A pending or
  applying plan now applies only when its gate is recorded done with the
  decision `approve`. Otherwise the apply fails with `plan_not_approved` and
  writes nothing. A plan that was already rejected or cancelled still fails
  with `plan_not_applicable`. Recovering an interrupted apply is unchanged.
- **Dashboard and CLI deciding the same gate.** A gate can now be decided
  from the dashboard and the CLI in any order:
  - A dashboard decision whose gate another surface closed first is reported
    `stale` and changes nothing, even when the decision matches. Before, it
    could report an option you did not choose.
  - The typed gates (`budget_exhausted`, `goal_complete` and
    `acceptor_blocked`) settle one at a time per gate. Before the effect
    runs, the settlement records the chosen option and its inputs, such as
    the note or the budget raise target. Once that record exists, a retry
    after a crash repeats the first choice with the same inputs, and a
    default budget raise is never applied twice.
  - A settlement that did not finish is no longer reported as applied. The
    dashboard marks the decision `failed` with a typed code, and each code
    says how to recover:
    - `gate_settlement_retry_required`: a failed effect, a failed write or a
      lock timeout. Retry the decision.
    - `plan_apply_recovery_required`: an interrupted plan apply. Retry the
      decision, or run the `loopx plan apply` command it names.
    - `gate_push_failed`: a failed push. The failure is final for that gate;
      approve the follow-up push gate that LoopX opens instead.

### Known limitations

- **`hard_lease` goals.** `in_review` is not supported on canonical
  `hard_lease` goals (decision 33). The default `soft_claim` works.
- **Event-projected todos.** `todo update` does not support event-projected
  todos, which are neither Markdown nor canonical. Delivery and verdicts
  therefore need a Markdown or promoted canonical goal.
- **Role board.** On canonical-authority goals, `running` reflects dispatcher
  Turns only. The todo list inherits the status `todo_index` cap of 240
  items across all goals. Verdict text is not shown on the board.
- **codex-cli orchestrators.** The orchestrator's system-prompt addendum and
  state digest only reach claude-code agents. A codex-cli orchestrator gets
  neither.
- **PyYAML.** PyYAML ships only in the `test` extra, and agent and provider
  config files need it. Install with `uv sync --extra test`, or run
  `pip install pyyaml`.
- **Dashboard from source.** A source checkout without the local install
  needs `npm run build:chat` before `loopx dashboard` can serve the chat
  bundle. `scripts/install-local.sh` builds it into the release.
- **Budgets.** A budget pause never kills running Turns, so spend can end up
  above the budget.
- **Usage recording.** The generic-cli and dsh hosts record no usage. A
  codex-cli Turn that times out before `turn.completed` records its duration
  only.
- **Gate authority.** Agent Turns cannot decide user gates, but this is a
  guardrail, not a security boundary: agents run as your OS user, and an
  agent that unsets `LOOPX_AGENT_TURN` can still decide a gate. `closed_by`
  records who decided each gate. A DSH Turn run through an explicit
  `--dsh-runner` runs in process and does not carry the marker.
- **CLI crash while closing a typed gate.** The CLI closes the gate before
  its settlement records the chosen option. If the process dies between the
  two, the option is not recorded yet, and a retry settles with the option
  that the retry passes.
- **Typed gates with unreadable options.** When the dashboard cannot read a
  typed gate's option list, it disables that gate's decisions. Decide it with
  `loopx gate resolve --option ...` instead.
- **Orchestrator ergonomics.** The orchestrator cannot run
  `todo add --agent-id` for agent todos (N11), so it omits `--agent-id`. Its
  clarification questions may arrive in the plan gate thread instead of a
  separate question gate (N7).
- **Not built yet.**
  - remote-SSH workspaces for AOSP-scale trees;
  - a leasable resource pool;
  - Lark and Telegram channels;
  - the dashboard intake form;
  - accept and reject actions on role board cards.

  Several design docs under `docs/fork/` list further known gaps.

### Documentation

- [docs/fork/usage.md](https://github.com/foolzzz/looper/blob/a93a851d61530f9feb7e8c262d6a16e07ebe547d/docs/fork/usage.md): a new usage guide for the product
  workflow and the CLI.
- Fork design and protocol docs:
  - [design-v0](https://github.com/foolzzz/looper/blob/a93a851d61530f9feb7e8c262d6a16e07ebe547d/docs/fork/design-v0.md), which records decisions 1 to 43;
  - [role-v1-protocol](https://github.com/foolzzz/looper/blob/a93a851d61530f9feb7e8c262d6a16e07ebe547d/docs/fork/role-v1-protocol.md);
  - [dispatcher-v0](https://github.com/foolzzz/looper/blob/a93a851d61530f9feb7e8c262d6a16e07ebe547d/docs/fork/dispatcher-v0.md);
  - [gates-plans-intake-v0](https://github.com/foolzzz/looper/blob/a93a851d61530f9feb7e8c262d6a16e07ebe547d/docs/fork/gates-plans-intake-v0.md);
  - [workspaces-v0](https://github.com/foolzzz/looper/blob/a93a851d61530f9feb7e8c262d6a16e07ebe547d/docs/fork/workspaces-v0.md);
  - [agent-and-provider-config](https://github.com/foolzzz/looper/blob/a93a851d61530f9feb7e8c262d6a16e07ebe547d/docs/fork/agent-and-provider-config.md);
  - [usage-accounting-v0](https://github.com/foolzzz/looper/blob/a93a851d61530f9feb7e8c262d6a16e07ebe547d/docs/fork/usage-accounting-v0.md);
  - [role-board-v0](https://github.com/foolzzz/looper/blob/a93a851d61530f9feb7e8c262d6a16e07ebe547d/docs/fork/role-board-v0.md).
- End-to-end pilot reports: [v0](https://github.com/foolzzz/looper/blob/a93a851d61530f9feb7e8c262d6a16e07ebe547d/docs/fork/e2e-pilot-report-v0.md) and
  [v1](https://github.com/foolzzz/looper/blob/a93a851d61530f9feb7e8c262d6a16e07ebe547d/docs/fork/e2e-pilot-report-v1.md).
