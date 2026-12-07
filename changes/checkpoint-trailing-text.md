### Fixed

- **Checkpoint replies may include plain text around one JSON block** (Refs #2185): a critical step's checkpoint parses when the reply has exactly one closed JSON block with text before or after it. Two or more blocks, an unclosed block, or invalid JSON still fail the contract. If the repair round still fails, the step goes ahead as before, and the step record (`result.review_skipped`, 240 characters) and the task activity carry the parse error.
