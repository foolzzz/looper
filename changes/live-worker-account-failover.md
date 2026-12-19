### Fixed

- **Live Worker account failover and auto-offline**: integrate `LiveWorkerPool` with `account_pool.handle_account_failure_and_next` and profile fallback chains on `AccountPoolError` / `401 Unauthorized` / rate-limit failures so broken accounts are quarantined (`signed_out` / cooled down), healthy sibling accounts or fallback profiles are rotated automatically, and unrecoverable seats are taken offline with an explicit `worker_auth_offline` coordinator wake.
- **Restart / start-over lingering runtime guard**: stop any lingering coordinator turn/process and release both DB-active and in-memory orphan live worker handles before starting, restarting, or starting over an employee-mode task.
