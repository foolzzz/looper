### Added

- **macOS Desktop Workbench Shortcuts, SSE Resume & Fleet Quick-Steer/Diff Deep-Links**:
  Added native Workbench menu accelerators (`Cmd+K` Command Palette, `Cmd+1..4`
  4-pane switching for Chat / Live Diff / Terminal / Embedded Browser, and
  `Cmd+Shift+D` Toggle Live Diff) bridging Electron IPC and renderer custom
  events (`looper:open-command-palette`, `looper:switch-pane`, `looper:jump-to-diff`);
  hardened Desktop `MainSseClient` with `Last-Event-ID` header/query replay,
  macOS sleep/wake resume reconnect (`powerMonitor` `resume`), `server_draining`
  clamped retry, `resync_required` snapshot refresh hooks, and `worktree_diff.updated`
  routing; and added typed workbench IPC helpers (`ipc-workbench.ts`) with
  fail-closed handling for disabled `worktree_diff` plus Fleet Popover
  changed-file badges, Jump-to-Diff deep-links, and inline Mid-Turn Quick Steer.
