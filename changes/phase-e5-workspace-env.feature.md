### Added

- **Declarative worktree lifecycle hooks and pluggable remote environment provider**: added opt-in per-project worktree setup/teardown hooks (`copy_files`, `setup_command`, `teardown_command`, optional `.looper/workspace.yaml` fallback), pluggable `local` / `ssh_devbox` / `recipe` environment provider drivers backed by a write-ahead `workspace_env_instances` ledger (migration `2690`), `/api/v1/workspace_env/*` operator endpoints, and the project settings configuration card.
