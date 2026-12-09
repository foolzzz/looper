### Fixed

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
