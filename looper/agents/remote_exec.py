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
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

from ..db import credential_broker as db_broker
from ..db import execution_hosts as db_execution_hosts
from . import credential_broker, env_provider, workspace_hooks

SSH_ALLOCATED_PORT_RE = re.compile(r"Allocated port (\d+) for remote forward", re.IGNORECASE)
DEFAULT_TUNNEL_STARTUP_TIMEOUT_SECONDS = 15.0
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


async def resolve_execution_host(
    *,
    on_host: str | None = None,
    task_host_id: str | None = None,
    project_default_host_id: str | None = None,
    require_enabled: bool = True,
    require_broker: bool = True,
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
        return ResolvedExecutionTarget(
            name=host["name"],
            host_kind="local",
            host_id=host["host_id"],
            remote_workdir=str(host.get("remote_workdir") or ""),
            broker_tunnel_required=False,
            max_concurrent_runs=int(host.get("max_concurrent_runs") or 4),
            is_remote=False,
            resolution_source=source,
        )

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

    return ResolvedExecutionTarget(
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
) -> list[str]:
    """Build a direct-exec SSH argv list for a Credential Broker reverse tunnel.

    Uses ``-R 127.0.0.1:<remote_bind_port>:127.0.0.1:<local_broker_port>`` so the
    remote host can only reach the host Credential Broker via loopback and never
    receives plaintext provider API keys.
    """
    validated_host = env_provider.validate_ssh_host(ssh_host)
    if not (1 <= int(local_broker_port) <= 65535):
        raise RemoteExecutionError("local_broker_port must be in 1..65535")
    if not (0 <= int(remote_bind_port) <= 65535):
        raise RemoteExecutionError("remote_bind_port must be in 0..65535")

    argv = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        f"ConnectTimeout={max(1, int(connect_timeout_seconds))}",
        "-o",
        "ServerAliveInterval=5",
        "-o",
        "ServerAliveCountMax=3",
        "-R",
        f"127.0.0.1:{int(remote_bind_port)}:127.0.0.1:{int(local_broker_port)}",
    ]
    if remote_command is None:
        argv.append("-N")
        argv.append(validated_host)
    else:
        argv.append(validated_host)
        argv.append(remote_command)
    return argv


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
    ) -> None:
        self.ssh_host = env_provider.validate_ssh_host(ssh_host)
        self.local_broker_port = int(local_broker_port)
        self.remote_bind_port = int(remote_bind_port)
        self.startup_timeout_seconds = max(1.0, float(startup_timeout_seconds))
        self.allocated_remote_port: int | None = None
        self._proc: asyncio.subprocess.Process | None = None

    async def start(self) -> int:
        """Start the SSH reverse tunnel and return the bound remote loopback port."""
        argv = build_reverse_tunnel_ssh_argv(
            self.ssh_host,
            local_broker_port=self.local_broker_port,
            remote_bind_port=self.remote_bind_port,
        )
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        self._proc = proc
        if self.remote_bind_port > 0:
            self.allocated_remote_port = self.remote_bind_port
            return self.remote_bind_port

        # Read stderr until OpenSSH reports "Allocated port <N> for remote forward" or exits.
        deadline = time.monotonic() + self.startup_timeout_seconds
        stderr_lines: list[str] = []
        assert proc.stderr is not None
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
                        return self.allocated_remote_port
                    if time.monotonic() > deadline:
                        break
        except TimeoutError:
            await self.close()
            raise RemoteExecutionError(
                f"SSH reverse tunnel to {self.ssh_host} timed out waiting for remote port allocation",
                code="tunnel_timeout",
            ) from None

        await self.close()
        detail = "; ".join(stderr_lines[-3:])[:300]
        raise RemoteExecutionError(
            f"SSH reverse tunnel to {self.ssh_host} failed to allocate remote port"
            + (f": {detail}" if detail else ""),
            code="tunnel_failed",
        )

    async def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        if proc.returncode is None:
            await workspace_hooks._terminate_subprocess_group(proc)

    async def __aenter__(self) -> SshReverseTunnel:
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()
