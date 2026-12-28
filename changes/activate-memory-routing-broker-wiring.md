### Fixed

- **Smart routing runtime & telemetry wiring**: Forward turn routing hints into `load_agent_settings` across `WorkerAgent`, `LiveWorkerPool`, and `ManagerAgent`, handle `smart_routing:*` provenance safely in `mode_selection.source_for`, and persist `smart_routing` metadata into `llm_records` so `intelligence-loop` metrics accurately report `routed_turns` and `fast_share`.
- **Host Credential Broker launch & DB audit wiring**: Wire DB-backed `LeaseStore` into `sync_global_broker`, resolve host-side API keys in `UpstreamCredentialResolver`, support host-pinned loopback upstream providers safely, and attach/release short-lived `lcb_` leases across `WorkerAgent`, `LiveWorkerPool`, `ManagerAgent`, and `DshAcpAdapter` while keeping host OAuth providers untouched.
