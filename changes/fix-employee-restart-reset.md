### Fixed

- **Employee-mode task restart reset & startup self-healing** (#2652): atomically clear terminal task columns (`completed_at`, `attempt_ended_at`, `error`, `fail_kind`, `result_summary`, `process_record`, `delivery`, terminal `phase`) and increment `run_no` via `reset_task_for_restart` on employee-mode `restart` / `start_over`, and idempotently repair pre-existing active rows with stale terminal timestamps on server startup so restarted tasks stay visible and recover across restarts.
