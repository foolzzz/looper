### Fixed

- **Manager turn lock release on same-tick cancellation**: Bind the session's `lock_owner` atomically inside `turn_lock` acquisition for both user and background turns, so a cancellation on the same event-loop tick as lock acquisition always releases `turn_lock` instead of deadlocking subsequent turns.
- **Resident restore cancellation consistency**: Remove the outer `token.step("claude_start", ...)` wrapper around `_restore_resident` in Manager turn preparation and align `TurnStopped` handling with `_start_turn`, preventing secondary cancellation of stop cleanup and keeping `_process` and tool hooks consistent with `self._claude.started`.
- **Stale terminal goals in Manager prompts**: Remove terminal (`completed`, `failed`, `cancelled`, `stopped`) tasks from `_goal_snapshots` on `GOAL_STATUS` updates and filter terminal snapshots out when rendering active-goal sections for main, scoped, and background side-run prompts.
