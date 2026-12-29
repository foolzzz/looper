### Changed

- **Single native Swift binary for macOS Mode C desktop service (`com.looper.desktop`)**: packaged the resident desktop service as a self-contained `Looper Computer Use.app` bundle (`com.looper.desktop`) with Looper's icon, native AF_UNIX socket server, POSIX `machine.lease`, policy engine, and direct LaunchAgent execution with zero Python daemon wrapper.
