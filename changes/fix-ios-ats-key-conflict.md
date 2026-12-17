### Fixed

- Remove `NSAllowsLocalNetworking` alongside `NSAllowsArbitraryLoads` in the iOS app and Share Extension ATS settings so iOS 10+ honors `NSAllowsArbitraryLoads` for private Tailscale CGNAT (`100.64.0.0/10`) and LAN HTTP endpoints while `LooperKit` continues enforcing HTTPS for public hosts.
