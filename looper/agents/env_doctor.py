"""One-click remote execution diagnostics (`looper env doctor` & `/api/v1/execution_hosts/doctor`).

Runs 6 deterministic checks within a hard 30s budget and returns a structured
``pass | warn | fail`` report with actionable fix suggestions:
1. ``ssh_connectivity``
2. ``remote_toolchain``
3. ``broker_tunnel_e2e``
4. ``remote_disk_and_quota``
5. ``hooks_and_sandbox_preflight``
6. ``orphan_instance_audit``
"""

from __future__ import annotations

import asyncio
import shlex
import shutil
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..db import credential_broker as db_broker
from ..db import execution_hosts as db_execution_hosts
from ..db import workspace_env as db_workspace_env
from . import credential_broker, env_provider, remote_exec, workspace_hooks

DOCTOR_HARD_TIMEOUT_SECONDS = 30.0
DISK_WARN_KIB = 5 * 1024 * 1024   # 5 GiB
DISK_FAIL_KIB = 1 * 1024 * 1024   # 1 GiB
INODE_FAIL_PCT = 95

ProbeRunner = Callable[[list[str], float], Awaitable[tuple[int | None, str, str, bool]]]


@dataclass(frozen=True)
class DoctorCheck:
    check_id: str
    status: str  # 'pass' | 'warn' | 'fail'
    summary: str
    fix_hint: str = ""
    details: dict[str, Any] = field(default_factory=dict)
    duration_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "check_id": self.check_id,
            "status": self.status,
            "summary": self.summary,
            "fix_hint": self.fix_hint,
            "details": dict(self.details),
            "duration_ms": int(self.duration_ms),
        }


async def _default_probe_runner(
    argv: list[str],
    timeout_seconds: float,
) -> tuple[int | None, str, str, bool]:
    """Execute a bounded diagnostic command with direct argv exec and group cleanup."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as exc:
        return None, "", str(exc), False

    timed_out = False
    try:
        async with asyncio.timeout(max(1.0, float(timeout_seconds))):
            out_bytes, err_bytes = await proc.communicate()
    except TimeoutError:
        timed_out = True
        out_bytes, err_bytes = await workspace_hooks._terminate_subprocess_group(proc)
    except BaseException:
        try:
            await workspace_hooks._terminate_subprocess_group(proc)
        except Exception:
            pass
        raise

    stdout = workspace_hooks._truncate(out_bytes.decode("utf-8", errors="replace"), 8000)
    stderr = workspace_hooks._truncate(err_bytes.decode("utf-8", errors="replace"), 8000)
    return (None if timed_out else proc.returncode), stdout, stderr, timed_out


def _parse_df_kib(df_output: str) -> int | None:
    """Parse available KiB from POSIX ``df -Pk`` output."""
    lines = [ln.strip() for ln in (df_output or "").splitlines() if ln.strip()]
    if len(lines) < 2:
        return None
    parts = lines[-1].split()
    if len(parts) < 4:
        return None
    try:
        return int(parts[3])
    except ValueError:
        return None


def _parse_df_inode_pct(df_output: str) -> int | None:
    """Parse inode usage percentage (0..100) from ``df -Pi`` output."""
    lines = [ln.strip() for ln in (df_output or "").splitlines() if ln.strip()]
    if len(lines) < 2:
        return None
    for token in lines[-1].split():
        if token.endswith("%"):
            try:
                return int(token[:-1])
            except ValueError:
                continue
    return None


def _transport_for_host(host: Mapping[str, Any]) -> env_provider.SshTransportOptions:
    return env_provider.parse_ssh_transport_options(host)


def _build_ssh_probe_argv(
    ssh_host: str,
    remote_cmd: str,
    *,
    transport: env_provider.SshTransportOptions | None = None,
) -> list[str]:
    return env_provider.SshDevboxDriver.build_ssh_argv(ssh_host, remote_cmd, transport=transport)


def _classify_ssh_failure(
    stderr: str,
    ssh_host: str,
    transport: env_provider.SshTransportOptions | None = None,
) -> tuple[str, str]:
    """Return ``(error_code, actionable_fix_hint)`` from OpenSSH stderr."""
    lower = (stderr or "").lower()
    port_flag = f" -p {transport.ssh_port}" if (transport and transport.ssh_port) else ""
    cfg_flag = f" -F {shlex.quote(transport.ssh_config_file)}" if (transport and transport.ssh_config_file) else ""
    probe_cmd = f"ssh{cfg_flag}{port_flag} -o BatchMode=yes {ssh_host} true"

    if "permission denied" in lower or "publickey" in lower:
        return (
            "ssh_auth_failed",
            f"Configure non-interactive SSH key authentication (ssh-add / identity_file) and verify `{probe_cmd}`.",
        )
    if "host key verification failed" in lower or "remote host identification has changed" in lower:
        return (
            "ssh_host_key_untrusted",
            f"Trust the remote host key in known_hosts (e.g. `ssh-keyscan`) and re-run `{probe_cmd}`.",
        )
    if "connection refused" in lower:
        return (
            "ssh_connection_refused",
            f"Verify sshd is listening on the target host/port and test `{probe_cmd}`.",
        )
    if "could not resolve hostname" in lower or "name or service not known" in lower or "nodename nor servname" in lower:
        return (
            "ssh_hostname_unresolved",
            f"Check DNS or your SSH config alias (~/.ssh/config or ssh_config_file) and test `{probe_cmd}`.",
        )
    if "proxycommand" in lower or "proxyjump" in lower or "stdio forwarding failed" in lower or "jump" in lower:
        return (
            "ssh_proxy_failed",
            f"Verify your ProxyJump/ProxyCommand bastion connectivity and test `{probe_cmd}`.",
        )
    return (
        "ssh_probe_failed",
        f"Ensure SSH key auth, known_hosts, and network reachability are configured: `{probe_cmd}`.",
    )


async def _check_connectivity(
    host: Mapping[str, Any],
    runner: ProbeRunner,
) -> DoctorCheck:
    started = time.monotonic()
    kind = str(host.get("host_kind") or "local")
    if kind == "local":
        return DoctorCheck(
            check_id="ssh_connectivity",
            status="pass",
            summary="Local host target active (no SSH required).",
            duration_ms=max(0, int((time.monotonic() - started) * 1000)),
        )

    if kind == "container_runner":
        runtime = str((host.get("recipe_config_json") or {}).get("container_runtime") or "docker")
        if runtime not in env_provider.VALID_CONTAINER_RUNTIMES:
            return DoctorCheck(
                check_id="ssh_connectivity",
                status="fail",
                summary=f"Unsupported container runtime {runtime!r}.",
                fix_hint="Set container_runtime to 'docker' or 'podman'.",
                duration_ms=max(0, int((time.monotonic() - started) * 1000)),
            )
        rc, _out, err, timed_out = await runner([runtime, "info", "--format", "{{.ServerVersion}}"], 10.0)
        elapsed = max(0, int((time.monotonic() - started) * 1000))
        if timed_out or rc != 0:
            return DoctorCheck(
                check_id="ssh_connectivity",
                status="fail",
                summary=f"Container runtime {runtime!r} is unreachable (rc={rc}).",
                fix_hint=f"Start the {runtime} daemon and verify `{runtime} info` succeeds.",
                details={"runtime": runtime, "stderr": err[:300]},
                duration_ms=elapsed,
            )
        return DoctorCheck(
            check_id="ssh_connectivity",
            status="pass",
            summary=f"Container runtime {runtime!r} is reachable.",
            details={"runtime": runtime},
            duration_ms=elapsed,
        )

    ssh_host = str(host.get("ssh_host") or "").strip()
    if not ssh_host:
        return DoctorCheck(
            check_id="ssh_connectivity",
            status="fail",
            summary="ssh_host is empty.",
            fix_hint="Configure a valid ssh_host (e.g. dev@devbox.example.com).",
            duration_ms=max(0, int((time.monotonic() - started) * 1000)),
        )
    try:
        transport = _transport_for_host(host)
        argv = _build_ssh_probe_argv(ssh_host, "true", transport=transport)
    except env_provider.EnvProviderError as exc:
        return DoctorCheck(
            check_id="ssh_connectivity",
            status="fail",
            summary=f"Invalid SSH host or transport config: {exc}",
            fix_hint="Update execution host ssh_host / transport options (ssh_port, ssh_config_file, proxy_jump, transport_wrapper).",
            duration_ms=max(0, int((time.monotonic() - started) * 1000)),
        )

    rc, _out, err, timed_out = await runner(argv, 12.0)
    elapsed = max(0, int((time.monotonic() - started) * 1000))
    if timed_out:
        return DoctorCheck(
            check_id="ssh_connectivity",
            status="fail",
            summary=f"SSH connectivity probe to {ssh_host} timed out.",
            fix_hint=f"Verify network reachability and run `ssh -o BatchMode=yes {ssh_host} true`.",
            details={"error_code": "ssh_timeout", "ssh_host": ssh_host},
            duration_ms=elapsed,
        )
    if rc != 0:
        err_code, fix_hint = _classify_ssh_failure(err, ssh_host, transport)
        return DoctorCheck(
            check_id="ssh_connectivity",
            status="fail",
            summary=f"SSH probe to {ssh_host} failed ({err_code}, exit={rc}): {err.strip()[:200]}",
            fix_hint=fix_hint,
            details={"error_code": err_code, "exit_code": rc, "stderr": err[:300]},
            duration_ms=elapsed,
        )
    return DoctorCheck(
        check_id="ssh_connectivity",
        status="pass",
        summary=f"SSH connection to {ssh_host} succeeded ({elapsed}ms).",
        details={"ssh_host": ssh_host, "rtt_ms": elapsed},
        duration_ms=elapsed,
    )


async def _check_toolchain(
    host: Mapping[str, Any],
    runner: ProbeRunner,
    *,
    connectivity_ok: bool,
) -> DoctorCheck:
    started = time.monotonic()
    kind = str(host.get("host_kind") or "local")
    if kind != "local" and not connectivity_ok:
        return DoctorCheck(
            check_id="remote_toolchain",
            status="fail",
            summary="Skipped remote toolchain probe because connectivity failed.",
            fix_hint="Fix ssh_connectivity first.",
            duration_ms=0,
        )

    if kind == "local":
        versions: dict[str, str] = {}
        missing_optional: list[str] = []
        for tool in ("git", "python3", "node"):
            path = await asyncio.to_thread(shutil.which, tool)
            if path:
                versions[tool] = path
            elif tool == "git":
                return DoctorCheck(
                    check_id="remote_toolchain",
                    status="fail",
                    summary="Required tool 'git' not found on local PATH.",
                    fix_hint="Install git and ensure it is on PATH.",
                    duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                )
            else:
                missing_optional.append(tool)
        elapsed = max(0, int((time.monotonic() - started) * 1000))
        if missing_optional:
            return DoctorCheck(
                check_id="remote_toolchain",
                status="warn",
                summary=f"Local toolchain ready for git; missing optional: {', '.join(missing_optional)}.",
                details={"found": versions, "missing_optional": missing_optional},
                duration_ms=elapsed,
            )
        return DoctorCheck(
            check_id="remote_toolchain",
            status="pass",
            summary="Local toolchain verified (git, python3, node).",
            details={"found": versions},
            duration_ms=elapsed,
        )

    probe_script = (
        'printf "git=%s\\n" "$(git --version 2>/dev/null || true)"; '
        'printf "python3=%s\\n" "$(python3 --version 2>/dev/null || true)"; '
        'printf "node=%s\\n" "$(node --version 2>/dev/null || true)"'
    )
    if kind == "container_runner":
        runtime = str((host.get("recipe_config_json") or {}).get("container_runtime") or "docker")
        image = str(host.get("container_image") or "").strip()
        try:
            env_provider.validate_container_image(image)
        except env_provider.EnvProviderError as exc:
            return DoctorCheck(
                check_id="remote_toolchain",
                status="fail",
                summary=f"Invalid container_image: {exc}",
                duration_ms=max(0, int((time.monotonic() - started) * 1000)),
            )
        argv = [runtime, "run", "--rm", "--entrypoint", "/bin/sh", image, "-c", probe_script]
    else:
        argv = _build_ssh_probe_argv(
            str(host.get("ssh_host") or ""),
            probe_script,
            transport=_transport_for_host(host),
        )

    rc, out, err, timed_out = await runner(argv, 10.0)
    elapsed = max(0, int((time.monotonic() - started) * 1000))
    if timed_out or rc != 0:
        return DoctorCheck(
            check_id="remote_toolchain",
            status="fail",
            summary=f"Toolchain probe failed (rc={rc}, timed_out={timed_out}): {err.strip()[:200]}",
            fix_hint="Verify remote shell PATH includes git, python3, and node.",
            duration_ms=elapsed,
        )

    parsed: dict[str, str] = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            parsed[k.strip()] = v.strip()

    if not parsed.get("git"):
        return DoctorCheck(
            check_id="remote_toolchain",
            status="fail",
            summary="Remote host is missing required binary 'git'.",
            fix_hint="Install git on the remote host and ensure it is in the default SSH PATH.",
            details={"versions": parsed},
            duration_ms=elapsed,
        )

    missing_opt = [name for name in ("python3", "node") if not parsed.get(name)]
    if missing_opt:
        return DoctorCheck(
            check_id="remote_toolchain",
            status="warn",
            summary=f"Remote git available; missing optional binaries: {', '.join(missing_opt)}.",
            fix_hint=f"Install {', '.join(missing_opt)} on the remote host if needed by your workflows.",
            details={"versions": parsed, "missing_optional": missing_opt},
            duration_ms=elapsed,
        )

    return DoctorCheck(
        check_id="remote_toolchain",
        status="pass",
        summary=f"Remote toolchain verified ({parsed['git']}, {parsed['python3']}, {parsed['node']}).",
        details={"versions": parsed},
        duration_ms=elapsed,
    )


async def _check_broker_tunnel(
    host: Mapping[str, Any],
    runner: ProbeRunner,
    *,
    connectivity_ok: bool,
    pool=None,
) -> DoctorCheck:
    started = time.monotonic()
    kind = str(host.get("host_kind") or "local")
    broker_cfg = await db_broker.get_config(pool=pool)
    broker_enabled = bool(broker_cfg.get("enabled"))

    if kind == "local":
        elapsed = max(0, int((time.monotonic() - started) * 1000))
        if not broker_enabled:
            return DoctorCheck(
                check_id="broker_tunnel_e2e",
                status="warn",
                summary="Host Credential Broker is currently disabled (local host still permitted).",
                fix_hint=f"Enable Credential Broker for secret isolation: `{remote_exec.BROKER_ENABLE_HINT}`.",
                details={"broker_enabled": False},
                duration_ms=elapsed,
            )
        return DoctorCheck(
            check_id="broker_tunnel_e2e",
            status="pass",
            summary="Host Credential Broker is enabled for local runs.",
            details={"broker_enabled": True},
            duration_ms=elapsed,
        )

    if not broker_enabled:
        return DoctorCheck(
            check_id="broker_tunnel_e2e",
            status="fail",
            summary="broker_disabled: Host Credential Broker is disabled; remote execution is Fail-Closed.",
            fix_hint=f"Enable Track B Credential Broker first: `{remote_exec.BROKER_ENABLE_HINT}`.",
            details={"error_code": "broker_disabled", "broker_enabled": False},
            duration_ms=max(0, int((time.monotonic() - started) * 1000)),
        )

    if not connectivity_ok:
        return DoctorCheck(
            check_id="broker_tunnel_e2e",
            status="fail",
            summary="Skipped Broker reverse tunnel probe because connectivity failed.",
            fix_hint="Fix ssh_connectivity first.",
            duration_ms=0,
        )

    broker = credential_broker.get_global_broker()
    if broker is None or not broker.running or not broker.loopback_url:
        return DoctorCheck(
            check_id="broker_tunnel_e2e",
            status="warn",
            summary="Credential Broker is enabled in DB, but no live broker listener is running in this process.",
            fix_hint="Run `looper env doctor` against a running `looper serve` instance to verify live SSH -R tunnel RTT.",
            details={"broker_enabled": True, "broker_running": False},
            duration_ms=max(0, int((time.monotonic() - started) * 1000)),
        )

    if kind != "ssh_devbox":
        return DoctorCheck(
            check_id="broker_tunnel_e2e",
            status="pass",
            summary="Host Credential Broker is active and ready for non-SSH runner.",
            details={"broker_enabled": True, "broker_running": True},
            duration_ms=max(0, int((time.monotonic() - started) * 1000)),
        )

    ssh_host = str(host.get("ssh_host") or "")
    transport = _transport_for_host(host)
    local_port = remote_exec.parse_loopback_port(broker.loopback_url)

    # Issue a short 60s diagnostic lease and revoke it unconditionally in finally.
    diag_run_id = f"doctor-{int(time.time())}"
    issued = await broker.lease_store.issue_lease(
        run_id=diag_run_id,
        session_key="env-doctor",
        provider_id="doctor-healthz",
        runtime_type="diagnostic",
        allowed_upstream_host="127.0.0.1",
        upstream_base_url=broker.loopback_url,
        audience="remote_tunnel",
        host_id=host.get("host_id"),
        ttl_seconds=60,
    )
    try:
        if runner is _default_probe_runner:
            # Live mode: establish a real SSH reverse tunnel, call GET /healthz through
            # the tunnel from the remote host, and verify 0 plaintext provider env vars.
            try:
                async with remote_exec.SshReverseTunnel(
                    ssh_host,
                    local_broker_port=local_port,
                    remote_bind_port=0,
                    startup_timeout_seconds=10.0,
                    transport=transport,
                ) as tunnel:
                    health = await tunnel.verify_remote_health(timeout_seconds=8.0)
            except remote_exec.RemoteExecutionError as exc:
                elapsed = max(0, int((time.monotonic() - started) * 1000))
                return DoctorCheck(
                    check_id="broker_tunnel_e2e",
                    status="fail",
                    summary=f"SSH reverse tunnel (-R) to {ssh_host} failed ({exc.code}): {exc}",
                    fix_hint="Ensure AllowTcpForwarding is enabled in remote sshd_config and no firewall blocks loopback forwarding.",
                    details={"error_code": exc.code, "tunnel_rtt_ms": elapsed},
                    duration_ms=elapsed,
                )

            elapsed = max(0, int((time.monotonic() - started) * 1000))
            if health.get("leaked_env_vars"):
                leaked = list(health["leaked_env_vars"])
                return DoctorCheck(
                    check_id="broker_tunnel_e2e",
                    status="fail",
                    summary=f"Remote environment already exposes plaintext provider keys: {', '.join(leaked)}.",
                    fix_hint="Remove static plaintext API keys from remote shell profiles (~/.bashrc, ~/.zshrc).",
                    details={
                        "tunnel_rtt_ms": elapsed,
                        "leaked_env_vars": leaked,
                        "allocated_remote_port": health.get("allocated_remote_port"),
                    },
                    duration_ms=elapsed,
                )
            if not health.get("healthz_ok"):
                return DoctorCheck(
                    check_id="broker_tunnel_e2e",
                    status="fail",
                    summary=f"Remote Credential Broker /healthz round-trip failed: {health.get('error', '')}",
                    fix_hint="Verify Host Credential Broker is reachable over 127.0.0.1 and remote has python3 or curl.",
                    details={
                        "tunnel_rtt_ms": elapsed,
                        "allocated_remote_port": health.get("allocated_remote_port"),
                        "healthz_ok": False,
                    },
                    duration_ms=elapsed,
                )
            return DoctorCheck(
                check_id="broker_tunnel_e2e",
                status="pass",
                summary=(
                    f"Credential Broker reverse tunnel verified ({elapsed}ms, "
                    f"remote 127.0.0.1:{health.get('allocated_remote_port')}/healthz OK, 0 plaintext keys)."
                ),
                details={
                    "tunnel_rtt_ms": elapsed,
                    "broker_enabled": True,
                    "healthz_ok": True,
                    "allocated_remote_port": health.get("allocated_remote_port"),
                    "zero_plaintext_keys": True,
                },
                duration_ms=elapsed,
            )

        # Injected probe runner mode (unit tests / offline checks).
        remote_probe_cmd = (
            "env | grep -E '^(ANTHROPIC_API_KEY|OPENAI_API_KEY|DEEPSEEK_API_KEY|XAI_API_KEY|CLAUDE_CODE_OAUTH_TOKEN)=' "
            "|| true; echo __BROKER_ENV_CLEAN__"
        )
        argv = remote_exec.build_reverse_tunnel_ssh_argv(
            ssh_host,
            local_broker_port=local_port,
            remote_bind_port=0,
            remote_command=remote_probe_cmd,
            transport=transport,
        )
        rc, out, err, timed_out = await runner(argv, 10.0)
        elapsed = max(0, int((time.monotonic() - started) * 1000))
        if timed_out or rc != 0:
            return DoctorCheck(
                check_id="broker_tunnel_e2e",
                status="fail",
                summary=f"SSH reverse tunnel (-R) to {ssh_host} failed (rc={rc}): {err.strip()[:200]}",
                fix_hint="Ensure AllowTcpForwarding is enabled in remote sshd_config.",
                details={"tunnel_rtt_ms": elapsed, "stderr": err[:300]},
                duration_ms=elapsed,
            )

        leaked_vars = [
            ln.split("=", 1)[0]
            for ln in out.splitlines()
            if "=" in ln and not ln.startswith("__")
        ]
        if leaked_vars:
            return DoctorCheck(
                check_id="broker_tunnel_e2e",
                status="fail",
                summary=f"Remote environment already exposes plaintext provider keys: {', '.join(leaked_vars)}.",
                fix_hint="Remove static plaintext API keys from remote shell profiles (~/.bashrc, ~/.zshrc).",
                details={"tunnel_rtt_ms": elapsed, "leaked_env_vars": leaked_vars},
                duration_ms=elapsed,
            )

        return DoctorCheck(
            check_id="broker_tunnel_e2e",
            status="pass",
            summary=f"Credential Broker reverse tunnel verified ({elapsed}ms, 0 plaintext keys on remote).",
            details={"tunnel_rtt_ms": elapsed, "broker_enabled": True, "zero_plaintext_keys": True},
            duration_ms=elapsed,
        )
    finally:
        await broker.lease_store.revoke_lease(issued.lease.lease_id, reason="doctor_probe_complete")


async def _check_disk_and_quota(
    host: Mapping[str, Any],
    runner: ProbeRunner,
    *,
    connectivity_ok: bool,
) -> DoctorCheck:
    started = time.monotonic()
    kind = str(host.get("host_kind") or "local")
    workdir = str(host.get("remote_workdir") or "").strip() or "."
    if kind != "local" and not connectivity_ok:
        return DoctorCheck(
            check_id="remote_disk_and_quota",
            status="fail",
            summary="Skipped disk probe because connectivity failed.",
            fix_hint="Fix ssh_connectivity first.",
            duration_ms=0,
        )

    if kind == "local":
        target_path = workdir if workdir != "." else str(Path.cwd())
        usage = await asyncio.to_thread(shutil.disk_usage, target_path)
        avail_kib = usage.free // 1024
        elapsed = max(0, int((time.monotonic() - started) * 1000))
        if avail_kib < DISK_FAIL_KIB:
            return DoctorCheck(
                check_id="remote_disk_and_quota",
                status="fail",
                summary=f"Local disk critically low: {avail_kib // 1024} MiB free at {target_path}.",
                fix_hint="Free disk space before running tasks.",
                details={"available_kib": avail_kib, "path": target_path},
                duration_ms=elapsed,
            )
        if avail_kib < DISK_WARN_KIB:
            return DoctorCheck(
                check_id="remote_disk_and_quota",
                status="warn",
                summary=f"Local disk below 5 GiB: {avail_kib // 1024} MiB free at {target_path}.",
                details={"available_kib": avail_kib, "path": target_path},
                duration_ms=elapsed,
            )
        return DoctorCheck(
            check_id="remote_disk_and_quota",
            status="pass",
            summary=f"Local disk healthy ({avail_kib // (1024 * 1024)} GiB free).",
            details={"available_kib": avail_kib, "path": target_path},
            duration_ms=elapsed,
        )

    if kind == "container_runner":
        return DoctorCheck(
            check_id="remote_disk_and_quota",
            status="pass",
            summary="Container runner uses host storage quota.",
            duration_ms=max(0, int((time.monotonic() - started) * 1000)),
        )

    quoted = env_provider.shell_quote_remote_path(workdir)
    cmd = (
        f"if [ ! -d {quoted} ]; then echo __WORKDIR_MISSING__; exit 42; fi; "
        f"df -Pk -- {quoted} && echo __INODES__ && df -Pi -- {quoted} && "
        f"echo __GIT__ && (git -C {quoted} rev-parse --is-inside-work-tree 2>/dev/null || echo false)"
    )
    argv = _build_ssh_probe_argv(
        str(host.get("ssh_host") or ""),
        cmd,
        transport=_transport_for_host(host),
    )
    rc, out, err, timed_out = await runner(argv, 10.0)
    elapsed = max(0, int((time.monotonic() - started) * 1000))
    if "__WORKDIR_MISSING__" in out or rc == 42:
        return DoctorCheck(
            check_id="remote_disk_and_quota",
            status="fail",
            summary=f"Remote workdir {workdir!r} does not exist on {host.get('ssh_host')}.",
            fix_hint=f"Create it with `ssh {host.get('ssh_host')} \"mkdir -p {workdir}\"` or enable auto_create_workdir.",
            details={"error_code": "remote_workdir_missing", "remote_workdir": workdir},
            duration_ms=elapsed,
        )
    if timed_out or rc != 0:
        return DoctorCheck(
            check_id="remote_disk_and_quota",
            status="fail",
            summary=f"Remote disk probe failed for {workdir!r} (rc={rc}): {err.strip()[:200]}",
            fix_hint=f"Ensure remote_workdir {workdir!r} exists and is accessible.",
            duration_ms=elapsed,
        )

    df_and_rest = out.split("__INODES__", 1)
    avail_kib = _parse_df_kib(df_and_rest[0])
    inode_section = df_and_rest[1] if len(df_and_rest) > 1 else ""
    inode_part, _, git_part = inode_section.partition("__GIT__")
    inode_pct = _parse_df_inode_pct(inode_part) if inode_part else None
    is_git_repo = git_part.strip().lower() == "true" if git_part.strip() else None
    details: dict[str, Any] = {
        "available_kib": avail_kib,
        "inode_used_pct": inode_pct,
        "remote_workdir": workdir,
    }
    if is_git_repo is not None:
        details["is_git_repo"] = is_git_repo

    if inode_pct is not None and inode_pct > INODE_FAIL_PCT:
        return DoctorCheck(
            check_id="remote_disk_and_quota",
            status="fail",
            summary=f"Remote inode usage critically high ({inode_pct}% > {INODE_FAIL_PCT}%).",
            fix_hint="Clean up stale worktrees or temporary files on the remote host.",
            details=details,
            duration_ms=elapsed,
        )
    if avail_kib is not None and avail_kib < DISK_FAIL_KIB:
        return DoctorCheck(
            check_id="remote_disk_and_quota",
            status="fail",
            summary=f"Remote disk critically low ({avail_kib // 1024} MiB free < 1 GiB).",
            fix_hint="Free disk space on the remote host before scheduling runs.",
            details=details,
            duration_ms=elapsed,
        )
    if avail_kib is not None and avail_kib < DISK_WARN_KIB:
        return DoctorCheck(
            check_id="remote_disk_and_quota",
            status="warn",
            summary=f"Remote disk low ({avail_kib // 1024} MiB free < 5 GiB).",
            fix_hint="Consider pruning old build caches on the remote host.",
            details=details,
            duration_ms=elapsed,
        )
    return DoctorCheck(
        check_id="remote_disk_and_quota",
        status="pass",
        summary=(
            f"Remote disk healthy ({(avail_kib or 0) // (1024 * 1024)} GiB free"
            + (f", inodes {inode_pct}% used" if inode_pct is not None else "")
            + ")."
        ),
        details=details,
        duration_ms=elapsed,
    )


async def _check_hooks_preflight(
    *,
    project_id: str | None = None,
    project_env: Mapping[str, Any] | None = None,
    project_work_dir: str | None = None,
    pool=None,
) -> DoctorCheck:
    started = time.monotonic()
    cfg = dict(project_env) if project_env is not None else None
    if cfg is None and project_id:
        cfg = await db_workspace_env.get_project_env_or_default(project_id, pool=pool)
    if cfg is None:
        return DoctorCheck(
            check_id="hooks_and_sandbox_preflight",
            status="pass",
            summary="No project hooks configured (default-off hooks_enabled=false).",
            duration_ms=max(0, int((time.monotonic() - started) * 1000)),
        )

    try:
        env_provider.validate_project_env_config(cfg)
    except env_provider.EnvProviderError as exc:
        return DoctorCheck(
            check_id="hooks_and_sandbox_preflight",
            status="fail",
            summary=f"Invalid workspace hook configuration: {exc}",
            fix_hint="Fix copy_files paths or hook_timeout_seconds (5..1800) in project workspace settings.",
            duration_ms=max(0, int((time.monotonic() - started) * 1000)),
        )

    warnings: list[str] = []
    copy_files = cfg.get("copy_files") or []
    if bool(cfg.get("hooks_enabled")) and copy_files and project_work_dir:
        try:
            _, report, file_warnings = await asyncio.to_thread(
                workspace_hooks.build_safe_copy_tar_bytes,
                project_work_dir,
                copy_files,
                strict_no_secrets=True,
            )
            warnings.extend(file_warnings)
            details: dict[str, Any] = {
                "hooks_enabled": True,
                "copied_count": len(report.copied),
                "skipped_count": len(report.skipped),
                "total_bytes": report.total_bytes,
                "warnings": warnings,
            }
        except workspace_hooks.WorkspaceHookError as exc:
            return DoctorCheck(
                check_id="hooks_and_sandbox_preflight",
                status="fail",
                summary=f"copy_files preflight failed: {exc}",
                fix_hint="Remove symlinks, traversal segments, oversized files, or plaintext secrets from copy_files.",
                duration_ms=max(0, int((time.monotonic() - started) * 1000)),
            )
    else:
        details = {"hooks_enabled": bool(cfg.get("hooks_enabled")), "copy_files_count": len(copy_files)}

    elapsed = max(0, int((time.monotonic() - started) * 1000))
    if warnings:
        return DoctorCheck(
            check_id="hooks_and_sandbox_preflight",
            status="warn",
            summary=f"Hooks preflight passed with warnings: {'; '.join(warnings[:3])}.",
            details=details,
            duration_ms=elapsed,
        )
    return DoctorCheck(
        check_id="hooks_and_sandbox_preflight",
        status="pass",
        summary="Workspace hooks and copy_files preflight passed.",
        details=details,
        duration_ms=elapsed,
    )


async def _check_orphans(
    host: Mapping[str, Any],
    *,
    pool=None,
) -> DoctorCheck:
    started = time.monotonic()
    host_id = host.get("host_id")
    host_name = str(host.get("name") or "local")
    try:
        orphans = await db_execution_hosts.list_orphan_candidates(
            host_id=host_id,
            stale_minutes=60,
            limit=100,
            pool=pool,
        )
    except Exception as exc:
        return DoctorCheck(
            check_id="orphan_instance_audit",
            status="warn",
            summary=f"Could not query orphan instances: {exc}",
            duration_ms=max(0, int((time.monotonic() - started) * 1000)),
        )

    elapsed = max(0, int((time.monotonic() - started) * 1000))
    if orphans:
        return DoctorCheck(
            check_id="orphan_instance_audit",
            status="warn",
            summary=f"Found {len(orphans)} unreaped orphan instance(s) on {host_name}.",
            fix_hint=f"Run `looper env reap --host {host_name}` to clean up leaked instances.",
            details={
                "orphan_count": len(orphans),
                "instance_ids": [row["instance_id"] for row in orphans[:20]],
            },
            duration_ms=elapsed,
        )
    return DoctorCheck(
        check_id="orphan_instance_audit",
        status="pass",
        summary=f"Zero orphan instances detected on {host_name}.",
        details={"orphan_count": 0},
        duration_ms=elapsed,
    )


async def run_env_doctor(
    *,
    host_ref: str | None = None,
    host_config: Mapping[str, Any] | None = None,
    project_id: str | None = None,
    project_env: Mapping[str, Any] | None = None,
    project_work_dir: str | None = None,
    persist: bool = True,
    pool=None,
    probe_runner: ProbeRunner | None = None,
) -> dict[str, Any]:
    """Execute all 6 deterministic diagnostics within the 30s hard timeout."""
    started = time.monotonic()
    runner = probe_runner or _default_probe_runner

    if host_config is not None:
        host = dict(host_config)
    elif host_ref and str(host_ref).strip().lower() != "local":
        found = await db_execution_hosts.get_host(str(host_ref).strip(), pool=pool)
        if found is None:
            raise remote_exec.RemoteHostNotFoundError(str(host_ref))
        host = found
    else:
        host = {
            "host_id": None,
            "name": "local",
            "host_kind": "local",
            "ssh_host": "",
            "remote_workdir": project_work_dir or "",
        }

    checks: list[DoctorCheck] = []
    async with asyncio.timeout(DOCTOR_HARD_TIMEOUT_SECONDS):
        c1 = await _check_connectivity(host, runner)
        checks.append(c1)
        conn_ok = c1.status == "pass"

        c2, c3, c4, c5, c6 = await asyncio.gather(
            _check_toolchain(host, runner, connectivity_ok=conn_ok),
            _check_broker_tunnel(host, runner, connectivity_ok=conn_ok, pool=pool),
            _check_disk_and_quota(host, runner, connectivity_ok=conn_ok),
            _check_hooks_preflight(
                project_id=project_id,
                project_env=project_env,
                project_work_dir=project_work_dir,
                pool=pool,
            ),
            _check_orphans(host, pool=pool),
        )
        checks.extend([c2, c3, c4, c5, c6])

    statuses = {c.status for c in checks}
    if "fail" in statuses:
        overall = "fail"
    elif "warn" in statuses:
        overall = "warn"
    else:
        overall = "pass"

    report = {
        "host_id": host.get("host_id"),
        "host_name": str(host.get("name") or "local"),
        "host_kind": str(host.get("host_kind") or "local"),
        "status": overall,
        "duration_ms": max(0, int((time.monotonic() - started) * 1000)),
        "checks": [c.to_dict() for c in checks],
    }

    if persist and host.get("host_id"):
        try:
            await db_execution_hosts.update_host_doctor_result(
                str(host["host_id"]),
                status=overall,
                report_json=report,
                pool=pool,
            )
        except Exception:
            pass

    return report
