### Added

- **Read-only research tasks and message-lead research**: Added immutable read-only research tasks (`tasks.research`, Planner `Access.RESEARCH`, Workers/Reviewers `Access.EXPLORE`, no project settings/hooks or web tools, no room/vault/advisor/subagents/step worktrees, no group-chat end notices or gates, result written to `<runtime_root>/research/<task_id>.md`) and operator-only `intents.research` / `intents.research_settings_get` / `intents.research_settings_put` to research a message lead or intent with default-off gating, spend caps (`$3` default, `$0.50–$20`), concurrency cap (`2`), and 24-hour cap (`10`).
- **Per-session rapid inbound message coalescing**: Added operator-only `inbound_coalesce.get` and `inbound_coalesce.update` (`manager.inbound_coalesce.enabled`, default off; `manager.inbound_coalesce.window_ms`, `100..5000`, default `1500`) to combine consecutive rapid plain user messages from the same sender and chat into one Manager turn (capped at 5 messages or `3 * window_ms`), with immediate wake-up on `/stop`, `/status`, `steer`, other senders/chats, completions, retirement, or shutdown, linked `TurnToken` stop handling, per-message chat persistence, and post-turn durable bus settlement.

### Fixed

- Adopting a kept run reads whether the task is research when the database is open, and otherwise keeps the launch it already had; database errors other than a closed pool still stop that launch.
