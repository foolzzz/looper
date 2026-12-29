### Fixed

- **macOS Desktop zero-login local loopback auto-authentication**: exchange the
  local `0600` operator token directly over loopback (`127.0.0.1`, `localhost`,
  `[::1]`) for a fresh `HttpOnly` browser session cookie injected into the
  Electron partition before loading the dashboard, add bounded automatic
  recovery on loopback `401` responses or `/login` redirects, and guard
  `safeStorage` against Keychain access failures after ad-hoc rebuilds so
  upgrading `Looper.app` never forces a re-login against the local server while
  strictly refusing local auto-auth on non-loopback hosts.
