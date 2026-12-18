### Added

- **iOS TestFlight GitHub Actions release pipeline & ASC provisioning sync**: Added `.github/workflows/ios-testflight.yml` (hosted `macos-15`, `workflow_dispatch` with optional `dry_run`, ephemeral keychain + WWDR G3 setup, and automatic cleanup), `mobile/ios/scripts/asc_provisioning.py` for zero-dependency App Store Connect `IOS_APP_STORE` provisioning profile sync, and fixed 3-target Bundle ID derivation (`LooperApp` + Share + Widgets extensions) and `keychain-access-groups` in `mobile/ios/project.yml` and `mobile/ios/scripts/ship-testflight.sh`.
