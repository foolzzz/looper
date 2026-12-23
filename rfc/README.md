# Engineering Standards (`rfc/`)

`rfc/` holds binding engineering standards and invariants that Looper development and code review must follow. Every specification lives in its own file named `NNNN-<slug>.md` (a four-digit zero-padded number and lowercase hyphenated slug) with `Status` (for example, `Accepted`) and `Date` metadata in its header.

This directory has a distinct role from the rest of the documentation:

- **`rfc/`** — normative rules that code, tests, and pull request reviews must enforce.
- **`docs/architecture/`** — descriptive documentation of how the system currently works (and historical feature design notes under `docs/architecture/rfcs/`).
- **`docs/plans/`** — phased delivery plans, progress summaries, and open todos.

Adding a new standard or changing an existing one requires a pull request. When a pull request resolves a gap recorded in an accepted RFC's Known Gaps table, that same pull request must update the table.

## Index

| RFC | Title | Status | Date |
| --- | --- | --- | --- |
| [0001](0001-model-uses-are-configurable.md) | Model Uses Are Configurable | Accepted | 2026-12-05 |
| [0002](0002-acp-first-and-warm-pool.md) | ACP-First Runtime Transport and Option-A Warm Pool | Accepted | 2026-12-21 |
| [0003](0003-async-client-adaptation-workflow.md) | Asynchronous Multi-Client Adaptation Workflow (macOS & iOS) | Accepted | 2026-12-22 |
