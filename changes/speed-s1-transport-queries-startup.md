### Added

- **HTTP/1.1 Keep-Alive & automatic `gzip` compression**: reuse persistent HTTP/1.1 connections (up to 200 requests, 30s idle timeout, immediate idle close on shutdown) for non-streaming responses with known `Content-Length`, and compress JSON/text/JS/CSS/SVG responses larger than 1 KiB when clients advertise `Accept-Encoding: gzip`.
- **Optional Wire-Diet chat history trimming**: added optional `wire_diet` flag on `operator_chat.messages` (default `false`) to truncate oversized bodies (> 2048 chars) with `content_truncated` and `full_content_length` metadata, plus `operator_chat.message_detail` for on-demand full message retrieval.

### Changed

- **Hot-path PG query parallelism & projection caching**: parallelized independent read-only sub-queries in `projects.task_detail` and `overview.build_overview` via `asyncio.gather`, and added a bounded 2s LRU projection cache for `tasks.detail` invalidated on mutations and broadcaster events.
- **Zero-PG live Activity SSE**: stream structured `ActivityEvent` payloads directly from `Broadcaster` memory on `tasks.activity_stream`, ignoring non-activity topics and falling back to PostgreSQL catch-up only on initial connect, resync, overflow, or legacy thin wakeups.
- **Append-only bus journal deltas & group-commit flush**: replaced per-message `os.fsync()` and full-file JSONL rewrites on `claim_notice`, `checkpoint_answer`, `mark_consumed`, and `save_reply_parts` with append-only delta lines folded on replay, periodic group-commit flushing, and bounded compaction.
- **Manager / WebChannel SSE delta coalescing**: coalesced high-frequency `answer.delta` and `answer.thinking` frames (30ms / 256-char threshold) with immediate barrier flushes on tool calls and terminal events.
- **Startup migration fast-path & lazy optional loops**: preloaded `schema_migrations` in a single `SELECT name FROM schema_migrations` query during startup checks and deferred idle polling loops for unconfigured optional background services until their first configuration mutation.
