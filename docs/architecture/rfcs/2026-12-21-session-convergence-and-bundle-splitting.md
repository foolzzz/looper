# RFC: Session Convergence Learning Flywheel, Orphan Re-homing, Web Route Splitting & CI Deflaking

- **Status**: Accepted / Implemented
- **Date**: 2026-12-21
- **Tier**: L2 (Cross-stack Backend + Web + CI Reliability)

## 1. Background & Goals

As multi-Bot session routing and the Web dashboard have grown, four operational and engineering gaps accumulated:

1. **Unconsolidated routing corrections**: Manual session reroutes and Bot ownership transfers inserted a new pending row in `learning_proposals` on every event without deduplication, project scoping, or Rule-of-Three readiness signals.
2. **Archived-Bot task drift & startup warning noise**: Tasks left behind by archived, disabled, or deleted Bots needed safe re-attribution (along with non-colliding `manager_sessions` and `live_worker_dispatches`), while terminal historical tasks whose original Bot was no longer running still emitted startup `WARNING` logs in `TaskRouter._manager_for`.
3. **Monolithic Web entry bundle**: `web/src/App.tsx` eagerly imported all 13 top-level pages and route helpers from `pages/agent-history.tsx`, producing a single `~3.95 MB` (`~1.07 MB` gzip) entry JS chunk that slowed cold page loads.
4. **Deterministic CI timing flakes**: Four timing-sensitive tests (`test_worker_input_delivery.py`, `test_live_employee_coordinator_db.py`, `test_planner_agent.py`, and `test_lark_cli_commands.py`) raced wall-clock sleeps against background async state transitions or unscaled timeouts.

### Goals

- Consolidate repeated Bot routing corrections into a single deduplicated, project-scoped pending learning proposal with Rule-of-Three promotion metadata (`occurrence_count >= 3`).
- Keep archived/disabled/deleted Bot task re-homing collision-safe across `tasks`, `manager_sessions`, and `live_worker_dispatches`, and downgrade terminal fallback logs in `TaskRouter._manager_for` to `INFO`.
- Split all 13 top-level Web pages via `React.lazy` + `Suspense` and safe vendor chunking so the initial entry JS chunk is strictly `< 1 MB` with zero extra startup `/api/v1/*` requests.
- Eliminate the 4 CI timing races so each deflaked test passes `10/10` under `LOOPER_TEST_TIME_SCALE=3`.

## 2. Route Correction Rule-of-Three Learning Synthesis

In `looper/db/session_routing_events.py`:

- Introduce `routing_correction_tag(from_bot_id, to_bot_id, project_id=None)`:
  - Unscoped: `routing_correction:<from_bot_id>-><to_bot_id>`
  - Project-scoped: `routing_correction:<from_bot_id>-><to_bot_id>:project:<project_id>`
- Enhance `record_routing_correction_learning(..., project_id: str | None = None)`:
  1. Queries up to 50 recent correction rows (`route_kind IN ('reassigned', 'manual_reroute') OR state = 'rerouted'`) in `session_route_events` matching `(from_bot_id, to_bot_id)` and optional `project_id`.
  2. Checks for an existing `pending` proposal in `learning_proposals` for `(manager_id='manager', target_kind='routing_rule', target_ref=pattern_tag)`.
  3. Computes `occurrence_count = max(len(history_rows), prev_count + 1, 1)` and `rule_of_three_ready = occurrence_count >= 3`, collecting up to 5 distinct recent subjects (`sample_subjects`) and reasons (`sample_reasons`) plus an actionable `suggested_routing_hint`.
  4. When `rule_of_three_ready` is true, prefixes the proposal title with `[Rule of 3 · {occurrence_count}x]` so operator review and `learning_proposals.rule_of_three` highlight mature rules.
  5. Updates the existing pending proposal in place (`title`, `rationale`, `proposed_content`, `updated_at`) instead of inserting duplicate pending rows; otherwise inserts a new pending proposal.
- Both `reassign_session_owner` and `session_routing.reroute` (`looper/agents/v1_domains/session_routing_ops.py`) pass `project_id` into `record_routing_correction_learning`.

## 3. Archived-Bot Orphan Re-homing & Startup Log Hygiene

- **`looper/agents/workspace_cleanup.py`**:
  - `_find_orphaned_manager_tasks` treats active managers as `SELECT id FROM managers WHERE enabled = TRUE AND deleted_at IS NULL` minus archived IDs plus `DEFAULT_MANAGER_ID` (`"manager"`).
  - Preview (`dry_run=True`) continues reporting `orphaned_manager_tasks_matched` and `kind="orphaned_manager_task"` items with full backward compatibility for the closed `/api/v1/workspaces/cleanup_*` response schema.
  - Execution (`dry_run=False`) re-attributes orphaned `tasks.manager_id` to `"manager"`, updates in-memory `TaskRouter._tasks`, moves non-colliding `manager_sessions` rows linked via `legacy_task_id` (guarded by `NOT EXISTS` on the `(manager_id, session_key)` primary key while clearing provider-specific `session_id`/`runtime_type`/`profile_id`/`provider_id`), and updates matching `live_worker_dispatches.manager_id`.
- **`looper/agents/tiers/task.py` (`TaskRouter._manager_for`)**:
  - Preserves routing fallback to `MANAGER_ADDRESS` when `task.manager_id` is not running.
  - Logs once per task at `INFO` when `task.status in _TERMINAL_STATUSES` (`completed`, `failed`, `stopped`, `cancelled`) and keeps `WARNING` once for non-terminal tasks.

## 4. Web Route-Level Code-Splitting

- Extract pure history route helpers (`HISTORY_ROLES`, `HistoryRole`, `isHistoryRole`, `historyHref`) from `web/src/pages/agent-history.tsx` into `web/src/lib/history-routes.ts` and re-export them from `agent-history.tsx` for backward compatibility.
- Convert all 13 top-level pages in `web/src/App.tsx` (`DashboardPage`, `WorkPage`, `DigitalEmployeeHubPage`, `TasksPage`, `ProjectPage`, `SchedulesPage`, `MessageStreamPage`, `LedgerPage`, `IntentsPage`, `MemoryPage`, `GatesPage`, `AgentHistoryPage`, `SettingsPage`) to `React.lazy(...)` rendered inside `<Suspense fallback={...}>` in `<main>`.
- Configure safe vendor chunking in `web/vite.config.ts` so shared React/icon/markdown/terminal/flow libraries do not bloat the initial entry JS chunk.
- **Invariant**: Zero new startup or shell-level `/api/v1/*` requests are introduced; the Suspense fallback is pure UI (`role="status"`).

## 5. Failure Modes & Fallbacks

| Component | Failure Mode | Fallback / Safeguard |
|---|---|---|
| Learning synthesis | DB error or missing table during best-effort proposal upsert | Logged at `DEBUG` and returns `None`; primary reroute/reassign transaction is already committed and unaffected. |
| Orphan `manager_sessions` re-homing | Default manager already owns a row with the same `session_key` | `NOT EXISTS` guard skips colliding rows without violating the `(manager_id, session_key)` primary key. |
| Orphaned task reporting | Original Bot stopped/archived mid-lifecycle | `_manager_for` routes to `MANAGER_ADDRESS`; terminal tasks log `INFO`, active tasks log `WARNING` once. |
| Lazy route chunk loading | Slow network / chunk fetch latency | `<Suspense>` displays a lightweight localized loading fallback inside `<main>` without blocking navigation chrome. |

## 6. Verification & Acceptance Criteria

1. **Learning Flywheel**: Unit/DB tests verify project-scoped and unscoped `pattern_tag` generation, in-place deduplication on repeated corrections, `occurrence_count` & `sample_subjects` aggregation from `session_route_events`, and `[Rule of 3 · Nx]` / `rule_of_three_ready=True` activation at count 3+.
2. **Orphan Re-homing & Hygiene**: DB tests verify archived/disabled/deleted manager tasks re-attribute to `"manager"`, non-colliding `manager_sessions` re-home with cleared provider session state while colliding rows do not raise PK errors, and `TaskRouter._manager_for` logs `INFO` for terminal tasks vs `WARNING` for active tasks.
3. **Web Bundle & Browser Gate**:
   - `cd web && npm run build` produces an initial entry JS chunk `< 1 MB`.
   - `cd web && npx vitest run` passes 100%.
   - `pytest tests/test_gate_pagination_browser.py` passes against the freshly staged `web/dist` with zero unexpected `/api/v1/*` calls and zero page errors.
4. **CI Deflake**: Each of the 4 deflaked test functions passes `10/10` consecutively under `LOOPER_TEST_TIME_SCALE=3`.
