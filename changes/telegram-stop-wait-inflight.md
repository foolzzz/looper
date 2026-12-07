### Changed

- Default behaviour change: Graceful shutdown waits up to five seconds for in-flight Telegram outbox sends to be recorded as sent with their message IDs. The shutdown wait never resends a message.
