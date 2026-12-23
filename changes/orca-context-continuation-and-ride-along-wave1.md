### Added

- **Unified context continuation and cross-runtime Ride-Along (Wave 1)**:
  - Added the 3-wave architecture ERD under `docs/architecture/rfcs/orca-inspired-unified-context-and-bot-memory-v1.zh-CN.md`.
  - Added database migration `2810` (`session_context_receipts_and_lineage`) adding `provider_handle_chain`, `context_boundary_seq`, `context_receipts`, and `compaction_gen` across `manager_sessions`, `agent_sessions`, and `live_worker_dispatches`.
  - Added `looper.agents.session_continuation` to reconstruct dual-budget (`36k` inline = `28k` prose + `8k` paired tool evidence, Priority-0 anchored, `16 MiB` atomic `0600` spillover snapshot) untrusted-framed continuation briefs on lost resume, cold profile/runtime switches, and Agy prompt/MCP replacements for `OPERATOR`, `WORKSPACE`, `TASK`, and live worker sessions.
  - Enabled all-runtime incremental `state_view` and Ride-Along delivery on `agy`, `codex`, `dsh`, and `grok` (ACP `compaction_update` mapping, token-drop silent compaction detection, 16-turn periodic refresh fallback, matched `manager_playbooks` injection with 2PC `context_receipts`, bound-project document index, 500ms Active Fleet Pulse, and live worker `<context_update>` knowledge/memory diff ride-along).
  - Wired project knowledge vault tools into `LiveWorkerPool` (read-only for reviewers) and added opt-in `domain_bot_read` vault access for non-default Domain Bots.

### Fixed

- **ACP resident idle eviction**: `ManagerAgent.try_suspend_idle`, delayed skill/library reloads, and `SessionRouter.reclaim_idle` now cleanly evict idle ACP sessions (`WORKSPACE`, `TASK`, `OPERATOR`) while keeping `per_chat` `GROUP` sessions un-reclaimed.
- **Silent fake-success on lost worker resume**: `ClaudeLiveSession`, `AcpLiveSession`, and `ResidentFallbackLiveSession` now flag `session_lost=True` and `outcome="failed"` on failed resume or missing result with non-zero exit, triggering automatic one-shot continuation recovery in `LiveWorkerPool`.
- **Agy prompt and MCP change propagation**: `ManagerAgent` detects `system_prompt` SHA changes and removed MCP servers on Agy sessions, replaces the native ACP handle cleanly, and carries session continuity via `Continuation`.
