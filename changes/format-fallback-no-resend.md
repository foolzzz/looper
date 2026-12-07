### Fixed

- **Telegram plain-text fallback no longer resends delivered chunks**: when a multi-part Telegram message falls back from MarkdownV2 to plain text within one send, chunks already accepted by Telegram are skipped instead of sent a second time.
