### Changed

- **Manager confirmation TTL tolerant of intervening read-only turns**: pending
  high-risk confirmations (`CONFIRMATION_TTL_SECONDS = 600`) now stay valid with
  their stable short `confirmation_id` across intervening read-only
  clarification/question turns within the 10-minute window instead of lapsing on
  the very next non-confirming message. Confirmations still clear immediately on
  confirmation, explicit cancellation/rejection, a stopped turn, a mutating
  turn, outside content entering the turn, replacement by a newer confirmation,
  session reset, or expiry after 600s, preserving sender/chat identity binding,
  outside-content re-checks, and typed vs button confirmation parity.
- **One-turn task creation when unambiguous**: when the operator gives a clear
  execution, build, or fix request for an unambiguous existing project and
  directory without destructive or external side effects, the Manager now
  creates and starts the task immediately in one turn
  (`looper_task_create(..., start=True)`) and replies with a clear receipt
  (task ID, title, project, and stop/modify reminder). Explicit 1-step
  confirmation is still required when creating a new project or directory, when
  the target project/directory or requirement is ambiguous, or when the request
  carries destructive or external side effects.
