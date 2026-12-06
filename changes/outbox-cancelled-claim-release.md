### Fixed

- **Outbox claim release**: Lark and Telegram retry a failed release after a send is cancelled before calling the platform. During a graceful stop, repeated cancellation no longer interrupts the release, so the next start can deliver the queued message safely.
