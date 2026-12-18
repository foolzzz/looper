### Fixed

- Guard worktree O(1) trash-rename removal against targeting the repository root or its ancestors, and sweep leftover trash directories inside `.looper-templates/` and `.looper-prepared/` at startup.
