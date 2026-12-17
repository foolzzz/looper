### Fixed

- **Completed task archival on Work Workbench**: added `"completed"` to `ARCHIVABLE_TASK_STATUSES` in `web/src/lib/work.ts` so completed tasks can be archived directly from the Workbench project tree, recently completed list, and task header.
- **Deletable built-in Agent Profiles**: allowed operator deletion of unused built-in Agent Profiles (such as `claude-code/opus`, `claude-code/fable-5-2`, `claude-code/sonnet-5-5`, and `claude-code/haiku-5-5`) in both `/api/v1/profiles/delete` and Settings → Agent Profiles, while preserving all active reference guards and recording deleted built-in profile tombstones in `system_settings` so future `seeds.sql` replays do not resurrect them.
