### Added

- **Configurable Bot dispatch routing (`manager_id` / `projects.default_manager_id`)**:
  - Projects now support an optional `default_manager_id` (`projects.default_manager_id` column, validated against enabled non-deleted Managers), editable via `project_admin.update`, `projects.update` (`loopercli projects update --default-manager-id`), and the Project Settings UI.
  - Task creation (`looper_task_create`, `loopercli task-create --manager-id`, and `tasks.create`) resolves the dispatch Bot in precedence order: explicit `manager_id` > project `default_manager_id` (for API clients, operators, and the default Manager) > caller's `manager_id`, and wakes the resolved target Bot directly on start.
  - Existing schedules can now change their dispatch Bot (`manager_id`) via `schedule_admin.update`, `schedules.update` (`loopercli schedules update --fields '{"manager_id":"..."}'`), and the Schedule edit form, with owner policy/scope and `notify_target` compatibility validation. `schedules.list` and `schedules.get` now expose `manager_id` and `manager_name`.
