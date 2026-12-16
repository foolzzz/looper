### Added

- **Autonomous EntityWatch exponential-backoff poller & PR auto-enroll**: added `EntityWatchPoller` with bounded exponential backoff (`180s` to `3600s` cap, resetting on actionable change), automatic `RESOLVED` transitions for merged/closed PRs, human-commit takeover auto-pause, CI/review `InboundEvent` dispatch with bot allowlist filtering, the operator-only `POST /api/v1/digital_employees/watches_poll` endpoint, and best-effort `watch=true` PR auto-enrollment in `tasks.pr_create`.
