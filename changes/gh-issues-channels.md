### Fixed

- **Lark inbound ordering, `/stop`, user-id activity tracking, and sent-thread cleanup**:
  prefetch same-chat attachments concurrently under the download limit while serializing
  publish/finalize per chat, restore bounded consumer backpressure, parse typed resources
  instead of substring matching, log `chat_queue_wait_ms`, cancel pre-`/stop` queued events
  so they finalize without starting a new turn, track user-addressed (`ou_...`) outbound
  notices/posts/notifications against in-place status replacement, and prune
  `pending_sent_threads` by age (7 days) with its count exposed in `healthcheck()`.
- **User gate short ids and spend-hold auto-limit authorization**: disambiguate
  `/gate <answer>` starting with digits against active list snapshots, avoid burning
  `task_user_gates.gate_id` sequence numbers on conflict updates, include `gate_id` in
  `gate_opened` progress payloads, route `G-<n>` only to waiting gates, and require an
  explicit `allow_auto_limit` flag on `cost_holds.decide`.
- **Telegram outbox notice recovery, plain-text persistence, and direct send safety**: add a
  persisted bounded reopen counter (`channel_outbox.reopen_count`) for provably unsent
  transient Telegram notice parts, preserve plain-text mode across restarts from sent outbox
  receipts, mark all tracked Telegram direct chunks in-flight so interrupted or timed-out
  chunks become uncertain rather than replaying, and fall back to plain text only on definite
  rejections for the current and remaining chunks.
