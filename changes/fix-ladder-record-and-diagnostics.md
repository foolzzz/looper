### Fixed

- **Escalation ladder `llm_record` isolation and diagnostics** (#2392, #2380):
  - Pass `record_id=None` on deterministic ladder retries and handoff gates (`_ladder_retry`, `_ladder_handoff_gate`), and guard `step_attempts.decide_attempt` with `attempt_id IS NULL` so an `llm_record` already attached to another step's attempt can never be reassigned.
  - Log warnings with tracebacks when escalation ladder consult lookups fail instead of silently swallowing errors.
  - Record `ladder_strong` profile source provenance (`Layer.LADDER_STRONG`) on Worker settings and Planner dispatch activity when a step escalates to `ladder_strong_profile`.
  - Fail the step cleanly at ladder handoff when `user_gates` is disabled (`GatePolicy.OFF` / `UNATTENDED`) instead of opening an unactionable gate that stalls the task.
  - Recover an `ANSWERED` ladder consult whose retry was cut off by a restart directly into an advisor-guided retry carrying the stored advice, and map `cancelled` consults to `ConsultState.FAILED` so restarts neither drop advisor guidance nor loop advisor consults.
