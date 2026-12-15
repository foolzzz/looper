### Added

- **First-class archival for non-active tasks and Settings Manager session archival**:
  - Added `tasks.archive`, `tasks.unarchive`, and `tasks.archived_list` operator-only `/api/v1` endpoints backed by `system_settings` (`tasks.archived`), allowing `stopped`, `draft`, `init`, `failed`, `cancelled`, and `completed` tasks to be archived while preserving their real status, git history, logs, and lessons (active tasks or tasks with a live Planner are rejected with `409 conflict`).
  - Excluded archived tasks from `overview` (`attention`, `ready`, and `draft` counts) and from `work_list` open/ended sections so archived stopped/draft/ready tasks no longer clutter active work lists or attention counts.
  - Added `Archive` / `Unarchive` actions and an `Archived` badge to the `TaskDetail` header for non-active tasks, and added session archive/restore controls plus a collapsible `Archived sessions` section to the Settings `ManagerSessions` panel.
