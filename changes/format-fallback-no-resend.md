### Fixed

- **Telegram plain-text fallback no longer resends accepted chunks**: direct multi-part Telegram sends now fall back from MarkdownV2 to plain text only after a Telegram rejection, skip chunks already accepted in the same send, treat HTTP 408 as an unknown outcome without plain-text fallback, and keep an uncertain direct send result across replay even when the outbox is later enabled.
