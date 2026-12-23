### Fixed

- Create missing parent directories safely when launching one-shot DSH ACP workers/reviewers with a nested `session_dir`, preserve compatibility with unresolved symlinked runtime roots (such as macOS `/var` or `/tmp`), validate `ensure_state_dirs` boundaries against traversal/unrelated paths, and allow per-run DSH `run-sessions` homes and `.local/dsh/acp/patches` files in enforced process confinement.
