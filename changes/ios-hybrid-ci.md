### Added

- **Hybrid iOS CI workflow**: added `.github/workflows/ios-tests.yml` running `LooperKit` Swift 6 unit tests and unsigned `LooperApp` Release archive verification only when `mobile/ios/**` changes, routing to `mac-looper` when online with automatic GitHub Hosted macOS fallback.
