### Changed

- **Real-time runtime streaming, native ACP system prompt, and Option-A blank warm pool**:
  - Unblocked every incremental `thinking_delta` chunk and added immediate `tool_call_start` emission (before `rawInput` completes) in `AcpResidentTurn`.
  - Added native `_meta.antigravity.systemPrompt.append` delivery on `session/new` (omitted on `session/load` and deduplicated from Turn 1 user prompts when supported by `agentCapabilities`).
  - Added an Option-A process-isolated blank-initialized warm pool (`WarmProcessKey`, `prime_initialized`, `adopt_initialized`, pool observability metrics, default `max_total=4`) and `agy.warm_process_key` / HTTP `mcpServers` support.
  - Aligned `ClaudeLiveSession`, `AgyLiveSession` (`AcpLiveSession`), and `CodexLiveSession` (plus `CodexAppServerSession` delta translation) to emit canonical `thinking_delta`, `assistant_delta`, `tool_start`, `tool_end`, and `steer` events while maintaining backward compatibility.
