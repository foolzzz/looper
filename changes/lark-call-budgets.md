### Fixed

- Lark channel status returns partial results at its time budget while CLI cleanup finishes separately (#2301).
- Lark preserves accepted sends while propagating thread lookup cancellation to notification callers. It stores unresolved thread associations across restarts and bounds parent lookups by the original read deadline (#2309).
