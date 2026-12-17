### Fixed

- **Lark catch-up advisory incidents & discovery label**: treated `warn`-grade `lark_catchup:*` checks (`boundary_expired`, `stale`, `too_old`, and transient `pending retry`) as non-actionable advisory warnings in `incident_recorder` so 72-hour historical skipped-window records do not resurrect after manual resolution, synced `incidents.resolve` to `attention_acks` for `fail`-grade catch-up incidents so resolved failures stay settled, and labeled empty-`chat_id` discovery catch-up records as `Chat discovery` instead of `Unknown chat`.
