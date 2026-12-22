### Added

- **macOS Desktop IDE Multi-Workspace Shell & Session-First Quick Ask**:
  - Unified Desktop terminology to **Secretary (`秘书`) / Bot / Session / Worker (`@seat_key`)** across the top chrome bar, Fleet Workspace Popover, Menu Bar Tray, and Quick Ask HUD (`zh`/`en`).
  - Upgraded `FleetPulseStore`, the native Fleet Strip, a new expandable Fleet Workspace Popover, and the macOS Menu Bar Tray to parse full `POST /api/v1/fleet/pulse` workspace/tree fields (`primary_work_dir`, `worktree_path`, `parent_dispatch_id`, `tree_depth`, `coordinator_session_key`, `project_name`, and live `tool`/`thinking`/`assistant` activity with elapsed timers) and group active Bot Sessions with recursive child Worker Seats.
  - Added 1-click IDE Multi-Workspace actions on Bot Session and Worker rows (Jump to conversation, dedicated Popout Window, Open in configured external IDE/editor, and Open in native Terminal, strictly gated to local Looper servers).
  - Upgraded Quick Ask with a Session-First Bot + Session picker, instant `+ New Session` creation (`POST /api/v1/manager_sessions/create`), and 1-click inline Route Correction (`POST /api/v1/session_routing/reroute` / `POST /api/v1/session_routing/reassign_bot`).
