### Fixed

- **Work activity feed, Needs You inline actions, and task mutation safety**:
  critical task events (`refused`, `sandbox_denial`, `queued`, `error`,
  `ref_report`, and gate/approval events) and failed tool calls now stay visible
  at the top level of the Work activity feed while routine tool calls stay
  collapsed; disabled/unsupported Attention panes collapse to a compact bar
  instead of occupying half the viewport; Needs You cards now support in-place
  resolution for user gates, web confirmations, cost holds, and failure holds;
  Tasks and Task Detail disable Start/Stop/Delete actions while pending, await
  stop/delete cleanly with visible error alerts (removing the 500 ms sleep and
  swallowed error), and remove the stale mount-only Agent Timeline in favor of
  `LiveActivityFeed`.
- **Settings roles, persona address, and morning brief delivery readiness**:
  Settings → Roles now exposes `explorer` and `memory_draft` with accurate
  access/permission descriptions (no longer labeling read-only/no-tools roles as
  `--dangerously-skip-permissions`), and saving a non-Claude Shared defaults
  profile succeeds with a typed warning for inheriting no-tools uses instead of
  hard-blocking; Manager persona context now passes the configured operator
  `address` in operator sessions (while omitting it from group/other-DM
  name-only scopes) and removes the stale unused-prompt disclaimer; Morning
  Brief settings now display resolved delivery target readiness and warn when
  enabled bots are missing an operator ID.
- **Configuration backup upgrade/roundtrip and `loopercli` operator token discovery**:
  configuration export/import now preserves portable non-secret chat and system
  settings (timezone, reply language, morning brief, attention, session routing,
  and task conversation switches) and upgrades valid v1–v3 backups to v4 in
  memory; `loopercli` now auto-discovers `$LOOPER_OPERATOR_TOKEN_FILE` and
  `0600` `~/.looper/operator-token` on localhost, rejects stdin conflicts when
  both `--operator-token-file -` and `--body -` are passed, and aligns `--help`
  text with actual behavior.
