### Changed

- Document how to interpret an `uncertain` Telegram outbox receipt after graceful shutdown, including when the message may already be in the chat, and clarify that Lark retries with the original key only while both the delivery deadline and deduplication window are open.
