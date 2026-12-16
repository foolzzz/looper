### Added

- **Workspace terminal error-to-agent bridge, Grok CLI resume, and worktree app launcher**: `WorkTerminalDrawer` now extracts recent ANSI-stripped error blocks (`extractTerminalErrorSnippet`) or active selections to send directly to the task agent (via `onSendToAgent`, mid-turn steer with queued `sendChat` fallback, or clipboard fallback), adds `grok --continue` support to `buildCliResumeCommand`, and provides one-click **Copy Path** and installed local app launching (`listApps` / `openPath`) with bilingual `zh-CN` / `en` labels.
