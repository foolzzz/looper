### Changed

- The maintainer command `scripts/release/release_tag_dispatch.py` verifies the tagged commit and looks for a Release run. If the push starts no run within 90 seconds, the command dispatches once and waits for it to appear. It asks GitHub to cancel that dispatch if a push-triggered run appears during the second wait, and exits with an actionable error if neither run appears. When a dispatch fails, the command can be run again; the receipt survives only a dispatch that may have reached GitHub.
