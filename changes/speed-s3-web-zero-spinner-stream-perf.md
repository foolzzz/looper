### Changed

- **Zero-spinner Work switching, rAF/isInputPending streaming, block-level Markdown & instant `Cmd+K`**:
  - Render cached Manager threads and `LiveWorkerPanel` views immediately via stale-while-revalidate while verifying ownership and refreshing snapshots silently in the background, plus add 120ms hover-dwell (scroll-cancelled), 0ms `pointerdown`, and 500ms adjacent-neighbor task prefetch in `WorkList`.
  - Eliminate per-token 1000-item cache sorting and `MutationObserver`/per-row `ResizeObserver` layout thrashing; batch streaming deltas through a shared `requestAnimationFrame` + `isInputPending` reveal scheduler with source-tracked scroll anchoring, memoized top-level Markdown blocks (`splitMarkdownTopLevelBlocks`), `React.memo(WorkMessageRow)`, and `@tanstack/react-virtual` windowing for feeds with >40 rows.
  - Refactor `use-work-conversation-state` to per-key subscriptions to stop cross-thread re-render fan-out, and back `CommandPalette` (`Cmd+K`) with an in-memory SWR index cache and post-paint lazy refresh so it opens and focuses on frame 1 with zero blocking HTTP requests.
