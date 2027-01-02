### Fixed

- **Live worker budget admission, usage billing, and smart-routing circuit fallback**:
  - Enforce `cost_guard` admission and reservation before every Live Worker and Reviewer model attempt, releasing or settling reservations on completion, failure, and cancellation, and blocking over-budget turns with zero model calls.
  - Normalize Codex Live token usage by subtracting cached and cache-write tokens from inclusive `inputTokens` and diffing cumulative thread totals across turns so multi-turn dispatches do not double-count cache or prior turns.
  - Preserve runtime-reported costs and unknown (`None`) usage/cost semantics when token counts are unreported instead of fabricating `$0.00` or overwriting runtime bills, while still billing explicit zero-token turns as `$0.00`.
  - Settle the first attempt's `llm_records` row, `cost_guard` reservation, and `llmrec` route before context-recovery rebuilds, open a separate child record bound to the rebuilt session's `llmrec` route for the retry attempt, and guarantee terminal settlement when cancellation occurs during recovery rebuild or retry execution.
  - Propagate open smart-routing circuit-breaker fallback profiles through Stage 6 compatibility checks into `load_agent_settings` so launchers actually switch off a degraded fast baseline profile.
