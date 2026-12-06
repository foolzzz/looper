### Fixed

- **Outbox claim release**: Lark and Telegram retry releasing a claim after a send is cancelled before calling the platform if the database is temporarily unavailable. If the release is saved before shutdown, the next start can deliver the queued message. Otherwise, the existing restart recovery rules apply.
