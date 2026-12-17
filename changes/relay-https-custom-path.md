### Added

- **Looper Relay native TLS (`wss://` / `https://`), HTTPS long-connection tunnel, and custom path routing**:
  `looper relay serve` now supports direct TLS termination (`--tls-cert`/`--tls-key` and `--tls-self-signed`),
  an HTTP/HTTPS long-connection duplex tunnel (`GET <tunnel_path>/stream` SSE downlink + `POST <tunnel_path>/send`
  uplink) with automatic WebSocket-to-HTTPS fallback (`transport=auto|ws|https`), custom path prefixes
  (`--base-path`, `--tunnel-path`, `--enroll-path`, `--default-slug`) with single-host `/s/<slug>/*` routing,
  and gateway-safe `X-Looper-Relay-Token` / `X-Looper-Device-Token` headers when an upstream proxy occupies
  `Authorization`.

### Fixed

- **User Gate error notices and non-retryable environment failures**:
  `GateCourier` now surfaces the Planner's actual failure reason in `MessageKind.ERROR` channel notices instead of
  hiding it behind a generic retry line, and `PlannerAgent._gate_turn` skips automatic 1-minute / 5-minute retry
  loops when a turn fails with a deterministic `FailureClass.ENVIRONMENT` error (such as a disabled provider or
  invalid Agent Profile).
