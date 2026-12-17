### Added

- **Playbook CLI (`loopercli playbook`)**: Add first-class `loopercli playbook` (and `playbooks` alias) commands (`list`, `get`, `put`, `update`, `delete`, `match`) with `--sop-file` partial read-modify-write support and safe local operator-token auto-discovery.
- **Faster Manager Responses**: Add startup pre-warming and stale-while-revalidate caching to `ManagerOps.tools_problem()`, parallelize database section reads in `ManagerAgent._sections()`, and wire `WarmAcpPool` standby priming into fleet startup, `manager_sessions.create`, `manager_sessions.reset`, and post-adoption refill.
