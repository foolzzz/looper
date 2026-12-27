### Added

- **Mode C Background Computer Use v2 & Doctor (`com.looper.desktop`)**:
  - Added `looper desktop doctor`, `install-agent`, `uninstall-agent`, and `restart` CLI commands (with `looper desktop` alias alongside `looper desktop-service`) and wired them into the Electron `DesktopServiceManager` for 7-point Aqua LaunchAgent diagnostics and restart recovery.
  - Added stable signed `LooperDesktopHelper.app` (`com.looper.desktop`) bundle packaging and signature inspection to preserve macOS TCC Accessibility and Screen Recording grants across rebuilds.
  - Added background `get_app_state` aggregation snapshots (with delta diff and untrusted content fencing), `CGEvent.postToPid` process-targeted background keyboard delivery without stealing foreground focus or moving the cursor, and interruptible `desktop_wait` conditions gated behind the default-off `browser.desktop.background_v2.enabled` setting.
