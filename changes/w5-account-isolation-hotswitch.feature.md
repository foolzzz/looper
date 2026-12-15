### Added

- **Process-isolated multi-account credential staging & zero-kill live hot-switch**:
  - Isolated per-account `0700`/`0600` credential staging directories and Compare-And-Swap (CAS) token refresh write-back across all four OAuth login pool runtimes (`agy`, `claude-code`, `codex`, and `grok`), ensuring concurrent processes never clobber sibling accounts or host global credentials.
  - Durable per-Agent-Profile account bindings (`provider_pool.bind_profile_account`, `provider_pool.profile_bindings`) and durable per-session account pins persisted via `system_settings` with strict `session_pin > profile_binding > quota_pool` precedence.
  - Zero-kill targeted resident session hot-switch when pinning a session's OAuth account (recycling only idle target handles or deferring busy sessions to the next turn boundary without interrupting unrelated sessions or tasks).
  - Compact inline `<WorkAccountSwitcher />` pill in the chat composer toolbar and per-Profile default account binding plus one-click host login snapshot controls in Settings → LLM Providers.
