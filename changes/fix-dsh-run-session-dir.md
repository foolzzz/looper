### Fixed

- Harden DSH ACP state directory boundaries for unresolved symlinked runtime roots (such as macOS `/var` or `/tmp`), fail fast on invalid `ensure_state_dirs` boundaries, and allow per-run DSH `run-sessions` homes and `.local/dsh/acp/patches` files in enforced process confinement.
