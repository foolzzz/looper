### Added

- **Hot/cold PostgreSQL `SessionJournal` and content-addressed blobs (Wave 2)**:
  - Added database migration `2820` (`session_journal_and_blobs`) creating `session_journal_items` (`(session_scope, epoch, seq)` primary key) and content-addressed `session_journal_blobs` (`sha256` primary key).
  - Added `looper.db.session_journal` with advisory-locked monotonic sequence allocation, automatic hot/cold payload separation (`<= 2 KiB` inline previews with deduplicated cold blobs up to `256 KiB`), and fail-open turn recording for Manager and Live Worker turns.
  - Updated `looper.agents.session_continuation` to reconstruct continuation catch-up from `session_journal_items` first (with `context_boundary_seq` filtering and archived `git_diff` handoff context) and fall back seamlessly to legacy `chat_messages` / `llm_record_events`.
- **Pre-cleanup worktree Git diff archiving**:
  - `LiveWorkerPool` now captures bounded worktree `git status`, unmerged commits, and `git diff` into `session_journal_blobs` before removing isolated worktrees so diagnostic and code-change context survives worktree teardown.
- **Proactive 54-minute prompt-cache idle compaction**:
  - Added `looper.agents.prompt_cache_lifecycle` and wired idle high-context (`>= 200k` tokens) compaction / rollover at 90% of a 1-hour prompt cache TTL (54–58 minutes idle, requiring `>= 2` minutes of warm cache remaining) inside `ManagerAgent.try_suspend_idle`.

### Fixed

- **DSH / runner compaction event recognition and cross-runtime context-overflow self-heal**:
  - Recognized runner `usage` events with `request_kind == "compaction"` (DSH `compaction-basic` / Pi) alongside `compact_boundary` on both `ManagerAgent` and `LiveWorkerPool` to invalidate stale `state_view` and `context_receipts`.
  - Detected provider context-window overflow errors across non-Claude runtimes (DSH / ACP / Codex / Grok) on both `ManagerAgent` (pre-output one-shot rollover + mid-turn post-tool session unbricking) and `LiveWorkerPool` (one-shot `Continuation` rollover), preventing sessions from remaining stuck on oversized native handles.
