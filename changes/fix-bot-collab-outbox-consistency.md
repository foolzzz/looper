### Fixed

- **Bot collaboration outbox concurrency, startup replay, and transaction consistency**:
  - Claim pending Bot Mail and Bot Group Room wake outbox rows atomically with `FOR UPDATE SKIP LOCKED` and lease tokens, assign stable delivery IDs, and guard dispatch/failure updates by state and claim token so late failures cannot overwrite dispatched rows.
  - Wire startup and periodic bounded outbox reconciliation for both Bot Mail and Bot Group Rooms into `looper serve`, draining backlogs larger than a single batch without waiting for new traffic.
  - Wrap idempotent thread/message inserts in nested `SAVEPOINT` transactions so concurrent unique-key collisions safely look up and return the winning record without aborting the outer transaction.
  - Serialize Bot Mail replies and thread closes under a thread row lock, and serialize Bot Group Room posts, member updates, and archiving under a room row lock with deterministic member lock ordering and monotonic commit-ordered message timestamps.
  - Harden collaboration guards and metrics: require zero substantive remainder for pure polite-ack suppression, support CJK/Unicode member mention matching without silent coordinator fallback, preserve active rate-limiter windows via a bounded overflow bucket, strip unclosed fenced code blocks in mention extraction, count distinct circuit-break episodes per thread while excluding internal notices from ignored-mention denominators, and attribute peer thread resolution using the latest resolution round.
