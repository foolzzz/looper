### Fixed

- **Suppress false model-mismatch INFO log for Claude Code aliases**: closing a run record now checks the account's alias map before logging a difference between the requested launch model and the runtime's reported init model, so aliases such as `opus` resolving to `claude-opus-5-5` are not logged as mismatches.
