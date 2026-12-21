### Fixed

- **Profile listing latency, live worker spend attribution, and API client `task-create --start` compatibility:**
  - Skip OAuth CLI subprocess login probes during `agent_profiles.list`, run OAuth login checks concurrently with a short TTL cache keyed by function identity, and keep `profile_registry.registry_view` compatible with existing callers.
  - Preserve `Launch` on `LiveChatSession` / `_LiveHandle` in `LiveWorkerPool`, price `provider_price` turns via `launch.price(actual_model, usage)` without collapsing `$0.0` known costs to `None`, pass `cost_source` to `llm_records`, and record `subscription_equivalent` metadata for OAuth runs.
  - Add `client_policy.refusal_with_reason` diagnostics on forbidden API client server logs and transparent two-step `task_create` + `task_control.start` fallback in `loopercli task-create --start` for API clients when only `ALLOW_OWN` creation fields are supplied.

### Added

- **Live worker dispatch fencing, workspace cleanup, and cross-task/PR-reference search:**
  - Extend `looper_worker_stop` with `action="abandon"` and optional `reason` to immediately fence unresponsive live worker dispatches, free their seat for replacement, and block late `looper_worker_done` / turn-completion overwrites.
  - Add operator-only `workspaces.cleanup_preview` and `workspaces.cleanup_run` (`/api/v1/workspaces/cleanup_preview`, `/api/v1/workspaces/cleanup_run`) to safely commit-and-remove stale non-running task worktrees and verifiable orphan directories, archive stale failed/stopped tasks, and re-attribute tasks referencing disabled/archived managers back to the default manager.
  - Add operator-only `tasks.search` (`/api/v1/tasks/search`, `loopercli tasks search`) searching across PR/watch/branch references (normalizing GitHub PR URLs to `owner/repo#number`), tasks, live worker summaries, and task room messages.
