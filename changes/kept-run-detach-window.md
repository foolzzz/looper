### Fixed

- **Control-plane upgrade**: a kept run that finishes after the last drain snapshot and before detach keeps its result, and the upgrade report counts only runs that were actually detached. If adoption cannot be observed because the new process is still starting, `adopted` is null instead of 0.
