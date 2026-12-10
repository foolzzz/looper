### Fixed

- **Planner context rotation and DSH output ceiling** (#2400, #2408): gate the
  25-turn unmeasured-context rotation on runtimes with
  `reports_request_context = True` so runtimes without request-context
  reporting keep session resume intact; scope proactive 85% rotation to
  non-self-compacting runtimes, announce proactive rotations in task activity,
  and attempt a handoff turn when live; centralize context-overflow text
  matching in `looper/agents/failures.py` and inspect only typed error fields
  and error envelopes (never model output text or stale `context_full` state on
  transient errors); preserve the full 256k DSH output ceiling on 1M-window
  models while keeping positive compaction headroom on smaller windows.
- **Escalation ladder classic limits, missed messages and handoff cleanup**
  (#2403): settle advisor advice before the escalation ladder runs; respect
  `DecisionContext.allowed()` (`max_step_retries`, verification round limits,
  `escalate_on_exhaustion`, check-budget exhaustion, and `RECHECK` on errored
  checks); carry and clear `step.missed_messages` through ladder retry, advisor
  and handoff paths; clean up step workspaces and reviews when a ladder handoff
  skips a step; return `float | None` from `attempts.last_attempt_cost` and fail
  closed on strong-profile budget checks when the read fails.
- **Checkpoint review-skipped visibility** (#2185): persist a bounded
  `review_skipped` reason on `step.result` (preserved across later step result
  updates) and emit an explicit warning activity when a critical step proceeds
  without its checkpoint review after repair fails.
- **Task lifecycle, delete guard and stop race handling** (#2337, #2407, #2297):
  unregister and stop a `PlannerAgent` and mark the task failed when
  `PlannerAgent.start()` raises; return typed `ErrorCode.TASK_ACTIVE`
  (`task_active`) from task deletion when a task is active or still has a
  registered Planner and match on `err.code === "task_active"` in the Tasks
  page; accept optional `expected_run_no` on `task_control.stop` and return
  `409 Conflict` (`task_run_changed`) instead of `200 stopped: true` whenever a
  stop targets a stale run or loses a concurrent `run_no` race.
- **Service upgrade timing breakdown and kept-run reconciliation** (#2306, #2277):
  record `stop_seconds`, `install_seconds`, `relaunch_seconds`, and
  `startup_total` alongside `gap_seconds` in `service_upgrade` reports and
  document the breakdown; reconcile `kept_before` against actual `detach_kept`
  handoff outcomes and clean pre-start completions so runs that finished cleanly
  before or during restart do not trigger false shortfall alerts.
