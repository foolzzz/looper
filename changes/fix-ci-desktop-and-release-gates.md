### Fixed

- **CI and release gate hardening**: enforce required Playwright browser test execution with JUnit and manifest verification in `Installed runtime tests`, reject stale or tree-mismatched release runs in `scripts/release/check_installed_tests.py`, trigger Web, Desktop, and iOS `LooperKit` contract suites on server API contract changes, run Desktop TypeScript typecheck/Vitest/build checks in CI, and assert full dynamic v1 domain and OpenAPI registration in the release wheel smoke check.
