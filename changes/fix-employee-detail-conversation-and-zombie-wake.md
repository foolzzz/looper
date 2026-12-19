### Fixed

- Allow idle `AcpResidentSession` / `FallbackAcpResidentSession` processes to stop on `try_stop_if_idle()` while preserving saved session IDs and usage totals, preventing Manager `SessionRouter` from wedging at `max_resident` with `resident_busy`.
- Guard employee task activity broadcast in `start_ready_task` / `control_task` so observability errors can never block coordinator wake-ups.
- Skip stale or replayed `live_worker_wake` envelopes in `ManagerAgent` when the owning task is already stopped, cancelled, completed, or failed.
- Show employee-mode conversation history (`task-chat:<task_id>` + live `watchChat` updates), enable "Talk to this task", and display factual employee coordination status instead of `Pending` on Task Detail.
