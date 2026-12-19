### Fixed

- **Digital Employee task progress, phase, activity, and Agent Trace visibility**:
  - Included Live Worker (`live-lw-%`, split by `role_kind`) and `employee`-mode Digital Employee Coordinator (`manager` / `manager-%`) runs in `task_run_rows`, `process_record_runs`, `task_costs`, `list_records`, and `runs/tree` (with `kind = 'coordinator'` and Live Worker `seat_key` projection), while keeping `planner`-mode Manager chat exclusion intact and excluding Live Workers from Planner `step_attempts` missing-attempt checks.
  - Persisted normalized `llm_record_events` (`system/init`, `assistant` thinking/text/tool_use, `user` tool_result, and `result`) and rich launch/profile metadata during Live Worker turns so Agent History displays full execution traces.
  - Emitted full lifecycle `task_activity` (including throttled tool calls via SSE broadcaster), `tasks.phase` transitions (`pending` → `coordinating` → `working` → `completed`/`failed`), and structured `task_journal` progress notes across both Digital Employee Coordinator turns and Live Worker lifecycle events.
