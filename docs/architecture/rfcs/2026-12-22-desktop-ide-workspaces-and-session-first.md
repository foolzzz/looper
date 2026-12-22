# ERD: macOS Desktop IDE Multi-Workspace Shell & Session-First Quick Ask

- **Status**: Implementing
- **Date**: 2026-12-22
- **Scope**: `desktop/**` (Electron main process, preload bridges, native chrome shell, Fleet Workspace popover, Menu Bar Tray, Quick Ask floating HUD)
- **Related Backend Domains**:
  - `looper/agents/v1_domains/fleet_pulse.py`
  - `looper/agents/v1_domains/sessions.py`
  - `looper/agents/v1_domains/manager_sessions.py`
  - `looper/agents/v1_domains/session_routing_ops.py`
  - `looper/agents/v1_domains/live_workers.py`
  - `looper/agents/v1_domains/operator_chat_history.py`
  - `looper/agents/v1_domains/operator_chat_streams.py`

---

## 1. Background & Goals

Looper's backend has transitioned to a **Session-First** multi-agent architecture where:
- The default coordinator is **秘书 (`Secretary`, `bot_id = "manager"`)** alongside peer **Bots** (`kind = "manager"`),
- Work is organized around **Bot Sessions** (`active_sessions` in `POST /api/v1/fleet/pulse`, backed by `/api/v1/sessions/*` and `/api/v1/manager_sessions/*`),
- Each Bot Session can recursively spawn **Worker Seats** (`@seat_key`, linked via `coordinator_session_key`, `parent_dispatch_id`, and `tree_depth` up to depth 4), each with live micro-activity (`current_activity`, `current_activity_kind`, `current_activity_started_at`) and local workspace paths (`primary_work_dir`, `worktree_path`, `work_dir`),
- Misrouted conversations can be corrected in one click via `POST /api/v1/session_routing/reroute` and `POST /api/v1/session_routing/reassign_bot`.

Prior to this change, the macOS Desktop client:
1. Retained legacy `"数字员工"` / `"Digital Employee"` / `"管家"` role-prefix copy in `shell.html`, `quick-ask.html`, and `main.ts`;
2. Rendered only a flat worker list in the native Fleet Strip and Menu Bar Tray, ignoring `primary_work_dir`, `worktree_path`, `parent_dispatch_id`, `tree_depth`, and Bot Session -> Worker hierarchy;
3. Lacked 1-click IDE Multi-Workspace actions (open in external IDE/editor via `WorktreeOpener` or open in native terminal via `WorktreeOpener` / `TerminalManager`) on Fleet Strip, Workspace Switcher, and Tray rows;
4. Treated Quick Ask as a flat target dropdown without a dedicated Bot -> Session Session-First picker or inline 1-click Route Correction (`Reassign Bot` / `Reroute`).

### Goals
1. **Terminology Unification**: Consistently present **秘书 (`Secretary`) / Bot / Session / Worker (`@seat_key`)** across every Desktop shell surface (`shell.html`, `fleet-popover.html`, `quick-ask.html`, `shortcuts.html`, `offline.html`, `pair.html`, `tray-controller.ts`, `fleet-pulse.ts`, `main.ts`) in both `zh` and `en`.
2. **IDE Multi-Workspace Shell & Recursive Bot Session -> Worker Tree**: Parse the complete `POST /api/v1/fleet/pulse` schema, build a cycle-safe recursive Bot Session -> Worker tree (depth 1..4), surface live per-worker activity tickers (`tool` / `thinking` / `assistant` / `room` + elapsed time) and `project_name` pills, and attach 1-click **Jump / Popout / Open in IDE / Open in Terminal** actions across the native Fleet Strip, an expandable native Fleet Workspace Popover (`fleet-popover.html`), and the macOS Menu Bar Tray.
3. **Quick Ask Session-First Picker & 1-Click Route Correction**: Let operators pick **秘书** or any active **Bot**, choose any active **Session** belonging to that Bot or create `+ New Session` (`POST /api/v1/manager_sessions/create`), inspect the latest route state (`POST /api/v1/session_routing/events_list`), and execute 1-click **Reroute** (`POST /api/v1/session_routing/reroute`) or **Reassign Bot** (`POST /api/v1/session_routing/reassign_bot`) directly from Quick Ask.

---

## 2. Terminology Unification

| Concept | Backend Identifier | Chinese (`zh`) | English (`en`) | Display Rule |
|---|---|---|---|---|
| Default coordinator | `bot_id = "manager"` | `秘书` | `Secretary` | Always localized for `manager`; never prefixed with `数字员工` / `管家` |
| Peer Bot | `kind = "manager"`, `id != "manager"` | Actual `bot_name` | Actual `bot_name` | Show actual Bot name directly (e.g. `DevBot` / `@DevBot`) |
| Workspace Session | `session_key` / `chat_session_id` | `会话` | `Session` | Show session `title` + optional `[project_name]` pill |
| Live Worker Seat | `seat_key` / `dispatch_id` | `@seat_key` | `@seat_key` | Show `@seat_key` directly; never prefix with `执行者` |

Audited files:
- `desktop/src/shell/shell.html`
- `desktop/src/shell/fleet-popover.html` (new)
- `desktop/src/shell/quick-ask.html`
- `desktop/src/shell/shortcuts.html`
- `desktop/src/shell/offline.html`
- `desktop/src/shell/pair.html`
- `desktop/src/core/tray-controller.ts`
- `desktop/src/core/fleet-pulse.ts`
- `desktop/src/core/session-routing.ts` (new)
- `desktop/src/main/main.ts`

---

## 3. IDE Multi-Workspace Native Fleet Strip & Recursive Bot Session -> Worker Tree

### 3.1 Full `FleetPulseSnapshot` Model (`desktop/src/core/fleet-pulse.ts`)

`FleetPulseSessionItem` is extended with:
- `taskStatus: string | null` (`task_status`)
- `primaryWorkDir: string | null` (`primary_work_dir`)
- `worktreePath: string | null` (`worktree_path`)

`FleetPulseWorkerItem` is extended with:
- `parentDispatchId: string | null` (`parent_dispatch_id`)
- `treeDepth: number` (`tree_depth`, clamped to `[1, 4]`)

`FleetPulseStore` preserves these fields across real-time `live_worker.state` and `live_worker.delta` SSE patches while keeping the existing 250ms coalesce throttle.

### 3.2 Recursive Tree Projection (`buildFleetSessionTree`)

`buildFleetSessionTree(snapshot: FleetPulseSnapshot)` groups active workers under their owning Bot Session and nests sub-workers recursively:
1. Index `activeSessions` by `(botId, sessionKey)`, `legacyTaskId`, and `chatSessionId`.
2. Resolve each worker's parent:
   - If `parentDispatchId` matches another active worker (and introduces no cycle), attach as a recursive child node (`depth = min(4, parent.depth + 1)`).
   - Otherwise attach as a root worker of its owning session matched in priority order:
     1. `(managerId, coordinatorSessionKey)`
     2. `taskId` against `session.legacyTaskId` or `task:web:<taskId>`
     3. `chatSessionId` against `session.chatSessionId`
     4. Synthetic fallback group `(managerId, coordinatorSessionKey ?? taskId ?? "direct")` so active workers without a matching session row remain visible.
3. Resolve IDE directory per node:
   - **Bot Session**: `session.worktreePath ?? session.primaryWorkDir ?? firstChildWorkDir ?? null`
   - **Worker**: `worker.workDir || sessionWorkDir || null`
4. Sort groups by attention/activity priority (`needs_you` / `waitingGates > 0` -> `working` / `workingWorkers > 0` -> `idle`, then `lastActiveAt` descending) and siblings by worker state priority (`working` -> `starting` -> `stopping` -> `idle`, then `updatedAt` descending).

### 3.3 UI Surfaces & 1-Click IDE Multi-Workspace Actions

1. **Top Chrome Fleet Strip (`shell.html`)**:
   - Compact live capsules prioritize active Bot Sessions and working `@seat_key` workers, displaying activity kind glyph (`tool` / `thinking` / `assistant` / `room`), condensed activity text, `project_name` pill, and live 1-second elapsed timer.
   - Left-click jumps to `#work/...` in the active window; `Shift+Click` opens a dedicated `PopoutWindowManager` window; right-click opens a native context menu with Jump, Popout, Open in IDE, and Open in Terminal.
   - Clicking `#btn-fleet-menu` toggles the anchored frameless **Fleet Workspace Popover (`fleet-popover.html`)**.
2. **Expandable Native Fleet Workspace Popover (`fleet-popover.html`)**:
   - Framed identically to `shortcuts.html` (`alwaysOnTop`, clamped to active display `workArea`, closes on `blur` or `Esc`, `zh`/`en` + `light`/`dark`).
   - Header displays fleet summary counts, a local IDE selector (`Cursor` / `VS Code` / `Zed` / `Xcode` / `Finder`, persisted in `appearance.json`), and a `+ New Session` action.
   - Renders each Bot Session with an expand/collapse toggle (`▾`/`▸`, expanded by default), `project_name` pill, live worker count, and 1-click action buttons (**Jump**, **Popout**, **Open in IDE**, **Open in Terminal**).
   - Under each expanded Bot Session, renders recursive child Worker rows indented by tree depth (`1..4`), showing `@seat_key`, activity kind badge (`tool`/`thinking`/`assistant`/`room`), live activity text + ticking elapsed time, and per-worker **Jump / Popout / Open in IDE / Open in Terminal** actions.
3. **macOS Menu Bar Tray (`tray-controller.ts` + `main.ts`)**:
   - Displays active **Bot Sessions & Workers** grouped recursively with indented `@seat_key` sub-workers, live activity, elapsed time, and `project_name` tags.
   - Each Bot Session and Worker submenu exposes:
     - **Open Session / Open Workspace** (`open-workbench`)
     - **Open Popout Window** (`open-popout`)
     - **Open in `<IDE>`** (`open-worktree-ide`, when `isLocalServer && resolvedWorkDir`)
     - **Open in `<Terminal>`** (`open-worktree-terminal`, when `isLocalServer && resolvedWorkDir`)

### 3.4 IDE & Terminal Launch Safety (`worktree-opener.ts`, `terminal-manager.ts`, `main.ts`)

- Both `open-worktree-ide` and `open-worktree-terminal` are strictly gated to `activeServer.kind === "local"` and trusted shell senders.
- `WorktreeOpener` validates existing absolute local directories (`validateLocalDirectoryPath`) and launches via `execFile("/usr/bin/open", ...)` without shell interpolation.
- `pickPreferredIdeApp` selects the user's configured IDE if installed, falling back to `cursor -> vscode -> zed -> xcode -> finder`.
- `pickPreferredTerminalApp` selects `ghostty -> iterm -> terminal`.
- `looper-shell:open-workspace-terminal` supports both `"external"` (macOS terminal app via `WorktreeOpener`) and `"builtin"` (pooled PTY via `DesktopTerminalManager.open(cwd, { key, reuse: true })` + navigating to the target workspace hash).

---

## 4. Quick Ask Session-First Picker & 1-Click Route Correction

### 4.1 Dual Bot + Session Picker (`quick-ask.html`)

- **Target / Bot Selector (`#target-select`)**: Lists **秘书（自动路由）** / **Secretary (Auto-route)**, every active peer **Bot** by actual name, plus optional Resident Specialists and Active Task Planners.
- **Session Selector (`#session-select`) + Quick Create (`#btn-create-session`)**: Visible whenever 秘书 or any Bot is selected:
  - `+ 新建会话` / `+ New Session` (creates a fresh operator session via `POST /api/v1/manager_sessions/create`)
  - `主会话（默认）` / `Main Session (Default)`
  - All active **Sessions** owned by the selected Bot, merged from `POST /api/v1/sessions/list`, `POST /api/v1/manager_sessions/list`, and `POST /api/v1/operator_chat/sessions`, showing `title`, optional `[project_name]`, live worker count, and channel tag.
  - Clicking `+` next to the session picker creates a new session immediately via `POST /api/v1/manager_sessions/create` and selects it.

### 4.2 1-Click Route Correction (`session-routing.ts` + `quick-ask.html`)

- Whenever a Bot Session is active, Quick Ask queries `POST /api/v1/session_routing/events_list` scoped to `{ bot_id, session_key, limit: 10 }` (degrading silently on 404).
- `resolveQuickAskRouteCorrectionMode` chooses the exact correction action:
  - **`reroute`**: When a recent routing event exists in state `routed`, `proposed`, or `needs_you` -> calls `POST /api/v1/session_routing/reroute` with `{ event_id, to_bot_id, target_session_key: "new", handoff_summary? }`.
  - **`reassign`**: When no open routing event matches, or when the operator directly transfers an active Bot Session with a known `session_key` -> calls `POST /api/v1/session_routing/reassign_bot` with `{ from_bot_id, session_key, to_bot_id, handoff_summary? }`.
- The route bar exposes a compact **改路由 (`Reroute`)** / **转派 Bot (`Reassign Bot`)** toggle that expands an inline bar with a target Bot dropdown (excluding the current owner Bot), optional handoff note input, and 1-click confirm button.
- On success, Quick Ask refreshes targets & sessions, switches focus to the new Bot + target session, triggers Fleet Pulse resync, and confirms with a localized status toast.

---

## 5. Exact `/api/v1/*` Contracts Verified Against Backend

| Endpoint | Request Body (Closed Schema) | Key Response Fields Used |
|---|---|---|
| `POST /api/v1/fleet/pulse` | `{ limit?: 1..50, bot_id?, project_id? }` | `server_time`, `summary.{working_sessions, active_workers, needs_you_sessions, waiting_gates}`, `active_sessions[].{bot_id, bot_name, session_key, chat_session_id, kind, title, project_id, project_name, runtime_state, status, legacy_task_id, task_status, primary_work_dir, worktree_path, waiting_gates, active_worker_count, total_worker_count, last_active_at}`, `active_workers[].{dispatch_id, task_id, manager_id, bot_name, coordinator_session_key, chat_session_id, seat_key, role_kind, role_key, title, state, work_dir, worktree_mode, project_id, parent_dispatch_id, tree_depth, current_activity, current_activity_kind, current_activity_started_at, updated_at}` |
| `POST /api/v1/sessions/list` | `{ bot_id?, lifecycle_state?: "active"\|"archived"\|"all", limit?: 1..100 }` | `items[].{bot_id, bot_name, session_key, chat_session_id, kind, channel, title, project_id, project_name, runtime_state, status, legacy_task_id, primary_work_dir, worktree_path, active_worker_count, total_worker_count, last_active_at}` |
| `POST /api/v1/manager_sessions/list` | `{ manager_id? }` | `sessions[].{key, kind, name, session_id?, state?, task_id?, task_status?, coordinator_mode?, active_worker_count?, total_worker_count?, last_active_at}` |
| `POST /api/v1/manager_sessions/create` | `{ name, profile_id?, manager_id? }` | `key`, `kind`, `name`, `session_id`, `state`, `created_at` |
| `POST /api/v1/session_routing/events_list` | `{ bot_id?, session_key?, state?, limit?: 1..100 }` | `events[].{id, source_bot_id, source_session_key, from_bot_id, to_bot_id, target_session_key, target_mode, route_kind, subject, handoff_summary, state, created_at, updated_at}` |
| `POST /api/v1/session_routing/reroute` | `{ event_id, to_bot_id, target_session_key?, project_id?, handoff_summary? }` | `original_event`, `new_event`, `target_session`, `stopped_previous`, `learning_tag` |
| `POST /api/v1/session_routing/reassign_bot` | `{ from_bot_id, session_key, to_bot_id, handoff_summary? }` | `session`, `route_event`, `chat_session_id`, `handoff_brief`, `learning_tag` |
| `POST /api/v1/operator_chat/targets` | `{}` | `targets[].{kind, id, name, task_id?, status?, can_send}` |
| `POST /api/v1/operator_chat/sessions` | `{ manager?, session_id? }` | `sessions[].{session_id, channel, title, state, last_content, last_message_at, first_message_at}` |
| `POST /api/v1/operator_chat/messages` | `{ session_id, manager?, limit? }` | `messages[].{message_id, role, content, created_at}` |
| `POST /api/v1/operator_chat/send` | `{ text, session_id?, message_id?, target?, delivery?, attachments? }` | `correlation_id` |
| `POST /api/v1/operator_chat/reply_events` | `{ correlation_id }` | SSE stream (`answer.thinking`, `answer.delta`, `answer.final`, `agent.tool.start`, `agent.tool`, `agent.phase`) |

---

## 6. Failure Modes & Fallbacks

1. **Older Looper Host (HTTP 404 on `/api/v1/sessions/list` or `/api/v1/session_routing/*`)**:
   - `fetchBotSessionsForQuickAsk` and `fetchSessionRoutingEvents` treat HTTP 404 as `{ supported: false }` without throwing; Quick Ask falls back seamlessly to `/api/v1/manager_sessions/list` + `/api/v1/operator_chat/sessions` and hides route-correction controls cleanly.
2. **Remote Server Mode (`activeServer.kind !== "local"`)**:
   - IDE/Editor and Terminal launch actions are hidden in the Fleet Popover and Tray menus, and main-process IPC handlers explicitly reject local path/terminal opens when attached to a remote server.
3. **Missing or Deleted Worktree Directory**:
   - `validateLocalDirectoryPath` / `validateTerminalCwd` fails fast with a clear error message surfaced in the popover status banner without spawning any external process.
4. **Cyclic or Orphaned `parent_dispatch_id` in Fleet Pulse**:
   - `buildFleetSessionTree` tracks visited dispatch IDs to prevent infinite recursion, clamps depth to `4`, and places orphaned workers into a synthetic session group so live activity is never dropped.
5. **Reassign / Reroute Conflict (e.g., Target Bot Disabled or Event Already Rerouted)**:
   - Backend `OpError` messages are propagated cleanly to Quick Ask's status line without losing the user's draft prompt.

---

## 7. Verification Plan

1. **Vitest Unit Tests (`desktop/src/**/*.test.ts`)**:
   - `fleet-pulse.test.ts`: full pulse parsing (`primary_work_dir`, `worktree_path`, `parent_dispatch_id`, `tree_depth`, `task_status`), recursive Bot Session -> Worker tree grouping, cycle safety, depth clamping, worktree resolution, `formatBotDisplayName`, SSE delta/state tree preservation.
   - `tray-controller.test.ts`: Bot Session -> recursive Worker tree tray rendering, `@seat_key` labels, `zh`/`en` terminology unification, 1-click Jump / Popout / Open in IDE / Open in Terminal actions (local vs remote gating).
   - `worktree-opener.test.ts`: `pickPreferredIdeApp` and `pickPreferredTerminalApp` preference & fallback order.
   - `session-routing.test.ts` (new): closed-schema request/response tests for `sessions/list`, `manager_sessions/create`, `session_routing/events_list`, `session_routing/reroute`, `session_routing/reassign_bot`, 404 fallback, and pure Quick Ask session picker + route-correction helpers.
   - `appearance-store.test.ts`: persistence of optional `preferredIdeApp` preference.
2. **Static & Build Checks**:
   - `npm test`
   - `npm run typecheck`
   - `npm run build`
3. **macOS Packaging Smoke Test**:
   - `npm run pack:mac` inside the isolated worktree (verifies `desktop/release/mac-arm64/Looper.app` builds cleanly and contains all shell HTML assets including `fleet-popover.html`, without touching `/Applications/Looper.app`).
4. **Changelog & Hygiene Validation**:
   - `changes/desktop-ide-workspaces-session-first.md` verified via `scripts.release.assemble_changelog.parse_fragment`.
   - Public-repo boundary audit (no local paths, no internal IDs/names) and `git status --short` clean check.
