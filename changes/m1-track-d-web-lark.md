### Added

- **Web Workbench & Lark interactive cards for M1 Work Items, Automations, and Contract Gates**:
  - Added `work_item_needs_you` interactive card rendering and callback handling in `looper/agents/card_actions.py` with structured `asks[]` options, recommended primary button, optimistic-lock version verification, idempotent claim protection, and default-off guard.
  - Added lazy-loaded Web UI components (`WorkItemsDrawer`, `NeedsYouCard`, `AutomationsPanel`, and `ContractGatesPanel`) with `zh`/`en` localization, light/dark theme tokens, optimistic locking, and graceful 403/404 degradation without adding startup requests.
  - Subscribed to `work_item.updated`, `work_item.needs_you`, `automation.run_updated`, and `contract_gate.blocked` SSE topics in `RealtimeHub` and `GlobalAttentionPill`.
