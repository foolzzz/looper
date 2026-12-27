### Added

- **Remote Execution Hosts & `--on <host>` Dispatch (Migration `2920`)**:
  - Added `execution_hosts`, `workspace_env_instance_leases`, and `workspace_env_reap_audit` tables via Migration `2920` (`remote_execution_hosts`), supporting `local`, `ssh_devbox`, `container_runner`, and `recipe` execution targets behind the default-off `remote_execution.enabled = false` guard.
  - Added `looper/agents/remote_exec.py` with deterministic `--on <host>` target resolution, Fail-Closed enforcement requiring Track B's Host Credential Broker (`remote_requires_credential_broker`), and direct-exec SSH reverse tunnels (`-R`) ensuring zero plaintext provider keys are copied to remote hosts.
  - Added `looper/agents/env_doctor.py` and `looper env doctor` for 6-point remote diagnostics (`ssh_connectivity`, `remote_toolchain`, `broker_tunnel_e2e`, `remote_disk_and_quota`, `hooks_and_sandbox_preflight`, `orphan_instance_audit`).
  - Added remote `tar`-stream safe `copy_files` sync (enforcing 32-file / 10 MiB / `O_NOFOLLOW` / `check_no_secrets` guardrails), remote `setsid` hook execution with process-group cleanup, setup-failure auto-cleanup, and the background `EnvOrphanReaper` with exponential backoff retry and P1 incident escalation.
  - Added operator-only `/api/v1/execution_hosts/{list,upsert,delete,doctor,reap_orphans}` endpoints, `looper env host/doctor/reap` CLI commands, `--on <host>` support in `loopercli create`, and the lazy-loaded `ExecutionHostsPanel` in Project Settings.
