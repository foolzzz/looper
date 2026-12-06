### Fixed

- **A stop signal during start-up no longer kills the process mid-replay**: `looper serve` now accepts SIGINT and SIGTERM before journal replay starts sending outbound messages, and that signal runs the same shutdown as one after the service is running (stop mode, channel prepare-stop, in-flight sends marked delivered, journal flush). A message whose send has already returned is not sent again after restart. A signal before the bus starts still exits, and a signal once the service is running is unchanged. With no signal during start-up, start-up and delivery are unchanged.
