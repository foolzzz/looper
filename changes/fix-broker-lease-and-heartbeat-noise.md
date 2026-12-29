### Fixed

- **Credential Broker automatic lease renewal and 1h default TTL**: added bounded background lease renewal while owning live workers remain active, raised the default broker lease TTL from 900s to 3600s, and wired immediate renewal cancellation on worker stop/revocation or startup failure to eliminate mid-run `rejected_expired` proxy rejections.
- **Digital Employee heartbeat overdue warning noise**: excluded inactive task-sourced ledger items (`failed`, `stopped`, `init`, `draft`, `completed`, `cancelled`) from active SLA patrol and suppressed redundant escalations when the overdue set shrinks without new breaches.
