### Fixed

- **Dismissible self-check banner and TTADK severity/fix formatting**:
  - Split TTADK self-check `detail` and `fix` cleanly so actionable fix instructions are reported in `fix` instead of leaving `fix` empty, and downgraded TTADK auth/launcher failures on saved profiles with no active role, manager, or task references from `fail` to `warn`.
  - Fixed empty `fix` rendering (`To fix: .`) and duplicate trailing periods in the dashboard self-check banner, and added per-alert and bulk dismiss controls persisted in `localStorage` by alert fingerprint (`id:status:detail`) with a compact one-click restore bar.
