### Added

- **Inline Visuals CSP sandbox & Chat-as-Config first-turn Onboarding (M3 Track C)**:
  - Added strict zero-network CSP sandbox rendering (`InlineVisualCard`, `sandbox="allow-scripts"`, `connect-src 'none'`, host light/dark `--lv-*` token sync via `postMessage`, nonce-authenticated `[120, 720]`px height clamping, and streaming skeleton placeholders) for `looper-visual` fenced blocks, `::looper-visual{...}` directives, and `metadata.inline_visuals[]`, default-off gated behind `ui.inline_visuals.enabled`.
  - Added low-friction 1-step Bot creation (`BotQuickOnboardingModal`, with full advanced form escape hatch), RFC 0001-compliant `memory_draft` incremental `SOUL.md` draft synthesis with operator confirmation/edit diff cards (`InlineSoulDraftCard`), and deterministic inline Connect / Setup guidance cards (`InlineSetupCardList`) with read-only write-control hiding, default-off gated behind `onboarding.chat_config.enabled`.
