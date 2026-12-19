### Fixed

- **Docker release upgrade acceptance harness (`v2.15.91+` predecessor compatibility)**: Pinned `LOOPER_DEFAULT_COORDINATOR_MODE="planner"` in `docker/acceptance/serve.py` so the synthetic Planner + Worker send-barrier harness continues to run cleanly when upgrading from `v2.15.91+` images (which default to `employee` mode), and invoked the upgrade acceptance gate in `.github/workflows/release.yml` from `release-tools/docker/acceptance/upgrade.sh`.
