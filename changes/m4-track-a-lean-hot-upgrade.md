### Fixed

- **Zero-downtime hot upgrades with active steps (#2277)**: added migration `2900` (`step_result_receipts`) and a transactional `at-least-once persist, at-most-once apply` receipt protocol so terminal worker and reviewer results persist to PostgreSQL before releasing keeper directories, apply atomically with step state and initial progress activity, replay automatically on control-plane startup, and reconcile cleanly in `handoff.json` v2 upgrade accounting.
- **Dead-path retirement for legacy memory writes**: retired automatic background writes into legacy `specialist_memories` and `manager_scratchpad_entries` in favor of the 4-tier `bot_memories` store while preserving all legacy tables and read-only convergence paths.
