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
SSH_CONNECT_TIMEOUT_SECONDS = 10
DEFAULT_PROVIDER_TIMEOUT_SECONDS = 120
MAX_REMOTE_WORKDIR_CHARS = 512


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
    """Validate an optional remote working directory string."""
    if not isinstance(workdir, str):
        raise EnvProviderError("remote_workdir must be a string")
    cleaned = workdir.strip()
    if len(cleaned) > MAX_REMOTE_WORKDIR_CHARS:
        raise EnvProviderError(f"remote_workdir exceeds {MAX_REMOTE_WORKDIR_CHARS} characters")
    if any(ch in cleaned for ch in ("\x00", "\n", "\r")):
        raise EnvProviderError("remote_workdir cannot contain control characters")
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
    def build_ssh_argv(ssh_host: str, remote_command: str) -> list[str]:
        """Construct the bounded OpenSSH argv list after validating ``ssh_host``."""
        validated_host = validate_ssh_host(ssh_host)
        return [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            f"ConnectTimeout={SSH_CONNECT_TIMEOUT_SECONDS}",
            validated_host,
            remote_command,
        ]

    async def _run_ssh(
        self,
        ssh_host: str,
        remote_command: str,
        *,
        timeout_seconds: int,
    ) -> ProvisionResult:
        argv = self.build_ssh_argv(ssh_host, remote_command)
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
        create_cmd = str(config.get("create_command") or "").strip()
        if create_cmd:
            remote_cmd = create_cmd
        elif remote_workdir:
            remote_cmd = f"cd -- {shlex.quote(remote_workdir)} && pwd"
        else:
            remote_cmd = "pwd"

        res = await self._run_ssh(ssh_host, remote_cmd, timeout_seconds=_timeout_from_config(config))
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
        resume_cmd = str(config.get("resume_command") or "").strip() or "true"
        res = await self._run_ssh(ssh_host, resume_cmd, timeout_seconds=_timeout_from_config(config))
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
        res = await self._run_ssh(ssh_host, suspend_cmd, timeout_seconds=_timeout_from_config(config))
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
        destroy_cmd = str(config.get("destroy_command") or "").strip()
        if not destroy_cmd:
            return ProvisionResult(ok=True, endpoint_meta=dict(endpoint_meta or {}))
        ssh_host = validate_ssh_host(str(config.get("ssh_host") or (endpoint_meta or {}).get("ssh_host") or ""))
        res = await self._run_ssh(ssh_host, destroy_cmd, timeout_seconds=_timeout_from_config(config))
        return ProvisionResult(
            ok=res.ok,
            endpoint_meta=dict(endpoint_meta or {}),
            stdout=res.stdout,
            stderr=res.stderr,
            error=res.error,
            duration_ms=res.duration_ms,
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


_DRIVERS: dict[str, EnvironmentProviderDriver] = {
    "local": LocalDriver(),
    "ssh_devbox": SshDevboxDriver(),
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
    elif ssh_host:
        validate_ssh_host(ssh_host)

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
