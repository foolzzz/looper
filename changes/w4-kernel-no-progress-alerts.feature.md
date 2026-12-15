### Added

- Add Worker no-progress loop circuit breaker (`NoProgressDetector`) to terminate deterministic repeated tool-call and repeated tool-error loops with `failure="no_progress_loop"` and structured `metadata.no_progress` diagnostics without wasting profile fallback retries.
- Add durable bounded outbound alert retry queue (migration `2700`, `outbound_alert_retries`, `ReliableAlertQueue`) with deduplication, 500-row active pending cap, exponential backoff (`15s`–`1800s`), and recovery summary attachment/superseding, wired into channel outage alerts and scheduler retries.
