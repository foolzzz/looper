### Added

- **Warm standby ACP session pool & instant turn-stage feedback**: added a
  bounded, spec-fingerprinted `WarmAcpPool` (`looper/agents/runtimes/warm_pool.py`)
  that keeps at most one pre-initialized ACP v1 standby process
  (`initialize` + `session/new` + optional `session/set_model`) per spec
  fingerprint (global LRU cap `max_total=2`, `idle_ttl_seconds=600.0`,
  deduplicated background priming with exponential failure backoff, and clean
  `proc_tree.end` eviction on expiry/death/invalidation/shutdown). Wired fresh
  session adoption into `AcpResidentSession` and `AgyChannel`, and emitted an
  immediate `system/turn_stage` (`prompt_dispatched`) event when
  `session/prompt` is dispatched so streaming listeners get instant turn-ack
  feedback before the first model token arrives.
