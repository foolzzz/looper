### Added

- **Autonomous single Task Room `@mention` collaboration & Peer Critic consensus**: added migration 2770 (`autonomous_room_and_specialists`) with room threading, delivery state, resolution tracking, specialist registry/memory tables, and 4D metrics columns; added natural `@mention` parsing (ignoring code blocks and emails), optional `to` and auto-bound `reply_to`, First-User-Prompt `<team_roster>`, concurrency-safe inline Wake-on-Mention delivery (`steered`/`queued`/`woken`/`resumed`/`ignored` with per-seat locking and cold-wake throttling), dual-dimension 3-round ping-pong hard circuit breaker, deterministic `resolved_by` transitions, and All-Seats Consensus with Reviewer as a read-only Peer Critic.

### Changed

- **Pipeline soft sunset to `employee` coordinator mode by default**: switched the production default coordinator mode to `employee`, routed task creation/start, Quick Squad launches, and `kind="agent"` schedules (`schedule:<schedule_id>` for continuing sessions) to Digital Employee coordination, added full `employee`-mode `stop`/`cancel`/`restart`/`start_over` and schedule-timeout lifecycles, exposed optional `coordinator_mode` on `TaskInfo`/`TaskDetail`, and added dynamic `LIVE_WORKERS_CONTRACT` guidance for Digital Employees.

### Fixed

- **Task Room operator post and seat visibility**: fixed `tasks.room_post` reading `room_ops.room` (instead of `_room`) so operator messages wake Live Workers, and merged Live Worker seats into `room.task_view`.
