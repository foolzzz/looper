### Added

- **macOS Desktop Quick Ask Live Workers & Digital Employee task sessions**:
  - Surface per-task Digital Employee sessions (`kind: "task"`, `task:web:<task_id>`) with live worker count badges in macOS Quick Ask target selection, and forward `manager_id` when creating fresh sessions for peer Digital Employees.
  - Lazily display a compact Live Workers pill strip when a task or task-session target is selected in Quick Ask, allowing direct seat steering (`delivery: "steer"`), 1-click interrupt/redirect (`⚡ Interrupt`, `delivery: "interrupt"`), and a 1-click default-off async review toggle (`POST /api/v1/live_workers/set_review`).
  - Derive distinct macOS pop-out window keys for per-seat Live Worker views (`#work/task/<taskId>?liveWorker=<seatKey>` / `#tasks/<taskId>?liveWorker=<seatKey>`) and per-session Digital Employee views (`#work/manager/<managerId>?session=<sessionKey>`) so multiple Live Worker streams can be tiled side-by-side.
