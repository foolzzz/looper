### Fixed

- **Session routing concurrency, lineage, and delivery consistency**: atomically claim routing proposals before creating sessions or delivering messages, return idempotent receipts on post-commit retries, validate bot/session candidate pairs when confirming with a bot override, propagate `visited_sessions` and `hop_depth` through the HTTP chat delivery path to prevent automatic bounce-back loops, and persist direct routes in a pending state until bus publication succeeds.
- **Execution host concurrency admission**: enforce `max_concurrent_runs` atomically per execution host with slot acquisition, release, and expiration reconciliation so concurrent requests contending for the final slot cannot oversubscribe a host.
- **Chat incremental cursor ordering**: serialize per-session `chat_messages` inserts with a transaction-scoped advisory lock and read pages in a consistent snapshot so late-committing concurrent writes cannot be skipped by `after` cursor pagination.
