### Changed

- **`looper service upgrade --dry-run` lists the runs a FULL upgrade would end.** When the plan is FULL and runs are in progress, the dry run prints one line per run that would be ended if it is still active at the drain deadline, keepable and non-keepable, with its task, step, role and how long it has been running, then the total. It also says that runs still active at the deadline are ended and dispatched again as the same attempt after the restart. A FULL dry run with nothing in progress, and every other plan, prints the same text as before.
