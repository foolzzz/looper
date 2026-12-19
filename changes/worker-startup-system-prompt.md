### Added

- **Worker startup system prompt inspector**: `POST /api/v1/live_workers/read` now returns the exact startup `system_prompt` persisted in each worker's `prompt.md` (read asynchronously off the event loop with a 256 KiB safety cap, while keeping `live_workers/list` and SSE summaries lean). The Web/Desktop `LiveWorkerPanel` and native iOS `LiveWorkerDetailSheet` display a collapsed-by-default **Startup System Prompt** viewer with character count, one-click Copy, and graceful fallback when no prompt file is present.
