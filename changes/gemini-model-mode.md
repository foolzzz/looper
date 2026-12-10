### Added

- **Built-in `gemini` model mode and full Agy role coverage**: added the
  read-only built-in `gemini` model mode (`agy/gemini-4-neon-high`,
  `agy/gemini-4-carbon-high`, `agy/gemini-4-hydrogen-medium`) alongside
  `claude` and `deepseek`, with atomic materialization of missing Gemini 4
  models (with complete four-field `0.0` pricing), Agent Profiles, and `rt-agy`
  capability refresh on switch. Unlocked `NO_TOOLS`, `ReadOnly.PERMISSIONS`,
  read-only `consult` session fork/load, `explorer`, side runs, and
  `task_manager` ACP resident sessions on `AgyRuntime`.
