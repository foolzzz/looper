### Added

- **Multi-Repo Workspace Groups (W14-B)**: Projects can now link up to 8 local companion Git repositories (persisted in `system_settings["projects.workspace_groups"]`) with strict symlink/repo-root/alias validation, atomic aligned task worktree provisioning with automatic rollback on partial failure, concurrent cross-repo status & diff aggregation, and dirty-protected cleanup via `/api/v1/workspace_groups/*`. Added a Project Settings Companion Repositories configuration card and a lazy-loaded cross-repo switcher bar inside the Workbench Git & PR panel.
