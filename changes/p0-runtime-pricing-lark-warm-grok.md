### Fixed

- **DeepSeek v4.1/v4 wire normalization & model modes**: normalize `deepseek-v4.1-flash`, `deepseek-v4-flash`, and `deepseek-v4.1-pro` (with or without `[1m]`) to DSH wire IDs (`deepseek-flash` / `deepseek-v4-pro`) and accept them in DeepSeek built-in mode checks.
- **Built-in pricing for GPT-6.2/6.1 and DeepSeek aliases**: add standard-tier built-in prices for `gpt-6.2-sol`, `gpt-6.2-astra`, and `gpt-6.1-terra` (also listed in `codex_login.SUGGESTED_MODELS`) and resolve `deepseek-v4.1-flash`, `deepseek-v4-flash`, and `deepseek-v4.1-pro` pricing aliases without altering `PRICES_AS_OF`.
- **ACP warm-process unknown-model self-heal**: when an adopted warm or reused ACP process rejects `session/set_model` with an unknown/invalid model error (or omits the requested model from `session/new` `availableModels`), terminate it and retry once on a fresh cold process before failing.
- **Lark catch-up `page_cap` progressive cursor advancement**: when chat history catch-up hits the per-pass page cap after advancing past the starting second, advance the durable debt cursor and drain the remaining window across subsequent retry passes instead of dropping the entire window immediately.

### Added

- **Grok ACP Option-A `WarmAcpPool` integration**: add `acp_warm_argv`, `warm_process_key`, blank-initialized warm adoption with background replenishment and cold fallback in `AcpGrok`, plus non-blocking startup prewarm in `looper serve`, closing the remaining RFC 0002 known gap.
