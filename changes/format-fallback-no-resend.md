### Fixed

- **Telegram plain-text fallback no longer resends accepted chunks**: direct multi-part Telegram sends now fall back from MarkdownV2 to plain text only after a Telegram rejection, skip chunks already accepted in the same send, and keep an uncertain send result instead of resending a chunk whose response was lost.
