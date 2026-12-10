### Added

- **Mode C desktop runtime wiring and operator approval endpoints**: wired the
  switch-gated Mode C `desktop_*` tools into the Default Manager (operator-present
  web/DM turns only) and direct-mode operator-initiated `TaskManager` sessions
  through `optional_capabilities` and `DesktopRuntimeManager`, with off-loop
  Unix socket execution (`asyncio.to_thread` + per-owner lock on
  `<runtime_root>/desktop-service/desktop.sock`), `turn.outside`
  tainting on window-list/snapshot/vision-screenshot reads, `desktop_type`
  argument redaction before audit and outbound review, per-turn `control` grant
  revocation at turn end, immediate `revoke_on_background` when leaving `direct`
  mode, starting/restarting into background, or revoking a task, shutdown cleanup,
  and operator-only `/api/v1/browser/desktop_pending_list`,
  `/api/v1/browser/desktop_grant_decide`, and `/api/v1/browser/desktop_confirm`
  endpoints gated behind `browser.enabled` and `browser.desktop`.
