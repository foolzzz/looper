### Added

- **Global quota and live pulse status bar**: Added `<WorkStatusBar />` at the bottom of the workspace shell to display live per-runtime OAuth login pool headroom pills (`AGY`, `Claude`, `Codex`, `Grok`) with color-coded health dots, an upward quota details popover supporting 1-click per-account usage refresh, 1-click cooldown clearing, and navigation to `#settings/providers`, plus right-side waiting User Gates pulse navigation (`#work/view/gates`), global quota refresh, and quick `中文 / EN` locale toggle.
- **Pop-out focus chrome (`?popout=1`)**: Opening any workspace URL with `?popout=1` now hides the outer `<Sidebar />` and `<WorkTopTabs />` chrome so focused pop-out task, gates, and preview windows maximize usable viewport space while keeping the compact bottom status bar.
