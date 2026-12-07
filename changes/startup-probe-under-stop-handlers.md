### Fixed

- **Graceful stop during start-up database probes**: `SIGINT` and `SIGTERM` arriving during the initial database check, degraded database retry or recovery handover, the post-recovery database re-check, or the handover to steady-state signal handlers now trigger a single graceful shutdown without an unguarded signal gap, a stray post-recovery probe, or a duplicate-signal forced exit instead of exiting abruptly on the default signal disposition.
