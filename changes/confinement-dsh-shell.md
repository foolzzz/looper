### Added

- **DSH shell confinement (off by default)**: a DSH session that enables bash must name a shell confinement. With the switch off, the shell is still `/bin/bash` and prompts, tool lists, and launch command lines are unchanged. An enforced session wraps that shell, and a one-process SDK session, and refuses a sensitive path that overlaps the task directory. The runner's shell-sandbox flag stays off, so a task that requires the stricter sandbox still will not select this runtime for that reason.
