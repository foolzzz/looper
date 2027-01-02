### Fixed

- **Unified task board and task workspace detail stability**: normalized `needs_you` payloads with top-level `options`, `version`, `ask_id`, and `user_gate` fallbacks; handled standalone Work Items with `task_id: null` safely during search and navigation; normalized registered `execution_host` objects to render host names and pass host IDs to remote diff/preview panes; switched the unified detail chat composer to send structured `operator_chat/send` target objects with client `message_id`; and removed the archive `404` fallback to `/api/v1/tasks/done`.
