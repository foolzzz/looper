### Changed

- **Remote execution transport hardening & safe first-flight**:
  - Added validated, configurable SSH transport options (`ssh_port`, `ssh_config_file`, `identity_file`, `proxy_jump`, allowlisted `ssh_options`, and direct-exec `transport_wrapper`) across `SshDevboxDriver`, `SshReverseTunnel`, `looper env doctor`, `looper env host add`, and remote workspace hooks.
  - Hardened remote path normalization (`~` / `~/...` safe quoting and traversal guards) and added managed remote git worktree preparation and automatic cleanup (`prepare_remote_git_worktree`, `cleanup_remote_git_worktree`, and `SshDevboxDriver.destroy`).
  - Hardened Host Credential Broker SSH reverse tunnels: accepted dynamic loopback tunnel ports in the broker DNS-rebinding `Host` guard, enforced `-o LogLevel=INFO` for ephemeral `-R` port allocation even when user SSH configs set `LogLevel ERROR/QUIET`, added port-conflict retries and `is_alive` / `ensure_alive` / `verify_remote_health` checks, and fixed `looper env doctor` diagnostic lease issuance (`runtime_type="diagnostic"` with `upstream_base_url`).
  - Hardened remote hook timeout handling with a POSIX process-group watchdog and `HUP/INT/TERM` cleanup trap, and updated `EnvOrphanReaper` to revoke bound Credential Broker leases and clean up managed remote worktrees during orphan recovery.
  - Improved `looper env doctor` SSH error classification, missing workdir / git repo detection, live reverse-tunnel `/healthz` verification, and actionable remediation output.
