### Added

- **Global Message Routing Phase 2 — Deterministic R2 Rules, Unified Bot Controls, Simulator & Observability:**
  - Added the `routing_rules` table, ReDoS-safe regex validation, operator-only v1 CRUD operations (`routing_rules.{list,create,update,delete}` + generated `loopercli routing-rules` commands), and atomic live rule cache invalidation in the R0–R4 Global Message Router pipeline (strictly after R1 explicit tags and before R3 thread affinity, never bypassing R0 security pruning).
  - Added per-channel unified bot controls on `channel_configs`: `reply_attribution` (`prefix` default, `explicit_only`, `hidden`) and `handoff_context_turns` (`0` default, `0–4`) with strict same-trust-boundary cross-Manager handoff isolation (`<recent_chat_handoff>` + `<untrusted>`).
  - Added `chat_routing_events` structured routing observability (excluding dry-run simulations and storing no message text, names, or secrets) aggregated into `manager_metrics.get` under `routing` (with R4 error-rate alerting).
  - Added **Settings → Routing** (R2 rule CRUD, interactive `routing.simulate` dry-run simulator, and routing metrics summary) and exposed `reply_attribution` / `handoff_context_turns` in **Settings → Channels**.
