### Added

- **Cross-route LLM trace deduplication & PostgreSQL full-text search (Migration `2970`)**: added content-addressed, zlib-compressed, pre-hash secret-redacted `llmrec_blobs` storage with reference-counted GC and GIN `tsvector` search indexes on `llm_requests`.
- **Magpie-style LLM Trace Inspector API & Agent/MCP self-debug tools**: added `/api/v1/llm_traces/{search,waterfall,request_detail,diff_turns}` for full-text trace search, multi-worker Gantt waterfalls, structured turn inspection, and KV-cache prefix Prompt Diff, plus 3 default-off read-only secret-redacted tools (`looper_trace_search`, `looper_trace_get_request`, `looper_trace_diff_turns`).
- **Unified Linear-style Dashboard Aggregation API**: added `/api/v1/dashboard/{task_board,task_workspace}` projecting `tasks`, `work_items`, live worker micro-status, PR/CI status, diff counts, and inline `Needs You` payloads into 5 board columns (`planned`, `in_progress`, `needs_you`, `waiting`, `done`) with `dashboard.task_board.updated` SSE events.
- **Remote Devbox read-only Diff & loopback SSH Port-Forwarding API**: added `/api/v1/remote_worktree/{diff_files,file_patch,port_forward_start,port_forward_stop,port_forward_list}` gated behind `remote_execution.enabled` and `remote_execution.worktree_preview.enabled` with strict allowlist, path-traversal, and `127.0.0.1`-only loopback enforcement.

### Fixed

- **`loopercli worktree-diff` command dispatch**: fixed the inverted `(ctx, args)` parameter order on `_worktree_diff` so `loopercli worktree-diff {files,patch,comments,inject}` dispatches cleanly.
