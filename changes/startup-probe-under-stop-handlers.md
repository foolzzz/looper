### Fixed

- **Graceful stop during start-up database probes**: `SIGINT` and `SIGTERM` arriving during the initial database check or the post-recovery database re-check now take the graceful start-up shutdown path instead of exiting abruptly on the default signal disposition.
