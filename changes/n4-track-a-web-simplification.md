### Changed

- **Unified Work Items & Automations workbench navigation**: streamlined the Work top bar from 9 flat tabs down to 5 primary tabs (`Sessions`, `Work Items`, `Automations`, `Overview`, `Tasks`) plus a collapsible `More` menu for secondary and legacy views (`Messages`, `Memory`, `Incidents`, `Gates`, `Schedules`, `Ledger`, `Intents`).
- **Zero-breaking legacy deep-link compatibility**: `#gates`, `#schedules`, and `#ledger` continue to render their full views with dismissible migration banners pointing to `#work-items` and `#automations`, while `GlobalAttentionPill` jumps directly to `#work-items` and deduplicates overlapping sidebar badges.
- **Command Palette & cross-view entrypoints**: promoted `Work Items` and `Automations` in `⌘K` navigation with bilingual and legacy keyword aliases, added direct links from Overview and Settings Scheduler, and kept zero new startup `/api/v1/*` requests.
