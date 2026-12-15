### Changed

- **Bilingual (zh/en) localization for Schedules, Tasks, and Project pages**: Added the shared `looper.locale` i18n helper and localized all visible labels, filters, status badges, run history details, and dialogs across `SchedulesPage`, `TasksPage`, and `ProjectPage` (plus their schedule, workspace, and project settings subcomponents), defaulting to `"zh"` for Chinese browser locales and `"en"` otherwise.
- **Archive and restore for stopped tasks**: Added one-click `Archive` / `归档` and `Restore` / `恢复` actions with an `Archived` / `已归档` toggle view on `TasksPage` and the `ProjectPage` task overview card for `stopped`, `draft`, `init`, `failed`, `cancelled`, and `completed` tasks, with graceful fallback to `/api/v1/tasks/done` on 404.
