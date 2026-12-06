### Fixed

- Failed Lark and Telegram answers now retry when safe, including with the outbound outbox disabled. Unsuccessful sends appear in Needs you and on the chat status line. Telegram sends with an unknown outcome are shown as uncertain and are never resent.
