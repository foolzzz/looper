### Fixed

- A spawned run's result is now read only with the rules of the runtime that actually ran the turn; the refusal check no longer silently falls back to Claude Code's reading when no runtime is given.
- A Claude run record now always carries the launch it records; constructing one without a launch raises instead of recording the run under Claude Code and its built-in provider by default.
