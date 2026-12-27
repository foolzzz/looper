### Added

- **Unified Work Items ledger, human-readable Needs You validator, and mandatory Waiting wakeups (Migration 2840)**: added `work_items`, `work_item_events`, and `work_item_links` tables with optimistic locking (`version`), deterministic `Needs You` machine-leak validation (`asks[]` / `answers[]`), mandatory `waiting` wake-source binding with 72-hour fallback via `WorkItemWakeSweeper`, bidirectional `Attention` / `UserGate` / `CompletionLedger` deduplication (gated behind default-off `work_items.enabled`), and `/api/v1/work_items/*` endpoints.

### Fixed

- **Dangling stopped-task user gates in Attention**: excluded open gates belonging to `stopped` parent tasks from `attention` pending counts so stopped tasks do not leave stale pending alerts.
