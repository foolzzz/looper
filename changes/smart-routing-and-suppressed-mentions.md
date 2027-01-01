### Fixed

- **Room delivery state & collaboration metrics**: separated intentional anti-ping-pong quiet suppression (`suppressed`) from real delivery failures (`ignored`) in `deliver_room_message`, `room_messages.delivery_state` (with a widening CHECK migration), Room UI badges, and collaboration metrics (`ignored_mention_count` and `has_alerts` now count only genuine delivery failures, while `suppressed_mention_count` tracks suppressed quiet posts).
- **Smart Tiered Routing sampling & reverse-upgrade guard**: stripped system-injected XML context blocks (such as `<matched_playbooks>`) before computing `routing_hint` and complexity classification, added `allow_upgrade` (default `false`) to `routing.smart_tiers` to prevent lower-tier baselines from being reverse-upgraded, and calibrated `FAST_MAX_CHARS` to 500 for Chinese/English read-only summaries.

### Added

- **Worker opt-in Smart Routing**: added `allow_smart_routing` (default `false`) to live worker dispatch specs (`looper_worker_start`, `/api/v1/live_workers/start`, `/api/v1/sessions/spawn_workers`) so seats with an explicit `profile_id` can opt in to Smart Tiered Routing while preserving explicit binding semantics by default.
