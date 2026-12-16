### Fixed

- **iOS LAN-only endpoint probe timeout**: `ConnectionManager.resolveReachableEndpoint` now uses the full remote probe timeout budget (`remoteProbeTimeoutSeconds`, `10 s` default) instead of the `800 ms` fast-failover ceiling when a server profile has only `.directLAN` endpoints (such as local Wi-Fi or Tailscale CGNAT without a remote/relay fallback), preventing legitimate DB-backed `/api/mobile/bootstrap` responses from failing with `Probe timed out after 800ms`. Profiles with remote or relay fallbacks retain the `800 ms` fast-failover LAN probe budget.
