### Added

- **iOS Per-Bot 4-tier operational memory**: added `LooperKit` models and `/api/v1/bots/memories/*` client methods (`list`, `get`, `update`, `undo`, `tidy`, `converge`) with optimistic-lock conflict handling and graceful `404` degradation on older servers, plus a SwiftUI `BotMemorySheet` in Manager chat with tier/document switching, optimistic-lock editing, collapsed-by-default guardrail metadata & revision history with 1-click Undo, and Tidy-up preview/apply confirmation.
