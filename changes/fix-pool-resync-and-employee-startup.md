### Added

- Per-CLI OAuth credential source selection (`host` to reuse the host machine's default OAuth CLI login vs `pool` to use isolated pooled accounts) via `POST /api/v1/provider_pool/modes` and `POST /api/v1/provider_pool/set_mode`, plus per-Profile and per-Session `__host__` overrides in Settings → LLM Providers and chat session account switchers.

### Fixed

- Symlink host Agy unified OAuth session artifacts (`antigravity-unified-session`, `antigravity-oauth-token-unified`, `antigravity-oauth-token-unified-session`, `installation_id`) in unpooled private `--gemini-dir` homes, remove stale copied token files when the host uses Keychain storage, allow those files in Agy process confinement, and exclude `host`-mode providers from `_pooled_oauth_coverage`.
- Auto-resync matching-subject pooled OAuth accounts from the host machine's active login when pooled credentials are expired or marked `signed_out`, accept rotated Agy refresh tokens when `subject_hash` matches, and apply bounded temporary cooldown retries instead of immediately marking an account permanently `signed_out` when a transient network error interrupts refreshing an expired access token.
- Support `fallback_profile_id` chains on `ManagerAgent` turns (clearing stale `pool_account` across hops and honoring `model_uses.cross_runtime_fallback`) so Bot coordinators fail over cleanly when their primary OAuth provider pool is unavailable.
- Automatically retry unstarted employee-mode tasks whose initial coordinator wake fails before dispatching any worker (with full task requirement preserved) and settle them as `failed` cleanly if all retries fail instead of leaving them stranded in `executing`; pass the full task requirement when waking unstarted employee tasks across server restarts.
