### Fixed

- Guarded `workspaces.impact()` to apply only to `tasks.delete` and `workspaces.discard` so operator calls to `/api/v1/workspaces/cleanup_run` no longer fail with `503 unavailable` due to a missing `task_id` lookup.
