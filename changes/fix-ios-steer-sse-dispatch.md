### Fixed

- **iOS quick mid-turn steer, SSE event unwrapping, and task board Needs You decoding**:
  - Send `kind: "instruct"` with `interrupt: false` for both quick mid-turn `steer` and `queue` requests so live worker instructions pass server validation without unintentionally interrupting the active turn, and recognize `"steered"`, `"soft_preempted"`, `"dispatched_idle"`, and `"resumed"` delivery receipts.
  - Unwrap known business event `type` payloads from `/api/mobile/events` `event: activity` envelopes (both replayed and live frames) while keeping `.activity` fallback for generic activity frames.
  - Decode `TaskBoardNeedsYouAction` options from top-level `options`, nested `question.options`, and server `asks[0].options` (including `user_gate` read-only fallback), and guard standalone Work Item board cards (`task_id == null`) against navigating to an empty task.
