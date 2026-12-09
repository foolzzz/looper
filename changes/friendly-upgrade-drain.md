### Added

- **Step-boundary upgrade drain (`looper service upgrade --drain-runs`)**: Wait for all active Worker and Reviewer runs (including keepable runs) to reach a clean step boundary (`scope="runs"`) before stopping the control plane, instead of detaching keepable runs under the default `turns` scope. Deploy reports include `drain_scope`, `--dry-run` previews the runs drain and active runs, and the dashboard `DrainBanner` shows live counts of active runs and turns finishing before restart.

### Fixed

- **In-turn child admission deadlock during drain**: Allow synchronous in-turn children (such as Explorer subagents and Advisor calls) whose parent turn already holds a running admission slot, as well as parents reclaiming a lent slot, to acquire admission while a service drain is active, while continuing to hold brand-new top-level turns and runs until after restart.
