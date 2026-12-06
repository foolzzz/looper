### Added

- **Agy Worker and Reviewer profiles.** The built-in `agy-login` provider shows
  sign-in status based on runs. Agy quota is unavailable. Add an exact model ID under the
  provider's Models list, then select an Agy profile for Worker or Reviewer in
  Model uses. Other uses report the capabilities they require.
- **Agy tool schemas.** Looper declares string items for room recipients,
  file paths and commit IDs, so the backend accepts the room tool declaration.
- **Default registration.** Agy now appears in Agent Runtimes on every installation.
  A missing executable is shown as uninstalled.
- **Task Manager sandbox.** Its protected workspace configuration includes the
  Agy `.agents` directory.
- **Agy launch checks.** Looper refuses workspace hooks and agent definitions in
  the work directory, added directories, and their subdirectories, and names the
  configuration path in the refusal.

- **Agy diagnostics.** ACP output, stderr and the CLI log stay in the private
  run directory until it is cleaned up. Version detection uses an isolated
  probe directory.
