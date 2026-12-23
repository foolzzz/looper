### Fixed

- **DSH ACP warm-pool key sharing for Live Workers and non-main Manager sessions**: `DshAcpRuntime` now writes `--patch` and `--state-dir` under shared `<runtime_root>/.local/dsh/acp` instead of per-task/per-session prompt directories and remembers the full provider model catalog discovered by `prime_startup_warm_pool`, so 1-model launches across Live Workers and non-main Manager sessions adopt startup-prewarmed ACP processes instead of leaking one-shot warm-init processes.
- **Event-loop stalls during Manager turn binding writes**: `ManagerOps` now exposes `publish_binding_async` and `clear_binding_async` with per-session serialization and worker-thread atomic file writes, removing synchronous file I/O from Manager turn start, mid-turn input, and cleanup paths.
