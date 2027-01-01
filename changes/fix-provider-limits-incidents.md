### Fixed

- **Provider quota tracking and stale open incidents**:
  - Explicitly clear `resets_at` (`NULL`) on full quota snapshots (`agy_usage`, `pool_quota` Codex/Grok parsers) and 0%-used stream windows so unused/reset quota buckets do not retain expired historical reset timestamps.
  - Forward `account/rateLimits/updated` notifications in `_SharedAppServer._read_loop()` and widen `provider_limit_windows_source_check` via migration `provider_limit_pool_sources` to accept pooled polling sources (`codex_wham_usage`, `claude_oauth_usage`, `grok_billing`), with rate-limited warning logs on mirror failures.
  - Allow Agy `1.6.x+` (all `1.x >= 1.5.29`) in `agy_usage._verified_semver()` while keeping the runtime `_check_model_free()` guard.
  - Refresh `provider_limit_checks()` live in `/api/v1/system/status` with a 45-second in-memory cache and 1-second timeout guard so recovered provider quotas auto-resolve open incidents without restarting `looper serve`.
  - Refine `provider_limit_checks()` warning semantics so 0%-used/unassigned-reset windows, idle rollovers past `resets_at` without subsequent runs, and superseded expired windows from older sources no longer raise false warnings, while preserving warnings for high usage/rejection, unknown utilization, and stale collection during active traffic.
