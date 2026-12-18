### Changed

- **Event-driven Web realtime SSE multiplexing and sub-second streaming**:
  - Added tab-level singleton `RealtimeHub` (`GET /api/v1/events/stream`) with lazy connect, grace disconnect, `last_event_id` tracking, exponential backoff reconnect (`1s → 15s`), `visibilitychange`/`online` immediate reconnect, and `resync_required` handling.
  - Added `useRealtimeTopic` / `startRealtimeTopic` so zero periodic polling timers run while the SSE stream is open, falling back to polite polling only when SSE is disconnected.
  - Upgraded `WorkConversation` (Manager, Task, and Planner adapters) to render `answer.thinking` as a compact collapsible single-line live-scrolling strip (collapsed by default, auto-collapsing on finish) and `agent.tool.start` as live running tool pills that merge in-place when `agent.tool` completes.
  - Upgraded `LiveWorkerPanel`, `WorkRoomPanel`, and `TaskRoomTab` to direct SSE push (`live_worker.delta`, `live_worker.state`, `room.message`) with zero periodic polling while connected.
  - Migrated all remaining dashboard, tasks, gates, attention, schedules, memory, intents, ledger, projects, desktop approvals, status bar, and agent history polling sites to event-driven `useRealtimeTopic` / `startRealtimeTopic`.
