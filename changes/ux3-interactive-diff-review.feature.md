### Added

- Added a read-only `POST /api/v1/tasks/diff` (`tasks.diff`, `ActionLevel.MACHINE`) endpoint reusing `task_changes`'s repository and branch boundaries to return bounded unified diffs (including untracked text files, binary detection, and size caps).
- Added a built-in interactive Diff viewer (`WorkDiffViewer`) with `对话 | 代码改动` tab toggle in the Work task header, Unified and Split views, file click-through from `WorkChanges`, and line-level review comments that format and dispatch directly back to the task's Planner or Task Manager in one click.
