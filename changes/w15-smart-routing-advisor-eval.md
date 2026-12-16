### Added

- **RFC 0001-compliant smart tiered model routing, deterministic no-progress Advisor escalation, and 1-click failure-to-eval regression flywheel**:
  - Added deterministic zero-LLM turn complexity classification (`fast` / `standard` / `deep`) and operator-configured Agent Profile resolution backed by `system_settings["routing.smart_tiers"]`, defaulting to `enabled = false` and validating all configured profile IDs against `agent_profiles` (`/api/v1/smart_routing/{get,update,preview}`).
  - Added deterministic no-progress spin-loop detection for repeated normalized error signatures and repeated empty/identical diffs, generating a redacted read-only Advisor consultation brief when tripped (`/api/v1/no_progress/evaluate`).
  - Added local failure-to-eval regression case capture with secret/path redaction and `0600` atomic storage under `<runtime_root>/.local/eval_flywheel/`, plus zero-LLM deterministic contract smoke evaluation (`/api/v1/eval_flywheel/{capture,list,run_smoke}`).
