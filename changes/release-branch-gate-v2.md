### Internal

- The release gate accepts a commit on `release/X.Y.Z` only when it is an exact cherry-pick of a `main` commit, a version-metadata edit, or named by `docs/releases/approvals/<tag>.toml` already merged on `main`. A conflict resolution needs that line before the tag is pushed.
