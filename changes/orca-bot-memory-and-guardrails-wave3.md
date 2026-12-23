### Added

- **Bot 4-tier operational memory, 6 host guardrails, nightly Tidy-up, and obs-srv proposal write-back (Wave 3)**:
  - Fixed Domain Bot `looper_memory_propose` mounting and added `obs-srv` `/v1/apply` optimistic-lock write-back support to Diff-gated `learning_proposals.create`/`decide(apply_to_vault=true)`.
  - Added PostgreSQL migration `2830` (`bot_memories`, `bot_memory_history`), per-Bot 4-tier operational memory (`SOUL.md`, `MEMORY.md`, `memory/<topic>.md`, `memory/archive.md`), bidirectional local Markdown mirroring under `~/looper-managers/<bot_id>/`, idempotent convergence of legacy `specialist_memories`/`memory_lessons`/`manager_scratchpad_entries`, and `looper_bot_memory_read`/`looper_bot_memory_write` tools for Bots and Live Workers.
  - Added 6 deterministic host guardrails (secret blocking & `· from:` provenance, `[protected]` & accidental bulk-deletion auto-restore, zero-LLM disk path existence check, LRU-256 tombstone & `>=0.80` similarity anti-resurrection, fail-closed CAS & 2s sibling-session burst barrier, and RFC 0001 `no_tools` `L12#a3f9` anchored JSON `Tidy-up` with `<=25%` removal cap, archive-first atomic writes, and 1-click Undo).
  - Added `/api/v1/bots/memories/{list,get,update,undo,tidy,converge}` endpoints and the lazy-loaded Bot Operational Memory editor, history, and 1-click Undo panel in Bot Studio.
