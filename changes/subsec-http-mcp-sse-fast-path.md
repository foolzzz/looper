### Added

- **In-process Streamable HTTP MCP (`POST /api/agent/v1/mcp`)**: Serve JSON-RPC 2.0 MCP requests (`initialize`, `ping`, `tools/list`, `tools/call`, and `202 Accepted` notifications) directly inside `AgentHTTPServer` using existing bearer-token scoping (`ManagerOps`, `PlannerOps`, `TaskManagerOps`, `RoomOps`), with `http_server_config` support and `looper mcp-server` stdio fallback.
- **Unified global SSE event bus (`GET /api/v1/events/stream`)**: Add `Broadcaster.publish_topic`, `?topics=` filtering, `Last-Event-ID` replay with `resync_required`, 15s heartbeats, central `*.changed` mutation notifications, `room.message` broadcasts, and `LiveWorkerPool` 30ms token micro-batch coalescing for `live_worker.delta` / `live_worker.state`.
- **Operator chat thinking & tool-start streaming**: Register and emit `answer.thinking` and `agent.tool.start` events on `operator_chat.reply_events`.

### Changed

- **Manager `<50ms` hot-turn fast-path**: Add immediate `T+0ms` `turn.started` + `thinking` ack, memory-first 0-DB quick-route guards across intent/ledger/memory/gate routers, in-process `config_revision` prepared-config snapshot caching, concurrent dynamic prompt reads, and `<state_delta>` hash diffing for active resident sessions.
- **Same-task live worker resume with evolving responsibilities**: Narrow `compute_prompt_signature` to the invariant seat skeleton and deliver changed `role_charter` / `owned_paths` via a User-Prompt `<assignment_update>` block while keeping the frozen system prompt and `provider_session_id` KV-Cache intact.
