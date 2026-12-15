### Added

- **Multi-tab xterm.js PTY terminal drawer**: replaced the plain-text terminal output pane with `@xterm/xterm` and `@xterm/addon-fit` supporting multiple shell tabs, one-click `Resume Agent CLI` tabs, clear/copy toolbar actions, `ResizeObserver` fit, and desktop PTY `resize` propagation in `DesktopTerminalManager`.
- **Optimistic-lock workspace file editing (`tasks.file_write`)**: added `POST /api/v1/tasks/file_write` with strict worktree confinement, symlink/traversal and binary rejection, 1 MiB UTF-8 size cap, SHA-256 optimistic concurrency checks (`409 conflict` with `current_sha256`), atomic temp-file replacement, and inline `Edit` / `Save (⌘S)` / conflict reload controls in the file explorer.
- **Persisted split-pane workbench and pop-out action**: persisted `WorkSplitPane` open state, split ratio, and active inspector tab per task in `localStorage`, and added a header pop-out action using `looperDesktop.popOutWindow` with a browser `window.open` fallback.
