### Added

- **Smart routing canary rollout & anti-cost-inversion circuit breaker (RFC 0001)**:
  extended `smart_routing` with per-project opt-in, sticky canary rollout
  percentages, hard deep-tier phase locks (planning, diagnosis, final review,
  retries, and stack traces never downgrade), `cross_runtime_fallback` boundary
  enforcement, and an anti-cost-inversion circuit breaker (`circuits_list`,
  `circuit_reset`, `evaluate_circuits`) that falls back to the strong Agent
  Profile on retry/first-pass regression or known-cost inversion and records
  top rework tasks as pending eval negative-sample leads. Default-off with zero
  behavior change until explicitly enabled.
