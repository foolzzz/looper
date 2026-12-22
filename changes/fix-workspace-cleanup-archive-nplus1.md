### Fixed

- Batched stale-task archival in `workspaces.cleanup_run` via a new `db.task_archive.archive_tasks()` helper so archiving N stale tasks runs in O(1) SQL queries and a single JSON write/savepoint instead of an N+1 per-task query loop.
