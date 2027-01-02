"""Transparent cross-machine execution (`--on <host>`) and Credential Broker reverse tunnels.

Implements the Orca-like ``--on <host>`` target resolution and remote execution
channel on top of Track B's Host Credential Broker:
- Deterministic resolution priority: explicit ``--on <host>`` > task-level
  ``execution_host_id`` > project default > ``local``.
- Default-off guard: ``remote_execution.enabled`` defaults to ``false``.
- Fail-Closed security gate: remote execution strictly requires Track B's
  ``credential_broker.enabled = true`` (raises ``RemoteBrokerRequiredError``
  with code ``remote_requires_credential_broker``); real provider API keys and
  OAuth tokens are NEVER copied to remote hosts.
- Controlled SSH reverse tunnel (``-R 127.0.0.1:<remote_port>:127.0.0.1:<broker_port>``)
  with direct argv exec (no local shell interpolation) and ``ExitOnForwardFailure=yes``.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import re
import shlex
import time
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

from ..db import credential_broker as db_broker
from ..db import execution_hosts as db_execution_hosts
from . import credential_broker, env_provider, workspace_hooks

SSH_ALLOCATED_PORT_RE = re.compile(r"Allocated port (\d+) for remote forward", re.IGNORECASE)
SSH_PORT_CONFLICT_RE = re.compile(
    r"(remote port forwarding failed|cannot listen to port|address already in use)",
    re.IGNORECASE,
)
_GIT_REF_RE = re.compile(r"^[a-zA-Z0-9._/@^~-]{1,128}$")
_SAFE_INSTANCE_ID_RE = re.compile(r"[^a-zA-Z0-9._-]")
DEFAULT_TUNNEL_STARTUP_TIMEOUT_SECONDS = 15.0
DEFAULT_TUNNEL_PORT_RETRIES = 3
BROKER_ENABLE_HINT = "loopercli credential-broker update-config --enabled true"


class RemoteExecutionError(ValueError):
    """Base error for remote execution target resolution or dispatch failures."""

    def __init__(self, message: str, *, code: str = "remote_execution_error") -> None:
        super().__init__(message)
        self.code = code


class RemoteExecutionDisabledError(RemoteExecutionError):
    """Raised when remote execution is requested while ``remote_execution.enabled`` is false."""

    def __init__(self, host_name: str) -> None:
        super().__init__(
            f"remote execution target {host_name!r} is disabled (remote_execution.enabled is false)",
            code="remote_execution_disabled",
        )


class RemoteBrokerRequiredError(RemoteExecutionError):
    """Raised Fail-Closed when a remote host requires Credential Broker but it is disabled."""

    def __init__(self, host_name: str) -> None:
        super().__init__(
            f"remote execution on {host_name!r} requires Host Credential Broker to be enabled "
            f"(fix: {BROKER_ENABLE_HINT})",
            code="remote_requires_credential_broker",
        )


class RemoteHostNotFoundError(LookupError):
    """Raised when a named execution host does not exist in ``execution_hosts``."""

    def __init__(self, host_ref: str) -> None:
        super().__init__(f"execution host not found: {host_ref!r}")
        self.code = "execution_host_not_found"


class RemoteHostCapacityError(RemoteExecutionError):
    """Raised when an execution host has reached its ``max_concurrent_runs`` limit."""

    def __init__(
        self,
        host_name: str,
        *,
        host_id: str,
        active_runs: int,
        max_concurrent_runs: int,
    ) -> None:
        super().__init__(
            f"execution host {host_name!r} is at capacity "
            f"({active_runs}/{max_concurrent_runs} concurrent runs active)",
            code="host_capacity_exceeded",
        )
        self.host_name = host_name
        self.host_id = host_id
        self.active_runs = active_runs
        self.max_concurrent_runs = max_concurrent_runs


@dataclass(frozen=True)
class HostRunSlot:
    """An acquired concurrency slot on a registered execution host."""

    host_id: str
    host_name: str
    run_id: str
    active_runs: int
    max_concurrent_runs: int
    reused: bool = False
    expires_at: str | None = None


@dataclass(frozen=True)
class ResolvedExecutionTarget:
    """Resolved execution target after applying priority and security gates."""

    name: str
    host_kind: str
    host_id: str | None = None
    ssh_host: str = ""
    remote_workdir: str = ""
    container_image: str = ""
    recipe_config_json: dict[str, Any] = field(default_factory=dict)
    broker_tunnel_required: bool = True
    max_concurrent_runs: int = 4
    is_remote: bool = False
    resolution_source: str = "default_local"


def local_execution_target(*, source: str = "default_local") -> ResolvedExecutionTarget:
    return ResolvedExecutionTarget(
        name="local",
        host_kind="local",
        host_id=None,
        broker_tunnel_required=False,
        is_remote=False,
        resolution_source=source,
    )


async def acquire_execution_slot(
    target: ResolvedExecutionTarget,
    run_id: str,
    *,
    ttl_seconds: int = db_execution_hosts.DEFAULT_INSTANCE_LEASE_TTL_SECONDS,
    pool=None,
) -> HostRunSlot | None:
    """Atomically claim a concurrency slot on ``target`` enforcing ``max_concurrent_runs``.

    Returns ``None`` for the unregistered default ``local`` target (which has no host row).
    Raises ``RemoteHostCapacityError`` when all slots on the host are currently occupied.
    """
    if not target.host_id:
        return None
    res = await db_execution_hosts.acquire_host_run_slot(
        target.host_id,
        run_id,
        ttl_seconds=ttl_seconds,
        pool=pool,
    )
    if not res["admitted"]:
        raise RemoteHostCapacityError(
            str(res["host_name"]),
            host_id=str(res["host_id"]),
            active_runs=int(res["active_runs"]),
            max_concurrent_runs=int(res["max_concurrent_runs"]),
        )
    return HostRunSlot(
        host_id=str(res["host_id"]),
        host_name=str(res["host_name"]),
        run_id=str(res["run_id"]),
        active_runs=int(res["active_runs"]),
        max_concurrent_runs=int(res["max_concurrent_runs"]),
        reused=bool(res.get("reused")),
        expires_at=res.get("expires_at"),
    )


async def release_execution_slot(host_id: str | None, run_id: str, *, pool=None) -> bool:
    """Release a previously claimed execution host concurrency slot."""
    if not host_id:
        return False
    return await db_execution_hosts.release_host_run_slot(host_id, run_id, pool=pool)


@asynccontextmanager
async def execution_host_slot(
    target: ResolvedExecutionTarget,
    run_id: str,
    *,
    ttl_seconds: int = db_execution_hosts.DEFAULT_INSTANCE_LEASE_TTL_SECONDS,
    pool=None,
) -> AsyncIterator[HostRunSlot | None]:
    """Acquire an execution host concurrency slot on enter and release it reliably on exit."""
    slot = await acquire_execution_slot(target, run_id, ttl_seconds=ttl_seconds, pool=pool)
    try:
        yield slot
    finally:
        if slot is not None:
            await release_execution_slot(slot.host_id, slot.run_id, pool=pool)


async def resolve_execution_host(
    *,
    on_host: str | None = None,
    task_host_id: str | None = None,
    project_default_host_id: str | None = None,
    require_enabled: bool = True,
    require_broker: bool = True,
    admit_run_id: str | None = None,
    slot_ttl_seconds: int = db_execution_hosts.DEFAULT_INSTANCE_LEASE_TTL_SECONDS,
    pool=None,
) -> ResolvedExecutionTarget:
    """Resolve the effective execution target with deterministic priority and Fail-Closed gates.

    Priority:
      1. Explicit ``on_host`` (``--on <host>``)
      2. Task-level ``task_host_id``
      3. Project-level ``project_default_host_id``
      4. Global default ``local``
    """
    chosen_ref: str | None = None
    source = "default_local"
    if on_host is not None and str(on_host).strip():
        chosen_ref = str(on_host).strip()
        source = "explicit_on_host"
    elif task_host_id is not None and str(task_host_id).strip():
        chosen_ref = str(task_host_id).strip()
        source = "task_host"
    elif project_default_host_id is not None and str(project_default_host_id).strip():
        chosen_ref = str(project_default_host_id).strip()
        source = "project_default"

    if chosen_ref is None or chosen_ref.lower() == "local":
        return local_execution_target(source=source)

    host = await db_execution_hosts.get_host(chosen_ref, pool=pool)
    if host is None:
        raise RemoteHostNotFoundError(chosen_ref)

    if not bool(host.get("enabled", True)):
        raise RemoteExecutionError(
            f"execution host {host['name']!r} is disabled",
            code="execution_host_disabled",
        )

    host_kind = str(host["host_kind"])
    if host_kind == "local":
        target = ResolvedExecutionTarget(
            name=host["name"],
            host_kind="local",
            host_id=host["host_id"],
            remote_workdir=str(host.get("remote_workdir") or ""),
            broker_tunnel_required=False,
            max_concurrent_runs=int(host.get("max_concurrent_runs") or 4),
            is_remote=False,
            resolution_source=source,
        )
        if admit_run_id:
            await acquire_execution_slot(
                target, admit_run_id, ttl_seconds=slot_ttl_seconds, pool=pool
            )
        return target

    # Non-local target: enforce default-off remote_execution flag & Track B Credential Broker gate.
    if require_enabled:
        remote_enabled = await db_execution_hosts.is_remote_execution_enabled(pool=pool)
        if not remote_enabled:
            raise RemoteExecutionDisabledError(host["name"])

    broker_required = bool(host.get("broker_tunnel_required", True))
    if require_broker and broker_required:
        broker_cfg = await db_broker.get_config(pool=pool)
        if not bool(broker_cfg.get("enabled")):
            raise RemoteBrokerRequiredError(host["name"])

    if host_kind == "ssh_devbox":
        env_provider.validate_ssh_host(str(host.get("ssh_host") or ""))
    elif host_kind == "container_runner":
        env_provider.validate_container_image(str(host.get("container_image") or ""))

    if host.get("remote_workdir"):
        env_provider.validate_remote_workdir(str(host["remote_workdir"]))

    target = ResolvedExecutionTarget(
        name=host["name"],
        host_kind=host_kind,
        host_id=host["host_id"],
        ssh_host=str(host.get("ssh_host") or ""),
        remote_workdir=str(host.get("remote_workdir") or ""),
        container_image=str(host.get("container_image") or ""),
        recipe_config_json=dict(host.get("recipe_config_json") or {}),
        broker_tunnel_required=broker_required,
        max_concurrent_runs=int(host.get("max_concurrent_runs") or 4),
        is_remote=True,
        resolution_source=source,
    )
    if admit_run_id:
        await acquire_execution_slot(
            target, admit_run_id, ttl_seconds=slot_ttl_seconds, pool=pool
        )
    return target


def parse_loopback_port(loopback_url: str) -> int:
    """Extract and validate a loopback broker port from ``http://127.0.0.1:<port>``."""
    parsed = urlparse(str(loopback_url or "").strip())
    if parsed.scheme not in ("http", "https") or parsed.hostname not in ("127.0.0.1", "localhost"):
        raise RemoteExecutionError(
            f"credential broker loopback_url must bind to 127.0.0.1/localhost (got {loopback_url!r})",
            code="invalid_broker_loopback_url",
        )
    if parsed.port is None or not (1 <= parsed.port <= 65535):
        raise RemoteExecutionError(
            f"credential broker loopback_url missing valid port: {loopback_url!r}",
            code="invalid_broker_loopback_url",
        )
    return int(parsed.port)


def build_reverse_tunnel_ssh_argv(
    ssh_host: str,
    *,
    local_broker_port: int,
    remote_bind_port: int = 0,
    remote_command: str | None = None,
    connect_timeout_seconds: int = env_provider.SSH_CONNECT_TIMEOUT_SECONDS,
    transport: env_provider.SshTransportOptions | None = None,
) -> list[str]:
    """Build a direct-exec SSH argv list for a Credential Broker reverse tunnel.

    Uses ``-R 127.0.0.1:<remote_bind_port>:127.0.0.1:<local_broker_port>`` so the
    remote host can only reach the host Credential Broker via loopback and never
    receives plaintext provider API keys.
    """
    env_provider.validate_ssh_host(ssh_host)
    if not (1 <= int(local_broker_port) <= 65535):
        raise RemoteExecutionError("local_broker_port must be in 1..65535")
    if not (0 <= int(remote_bind_port) <= 65535):
        raise RemoteExecutionError("remote_bind_port must be in 0..65535")

    opts = transport or env_provider.SshTransportOptions(
        connect_timeout_seconds=max(1, int(connect_timeout_seconds)),
    )
    extra_args: list[str] = [
        "-o",
        "ExitOnForwardFailure=yes",
        "-R",
        f"127.0.0.1:{int(remote_bind_port)}:127.0.0.1:{int(local_broker_port)}",
    ]
    if int(remote_bind_port) == 0:
        # OpenSSH prints "Allocated port <N> for remote forward" at LogLevel INFO.
        # Command-line -o takes precedence over LogLevel ERROR/QUIET in ~/.ssh/config.
        extra_args.extend(["-o", "LogLevel=INFO"])
    if remote_command is None:
        extra_args.append("-N")
    return env_provider.SshDevboxDriver.build_ssh_argv(
        ssh_host,
        remote_command,
        transport=opts,
        extra_ssh_args=extra_args,
    )


def build_remote_broker_env(
    *,
    runtime_type: str,
    lease_id: str,
    token: str,
    remote_broker_port: int,
    provider_id: str,
    protocol: str = "anthropic-messages",
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build a sanitized environment dict for remote execution using only a short-lived ``lcb_`` token."""
    if not credential_broker.is_broker_token(token):
        raise RemoteExecutionError(
            "remote execution refuses non-broker token; only short-lived lcb_ session tokens are permitted",
            code="plaintext_secret_refused",
        )
    if not (1 <= int(remote_broker_port) <= 65535):
        raise RemoteExecutionError("remote_broker_port must be in 1..65535")
    route = credential_broker.BrokerRoute(
        lease_id=lease_id,
        token=token,
        base_url=f"http://127.0.0.1:{int(remote_broker_port)}",
        runtime_type=runtime_type,
        provider_id=provider_id,
        protocol=protocol,
    )
    sanitized = credential_broker.apply_broker_env(
        dict(base_env or {}),
        runtime_type=runtime_type,
        route=route,
        protocol=protocol,
    )
    assert_no_plaintext_provider_secrets(sanitized)
    return sanitized


def assert_no_plaintext_provider_secrets(env: Mapping[str, str]) -> None:
    """Assert that ``env`` contains zero plaintext real provider keys or OAuth tokens."""
    for key in credential_broker.SENSITIVE_PROVIDER_ENV_VARS:
        val = env.get(key)
        if val is None or val == "":
            continue
        if not credential_broker.is_broker_token(str(val)):
            raise RemoteExecutionError(
                f"refused: plaintext provider secret detected in remote env key {key!r}",
                code="plaintext_secret_refused",
            )


class SshReverseTunnel:
    """Managed SSH reverse tunnel exposing the host Credential Broker on remote loopback."""

    def __init__(
        self,
        ssh_host: str,
        *,
        local_broker_port: int,
        remote_bind_port: int = 0,
        startup_timeout_seconds: float = DEFAULT_TUNNEL_STARTUP_TIMEOUT_SECONDS,
        transport: env_provider.SshTransportOptions | None = None,
        max_port_retries: int = DEFAULT_TUNNEL_PORT_RETRIES,
    ) -> None:
        self.ssh_host = env_provider.validate_ssh_host(ssh_host)
        self.local_broker_port = int(local_broker_port)
        self.remote_bind_port = int(remote_bind_port)
        self.startup_timeout_seconds = max(1.0, float(startup_timeout_seconds))
        self.transport = transport
        self.max_port_retries = max(1, min(10, int(max_port_retries)))
        self.allocated_remote_port: int | None = None
        self.attempts_made: int = 0
        self._proc: asyncio.subprocess.Process | None = None

    @property
    def is_alive(self) -> bool:
        """Return True while the backing SSH tunnel subprocess is still running."""
        return self._proc is not None and self._proc.returncode is None

    async def _start_once(self, bind_port: int) -> tuple[int | None, str, bool]:
        """Attempt one SSH reverse tunnel startup.

        Returns ``(allocated_port, error_detail, is_port_conflict)``.
        """
        argv = build_reverse_tunnel_ssh_argv(
            self.ssh_host,
            local_broker_port=self.local_broker_port,
            remote_bind_port=bind_port,
            transport=self.transport,
        )
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        self._proc = proc
        assert proc.stderr is not None

        if bind_port > 0:
            # Wait briefly to catch immediate ExitOnForwardFailure=yes exits on busy ports.
            try:
                async with asyncio.timeout(min(0.4, self.startup_timeout_seconds)):
                    await proc.wait()
            except TimeoutError:
                self.allocated_remote_port = bind_port
                return bind_port, "", False
            except BaseException:
                await self.close()
                raise
            try:
                err_bytes = await proc.stderr.read()
            except BaseException:
                await self.close()
                raise
            detail = err_bytes.decode("utf-8", errors="replace").strip()
            await self.close()
            return None, detail[:300], bool(SSH_PORT_CONFLICT_RE.search(detail))

        # Read stderr until OpenSSH reports "Allocated port <N> for remote forward" or exits.
        deadline = time.monotonic() + self.startup_timeout_seconds
        stderr_lines: list[str] = []
        try:
            async with asyncio.timeout(self.startup_timeout_seconds):
                while True:
                    line_bytes = await proc.stderr.readline()
                    if not line_bytes:
                        break
                    line = line_bytes.decode("utf-8", errors="replace").strip()
                    stderr_lines.append(line)
                    match = SSH_ALLOCATED_PORT_RE.search(line)
                    if match:
                        self.allocated_remote_port = int(match.group(1))
                        return self.allocated_remote_port, "", False
                    if time.monotonic() > deadline:
                        break
        except TimeoutError:
            await self.close()
            raise RemoteExecutionError(
                f"SSH reverse tunnel to {self.ssh_host} timed out waiting for remote port allocation",
                code="tunnel_timeout",
            ) from None
        except BaseException:
            await self.close()
            raise

        await self.close()
        detail = "; ".join(stderr_lines[-3:])[:300]
        return None, detail, bool(SSH_PORT_CONFLICT_RE.search(detail))

    async def start(self) -> int:
        """Start the SSH reverse tunnel (retrying on remote port conflict) and return remote port."""
        bind_port = self.remote_bind_port
        last_detail = ""
        last_conflict = False
        for attempt in range(1, self.max_port_retries + 1):
            self.attempts_made = attempt
            port, detail, is_conflict = await self._start_once(bind_port)
            if port is not None:
                return port
            last_detail = detail
            last_conflict = is_conflict
            if not is_conflict or attempt >= self.max_port_retries:
                break
            # Fall back to ephemeral port allocation on fixed-port conflict.
            bind_port = 0
            await asyncio.sleep(min(0.5, 0.1 * attempt))

        code = "tunnel_port_conflict" if last_conflict else "tunnel_failed"
        raise RemoteExecutionError(
            f"SSH reverse tunnel to {self.ssh_host} failed to allocate remote port"
            + (f": {last_detail}" if last_detail else ""),
            code=code,
        )

    async def ensure_alive(self) -> int:
        """Return the active remote port, restarting the tunnel if it disconnected."""
        if self.is_alive and self.allocated_remote_port is not None:
            return self.allocated_remote_port
        await self.close()
        return await self.start()

    async def verify_remote_health(self, *, timeout_seconds: float = 8.0) -> dict[str, Any]:
        """Verify tunnel liveness, remote ``GET /healthz`` round-trip, and 0 plaintext env secrets."""
        started = time.monotonic()
        if not self.is_alive or self.allocated_remote_port is None:
            return {
                "ok": False,
                "healthz_ok": False,
                "leaked_env_vars": [],
                "rtt_ms": 0,
                "error": "SSH reverse tunnel is not alive",
            }
        port = int(self.allocated_remote_port)
        sensitive_pattern = "|".join(sorted(credential_broker.SENSITIVE_PROVIDER_ENV_VARS))
        probe_script = (
            f"env | grep -E '^({sensitive_pattern})=' || true; "
            "echo __BROKER_HEALTHZ__; "
            f"if command -v python3 >/dev/null 2>&1; then "
            f"python3 -c 'import urllib.request; print(urllib.request.urlopen(\"http://127.0.0.1:{port}/healthz\", timeout=4).read().decode())'; "
            f"elif command -v curl >/dev/null 2>&1; then "
            f"curl -fsS --max-time 4 http://127.0.0.1:{port}/healthz; "
            "else echo '__NO_HTTP_CLIENT__'; fi"
        )
        argv = env_provider.SshDevboxDriver.build_ssh_argv(
            self.ssh_host,
            probe_script,
            transport=self.transport,
        )
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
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

        rtt_ms = max(0, int((time.monotonic() - started) * 1000))
        stdout = out_bytes.decode("utf-8", errors="replace")
        stderr = err_bytes.decode("utf-8", errors="replace").strip()
        if timed_out or proc.returncode != 0:
            return {
                "ok": False,
                "healthz_ok": False,
                "leaked_env_vars": [],
                "rtt_ms": rtt_ms,
                "error": f"remote health probe failed (rc={proc.returncode}, timed_out={timed_out}): {stderr[:200]}",
            }

        env_part, _, health_part = stdout.partition("__BROKER_HEALTHZ__")
        leaked_vars = [
            ln.split("=", 1)[0].strip()
            for ln in env_part.splitlines()
            if "=" in ln and not credential_broker.is_broker_token(ln.split("=", 1)[1].strip())
        ]
        health_text = health_part.strip()
        healthz_ok = False
        health_payload: dict[str, Any] = {}
        if health_text and health_text != "__NO_HTTP_CLIENT__":
            try:
                parsed = json.loads(health_text.splitlines()[-1].strip())
                if isinstance(parsed, dict) and parsed.get("ok") is True:
                    healthz_ok = True
                    health_payload = parsed
            except json.JSONDecodeError:
                healthz_ok = False

        ok = healthz_ok and not leaked_vars
        error = ""
        if leaked_vars:
            error = f"remote shell exposes plaintext provider keys: {', '.join(leaked_vars)}"
        elif not healthz_ok:
            error = f"remote /healthz probe over tunnel did not return ok=true (got: {health_text[:160]})"
        return {
            "ok": ok,
            "healthz_ok": healthz_ok,
            "healthz_payload": health_payload,
            "leaked_env_vars": leaked_vars,
            "allocated_remote_port": port,
            "rtt_ms": rtt_ms,
            "error": error,
        }

    async def close(self) -> None:
        proc = self._proc
        self._proc = None
        self.allocated_remote_port = None
        if proc is None:
            return
        if proc.returncode is None:
            await workspace_hooks._terminate_subprocess_group(proc)

    async def __aenter__(self) -> SshReverseTunnel:
        try:
            await self.start()
        except BaseException:
            await self.close()
            raise
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()


def validate_git_remote_url(url: str) -> str:
    """Validate an optional git remote URL for self-healing remote repository initialization."""
    if not isinstance(url, str):
        raise RemoteExecutionError("git_remote_url must be a string", code="invalid_git_remote_url")
    cleaned = url.strip()
    if not cleaned:
        return ""
    if cleaned.startswith("-"):
        raise RemoteExecutionError("git_remote_url cannot start with '-'", code="invalid_git_remote_url")
    if any(ch in cleaned for ch in ("\x00", "\n", "\r", " ", "\t")):
        raise RemoteExecutionError("git_remote_url contains disallowed whitespace/control chars", code="invalid_git_remote_url")
    return cleaned


def validate_git_ref(ref: str) -> str:
    """Validate a git ref/branch/commit name strictly (blocks option injection)."""
    cleaned = str(ref or "HEAD").strip() or "HEAD"
    if cleaned.startswith("-") or not _GIT_REF_RE.fullmatch(cleaned) or ".." in cleaned:
        raise RemoteExecutionError(f"invalid git ref: {ref!r}", code="invalid_git_ref")
    return cleaned


async def prepare_remote_git_worktree(
    ssh_host: str,
    remote_workdir: str,
    instance_id: str,
    *,
    transport: env_provider.SshTransportOptions | None = None,
    git_remote_url: str = "",
    base_ref: str = "HEAD",
    auto_init_clone: bool = True,
    timeout_seconds: int = 120,
) -> dict[str, Any]:
    """Ensure ``remote_workdir`` is an initialized git repo and create an isolated per-run worktree.

    - Normalizes ``remote_workdir`` (supporting ``~`` / ``~/...``).
    - If the directory is missing or not a git repository:
      - When ``git_remote_url`` is configured and ``auto_init_clone`` is True, self-heals via ``git clone``.
      - Otherwise returns ``ok=False`` with ``code='remote_repo_uninitialized'`` and actionable guidance.
    - Creates an isolated detached worktree under ``<canonical_workdir>/.looper-worktrees/<instance_id>``.
    """
    validated_host = env_provider.validate_ssh_host(ssh_host)
    normalized_dir = env_provider.validate_remote_workdir(remote_workdir)
    if not normalized_dir:
        raise RemoteExecutionError("remote_workdir is required for remote git worktree sync", code="remote_workdir_required")
    validated_url = validate_git_remote_url(git_remote_url)
    validated_ref = validate_git_ref(base_ref)
    safe_leaf = _SAFE_INSTANCE_ID_RE.sub("-", str(instance_id or "run").strip())[:64].strip("-.") or "run"

    quoted_dir = env_provider.shell_quote_remote_path(normalized_dir)
    if validated_url and auto_init_clone:
        init_block = (
            f"if [ ! -d {quoted_dir} ] || ! git -C {quoted_dir} rev-parse --is-inside-work-tree >/dev/null 2>&1; then "
            f"mkdir -p -- $(dirname {quoted_dir}) && "
            f"git clone -- {shlex.quote(validated_url)} {quoted_dir}; "
            "fi"
        )
    else:
        init_block = (
            f"if [ ! -d {quoted_dir} ]; then "
            "echo '__LOOPER_ERR__:remote_workdir_missing' >&2; exit 42; fi; "
            f"if ! git -C {quoted_dir} rev-parse --is-inside-work-tree >/dev/null 2>&1; then "
            "echo '__LOOPER_ERR__:remote_repo_uninitialized' >&2; exit 43; fi"
        )

    remote_script = (
        f"set -e; {init_block}; "
        f"BASE_DIR=$(cd -- {quoted_dir} && pwd -P); "
        f"WT_PARENT=\"$BASE_DIR/{env_provider.MANAGED_WORKTREE_DIRNAME}\"; "
        f"WT_DIR=\"$WT_PARENT/{safe_leaf}\"; "
        "mkdir -p -- \"$WT_PARENT\"; "
        "if [ -e \"$WT_DIR\" ]; then "
        "git -C \"$BASE_DIR\" worktree remove --force \"$WT_DIR\" >/dev/null 2>&1 || true; "
        "rm -rf -- \"$WT_DIR\"; "
        "fi; "
        f"git -C \"$BASE_DIR\" worktree add --detach \"$WT_DIR\" {shlex.quote(validated_ref)} >/dev/null; "
        "SHA=$(git -C \"$WT_DIR\" rev-parse HEAD); "
        "printf '__LOOPER_WT__=%s\\n__LOOPER_BASE__=%s\\n__LOOPER_SHA__=%s\\n' \"$WT_DIR\" \"$BASE_DIR\" \"$SHA\""
    )

    driver = env_provider.SshDevboxDriver()
    res = await driver._run_ssh(
        validated_host,
        remote_script,
        timeout_seconds=max(5, int(timeout_seconds)),
        transport=transport,
    )
    if not res.ok:
        combined = f"{res.stderr}\n{res.error}"
        if "__LOOPER_ERR__:remote_workdir_missing" in combined:
            return {
                "ok": False,
                "code": "remote_workdir_missing",
                "error": (
                    f"Remote workdir {normalized_dir!r} does not exist on {validated_host}. "
                    "Create the directory, initialize git, or configure git_remote_url for automatic clone."
                ),
                "duration_ms": res.duration_ms,
            }
        if "__LOOPER_ERR__:remote_repo_uninitialized" in combined:
            return {
                "ok": False,
                "code": "remote_repo_uninitialized",
                "error": (
                    f"Remote workdir {normalized_dir!r} on {validated_host} is not an initialized git repository. "
                    "Run `git init` / `git clone` on the remote host or configure git_remote_url."
                ),
                "duration_ms": res.duration_ms,
            }
        return {
            "ok": False,
            "code": "remote_worktree_failed",
            "error": res.error or "failed to prepare remote git worktree",
            "stderr": res.stderr,
            "duration_ms": res.duration_ms,
        }

    parsed: dict[str, str] = {}
    for line in res.stdout.splitlines():
        if "=" in line and line.startswith("__LOOPER_"):
            k, v = line.split("=", 1)
            parsed[k.strip()] = v.strip()

    wt_path = parsed.get("__LOOPER_WT__", "")
    base_path = parsed.get("__LOOPER_BASE__", normalized_dir)
    commit_sha = parsed.get("__LOOPER_SHA__", "")
    if not wt_path:
        return {
            "ok": False,
            "code": "remote_worktree_failed",
            "error": "remote git worktree command succeeded without returning worktree path",
            "duration_ms": res.duration_ms,
        }
    return {
        "ok": True,
        "code": "ok",
        "remote_workdir": base_path,
        "remote_worktree_path": wt_path,
        "commit_sha": commit_sha,
        "duration_ms": res.duration_ms,
    }


async def cleanup_remote_git_worktree(
    ssh_host: str,
    remote_workdir: str,
    worktree_path: str,
    *,
    transport: env_provider.SshTransportOptions | None = None,
    timeout_seconds: int = 60,
) -> dict[str, Any]:
    """Cleanly remove a Looper-managed remote git worktree and prune stale worktree metadata."""
    validated_host = env_provider.validate_ssh_host(ssh_host)
    validated_wt = env_provider.validate_managed_worktree_path(worktree_path)
    quoted_wt = env_provider.shell_quote_remote_path(validated_wt)
    normalized_base = env_provider.validate_remote_workdir(remote_workdir) if remote_workdir else ""
    if normalized_base:
        quoted_base = env_provider.shell_quote_remote_path(normalized_base)
        cmd = (
            f"if [ -d {quoted_base} ]; then "
            f"git -C {quoted_base} worktree remove --force {quoted_wt} >/dev/null 2>&1 || true; "
            f"git -C {quoted_base} worktree prune >/dev/null 2>&1 || true; "
            f"fi; rm -rf -- {quoted_wt}"
        )
    else:
        cmd = f"rm -rf -- {quoted_wt}"

    driver = env_provider.SshDevboxDriver()
    res = await driver._run_ssh(
        validated_host,
        cmd,
        timeout_seconds=max(5, int(timeout_seconds)),
        transport=transport,
    )
    from . import remote_worktree as _remote_worktree

    await _remote_worktree.get_port_forward_manager().stop_for_worktree_path(validated_wt)
    return {
        "ok": res.ok,
        "remote_worktree_path": validated_wt,
        "error": res.error,
        "duration_ms": res.duration_ms,
    }
