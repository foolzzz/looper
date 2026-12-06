### Added

- Operators can read and store a global process-confinement mode and a per-project exemption with a reason. The mode defaults to off. Seatbelt on macOS protects runtime state and denies outbound TCP connections to the configured database port. Bubblewrap on Linux confines the filesystem and Unix sockets. Database TCP connections remain available on Linux. Host process identity checks run outside the confined child. The dashboard startup checks show when an enforced mode cannot be applied.
