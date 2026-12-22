### Fixed

- **Codex app-server cold-start RPC budget & timeout diagnostics**: raised the cold startup RPC multiplier (`initialize`, `thread/start`, `thread/resume`) from `2.0` (30s) to `4.0` (60s) while keeping regular RPCs at 15s and steering at 4s, and enriched RPC `TimeoutError` messages with the timed-out method, deadline, and bounded single-line `stderr` tail.
- **Non-blocking `proc_tree.track` in async runtime launchers**: offloaded initial synchronous `ps` process-tree tracking onto `asyncio.to_thread` in `ResidentClaude`, `GrokACP`, `PerTurn`, and acceptance sandbox preflight so spawning agents cannot block the event loop.
