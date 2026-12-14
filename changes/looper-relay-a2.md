### Added

- **Optional zero-config Docker Relay (`looper/relay/`, `deploy/relay/`)**: added the `looper-relay/v1` multiplexed reverse-tunnel protocol, zero-config Docker volume and static YAML state stores, single-port HTTP/1.1 + WebSocket relay server with On-Demand TLS admission (`/_relay/tls-allow`), self-enrollment (`POST /v1/enroll`), zero-buffered SSE streaming and disconnect cancellation, outbound `RelayClient`, `looper relay` CLI subcommands, and a stock Caddy + Looper Docker Compose deployment template.
