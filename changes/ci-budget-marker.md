### Fixed

- CI now reports the time left for pytest after setup and flags timeouts or interrupts once the shard's test budget has elapsed. Diagnostic failures leave the test result unchanged, and pytest output is logged as plain text without creating workflow annotations. The self-hosted pool keeps budget-exhausted shards failed and explains why it skipped the retry.
