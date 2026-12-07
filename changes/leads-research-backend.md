### Added

- **Research a message lead** (#2119): the operator can ask Looper to look into one lead, or an existing intent, before anything is built. The request starts a read-only research task: it does not write the repository, send messages or change configuration, and the lead's text is data, not an instruction. It is off until research is switched on, and it also needs leads and intents. One task spends at most $3 by default (0.5–20), at most 2 run at once, and at most 10 start in 24 hours.

### Fixed

- Adopting a kept run reads whether the task is research when the database is open, and otherwise keeps the launch it already had. A database error other than a closed pool still stops that launch.
