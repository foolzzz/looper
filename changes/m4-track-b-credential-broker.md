### Added

- **Host Credential Broker credential isolation (`Refs #2294`, Migration `2910`)**:
  added a host-side Unix Domain Socket (`0600`) and loopback HTTP Credential
  Broker (`looper/agents/credential_broker/`) that issues short-lived,
  scope-bound `lcb_*` session leases keyed by `(run_id, session_key, provider_id)`,
  injects real upstream API keys / OAuth access tokens on the host with
  zero-buffering SSE streaming passthrough across Claude Code, Codex, DSH, Agy,
  and Grok runtimes, supports host-side single-flight OAuth 401 refresh and 429
  multi-account rotation, tightens OS sandbox and Keychain confinement when
  enabled, and exposes operator-only `/api/v1/credential_broker/*` endpoints.
  Defaults to `credential_broker.enabled = false` for zero behavior drift when
  disabled.
