### Added

- **Task-layer advisor profile initialization and configuration** ([#2179](https://github.com/foolzzz/looper/pull/2179)):
  - Added `looper_task_advisor_init` for Planners on new tasks in projects with `advisor` enabled, allowing the Planner to inspect compatible profiles (filtered by `no_tools`, non-gateway-translated, `price_blocks_cap`, non-ACP, and project allow-list), budgets, judge pricing, and the suggested default before initializing the task's advisor profile (`planner`) or explicitly declining (`off`/`declined`).
  - Added `POST /api/v1/tasks/advisor_profile` (and generated CLI), optional `advisor_profile_id` on `tasks.create`, and Task Create / Task Agents UI controls so users can configure or override `advisor` and `advice_check` profiles per task with user choices taking precedence over the Planner.
  - Added operator-only `advisor_project_default.get` / `advisor_project_default.update` (with `looper-config/v4` export/import), per-consult profile snapshotting on `agent_spawns`, and a dedicated **Platform features** (`platform_feature`) group in Settings → Model Uses for `advisor` and `advice_check`.
  - Pre-upgrade tasks (`advisor_profile_state IS NULL`) and projects with `advisor` off keep their existing behavior and byte-identical Planner prompts/contracts unchanged.

### Changed

- New tasks in projects with the advisor on no longer consult the advisor unless the Planner (or the user) picks an advisor profile for the task.
