### Fixed

- Lark channel status returns partial results at its time budget while CLI cleanup finishes separately (#2301).
- Lark keeps accepted sends delivered if thread lookup is cancelled and stores unresolved thread associations across restarts (#2309).
