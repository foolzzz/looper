### Fixed

- A tool-less DSH launch that stops before the child receives its provider key now drops that key immediately. The key no longer stays in memory until the handoff timer expires. A handoff whose expiry timer does not start is not kept, and an error while preparing the launch environment is still recorded as a start failure.
