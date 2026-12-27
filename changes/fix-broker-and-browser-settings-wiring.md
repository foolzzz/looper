### Fixed

- **Host Credential Broker live lifecycle wiring**: `looper serve` now starts and stops the in-process `HostCredentialBrokerServer` according to `credential_broker.enabled`, and `credential_broker.update_config` immediately syncs the running broker instance without requiring a server restart.
- **Browser embedded/annotations/background_v2 settings wiring**: `browser.settings_get` / `browser.settings_update` and `chat_settings.load()` now expose and persist `embedded`, `annotations`, and `desktop_background_v2` switches so live toggles take effect immediately.
