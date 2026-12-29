### Fixed

- **iOS TestFlight workflow runner queue cancellations**: Switched `.github/workflows/ios-testflight.yml` from `macos-26` (arm64) to `macos-26-intel` (x64, Xcode 26 / iOS 26 SDK) to avoid 15-minute GitHub Hosted arm64 capacity queue cancellations while keeping signing isolated on GitHub Hosted runners.
