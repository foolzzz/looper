### Changed

- A GitHub release, its wheel and its image are published only by a `workflow_dispatch` of the Release workflow on `main`. A tag push verifies and reports, and it does not publish. The installed-runtime gate is read from that workflow revision. [#2314](https://github.com/foolzzz/looper/issues/2314)
