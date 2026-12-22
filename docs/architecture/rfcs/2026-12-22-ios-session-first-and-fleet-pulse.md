# iOS Session-First Chat, Route Correction & Live Multi-Agent Fleet Pulse

- **Status**: Implemented
- **Date**: 2026-12-22
- **Scope**: `mobile/ios/LooperKit/**`, `mobile/ios/LooperApp/**`

## 1. Background & Goals

Looper's backend now models conversations and background execution as a unified **Bot → Session → recursive Worker** hierarchy (`POST /api/v1/sessions/*`, `POST /api/v1/session_routing/*`, `POST /api/v1/fleet/pulse`). Earlier iOS waves still exposed legacy "Digital Employee" ("数字员工") copy, restricted multi-session creation to the default Manager, had no mobile route-correction controls, and rendered Workbench tasks as a flat list without real-time visibility into live Worker micro-activity across Bot sessions.

This change delivers three cohesive upgrades on iOS while keeping zero aggressive polling and preserving strict `read_only` device boundaries:

1. **Unified Terminology**: Standardize iOS UI copy (`zh`/`en` via `store.tx(...)`) around **秘书 (`Secretary`) / Bot / Session / Worker**, surfacing real Bot names and `@seat_key` Worker names directly.
2. **Session-First Chat & Route Correction**: Upgrade the chat target/session switcher to a **Bot → Session-First** flow supporting `+ New Session` (`POST /api/v1/manager_sessions/create`) for Secretary or any active Bot, rich Session badges (`project_name`, runtime status, active Worker count), and 1-tap **Reassign Bot / Reroute** (`POST /api/v1/session_routing/reassign_bot`, `POST /api/v1/session_routing/reroute`) guarded for `read_only` devices.
3. **Live Multi-Agent Fleet Pulse & Recursive Session → Worker Tree**: Add typed `FleetPulseSnapshot` models in `LooperKit`, SSE-driven live updates in `LooperStore` (zero active timer polling), and an interactive **Live Fleet Pulse** strip plus expandable **Bot Session → Worker Seats** tree in `WorkbenchView` with **By Status / By Project / By Bot** grouping, live `current_activity` badges, and 1-tap navigation directly into a Worker's streaming detail & steer/stop sheet.

## 2. Terminology Unification

| Concept | Chinese (`zh`) | English (`en`) | Presentation Rule |
| --- | --- | --- | --- |
| Default reception coordinator (`manager`) | `秘书` | `Secretary` | Shown as `秘书` / `Secretary` (or custom name when explicitly renamed) |
| Domain / specialized coordinator | `Bot` | `Bot` | Display the actual Bot name directly (e.g., `iOS Lead`, `Ops Bot`) instead of generic `"数字员工"` / `"Digital Employee"` |
| Conversation / workspace thread | `Session` / `会话` | `Session` | Shows title, optional `project_name` badge, runtime status (`working` / `needs_you` / `idle`), and active Worker count |
| Live execution / review seat | `Worker` | `Worker` | Display `@seat_key` directly (e.g., `@backend@w1` normalized to `@backend-w1` / `@seat_key`), role badge (`Worker` / `Reviewer`), and live activity |

Removed legacy labels across `LooperKit` and `LooperApp`: `"数字员工"`, `"后台数字员工"`, `"后台员工"`, `"前台秘书"`, `"Digital Employee"`, `"Front-Desk Secretary"`, `"执行者"`.

## 3. Session-First Chat Switcher & Route Correction

### 3.1 Bot → Session-First Flow (`ManagerChatView.swift`)
- **Bot Selector Section**: Lists **秘书 (`Secretary`)** and every active **Bot** with real Bot name, busy badge, and active Session/Worker indicator. Archived/disabled Bots remain collapsed by default in a disclosure group.
- **Sessions Section (scoped to selected Bot)**:
  - Lists active & archived Sessions for the currently selected Bot, merging `/api/v1/manager_sessions/list` with `/api/v1/sessions/list` and `fleetPulse.activeSessions` so each row shows:
    - Session title
    - `project_name` pill (when bound to a project)
    - Runtime state pill (`working`, `needs_you`, `idle`)
    - Active Worker count badge (`N Workers`)
  - Inline **`+ New Session`** creation (`POST /api/v1/manager_sessions/create` with `manager_id` when a non-default Bot is selected). Hidden when the paired device is `read_only`.
- **1-Tap Route Correction (`Reassign Bot` / `Reroute`)**:
  - Available per Session in the switcher (trailing swipe action / context menu / inline button) and in `ManagerChatView` for the active Session.
  - **Read-only guard**: Completely hidden and disabled when `store.activeServer?.scope.allowsWrites == false`; `LooperStore` also enforces `server.scope.allowsWrites` before issuing any network request, returning `.deviceReadOnly`.
  - When opened for a `(from_bot_id, session_key)`:
    - Lazily loads recent routing events via `POST /api/v1/session_routing/events_list` (`bot_id`, `session_key`, `limit: 10`).
    - Lets the operator pick a destination Bot (Secretary or any other active Bot) and enter an optional `handoff_summary`.
    - **Reassign Bot** invokes `POST /api/v1/session_routing/reassign_bot` (`from_bot_id`, `session_key`, `to_bot_id`, `handoff_summary?`), seamlessly transfers visible chat history, updates `selectedManagerId` & `chatSessionId` if the active session was transferred, and refreshes sessions + Fleet Pulse.
    - **Reroute Event** (shown whenever a reroutable route event in state `routed` / `proposed` / `needs_you` exists for the session) invokes `POST /api/v1/session_routing/reroute` (`event_id`, `to_bot_id`, `target_session_key?`, `project_id?`, `handoff_summary?`), interrupting the previous target turn and forwarding the brief to the newly chosen Bot.

## 4. Live Multi-Agent Fleet Pulse & Recursive Session → Worker Tree

### 4.1 Typed Models & Recursive Tree Builder (`FleetPulseModels.swift`)
- `FleetPulseSummary`: `working_sessions`, `active_workers`, `needs_you_sessions`, `waiting_gates`.
- `FleetPulseSessionItem`: exact projection of `_FLEET_SESSION` (and superset-compatible with `sessions.list` `_SESSION_VIEW`).
- `FleetPulseWorkerItem`: exact projection of `_FLEET_WORKER`, including `parent_dispatch_id`, `tree_depth`, `current_activity`, `current_activity_kind` (`tool` | `thinking` | `assistant` | `room` | `idle`), and `current_activity_started_at`.
- `FleetPulseSnapshot.sessionTrees(...)`:
  - Matches each worker to its owning `FleetPulseSessionItem` via `(manager_id == bot_id && coordinator_session_key == session_key)` or `(task_id != nil && task_id == legacy_task_id)`.
  - Builds a cycle-safe recursive `FleetWorkerTreeNode` forest using `parent_dispatch_id` (capped at backend max depth 4).
  - Preserves orphan active workers under a synthetic per-Bot Session bucket so no running Worker ever disappears from the UI.

### 4.2 Workbench UI (`WorkbenchView.swift` & `TaskWorkspaceDetailView.swift`)
- **Grouping & Filter Strip**:
  - Horizontal Bot filter strip (`All` + each active Bot with live dot & active count).
  - Segmented control supporting **By Status / By Project / By Bot** (`WorkbenchGroupingMode.status`, `.project`, `.bot`).
- **Live Fleet Pulse Strip**:
  - Compact 4-tile summary bar: `Working Sessions`, `Active Workers`, `Needs You`, `Waiting Gates`.
- **Expandable Recursive `Bot Session → Worker Seats` Tree**:
  - Grouped according to the selected filter/grouping mode (`Status`, `Project`, or `Bot`).
  - Each Bot Session card shows Bot name, Session title, `project_name` badge, runtime status pill, active Worker count, and quick "Open Chat" / "Open Task" actions.
  - Nested Worker rows display indented tree rails (`depth 1...4`), `@seat_key`, role badge (`Worker` / `Reviewer`), state pill, and a live `current_activity` pill with semantic icon (`wrench` for `tool`, `sparkles` for `thinking`, `text.bubble` for `assistant`, `bubble.left.and.bubble.right` for `room`).
  - **1-Tap Worker Inspection**: Tapping any Worker row opens `LiveWorkerDetailSheet` directly with streaming events, collapsed thinking disclosure, active tool chips, steer/interrupt composer, and release controls. Taskless session workers (`task_id == nil`) route steer messages cleanly via `POST /api/v1/operator_chat/send` (`target: { kind: "live_worker", dispatch_id }`) and hide task-only `live_workers/stop` controls so invalid empty `task_id` requests are never sent.

## 5. Exact `/api/v1/*` Contracts & `read_only` Guards

| Operation | Path | Request Fields (Closed Schema) | Risk | `read_only` Device Policy |
| --- | --- | --- | --- | --- |
| `fleet.pulse` | `POST /api/v1/fleet/pulse` | `limit?` (1..50), `bot_id?`, `project_id?` | `read` | Allowed |
| `sessions.list` | `POST /api/v1/sessions/list` | `bot_id?`, `project_id?`, `include_worker_projects?`, `lifecycle_state?`, `runtime_state?`, `query?`, `cursor?`, `limit?` | `read` | Allowed |
| `manager_sessions.create` | `POST /api/v1/manager_sessions/create` | `name`, `profile_id?`, `manager_id?` | `write` | Denied (`403 device_read_only`); hidden in UI |
| `session_routing.events_list` | `POST /api/v1/session_routing/events_list` | `bot_id?`, `session_key?`, `state?`, `limit?` | `read` | Allowed |
| `session_routing.reassign_bot` | `POST /api/v1/session_routing/reassign_bot` | `from_bot_id`, `session_key`, `to_bot_id`, `handoff_summary?` | `write` | Denied (`403 device_read_only`); hidden in UI |
| `session_routing.reroute` | `POST /api/v1/session_routing/reroute` | `event_id`, `to_bot_id`, `target_session_key?`, `project_id?`, `handoff_summary?` | `write` | Denied (`403 device_read_only`); hidden in UI |
| `live_workers.read` | `POST /api/v1/live_workers/read` | `dispatch_id`, `limit?` | `read` | Allowed |
| `live_workers.send` | `POST /api/v1/live_workers/send` | `task_id`, `to`, `body`, `kind?`, `delivery?`, `interrupt?`, `keep_open?` | `write` | Denied (`403 device_read_only`); disabled in UI |
| `live_workers.stop` | `POST /api/v1/live_workers/stop` | `task_id`, `dispatch_id?`, `action?` | `write` | Denied (`403 device_read_only`); disabled in UI |
| `operator_chat.send` | `POST /api/v1/operator_chat/send` | `text`, `session_id?`, `message_id?`, `target?`, `language?`, `delivery?` | `write` | Denied (`403 device_read_only`); disabled in UI |

> **Backend Defense-in-Depth Note**: `looper/agents/mobile_auth.py`'s `is_read_only_allowed()` already blocks all `risk="write"` operations (`session_routing.{reroute,recall,reassign_bot,confirm_proposal}` and `sessions.{create,update,send,archive,restore,spawn_workers}`) with HTTP `403 device_read_only`. A future backend cleanup may also add those operation IDs to `_READ_ONLY_DENIED_OPS` for explicit defense-in-depth parity.

## 6. SSE Live Refresh, Failure Modes & Offline Fallbacks

- **Zero Aggressive Active Polling**: `LooperStore` never starts a background timer to poll `/api/v1/fleet/pulse`. Instead:
  - Initial load happens alongside `refreshWorkbenchData()` / foreground resume / manual pull-to-refresh.
  - `live_worker.delta` SSE frames patch `fleetPulse.activeWorkers` (`currentActivity`, `currentActivityKind`, `currentActivityStartedAt`, `state`) **in place** with zero HTTP round-trips.
  - `live_worker.state` SSE frames patch matching worker states in place and only schedule a single debounced `refreshFleetPulse()` when an unseen active worker appears or a worker transitions to a terminal state (`released` / `failed`).
  - `task.changed`, `gate.changed`, `attention.changed`, `session.changed`, `session_routing.changed`, `fleet.changed`, `activity`, and `resync_required` coalesce into a single debounced `refreshFleetPulse()` sharing `activityDebounceNanoseconds`.
- **Legacy Server Degradation**: If an older host returns HTTP `404` or `501` (`not_found` / `unknown_operation` / `unsupported`) for `/api/v1/fleet/pulse` or `/api/v1/sessions/list`, `LooperStore` sets `fleetPulseSupported = false` and falls back cleanly to standard Workbench tasks and `manager_sessions/list` with no error banners.
- **Host Offline / Transport Errors**: Transient errors keep the last known `fleetPulse` snapshot visible without wiping state; `503 tunnel_offline` continues to preserve Keychain pairing credentials and enters `.hostOffline`.
- **Server Switching**: `resetActiveSessionState()` cancels any in-flight `fleetPulseRefreshTask` and clears `fleetPulse`, `botSessions`, and `activeSessionRouteEvents` to eliminate cross-server state leakage.

## 7. Verification Plan

1. **Unit Tests (`LooperKitTests`)**:
   - `FleetPulseSnapshot` decoding (full payload, null fields, empty collections) and `FleetPulseWorkerItem.toLiveWorkerSummary()`.
   - Recursive `Bot Session → Worker` tree grouping (`parent_dispatch_id` depth 1..4, cycle guard, orphan worker fallback, `botId`/`projectId` filters).
   - `LooperAPIClient` exact URL paths, closed JSON request bodies, and response decoding for `/api/v1/fleet/pulse`, `/api/v1/sessions/list`, `/api/v1/session_routing/events_list`, `/api/v1/session_routing/reassign_bot`, and `/api/v1/session_routing/reroute`.
   - `LooperStore` live Fleet Pulse refresh, 404 legacy degradation, SSE `live_worker.delta` / `live_worker.state` in-place patching (0 extra HTTP calls), debounced refresh on `session.changed` / `task.changed`, and `read_only` device guard blocking `reassignSessionBot` & `rerouteSessionEvent`.
   - Updated terminology assertions in `SecretaryAndDigitalEmployeesTests.swift`.
2. **Swift Package Test Suite**: `swift test` in `mobile/ios/LooperKit` passing with zero failures and zero Swift 6 concurrency warnings.
3. **iOS App Build**: `xcodebuild -project mobile/ios/Looper.xcodeproj -scheme LooperApp -destination 'generic/platform=iOS Simulator' CODE_SIGNING_ALLOWED=NO build` succeeding with zero errors and zero Swift 6 strict concurrency warnings.
