### Added

- **Context receipt persistence fixes, 5m vs 1h prompt-cache clock sniffing, intra-session Bot memory diffs, and Tidy-up parity**:
  - Fixed `ManagerAgent._persist_context_receipts` omitting `session.key` when persisting `manager_sessions.context_receipts`, added atomic `sync_compaction_gen` DB synchronization on compaction while preserving `instructions_sha` alongside `agy_launch_cursor`, and fixed `bot_memory_ops.enabled_for_bot` to read `system_settings.get_settings(("bot_memory.enabled",))` (plus `enable_globally` option on `/api/v1/bots/memories/converge` and `BOT_MEMORY_CONTRACT` system-prompt wiring).
  - Added `observe_cache_ttl_seconds` in `looper/agents/prompt_cache_lifecycle.py` to distinguish Anthropic 5-minute vs 1-hour ephemeral prompt caches and skip proactive 54-minute idle compaction on 5-minute caches.
  - Added compact line-level `Added`/`Removed` Bot operational memory delta rendering (`render_bot_memory_line_diff`) for reused Live Worker `<context_update>` ride-alongs.
  - Enhanced RFC 0001 `Tidy-up` with a deterministic zero-LLM transient PR/commit/CI status-line migration pass into `memory/journal-YYYY-MM.md` (sparing owner rules and `[protected]` lines) and optional verbatim `quote_anchor`-verified missed-preference extraction from pure operator direct-chat sessions.
