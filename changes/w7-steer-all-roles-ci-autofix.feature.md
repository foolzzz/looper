### Added

- **All-role mid-turn steer with priority-front queue fallback**: enabled `delivery="steer"` across custom Manager sessions, specialist Managers, Planners, and task conversations, with automatic priority-front queueing (`staged[0]`) and bilingual notice when live mid-turn steer is unavailable or refused.
- **1-click batch PR/CI & review autofix**: added `formatBatchPrAutofixPrompt` and a header `Auto-Fix All (N)` action in `WorkGitPrPanel` that consolidates deduplicated failing CI checks (with truncated log tails) and unresolved review comments into one steer-aware dispatch, with full zh/en localization.
- **Per-context split layout and open file tab persistence**: upgraded `WorkSplitPane` to persist `{ open, ratio, tab }` per context key (`task:*`, `project:*`, `manager:*`) in a bounded 30-entry LRU, and added a closeable open file tab strip to `WorkFileExplorer` with per-context 30-entry LRU persistence and zh/en localization.
