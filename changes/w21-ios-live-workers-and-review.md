### Added

- **iOS Live Workers, Auto-Review Toggle & Per-Task Digital Employee Sessions**:
  - Updated `DelegationReceiptParser` and `DelegationReceiptCapsule` to parse enriched task-linked delegation receipts (`协作单 #<id> · 任务 #<taskId>`) alongside legacy receipts, and added a one-tap **Open Task** action directly on delegation cards in `ManagerChatView`.
  - Added typed Swift 6 `LooperKit` models, `LooperAPIClient` methods, and `LooperStore` wrappers for `POST /api/v1/live_workers/{list,read,send,stop,set_review}` and optional `manager_id` support across `manager_sessions/{list,create,rename,archive,restore}` (including `kind == "task"` session metadata and active worker counts).
  - Added a native **Live Workers & Auto-Review** control section and `LiveWorkerDetailSheet` to `TaskWorkspaceDetailView` with a default-off one-tap review toggle (`Review: Off` ⇄ `Review: Async On`), global default persistence, Prompt Cache ratio and duplex status badges, collapsed-by-default seat metadata, live stream events, and read-only-guarded steer/interrupt/release actions.
  - Updated `ManagerSessionSwitcherSheet` to surface per-task Digital Employee sessions (`kind == "task"`) with active worker count badges and one-tap task jump actions.
