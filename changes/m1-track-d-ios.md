### Added

- **iOS M1 Work Items, Needs You Decision Cards, Event Automations & Contract Gate Ledger (`mobile/ios/`)**:
  - Added Swift 6 `Sendable & Codable` models (`WorkItem`, `WorkItemAsk`, `WorkItemAskOption`, `WorkItemAnswer`, `WorkItemEvent`, `WorkItemLink`, `WorkItemConflict`, `AutomationSummary`, `ContractGateSummary`) and `/api/v1/work_items/*` (`list`/`get`/`answer`/`done`/`cancel`), `/api/v1/automations/list`, and `/api/v1/contract_gates/decisions_list` client methods in `LooperKit` with typed `409 Conflict` handling and silent `403`/`404` degradation for older or feature-disabled servers.
  - Added SSE decoding and debounced `LooperStore` refresh support for `work_item.updated`, `work_item.needs_you`, `automation.run_updated`, and `contract_gate.blocked`, plus `work_item_needs_you` APNs / `looper://work_item/<id>` deep-link routing.
  - Added bilingual (`zh`/`en`), accessible, light/dark SwiftUI `NeedsYouWorkItemCard`, `WorkItemDetailSheet`, `WorkItemCompactRow`, and collapsed-by-default `AutomationsAndGatesSection` views in `InboxView` and `WorkbenchView`.
