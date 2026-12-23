### Added

- **Native DSH `openai-chat` protocol (`llm-pi-ai`) and built-in `deepseek-ark` model mode**:
  - Enabled native OpenAI Chat Completions (`openai-chat` via DSH's `llm-pi-ai` `openai-completions` plugin) in the DSH ACP, headless CLI, WarmAcpPool prewarm, and hardened `no_tools` request-audit paths alongside existing `anthropic-messages` (`llm-deepseek`) support.
  - Added the read-only built-in `deepseek-ark` model mode (`dsh/deepseek-ark`) targeting non-official OpenAI-compatible DeepSeek Flash endpoints (such as Volcengine Ark / Ark Coding Plan models like `deepseek-v4.1-flash-1214`), with automatic profile materialization on mode switch, strict-mode selection tracking, and built-in DeepSeek Flash pricing resolution for date-stamped DeepSeek v4/v4.1 Flash releases.
  - Filtered foreign Claude-Code-only (`CLAUDE_CODE_*`) provider preset environment variables out of DSH bindings, `no_tools` allowlist checks, and model-mode compatibility checks so default `deepseek` vendor accounts work out of the box with both `deepseek` and `deepseek-ark` modes.
