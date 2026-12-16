### Added

- **Built-in System Incidents Ledger**: Added the `system_incidents` PostgreSQL table (migration `2750`), deduplicated lifecycle repository (`open` -> `acknowledged` -> `resolved`), non-blocking health-check reconciler, `/api/v1/incidents/{list,summary,acknowledge,resolve}` endpoints, and the Work workbench **Incidents** tab (`#work/view/incidents`) with active count badge.
- **Single-line compact alert bar**: Slimmed `ClaudeCheckBanner` into a single-line compact alert bar showing the primary headline, active incident count, dismiss/restore controls, and a direct link to `#work/view/incidents`.
