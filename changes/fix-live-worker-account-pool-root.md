### Fixed

- **Live Worker pooled Agy credential staging**: include `live-workers` in `account_pool.normalize_vault_root()` so live worker prompts under `.local/live-workers/<task_id>/<seat_key>/prompt.md` (and `direct/<dispatch_id>/prompt.md`) resolve `.local/accounts` at the top-level `runtime_root` instead of failing with `pooled Agy credential file is missing for slot unified` and marking pooled accounts signed out.
