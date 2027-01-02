"""Pluggable workspace environment providers and write-ahead instance ledger (Phase E5).

Supports three provider drivers behind a common ``EnvironmentProviderDriver``
protocol:
- ``local`` (``LocalDriver``): verifies the local host workspace.
- ``ssh_devbox`` (``SshDevboxDriver``): invokes ``ssh`` with an argv list (no
  local shell interpolation), ``BatchMode=yes``, ``ConnectTimeout=10``, and
  strict host validation rejecting leading ``-`` option injection.
- ``recipe`` (``ShellRecipeDriver``): runs operator-defined declarative
  ``create / resume / suspend / destroy`` commands with
  ``LOOPER_ENV_INSTANCE_ID``, ``LOOPER_PROJECT_ID`` and ``LOOPER_TASK_ID``.

All provisioning follows a write-ahead ledger protocol: a
``workspace_env_instances`` row is persisted in state ``'provisioning'`` BEFORE
any external command runs, and transitions to ``'ready'`` or ``'failed'`` once
complete. ``reap_instance`` transitions through ``'destroying'`` to
``'destroyed'`` so remote cloud DevBoxes cannot silently leak.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shlex
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from ..db import workspace_env as db_workspace_env
from . import workspace_hooks

SSH_HOST_PATTERN = re.compile(r"^[a-zA-Z0-9._@-]{1,128}$")
CONTAINER_IMAGE_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._/:@-]{0,255}$")
VALID_CONTAINER_RUNTIMES = frozenset({"docker", "podman"})
SSH_CONNECT_TIMEOUT_SECONDS = 10
DEFAULT_PROVIDER_TIMEOUT_SECONDS = 120
MAX_REMOTE_WORKDIR_CHARS = 512
MAX_TRANSPORT_WRAPPER_TOKENS = 16
MANAGED_WORKTREE_DIRNAME = ".looper-worktrees"

# Strict allowlist of safe OpenSSH -o option keys (excludes LocalCommand,
# ProxyCommand, RemoteCommand, etc. to prevent command injection via config;
# operators needing ProxyCommand should define an SSH alias in ssh_config_file).
ALLOWED_SSH_OPTION_KEYS: frozenset[str] = frozenset({
    "StrictHostKeyChecking",
    "UserKnownHostsFile",
    "ServerAliveInterval",
    "ServerAliveCountMax",
    "ConnectTimeout",
    "ForwardAgent",
    "IdentitiesOnly",
    "ControlMaster",
    "ControlPath",
    "ControlPersist",
    "Compression",
    "IPQoS",
    "LogLevel",
})
_SSH_OPTION_VALUE_RE = re.compile(r"^[a-zA-Z0-9._/:@~=%+,-]{1,256}$")


@dataclass(frozen=True)
class SshTransportOptions:
    """Validated transport options for SSH aliases, jump hosts, ports, and custom wrappers."""

    ssh_port: int | None = None
    ssh_config_file: str = ""
    identity_file: str = ""
    proxy_jump: str = ""
    ssh_options: tuple[tuple[str, str], ...] = ()
    transport_wrapper: tuple[str, ...] = ()
    connect_timeout_seconds: int = SSH_CONNECT_TIMEOUT_SECONDS
    server_alive_interval: int = 5
    server_alive_count_max: int = 3


def _validate_local_path_arg(raw: Any, *, field_name: str) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise EnvProviderError(f"{field_name} must be a string")
    cleaned = raw.strip()
    if not cleaned:
        return ""
    if cleaned.startswith("-"):
        raise EnvProviderError(f"{field_name} cannot start with '-'")
    if len(cleaned) > MAX_REMOTE_WORKDIR_CHARS:
        raise EnvProviderError(f"{field_name} exceeds {MAX_REMOTE_WORKDIR_CHARS} characters")
    if any(ch in cleaned for ch in ("\x00", "\n", "\r")):
        raise EnvProviderError(f"{field_name} cannot contain control characters")
    return cleaned


def validate_proxy_jump(proxy_jump: str) -> str:
    """Validate an OpenSSH ``-J`` proxy jump chain (comma-separated ``[user@]host[:port]``)."""
    if not isinstance(proxy_jump, str):
        raise EnvProviderError("proxy_jump must be a string")
    cleaned = proxy_jump.strip()
    if not cleaned:
        return ""
    hops = [h.strip() for h in cleaned.split(",")]
    if not hops or any(not h for h in hops):
        raise EnvProviderError("proxy_jump contains an empty hop")
    validated_hops: list[str] = []
    for hop in hops:
        host_part = hop
        port_part = ""
        if ":" in hop:
            host_part, port_part = hop.rsplit(":", 1)
            if not port_part.isdigit() or not (1 <= int(port_part) <= 65535):
                raise EnvProviderError(f"proxy_jump hop has invalid port: {hop!r}")
        validated_host = validate_ssh_host(host_part)
        validated_hops.append(f"{validated_host}:{port_part}" if port_part else validated_host)
    return ",".join(validated_hops)


def validate_transport_wrapper(raw: Any) -> tuple[str, ...]:
    """Validate an optional custom transport wrapper argv prefix (direct exec, no shell)."""
    if raw is None or raw == "":
        return ()
    if isinstance(raw, str):
        tokens = shlex.split(raw)
    elif isinstance(raw, (list, tuple)):
        tokens = list(raw)
    else:
        raise EnvProviderError("transport_wrapper must be a list of command tokens")
    if not tokens:
        return ()
    if len(tokens) > MAX_TRANSPORT_WRAPPER_TOKENS:
        raise EnvProviderError(f"transport_wrapper exceeds {MAX_TRANSPORT_WRAPPER_TOKENS} tokens")
    cleaned: list[str] = []
    for tok in tokens:
        if not isinstance(tok, str) or not tok.strip():
            raise EnvProviderError("transport_wrapper tokens must be non-empty strings")
        if any(ch in tok for ch in ("\x00", "\n", "\r")):
            raise EnvProviderError("transport_wrapper token cannot contain control characters")
        cleaned.append(tok)
    if cleaned[0].startswith("-"):
        raise EnvProviderError("transport_wrapper executable cannot start with '-'")
    return tuple(cleaned)


def parse_ssh_transport_options(config: Mapping[str, Any] | None) -> SshTransportOptions:
    """Parse and strictly validate ``SshTransportOptions`` from a host/recipe config mapping."""
    if not config:
        return SshTransportOptions()
    src: Mapping[str, Any] = config
    if isinstance(config.get("recipe_config_json"), Mapping):
        merged = dict(config["recipe_config_json"])
        for k, v in config.items():
            if k != "recipe_config_json" and v not in (None, "", []):
                merged.setdefault(k, v)
        src = merged

    ssh_port: int | None = None
    raw_port = src.get("ssh_port")
    if raw_port is not None and raw_port != "":
        try:
            port_val = int(raw_port)
        except (TypeError, ValueError):
            raise EnvProviderError(f"ssh_port must be an integer (got {raw_port!r})") from None
        if not (1 <= port_val <= 65535):
            raise EnvProviderError("ssh_port must be between 1 and 65535")
        ssh_port = port_val

    ssh_config_file = _validate_local_path_arg(src.get("ssh_config_file"), field_name="ssh_config_file")
    identity_file = _validate_local_path_arg(src.get("identity_file"), field_name="identity_file")
    proxy_jump = validate_proxy_jump(str(src.get("proxy_jump") or ""))
    transport_wrapper = validate_transport_wrapper(src.get("transport_wrapper"))

    raw_opts = src.get("ssh_options")
    ssh_options: list[tuple[str, str]] = []
    if raw_opts is not None:
        if isinstance(raw_opts, Mapping):
            items = list(raw_opts.items())
        elif isinstance(raw_opts, (list, tuple)):
            items = []
            for entry in raw_opts:
                if not isinstance(entry, str) or "=" not in entry:
                    raise EnvProviderError(f"ssh_options entry must be 'Key=Value': {entry!r}")
                k, v = entry.split("=", 1)
                items.append((k, v))
        else:
            raise EnvProviderError("ssh_options must be a mapping or list of 'Key=Value' strings")
        for k, v in items:
            key = str(k).strip()
            val = str(v).strip()
            if key not in ALLOWED_SSH_OPTION_KEYS:
                raise EnvProviderError(
                    f"ssh_options key {key!r} is not in allowlist; configure custom ProxyCommand via ssh_config_file"
                )
            if not _SSH_OPTION_VALUE_RE.fullmatch(val):
                raise EnvProviderError(f"ssh_options value for {key!r} contains disallowed characters")
            ssh_options.append((key, val))

    connect_timeout = SSH_CONNECT_TIMEOUT_SECONDS
    if src.get("connect_timeout_seconds") is not None:
        try:
            connect_timeout = max(1, min(120, int(src["connect_timeout_seconds"])))
        except (TypeError, ValueError):
            raise EnvProviderError("connect_timeout_seconds must be an integer") from None

    alive_interval = 5
    if src.get("server_alive_interval") is not None:
        try:
            alive_interval = max(1, min(300, int(src["server_alive_interval"])))
        except (TypeError, ValueError):
            raise EnvProviderError("server_alive_interval must be an integer") from None

    alive_count = 3
    if src.get("server_alive_count_max") is not None:
        try:
            alive_count = max(1, min(30, int(src["server_alive_count_max"])))
        except (TypeError, ValueError):
            raise EnvProviderError("server_alive_count_max must be an integer") from None

    return SshTransportOptions(
        ssh_port=ssh_port,
        ssh_config_file=ssh_config_file,
        identity_file=identity_file,
        proxy_jump=proxy_jump,
        ssh_options=tuple(ssh_options),
        transport_wrapper=transport_wrapper,
        connect_timeout_seconds=connect_timeout,
        server_alive_interval=alive_interval,
        server_alive_count_max=alive_count,
    )


class EnvProviderError(ValueError):
    """Raised when environment provider configuration is invalid or refused."""


class EnvInstanceNotFoundError(LookupError):
    """Raised when a workspace environment instance id does not exist."""


def validate_ssh_host(host: str) -> str:
    """Validate an SSH host / ``user@host`` specification strictly.

    Must match ``^[a-zA-Z0-9._@-]{1,128}$``, must not begin with ``-`` (blocks
    OpenSSH option injection), and may contain at most one non-edge ``@``.
    """
    if not isinstance(host, str):
        raise EnvProviderError("ssh_host must be a string")
    cleaned = host.strip()
    if not cleaned:
        raise EnvProviderError("ssh_host is required for ssh_devbox provider")
    if cleaned.startswith("-"):
        raise EnvProviderError("ssh_host cannot start with '-'")
    if not SSH_HOST_PATTERN.fullmatch(cleaned):
        raise EnvProviderError(
            "ssh_host contains invalid characters; allowed: letters, digits, '.', '_', '@', '-' (max 128 chars)"
        )
    if cleaned.count("@") > 1 or cleaned.startswith("@") or cleaned.endswith("@"):
        raise EnvProviderError("ssh_host has an invalid '@' placement")
    if "@" in cleaned:
        user, hostname = cleaned.split("@", 1)
        if not user or not hostname or hostname.startswith("-"):
            raise EnvProviderError("ssh_host has an invalid user@host format")
    return cleaned


def validate_remote_workdir(workdir: str) -> str:
    """Validate and normalize an optional remote working directory string.

    Rejects control characters and ``..`` traversal segments while preserving
    ``~`` / ``~/...`` prefixes for safe remote ``$HOME`` expansion.
    """
    if not isinstance(workdir, str):
        raise EnvProviderError("remote_workdir must be a string")
    cleaned = workdir.strip()
    if len(cleaned) > MAX_REMOTE_WORKDIR_CHARS:
        raise EnvProviderError(f"remote_workdir exceeds {MAX_REMOTE_WORKDIR_CHARS} characters")
    if any(ch in cleaned for ch in ("\x00", "\n", "\r")):
        raise EnvProviderError("remote_workdir cannot contain control characters")
    if not cleaned:
        return ""
    if "\\" in cleaned:
        raise EnvProviderError("remote_workdir must use POSIX '/' path separators")
    # Collapse repeated slashes (keeping leading '/' for absolute paths).
    is_abs = cleaned.startswith("/")
    segments = [seg for seg in cleaned.split("/") if seg and seg != "."]
    if any(seg == ".." for seg in segments):
        raise EnvProviderError("remote_workdir cannot contain '..' traversal segments")
    if is_abs:
        return "/" + "/".join(segments) if segments else "/"
    if not segments:
        return "."
    return "/".join(segments)


def shell_quote_remote_path(path: str) -> str:
    """Safely quote a POSIX remote path, expanding leading ``~`` via ``"$HOME"``."""
    normalized = validate_remote_workdir(path)
    if not normalized:
        return "''"
    if normalized == "~":
        return '"$HOME"'
    if normalized.startswith("~/"):
        suffix = normalized[2:]
        return '"$HOME"/' + shlex.quote(suffix)
    return shlex.quote(normalized)


def validate_managed_worktree_path(path: str) -> str:
    """Validate that ``path`` is a Looper-managed remote worktree path under ``.looper-worktrees/``."""
    normalized = validate_remote_workdir(path)
    if not normalized:
        raise EnvProviderError("managed remote worktree path cannot be empty")
    parts = [p for p in normalized.split("/") if p]
    try:
        idx = parts.index(MANAGED_WORKTREE_DIRNAME)
    except ValueError:
        raise EnvProviderError(
            f"refusing to delete non-managed remote path (missing {MANAGED_WORKTREE_DIRNAME!r}): {path!r}"
        ) from None
    if idx + 1 >= len(parts):
        raise EnvProviderError(f"managed remote worktree path missing instance leaf: {path!r}")
    return normalized


def validate_container_image(image: str) -> str:
    """Validate an OCI container image reference strictly (blocks option/shell injection)."""
    if not isinstance(image, str):
        raise EnvProviderError("container_image must be a string")
    cleaned = image.strip()
    if not cleaned:
        raise EnvProviderError("container_image is required for container_runner")
    if cleaned.startswith("-"):
        raise EnvProviderError("container_image cannot start with '-'")
    if not CONTAINER_IMAGE_PATTERN.fullmatch(cleaned):
        raise EnvProviderError(
            "container_image contains invalid characters; allowed: alphanumeric, '.', '_', '/', ':', '@', '-'"
        )
    return cleaned


def _parse_json_meta(stdout: str) -> dict[str, Any]:
    """Extract optional JSON object metadata from the last non-empty line of stdout."""
    for line in reversed((stdout or "").splitlines()):
        text = line.strip()
        if not text:
            continue
        if text.startswith("{") and text.endswith("}"):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                return {}
            if isinstance(parsed, dict):
                return {str(k): v for k, v in parsed.items()}
        break
    return {}


def _timeout_from_config(config: Mapping[str, Any]) -> int:
    raw = config.get("hook_timeout_seconds", DEFAULT_PROVIDER_TIMEOUT_SECONDS)
    try:
        seconds = int(raw)
    except (TypeError, ValueError):
        seconds = DEFAULT_PROVIDER_TIMEOUT_SECONDS
    return max(5, min(1800, seconds))


@dataclass(frozen=True)
class ProvisionResult:
    ok: bool
    endpoint_meta: dict[str, Any] = field(default_factory=dict)
    stdout: str = ""
    stderr: str = ""
    error: str = ""
    duration_ms: int = 0


@runtime_checkable
class EnvironmentProviderDriver(Protocol):
    kind: str

    async def provision(
        self,
        config: Mapping[str, Any],
        *,
        instance_id: str,
        project_id: str,
        task_id: str | None = None,
        project_work_dir: str = "",
    ) -> ProvisionResult: ...

    async def resume(
        self,
        config: Mapping[str, Any],
        *,
        instance_id: str,
        project_id: str,
        task_id: str | None = None,
        endpoint_meta: Mapping[str, Any] | None = None,
        project_work_dir: str = "",
    ) -> ProvisionResult: ...

    async def suspend(
        self,
        config: Mapping[str, Any],
        *,
        instance_id: str,
        project_id: str,
        task_id: str | None = None,
        endpoint_meta: Mapping[str, Any] | None = None,
        project_work_dir: str = "",
    ) -> ProvisionResult: ...

    async def destroy(
        self,
        config: Mapping[str, Any],
        *,
        instance_id: str,
        project_id: str,
        task_id: str | None = None,
        endpoint_meta: Mapping[str, Any] | None = None,
        project_work_dir: str = "",
    ) -> ProvisionResult: ...


class LocalDriver:
    """Default local-host execution environment driver."""

    kind = "local"

    async def provision(
        self,
        config: Mapping[str, Any],
        *,
        instance_id: str,
        project_id: str,
        task_id: str | None = None,
        project_work_dir: str = "",
    ) -> ProvisionResult:
        started = time.monotonic()
        workdir = str(config.get("remote_workdir") or project_work_dir or "").strip()
        exists = True
        if workdir:
            exists = await asyncio.to_thread(Path(workdir).is_dir)
        duration_ms = max(0, int((time.monotonic() - started) * 1000))
        if workdir and not exists:
            return ProvisionResult(
                ok=False,
                endpoint_meta={"mode": "local", "workdir": workdir},
                error=f"local workspace directory does not exist: {workdir}",
                duration_ms=duration_ms,
            )
        return ProvisionResult(
            ok=True,
            endpoint_meta={"mode": "local", "workdir": workdir},
            stdout=workdir or "local",
            duration_ms=duration_ms,
        )

    async def resume(
        self,
        config: Mapping[str, Any],
        *,
        instance_id: str,
        project_id: str,
        task_id: str | None = None,
        endpoint_meta: Mapping[str, Any] | None = None,
        project_work_dir: str = "",
    ) -> ProvisionResult:
        return ProvisionResult(ok=True, endpoint_meta=dict(endpoint_meta or {"mode": "local"}))

    async def suspend(
        self,
        config: Mapping[str, Any],
        *,
        instance_id: str,
        project_id: str,
        task_id: str | None = None,
        endpoint_meta: Mapping[str, Any] | None = None,
        project_work_dir: str = "",
    ) -> ProvisionResult:
        return ProvisionResult(ok=True, endpoint_meta=dict(endpoint_meta or {"mode": "local"}))

    async def destroy(
        self,
        config: Mapping[str, Any],
        *,
        instance_id: str,
        project_id: str,
        task_id: str | None = None,
        endpoint_meta: Mapping[str, Any] | None = None,
        project_work_dir: str = "",
    ) -> ProvisionResult:
        return ProvisionResult(ok=True, endpoint_meta=dict(endpoint_meta or {"mode": "local"}))


class SshDevboxDriver:
    """SSH / remote DevBox driver using direct argv exec (never local shell interpolation)."""

    kind = "ssh_devbox"

    @staticmethod
    def build_ssh_argv(
        ssh_host: str,
        remote_command: str | None = None,
        *,
        transport: SshTransportOptions | None = None,
        extra_ssh_args: tuple[str, ...] | list[str] = (),
    ) -> list[str]:
        """Construct the bounded OpenSSH argv list after validating ``ssh_host`` and transport options."""
        validated_host = validate_ssh_host(ssh_host)
        opts = transport or SshTransportOptions()
        argv: list[str] = list(opts.transport_wrapper)
        argv.append("ssh")
        if opts.ssh_config_file:
            argv.extend(["-F", opts.ssh_config_file])
        if opts.identity_file:
            argv.extend(["-i", opts.identity_file])
        if opts.ssh_port is not None:
            argv.extend(["-p", str(opts.ssh_port)])
        if opts.proxy_jump:
            argv.extend(["-J", opts.proxy_jump])
        argv.extend([
            "-o",
            "BatchMode=yes",
            "-o",
            f"ConnectTimeout={max(1, int(opts.connect_timeout_seconds))}",
            "-o",
            f"ServerAliveInterval={max(1, int(opts.server_alive_interval))}",
            "-o",
            f"ServerAliveCountMax={max(1, int(opts.server_alive_count_max))}",
        ])
        for key, val in opts.ssh_options:
            argv.extend(["-o", f"{key}={val}"])
        if extra_ssh_args:
            argv.extend(str(a) for a in extra_ssh_args)
        argv.append(validated_host)
        if remote_command is not None:
            argv.append(remote_command)
        return argv

    async def _run_ssh(
        self,
        ssh_host: str,
        remote_command: str,
        *,
        timeout_seconds: int,
        transport: SshTransportOptions | None = None,
    ) -> ProvisionResult:
        argv = self.build_ssh_argv(ssh_host, remote_command, transport=transport)
        started = time.monotonic()
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as exc:
            duration_ms = max(0, int((time.monotonic() - started) * 1000))
            return ProvisionResult(ok=False, error=f"failed to launch ssh: {exc}", duration_ms=duration_ms)

        timed_out = False
        try:
            async with asyncio.timeout(max(1.0, float(timeout_seconds))):
                out_bytes, err_bytes = await proc.communicate()
        except TimeoutError:
            timed_out = True
            out_bytes, err_bytes = await workspace_hooks._terminate_subprocess_group(proc)
        except BaseException:
            with contextlib.suppress(Exception):
                await workspace_hooks._terminate_subprocess_group(proc)
            raise

        duration_ms = max(0, int((time.monotonic() - started) * 1000))
        stdout = workspace_hooks._truncate(out_bytes.decode("utf-8", errors="replace"))
        stderr = workspace_hooks._truncate(err_bytes.decode("utf-8", errors="replace"))
        if timed_out:
            return ProvisionResult(
                ok=False,
                stdout=stdout,
                stderr=stderr,
                error=f"ssh command timed out after {timeout_seconds}s",
                duration_ms=duration_ms,
            )
        if proc.returncode != 0:
            detail = (stderr or stdout).strip()[:300]
            return ProvisionResult(
                ok=False,
                stdout=stdout,
                stderr=stderr,
                error=f"ssh exited with code {proc.returncode}" + (f": {detail}" if detail else ""),
                duration_ms=duration_ms,
            )
        return ProvisionResult(ok=True, stdout=stdout, stderr=stderr, duration_ms=duration_ms)

    async def provision(
        self,
        config: Mapping[str, Any],
        *,
        instance_id: str,
        project_id: str,
        task_id: str | None = None,
        project_work_dir: str = "",
    ) -> ProvisionResult:
        ssh_host = validate_ssh_host(str(config.get("ssh_host") or ""))
        remote_workdir = validate_remote_workdir(str(config.get("remote_workdir") or ""))
        transport = parse_ssh_transport_options(config)
        auto_create = bool(config.get("auto_create_workdir", True))
        create_cmd = str(config.get("create_command") or "").strip()
        if create_cmd:
            remote_cmd = create_cmd
        elif remote_workdir:
            quoted_dir = shell_quote_remote_path(remote_workdir)
            if auto_create:
                remote_cmd = f"mkdir -p -- {quoted_dir} && cd -- {quoted_dir} && pwd -P"
            else:
                remote_cmd = (
                    f"if [ ! -d {quoted_dir} ]; then "
                    f"echo 'remote_workdir_missing: directory does not exist' >&2; exit 42; fi; "
                    f"cd -- {quoted_dir} && pwd -P"
                )
        else:
            remote_cmd = "pwd -P"

        res = await self._run_ssh(
            ssh_host,
            remote_cmd,
            timeout_seconds=_timeout_from_config(config),
            transport=transport,
        )
        resolved_dir = remote_workdir
        if res.ok and res.stdout.strip():
            last_line = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()][-1]
            if not (last_line.startswith("{") and last_line.endswith("}")):
                resolved_dir = last_line
        meta: dict[str, Any] = {
            "mode": "ssh_devbox",
            "ssh_host": ssh_host,
            "remote_workdir": resolved_dir,
        }
        if transport.ssh_port is not None:
            meta["ssh_port"] = transport.ssh_port
        meta.update(_parse_json_meta(res.stdout))
        return ProvisionResult(
            ok=res.ok,
            endpoint_meta=meta,
            stdout=res.stdout,
            stderr=res.stderr,
            error=res.error,
            duration_ms=res.duration_ms,
        )

    async def resume(
        self,
        config: Mapping[str, Any],
        *,
        instance_id: str,
        project_id: str,
        task_id: str | None = None,
        endpoint_meta: Mapping[str, Any] | None = None,
        project_work_dir: str = "",
    ) -> ProvisionResult:
        ssh_host = validate_ssh_host(str(config.get("ssh_host") or (endpoint_meta or {}).get("ssh_host") or ""))
        transport = parse_ssh_transport_options(config)
        resume_cmd = str(config.get("resume_command") or "").strip() or "true"
        res = await self._run_ssh(
            ssh_host,
            resume_cmd,
            timeout_seconds=_timeout_from_config(config),
            transport=transport,
        )
        meta = dict(endpoint_meta or {"mode": "ssh_devbox", "ssh_host": ssh_host})
        meta.update(_parse_json_meta(res.stdout))
        return ProvisionResult(
            ok=res.ok,
            endpoint_meta=meta,
            stdout=res.stdout,
            stderr=res.stderr,
            error=res.error,
            duration_ms=res.duration_ms,
        )

    async def suspend(
        self,
        config: Mapping[str, Any],
        *,
        instance_id: str,
        project_id: str,
        task_id: str | None = None,
        endpoint_meta: Mapping[str, Any] | None = None,
        project_work_dir: str = "",
    ) -> ProvisionResult:
        suspend_cmd = str(config.get("suspend_command") or "").strip()
        if not suspend_cmd:
            return ProvisionResult(ok=True, endpoint_meta=dict(endpoint_meta or {}))
        ssh_host = validate_ssh_host(str(config.get("ssh_host") or (endpoint_meta or {}).get("ssh_host") or ""))
        transport = parse_ssh_transport_options(config)
        res = await self._run_ssh(
            ssh_host,
            suspend_cmd,
            timeout_seconds=_timeout_from_config(config),
            transport=transport,
        )
        return ProvisionResult(
            ok=res.ok,
            endpoint_meta=dict(endpoint_meta or {}),
            stdout=res.stdout,
            stderr=res.stderr,
            error=res.error,
            duration_ms=res.duration_ms,
        )

    async def destroy(
        self,
        config: Mapping[str, Any],
        *,
        instance_id: str,
        project_id: str,
        task_id: str | None = None,
        endpoint_meta: Mapping[str, Any] | None = None,
        project_work_dir: str = "",
    ) -> ProvisionResult:
        meta = dict(endpoint_meta or {})
        destroy_cmd = str(config.get("destroy_command") or "").strip()
        managed_wt = str(meta.get("remote_worktree_path") or "").strip()
        base_dir = str(meta.get("remote_workdir") or config.get("remote_workdir") or "").strip()

        if not destroy_cmd and not managed_wt:
            return ProvisionResult(ok=True, endpoint_meta=meta)

        ssh_host = validate_ssh_host(str(config.get("ssh_host") or meta.get("ssh_host") or ""))
        transport = parse_ssh_transport_options(config)
        timeout = _timeout_from_config(config)

        # Clean up managed remote git worktree if recorded in endpoint_meta.
        wt_res: ProvisionResult | None = None
        if managed_wt:
            validated_wt = validate_managed_worktree_path(managed_wt)
            quoted_wt = shell_quote_remote_path(validated_wt)
            if base_dir:
                quoted_base = shell_quote_remote_path(base_dir)
                cleanup_cmd = (
                    f"if [ -d {quoted_base} ]; then "
                    f"git -C {quoted_base} worktree remove --force {quoted_wt} >/dev/null 2>&1 || true; "
                    f"git -C {quoted_base} worktree prune >/dev/null 2>&1 || true; "
                    f"fi; rm -rf -- {quoted_wt}"
                )
            else:
                cleanup_cmd = f"rm -rf -- {quoted_wt}"
            wt_res = await self._run_ssh(
                ssh_host,
                cleanup_cmd,
                timeout_seconds=timeout,
                transport=transport,
            )
            if not wt_res.ok and not destroy_cmd:
                return ProvisionResult(
                    ok=False,
                    endpoint_meta=meta,
                    stdout=wt_res.stdout,
                    stderr=wt_res.stderr,
                    error=wt_res.error,
                    duration_ms=wt_res.duration_ms,
                )

        if not destroy_cmd:
            assert wt_res is not None
            return ProvisionResult(
                ok=wt_res.ok,
                endpoint_meta=meta,
                stdout=wt_res.stdout,
                stderr=wt_res.stderr,
                error=wt_res.error,
                duration_ms=wt_res.duration_ms,
            )

        res = await self._run_ssh(
            ssh_host,
            destroy_cmd,
            timeout_seconds=timeout,
            transport=transport,
        )
        ok = res.ok and (wt_res.ok if wt_res is not None else True)
        err = res.error or (wt_res.error if wt_res is not None else "")
        return ProvisionResult(
            ok=ok,
            endpoint_meta=meta,
            stdout=res.stdout,
            stderr=res.stderr,
            error=err,
            duration_ms=res.duration_ms + (wt_res.duration_ms if wt_res is not None else 0),
        )


class ShellRecipeDriver:
    """Declarative lifecycle shell recipe driver (``create`` / ``resume`` / ``suspend`` / ``destroy``)."""

    kind = "recipe"

    async def _run_recipe_step(
        self,
        command: str,
        config: Mapping[str, Any],
        *,
        step_name: str,
        required: bool,
        instance_id: str,
        project_id: str,
        task_id: str | None = None,
        endpoint_meta: Mapping[str, Any] | None = None,
        project_work_dir: str = "",
    ) -> ProvisionResult:
        cmd = (command or "").strip()
        if not cmd:
            if required:
                return ProvisionResult(ok=False, error=f"{step_name}_command is required for recipe provider")
            return ProvisionResult(ok=True, endpoint_meta=dict(endpoint_meta or {}))

        cwd = project_work_dir if (project_work_dir and await asyncio.to_thread(Path(project_work_dir).is_dir)) else os.getcwd()
        extra_env = {
            "LOOPER_ENV_INSTANCE_ID": instance_id,
            "LOOPER_PROJECT_ID": project_id,
            "LOOPER_TASK_ID": task_id or "",
            "LOOPER_ENV_PROVIDER_KIND": self.kind,
            "LOOPER_REMOTE_WORKDIR": str(config.get("remote_workdir") or ""),
        }
        hook_res = await workspace_hooks.run_hook_command(
            cmd,
            cwd,
            timeout_seconds=_timeout_from_config(config),
            extra_env=extra_env,
        )
        meta = dict(endpoint_meta or {"mode": "recipe"})
        meta.update(_parse_json_meta(hook_res.stdout))
        error = ""
        if not hook_res.ok:
            if hook_res.timed_out:
                error = f"recipe {step_name}_command timed out"
            else:
                detail = (hook_res.stderr or hook_res.stdout).strip()[:300]
                error = f"recipe {step_name}_command failed (exit={hook_res.exit_code})" + (
                    f": {detail}" if detail else ""
                )
        return ProvisionResult(
            ok=hook_res.ok,
            endpoint_meta=meta,
            stdout=hook_res.stdout,
            stderr=hook_res.stderr,
            error=error,
            duration_ms=hook_res.duration_ms,
        )

    async def provision(
        self,
        config: Mapping[str, Any],
        *,
        instance_id: str,
        project_id: str,
        task_id: str | None = None,
        project_work_dir: str = "",
    ) -> ProvisionResult:
        return await self._run_recipe_step(
            str(config.get("create_command") or ""),
            config,
            step_name="create",
            required=True,
            instance_id=instance_id,
            project_id=project_id,
            task_id=task_id,
            project_work_dir=project_work_dir,
        )

    async def resume(
        self,
        config: Mapping[str, Any],
        *,
        instance_id: str,
        project_id: str,
        task_id: str | None = None,
        endpoint_meta: Mapping[str, Any] | None = None,
        project_work_dir: str = "",
    ) -> ProvisionResult:
        return await self._run_recipe_step(
            str(config.get("resume_command") or ""),
            config,
            step_name="resume",
            required=False,
            instance_id=instance_id,
            project_id=project_id,
            task_id=task_id,
            endpoint_meta=endpoint_meta,
            project_work_dir=project_work_dir,
        )

    async def suspend(
        self,
        config: Mapping[str, Any],
        *,
        instance_id: str,
        project_id: str,
        task_id: str | None = None,
        endpoint_meta: Mapping[str, Any] | None = None,
        project_work_dir: str = "",
    ) -> ProvisionResult:
        return await self._run_recipe_step(
            str(config.get("suspend_command") or ""),
            config,
            step_name="suspend",
            required=False,
            instance_id=instance_id,
            project_id=project_id,
            task_id=task_id,
            endpoint_meta=endpoint_meta,
            project_work_dir=project_work_dir,
        )

    async def destroy(
        self,
        config: Mapping[str, Any],
        *,
        instance_id: str,
        project_id: str,
        task_id: str | None = None,
        endpoint_meta: Mapping[str, Any] | None = None,
        project_work_dir: str = "",
    ) -> ProvisionResult:
        return await self._run_recipe_step(
            str(config.get("destroy_command") or ""),
            config,
            step_name="destroy",
            required=False,
            instance_id=instance_id,
            project_id=project_id,
            task_id=task_id,
            endpoint_meta=endpoint_meta,
            project_work_dir=project_work_dir,
        )


class ContainerRunnerDriver:
    """OCI container runner driver (Docker / Podman) using direct argv exec."""

    kind = "container_runner"

    @staticmethod
    def _runtime_bin(config: Mapping[str, Any]) -> str:
        raw = str(config.get("container_runtime") or "docker").strip().lower()
        if raw not in VALID_CONTAINER_RUNTIMES:
            raise EnvProviderError(f"unsupported container_runtime: {raw!r} (expected docker or podman)")
        return raw

    @staticmethod
    def _container_name(instance_id: str) -> str:
        safe = re.sub(r"[^a-zA-Z0-9_.-]", "-", str(instance_id or "env"))[:48]
        return f"looper-{safe}"

    async def _run_argv(self, argv: list[str], *, timeout_seconds: int) -> ProvisionResult:
        started = time.monotonic()
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as exc:
            duration_ms = max(0, int((time.monotonic() - started) * 1000))
            return ProvisionResult(ok=False, error=f"failed to launch {argv[0]}: {exc}", duration_ms=duration_ms)

        timed_out = False
        try:
            async with asyncio.timeout(max(1.0, float(timeout_seconds))):
                out_bytes, err_bytes = await proc.communicate()
        except TimeoutError:
            timed_out = True
            out_bytes, err_bytes = await workspace_hooks._terminate_subprocess_group(proc)
        except BaseException:
            with contextlib.suppress(Exception):
                await workspace_hooks._terminate_subprocess_group(proc)
            raise

        duration_ms = max(0, int((time.monotonic() - started) * 1000))
        stdout = workspace_hooks._truncate(out_bytes.decode("utf-8", errors="replace"))
        stderr = workspace_hooks._truncate(err_bytes.decode("utf-8", errors="replace"))
        if timed_out:
            return ProvisionResult(
                ok=False,
                stdout=stdout,
                stderr=stderr,
                error=f"{argv[0]} command timed out after {timeout_seconds}s",
                duration_ms=duration_ms,
            )
        if proc.returncode != 0:
            detail = (stderr or stdout).strip()[:300]
            return ProvisionResult(
                ok=False,
                stdout=stdout,
                stderr=stderr,
                error=f"{argv[0]} exited with code {proc.returncode}" + (f": {detail}" if detail else ""),
                duration_ms=duration_ms,
            )
        return ProvisionResult(ok=True, stdout=stdout, stderr=stderr, duration_ms=duration_ms)

    async def provision(
        self,
        config: Mapping[str, Any],
        *,
        instance_id: str,
        project_id: str,
        task_id: str | None = None,
        project_work_dir: str = "",
    ) -> ProvisionResult:
        runtime = self._runtime_bin(config)
        image = validate_container_image(str(config.get("container_image") or ""))
        workdir = validate_remote_workdir(str(config.get("remote_workdir") or "/workspace")) or "/workspace"
        cname = self._container_name(instance_id)
        argv = [
            runtime,
            "run",
            "-d",
            "--rm",
            "--name",
            cname,
            "-w",
            workdir,
            "--label",
            f"looper.instance_id={instance_id}",
            "--label",
            f"looper.project_id={project_id}",
            image,
            "sleep",
            "infinity",
        ]
        res = await self._run_argv(argv, timeout_seconds=_timeout_from_config(config))
        meta: dict[str, Any] = {
            "mode": "container_runner",
            "container_runtime": runtime,
            "container_name": cname,
            "container_image": image,
            "remote_workdir": workdir,
        }
        if res.ok and res.stdout.strip():
            meta["container_id"] = res.stdout.strip().splitlines()[-1].strip()
        return ProvisionResult(
            ok=res.ok,
            endpoint_meta=meta,
            stdout=res.stdout,
            stderr=res.stderr,
            error=res.error,
            duration_ms=res.duration_ms,
        )

    async def resume(
        self,
        config: Mapping[str, Any],
        *,
        instance_id: str,
        project_id: str,
        task_id: str | None = None,
        endpoint_meta: Mapping[str, Any] | None = None,
        project_work_dir: str = "",
    ) -> ProvisionResult:
        runtime = self._runtime_bin(config)
        cname = str((endpoint_meta or {}).get("container_name") or self._container_name(instance_id))
        res = await self._run_argv([runtime, "unpause", cname], timeout_seconds=_timeout_from_config(config))
        return ProvisionResult(
            ok=res.ok,
            endpoint_meta=dict(endpoint_meta or {"mode": "container_runner", "container_name": cname}),
            stdout=res.stdout,
            stderr=res.stderr,
            error=res.error,
            duration_ms=res.duration_ms,
        )

    async def suspend(
        self,
        config: Mapping[str, Any],
        *,
        instance_id: str,
        project_id: str,
        task_id: str | None = None,
        endpoint_meta: Mapping[str, Any] | None = None,
        project_work_dir: str = "",
    ) -> ProvisionResult:
        runtime = self._runtime_bin(config)
        cname = str((endpoint_meta or {}).get("container_name") or self._container_name(instance_id))
        res = await self._run_argv([runtime, "pause", cname], timeout_seconds=_timeout_from_config(config))
        return ProvisionResult(
            ok=res.ok,
            endpoint_meta=dict(endpoint_meta or {"mode": "container_runner", "container_name": cname}),
            stdout=res.stdout,
            stderr=res.stderr,
            error=res.error,
            duration_ms=res.duration_ms,
        )

    async def destroy(
        self,
        config: Mapping[str, Any],
        *,
        instance_id: str,
        project_id: str,
        task_id: str | None = None,
        endpoint_meta: Mapping[str, Any] | None = None,
        project_work_dir: str = "",
    ) -> ProvisionResult:
        runtime = self._runtime_bin(config)
        cname = str((endpoint_meta or {}).get("container_name") or self._container_name(instance_id))
        res = await self._run_argv([runtime, "rm", "-f", cname], timeout_seconds=_timeout_from_config(config))
        return ProvisionResult(
            ok=res.ok,
            endpoint_meta=dict(endpoint_meta or {"mode": "container_runner", "container_name": cname}),
            stdout=res.stdout,
            stderr=res.stderr,
            error=res.error,
            duration_ms=res.duration_ms,
        )


_DRIVERS: dict[str, EnvironmentProviderDriver] = {
    "local": LocalDriver(),
    "ssh_devbox": SshDevboxDriver(),
    "container_runner": ContainerRunnerDriver(),
    "recipe": ShellRecipeDriver(),
}


def driver_for(provider_kind: str) -> EnvironmentProviderDriver:
    driver = _DRIVERS.get(str(provider_kind or "local"))
    if driver is None:
        raise EnvProviderError(f"unsupported provider_kind: {provider_kind!r}")
    return driver


def validate_project_env_config(config: Mapping[str, Any]) -> None:
    """Validate project workspace environment settings before saving or provisioning."""
    provider_kind = str(config.get("provider_kind") or "local")
    if provider_kind not in db_workspace_env.VALID_PROVIDER_KINDS:
        raise EnvProviderError(f"unsupported provider_kind: {provider_kind!r}")

    ssh_host = str(config.get("ssh_host") or "").strip()
    if provider_kind == "ssh_devbox":
        validate_ssh_host(ssh_host)
        parse_ssh_transport_options(config)
    elif ssh_host:
        validate_ssh_host(ssh_host)
        parse_ssh_transport_options(config)

    remote_workdir = str(config.get("remote_workdir") or "")
    if remote_workdir:
        validate_remote_workdir(remote_workdir)

    copy_files = config.get("copy_files")
    if copy_files is not None:
        if not isinstance(copy_files, list):
            raise EnvProviderError("copy_files must be a list of relative paths")
        if len(copy_files) > workspace_hooks.MAX_COPY_FILES:
            raise EnvProviderError(f"copy_files exceeds {workspace_hooks.MAX_COPY_FILES} file limit")
        for item in copy_files:
            try:
                workspace_hooks.validate_relative_copy_path(item)
            except workspace_hooks.WorkspaceHookError as exc:
                raise EnvProviderError(str(exc)) from None

    timeout = config.get("hook_timeout_seconds")
    if timeout is not None:
        try:
            seconds = int(timeout)
        except (TypeError, ValueError):
            raise EnvProviderError("hook_timeout_seconds must be an integer") from None
        if not (db_workspace_env.MIN_HOOK_TIMEOUT_SECONDS <= seconds <= db_workspace_env.MAX_HOOK_TIMEOUT_SECONDS):
            raise EnvProviderError(
                f"hook_timeout_seconds must be between "
                f"{db_workspace_env.MIN_HOOK_TIMEOUT_SECONDS} and {db_workspace_env.MAX_HOOK_TIMEOUT_SECONDS}"
            )


async def provision_instance(
    project_id: str,
    *,
    task_id: str | None = None,
    config: Mapping[str, Any] | None = None,
    project_work_dir: str = "",
    pool=None,
    driver_override: EnvironmentProviderDriver | None = None,
) -> dict[str, Any]:
    """Write-ahead provision a workspace environment instance and record its outcome."""
    effective = dict(config) if config is not None else await db_workspace_env.get_project_env_or_default(
        project_id, pool=pool
    )
    validate_project_env_config(effective)
    provider_kind = str(effective.get("provider_kind") or "local")
    driver = driver_override or driver_for(provider_kind)
    instance_id = f"env-{uuid.uuid4().hex[:12]}"

    # Write-ahead: persist 'provisioning' BEFORE invoking any external command or SSH call.
    await db_workspace_env.create_instance(
        instance_id=instance_id,
        project_id=project_id,
        task_id=task_id,
        provider_kind=provider_kind,
        state="provisioning",
        endpoint_meta={},
        last_error="",
        pool=pool,
    )

    try:
        result = await driver.provision(
            effective,
            instance_id=instance_id,
            project_id=project_id,
            task_id=task_id,
            project_work_dir=project_work_dir,
        )
    except Exception as exc:
        err_text = str(exc) or exc.__class__.__name__
        updated = await db_workspace_env.transition_instance(
            instance_id,
            "failed",
            last_error=err_text,
            pool=pool,
        )
        return {
            "ok": False,
            "instance": updated,
            "stdout": "",
            "stderr": "",
            "error": err_text,
            "duration_ms": 0,
        }

    next_state = "ready" if result.ok else "failed"
    updated = await db_workspace_env.transition_instance(
        instance_id,
        next_state,
        endpoint_meta=result.endpoint_meta,
        last_error="" if result.ok else result.error,
        pool=pool,
    )
    return {
        "ok": result.ok,
        "instance": updated,
        "stdout": result.stdout,
        "stderr": result.stderr,
        "error": result.error,
        "duration_ms": result.duration_ms,
    }


async def reap_instance(
    instance_id: str,
    *,
    config: Mapping[str, Any] | None = None,
    project_work_dir: str = "",
    pool=None,
    driver_override: EnvironmentProviderDriver | None = None,
) -> dict[str, Any]:
    """Write-ahead transition an instance through ``destroying`` -> ``destroyed`` (or ``failed``)."""
    existing = await db_workspace_env.get_instance(instance_id, pool=pool)
    if existing is None:
        raise EnvInstanceNotFoundError(f"workspace environment instance not found: {instance_id}")
    if existing["state"] == "destroyed":
        return {
            "ok": True,
            "instance": existing,
            "stdout": "",
            "stderr": "",
            "error": "",
        }

    effective = dict(config) if config is not None else await db_workspace_env.get_project_env_or_default(
        existing["project_id"], pool=pool
    )
    driver = driver_override or driver_for(existing["provider_kind"])

    # Write-ahead: mark 'destroying' before invoking external teardown.
    await db_workspace_env.transition_instance(instance_id, "destroying", pool=pool)

    try:
        result = await driver.destroy(
            effective,
            instance_id=instance_id,
            project_id=existing["project_id"],
            task_id=existing["task_id"],
            endpoint_meta=existing["endpoint_meta"],
            project_work_dir=project_work_dir,
        )
    except Exception as exc:
        err_text = str(exc) or exc.__class__.__name__
        updated = await db_workspace_env.transition_instance(
            instance_id,
            "failed",
            last_error=err_text,
            pool=pool,
        )
        return {
            "ok": False,
            "instance": updated,
            "stdout": "",
            "stderr": "",
            "error": err_text,
        }

    if result.ok:
        updated = await db_workspace_env.transition_instance(
            instance_id,
            "destroyed",
            endpoint_meta=result.endpoint_meta,
            last_error="",
            pool=pool,
        )
    else:
        updated = await db_workspace_env.transition_instance(
            instance_id,
            "failed",
            last_error=result.error,
            pool=pool,
        )
    return {
        "ok": result.ok,
        "instance": updated,
        "stdout": result.stdout,
        "stderr": result.stderr,
        "error": result.error,
    }


async def provision_and_setup_with_auto_cleanup(
    project_id: str,
    *,
    task_id: str | None = None,
    host_id: str | None = None,
    owner_run_id: str | None = None,
    broker_lease_id: str | None = None,
    lease_ttl_seconds: int = 3600,
    config: Mapping[str, Any] | None = None,
    project_work_dir: str = "",
    setup_fn=None,
    teardown_fn=None,
    pool=None,
    driver_override: EnvironmentProviderDriver | None = None,
) -> dict[str, Any]:
    """Provision an environment instance, register its lease, run setup, and auto-reap on failure.

    If ``setup_fn`` fails or raises, automatically runs ``teardown_fn`` (never masking
    the original setup error), reaps the instance through ``destroying -> destroyed``,
    and records a ``setup_failed_auto_cleanup`` entry in ``workspace_env_reap_audit``.
    """
    from ..db import execution_hosts as db_execution_hosts

    prov = await provision_instance(
        project_id,
        task_id=task_id,
        config=config,
        project_work_dir=project_work_dir,
        pool=pool,
        driver_override=driver_override,
    )
    instance = prov.get("instance")
    if instance is None:
        return {**prov, "setup_ok": False, "auto_reaped": False}

    instance_id = instance["instance_id"]
    await db_execution_hosts.upsert_instance_lease(
        instance_id,
        host_id=host_id,
        owner_run_id=owner_run_id,
        broker_lease_id=broker_lease_id,
        ttl_seconds=lease_ttl_seconds,
        auto_reap_on_failure=True,
        pool=pool,
    )

    if not prov["ok"]:
        started = time.monotonic()
        reap_res = await reap_instance(
            instance_id,
            config=config,
            project_work_dir=project_work_dir,
            pool=pool,
            driver_override=driver_override,
        )
        duration_ms = max(0, int((time.monotonic() - started) * 1000))
        await db_execution_hosts.record_reap_audit(
            instance_id=instance_id,
            host_id=host_id,
            trigger_reason="setup_failed_auto_cleanup",
            outcome="destroyed" if reap_res["ok"] else "failed",
            duration_ms=duration_ms,
            error_summary=reap_res.get("error") or prov.get("error") or "",
            pool=pool,
        )
        return {
            **prov,
            "instance": reap_res.get("instance") or instance,
            "setup_ok": False,
            "auto_reaped": bool(reap_res["ok"]),
        }

    if setup_fn is None:
        return {**prov, "setup_ok": True, "auto_reaped": False}

    setup_error = ""
    setup_ok = True
    try:
        setup_res = await setup_fn(instance)
        if hasattr(setup_res, "ok"):
            setup_ok = bool(setup_res.ok)
            if not setup_ok:
                detail = (getattr(setup_res, "stderr", "") or getattr(setup_res, "stdout", "")).strip()[:300]
                if getattr(setup_res, "timed_out", False):
                    setup_error = f"setup_command timed out" + (f": {detail}" if detail else "")
                else:
                    setup_error = f"setup_command failed (exit={getattr(setup_res, 'exit_code', None)})" + (
                        f": {detail}" if detail else ""
                    )
        elif isinstance(setup_res, Mapping) and "ok" in setup_res:
            setup_ok = bool(setup_res["ok"])
            if not setup_ok:
                setup_error = str(setup_res.get("error") or "setup failed")
    except Exception as exc:
        setup_ok = False
        setup_error = str(exc) or exc.__class__.__name__

    if setup_ok:
        return {**prov, "setup_ok": True, "auto_reaped": False}

    # Auto-cleanup: attempt teardown_fn without masking setup_error, then reap instance.
    if teardown_fn is not None:
        try:
            await teardown_fn(instance)
        except Exception:
            pass

    started = time.monotonic()
    reap_res = await reap_instance(
        instance_id,
        config=config,
        project_work_dir=project_work_dir,
        pool=pool,
        driver_override=driver_override,
    )
    duration_ms = max(0, int((time.monotonic() - started) * 1000))
    await db_execution_hosts.record_reap_audit(
        instance_id=instance_id,
        host_id=host_id,
        trigger_reason="setup_failed_auto_cleanup",
        outcome="destroyed" if reap_res["ok"] else "failed",
        duration_ms=duration_ms,
        error_summary=setup_error if reap_res["ok"] else (reap_res.get("error") or setup_error),
        pool=pool,
    )
    return {
        "ok": False,
        "instance": reap_res.get("instance") or instance,
        "stdout": prov.get("stdout", ""),
        "stderr": prov.get("stderr", ""),
        "error": setup_error,
        "duration_ms": prov.get("duration_ms", 0),
        "setup_ok": False,
        "auto_reaped": bool(reap_res["ok"]),
    }
