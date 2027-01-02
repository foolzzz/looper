### Fixed

- **iOS SSE & store resilience**:
  - Reset SSE reconnect backoff only after receiving a complete event frame or surviving past a healthy window so repeated short-lived EOF connections escalate backoff and honor `maxAttempts`.
  - Commit `Last-Event-ID` only when a complete blank-line-terminated SSE event with data is dispatched, discarding incomplete EOF frames.
  - Distinguish unexpected premature EOF and unsaved final replies from normal completion in direct chat streams, surfacing actionable retry guidance while preserving local unconfirmed turns.
  - Scope 1-tap `Needs You` optimistic transitions and failure rollbacks to the individual board card so concurrent approvals and refreshes are not overwritten.
  - Restore Automations and Contract Gates refreshes during SSE `resync_required` recovery, guard server switching and disconnect flows with `connectionGeneration`, and bound debounced refreshes with a max-wait ceiling.
  - Align iOS task board badges and labels for active worker seat names (`role_key`/`title`), changed files vs. open comment files, and mid-turn steer delivery receipts (`steered`/`woken`/`queued_after_turn` with `fallback_reason`).
