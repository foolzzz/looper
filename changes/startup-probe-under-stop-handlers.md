### Fixed

- **Graceful stop during start-up database probes**: `SIGINT` and `SIGTERM` arriving during the initial database check, degraded database retry or recovery handover, or the post-recovery database re-check now take the graceful start-up shutdown path without an unguarded signal gap or a stray post-recovery probe instead of exiting abruptly on the default signal disposition.
