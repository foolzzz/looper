### Fixed

- Lark channel status returns partial results at its time budget while CLI cleanup finishes separately (#2301).
- Lark propagates thread lookup cancellation to notification callers while preserving accepted sends in the outbox. It stores unresolved thread associations across restarts and bounds parent lookups by the original read deadline (#2309).
- A Lark message read's deadline now includes reaping its sibling call, so a read that finishes within the last 2 seconds before that deadline can be treated as a timeout and its items are dropped.
