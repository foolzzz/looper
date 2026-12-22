### Fixed

- **Recoverable Codex app-server startup and crash respawn**: Keep `CodexAppServerSession` open for retries after a transient dedicated startup failure and respawn cleanly when a dedicated subprocess exits unexpectedly, while preserving permanent closure on explicit `stop()`.
- **Non-blocking Manager system prompt file write**: Offload `system_prompt.write_file(...)` in `ManagerAgent._prepare_turn` to a worker thread via `token.step("system_prompt_file", asyncio.to_thread(...))` so filesystem stalls do not block the asyncio event loop.
