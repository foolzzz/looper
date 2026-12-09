### Fixed

- **DB lock ordering, retention re-read, and runtime hardening**:
  - `step_check_runs.create_run` now locks the owning `tasks` row (`FOR KEY SHARE`) before `task_steps` (`FOR UPDATE`) to match `tasks.reset_task_for_restart` and `tasks.delete_task`, preventing `DeadlockDetectedError` under concurrent task restarts or deletions.
  - `message_stream.retain_bodies` now re-reads `app_body_retention_days` and `body_retention_days` under `FOR UPDATE` inside each batch transaction so retention extensions take effect immediately on the next batch.
  - `MemoryWriteService` now checks candidate existence and identity before creating a worktree and again immediately before Git fast-forward (cleanly discarding the temporary worktree and branch if deleted mid-write), and clears repo reconciliation state on post-Git DB writeback timeouts/failures so the next pass reconciles instead of stranding a candidate in `writing`.
  - `llmrec.capture` now preserves `error` payloads from Chat Completions SSE frames (marking them `upstream_error`), guards Anthropic `message_start`/`message_delta` `usage` against `null` or non-dict values while filtering `null` fields, and `RunnerTurn.call_tool` requires `wait_seconds` to be finite before extending tool timeouts.
  - `SpawnService` now coordinates in-process `CANCELLING` transitions with `_clear_active` so queued explorers wake promptly when cancellation completes instead of exiting early to wait for the polling scan.
