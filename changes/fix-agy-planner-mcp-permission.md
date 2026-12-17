### Fixed

- Allowed read-only Agy resident sessions (such as task Planners) to invoke MCP tools belonging to servers explicitly attached to the session (such as `looper` for `looper_task_roles` / `looper_task_role_set` / `looper_task_concurrency`), while keeping shell execution, file edits, and unattached MCP servers strictly denied.
