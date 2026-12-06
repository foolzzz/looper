### Fixed

- **A claimed outbox send that never reached the platform is sent once.** A `sending` row with no attempt timestamp returns to pending on recovery, for Telegram and Lark, and does not use up a retry. A graceful stop or a cancellation after the timestamp is written, but before the platform call, also sends once and drops that timestamp when this attempt wrote it. A timestamp left by a kill stays: Telegram becomes `uncertain` and is not sent again, and Lark retries the same idempotency key while its one-hour window holds. A timestamp stored by an earlier attempt is kept.
