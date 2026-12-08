### Changed

- **Darwin kernel CI gate (#2323)**: A Python Tests run whose darwin-kernel job never executed now ends **red** with `DARWIN_KERNEL_NOT_EXECUTED` instead of green with a warning, and a dropped job is no longer reported as a test failure.
