### Fixed

- Lark channel status returns partial results at its time budget while CLI cleanup finishes separately (#2301).
- Lark propagates thread lookup cancellation to notification callers while preserving accepted sends in the outbox. It stores unresolved thread associations across restarts and bounds parent lookups by the original read deadline (#2309).
