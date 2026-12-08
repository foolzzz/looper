### Changed

- A GitHub release, its wheel and its image are published only by a `workflow_dispatch` of the Release workflow on `main`. For image releases, a tag push runs verification and shows the publishing jobs as skipped. The installed-runtime gate is read from that workflow revision. [#2314](https://github.com/foolzzz/looper/issues/2314)
