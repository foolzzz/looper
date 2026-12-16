### Changed

- **Sidebar Settings consolidation & Settings quick search**: collapsed the expanded L1 sidebar Settings list from 22 flat pages into the 5 logical groups (`Models & Providers`, `Roles & Workflows`, `Chat & Channels`, `Knowledge & Guardrails`, `System & Access`), while preserving the collapsed 48px icon rail; added an instant quick-filter search bar in the Settings header matching all 22 pages by id, bilingual title, and description.
- **Digital Employee Hub Learning Diff Banner & Watch Guardrails**: surfaced pending learning proposals in a prominent collapsible Diff banner above Digital Employee Studio with syntax-tinted unified diff rendering and 1-click Approve/Reject actions; added Quick-Start Watch presets (`GitHub PR Watch`, `Command CLI Watch`), an on-demand `Poll Now` action wired to `/api/v1/digital_employees/watches_poll`, and fingerprint-guarded gate approval that verifies watch fingerprints before transitioning and blocks stale approvals on HTTP `409 fingerprint_drifted`.

### Fixed

- **Unused-profile advisory incident de-noising**: ignored non-actionable advisory `warn` status checks (explicit `advisory: true` or unused saved profile warnings) in `incident_recorder.build_incident_payload`, allowing previously opened advisory incidents to auto-resolve on reconciliation while keeping genuine active `warn` and `fail` checks recorded normally.
