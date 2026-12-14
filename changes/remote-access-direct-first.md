### Added

- **Direct-first remote access, native TLS, Bonjour LAN discovery, optional Relay integration, and Dashboard Remote Access UI**:
  - Extended `looper/agents/mobile_auth.py` with strict RFC1918/CGNAT/ULA/link-local `is_private_lan_ip()` and `is_mobile_transport_allowed(..., is_tls=..., allow_private_lan_http=...)` while keeping `operator-token` strictly loopback-only (`NOT_LOCAL`).
  - Added native TLS support to `looper serve` (`--tls-cert`, `--tls-key`, `--tls-self-signed`) in `looper/agents/direct_tls.py` with auto-generated `0600` ECDSA P-256 certificates and leaf DER SHA-256 fingerprint pinning.
  - Added optional zero-dependency Bonjour `_looper._tcp` LAN advertiser (`looper/agents/bonjour.py`) via `dns-sd` / `avahi-publish-service` with silent degradation.
  - Added `RemoteAccessController` (`looper/agents/remote_access.py`) and operator-only `/api/v1/remote_access/{status,configure_direct,configure_relay,relay_join}` endpoints (plus `loopercli remote-access` commands) integrating optional `looper.relay.client.RelayClient` hot start/stop and multi-endpoint `looper://pair` QR generation (`mode: both | direct | relay`, `alt=`, `fp=`).
  - Added the **Remote Access (Direct-First & Optional Relay)** management card and endpoint-mode QR selector to Dashboard **Settings → Mobile Devices**.
