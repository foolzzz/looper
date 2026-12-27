### Added

- **M2 Track B — Embedded browser control plane, `@eN` AX Snapshot perception, and full-stack self-verification protocol (Migration `2875`)**:
  - Added Migration `2875` (`embedded_browser_control`) with `embedded_browser_tabs`, `browser_console_entries`, `browser_network_entries`, `browser_intercept_rules`, and `browser_verification_runs`, plus pure-DB storage helpers in `looper/db/embedded_browser.py`.
  - Added native `console` and `network` telemetry capture with secret/query/header redaction, bounded 500-entry ring buffers, tab-scoped request interception (`mock`/`block`/`delay` with SSO host prohibition and automatic cleanup on tab close), `full_page` screenshots, `@eN` semantic ref normalization, `expect_url` pre-write drift guard (`url_mismatch`), and 100% escape-safe `untrusted fence` coverage.
  - Added full-stack page self-verification (`browser_verify_page` / `/api/v1/browser/verify_run` / `looper browser verify`) with deterministic Pass/Fail verdicts and `0o600` evidence persistence, dual-backend `EmbeddedBrowserRouter`, unified `looper browser` CLI, and default-off `browser.embedded.enabled` gating.
