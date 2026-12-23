### Fixed

- Create missing parent directories safely when launching one-shot DSH ACP workers/reviewers with a nested `session_dir` (and reject symlink parents or `..` traversal in `ensure_state_dirs`).
