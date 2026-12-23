### Fixed

- Auto-resync matching-subject pooled OAuth accounts from the host machine's active login when pooled credentials are expired or marked `signed_out`, accept rotated Agy refresh tokens when `subject_hash` matches, and apply bounded temporary cooldown retries instead of immediately marking an account permanently `signed_out` when a transient network error interrupts refreshing an expired access token.
- Support `fallback_profile_id` chains on `ManagerAgent` turns (clearing stale `pool_account` across hops and honoring `model_uses.cross_runtime_fallback`) so Bot coordinators fail over cleanly when their primary OAuth provider pool is unavailable.
- Automatically retry unstarted employee-mode tasks whose initial coordinator wake fails before dispatching any worker (with full task requirement preserved) and settle them as `failed` cleanly if all retries fail instead of leaving them stranded in `executing`.
