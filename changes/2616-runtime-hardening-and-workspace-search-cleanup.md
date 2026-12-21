### Fixed

- **Profile listing latency, Agy idle-home event-loop blocking, live worker spend attribution, and API client `task-create --start` compatibility:**
  - Skip OAuth CLI subprocess login probes during `agent_profiles.list`, run OAuth `login_view()` checks concurrently via `asyncio.gather` while preserving each login module's own probe cache and live DB problem state, and keep `profile_registry.registry_view` compatible with existing callers.
  - Short-circuit `agy._remove_idle_homes` on top-level `lstat` mtime and first fresh descendant via `os.scandir`, and offload `processor` prompt/command disk setup via `asyncio.to_thread`, eliminating multi-second event-loop stalls during periodic runs.
  - Preserve `Launch` on `LiveChatSession` / `_LiveHandle` in `LiveWorkerPool`, price `provider_price` turns via `launch.price(actual_model, usage)` without collapsing `$0.0` known costs to `None`, pass `cost_source` to `llm_records`, and record `subscription_equivalent` metadata for OAuth runs.
  - Add `client_policy.refusal_with_reason` diagnostics on forbidden API client server logs and transparent two-step `task_create` + `task_control.start` fallback in `loopercli task-create --start` for API clients when only `ALLOW_OWN` creation fields are supplied.

### Added

- **Expandable per-task agent roster & direct agent session navigation (`web/`):**
  - Add a lazy-loaded per-task agent tree (`TaskAgentsToggleButton` / `TaskAgentsTree`) to every task row in Work (`ProjectTaskTree`, `AttentionGroups`, `Recently completed`) and the Tasks page, plus direct "Open session" links on Task Detail Live Worker rows. Expanding any task lists its Coordinator/Planner main session, Live Worker / Async Reviewer seats, and step Worker/Reviewer runs with zero extra startup requests; clicking any agent opens that agent's conversation directly.
- **Live worker dispatch fencing, workspace cleanup, and cross-task/PR-reference search:**
  - Extend `looper_worker_stop` with `action="abandon"` and optional `reason` to immediately fence unresponsive live worker dispatches, free their seat for replacement, and block late `looper_worker_done` / turn-completion overwrites.
  - Add operator-only `workspaces.cleanup_preview` and `workspaces.cleanup_run` (`/api/v1/workspaces/cleanup_preview`, `/api/v1/workspaces/cleanup_run`) to safely commit-and-remove stale non-running task worktrees and verifiable orphan directories, archive stale failed/stopped tasks, and re-attribute tasks referencing disabled/archived managers back to the default manager.
  - Add operator-only `tasks.search` (`/api/v1/tasks/search`, `loopercli tasks search`) searching across PR/watch/branch references (normalizing GitHub PR URLs to `owner/repo#number`), tasks, live worker summaries, and task room messages.
