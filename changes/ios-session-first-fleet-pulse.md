### Added

- **iOS Session-First Bot Switcher, Route Correction & Live Fleet Pulse**:
  Unified iOS terminology around Secretary (`秘书`), Bot, Session, and `@seat_key`
  Worker; upgraded the chat switcher to a Bot → Session-First flow with per-Bot
  `+ New Session` creation (`POST /api/v1/manager_sessions/create`) and 1-tap
  Reassign Bot / Reroute correction (`POST /api/v1/session_routing/reassign_bot`,
  `POST /api/v1/session_routing/reroute`) guarded for `read_only` paired devices;
  and added an SSE-driven Live Multi-Agent Fleet Pulse summary strip plus
  expandable recursive Bot Session → Worker tree (`POST /api/v1/fleet/pulse`) in
  Workbench with By-Status / By-Project / By-Bot grouping and 1-tap Worker
  streaming inspection.
