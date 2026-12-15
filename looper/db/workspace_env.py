"""Database storage helpers for workspace lifecycle hooks and remote environment instances.

Pure DB layer (never imports ``looper.agents``). Manages per-project opt-in
worktree hook / environment provider settings (``project_workspace_envs``) and
the write-ahead instance ledger (``workspace_env_instances``).
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from typing import Any

from .connection import get_pool

VALID_PROVIDER_KINDS = frozenset({"local", "ssh_devbox", "recipe"})
VALID_INSTANCE_STATES = frozenset({
    "provisioning",
    "ready",
    "suspended",
    "destroying",
    "destroyed",
    "failed",
})

DEFAULT_HOOK_TIMEOUT_SECONDS = 120
MIN_HOOK_TIMEOUT_SECONDS = 5
MAX_HOOK_TIMEOUT_SECONDS = 1800
MAX_ERROR_CHARS = 1000

_PROJECT_COLUMNS = (
    "project_id, hooks_enabled, copy_files, setup_command, teardown_command, "
    "hook_timeout_seconds, provider_kind, ssh_host, remote_workdir, "
    "create_command, resume_command, suspend_command, destroy_command, updated_at"
)

_INSTANCE_COLUMNS = (
    "instance_id, project_id, task_id, provider_kind, state, "
    "endpoint_meta, last_error, created_at, updated_at"
)


def _decode_json(value: Any, *, fallback: Any) -> Any:
    if value is None:
        return fallback
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return fallback
    return value


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _normalize_project_row(row: Mapping[str, Any]) -> dict[str, Any]:
    raw_files = _decode_json(row.get("copy_files"), fallback=[])
    copy_files = [str(item) for item in raw_files] if isinstance(raw_files, list) else []
    return {
        "project_id": str(row["project_id"]),
        "hooks_enabled": bool(row.get("hooks_enabled", False)),
        "copy_files": copy_files,
        "setup_command": str(row.get("setup_command") or ""),
        "teardown_command": str(row.get("teardown_command") or ""),
        "hook_timeout_seconds": int(row.get("hook_timeout_seconds") or DEFAULT_HOOK_TIMEOUT_SECONDS),
        "provider_kind": str(row.get("provider_kind") or "local"),
        "ssh_host": str(row.get("ssh_host") or ""),
        "remote_workdir": str(row.get("remote_workdir") or ""),
        "create_command": str(row.get("create_command") or ""),
        "resume_command": str(row.get("resume_command") or ""),
        "suspend_command": str(row.get("suspend_command") or ""),
        "destroy_command": str(row.get("destroy_command") or ""),
        "updated_at": _iso(row.get("updated_at")),
    }


def _normalize_instance_row(row: Mapping[str, Any]) -> dict[str, Any]:
    raw_meta = _decode_json(row.get("endpoint_meta"), fallback={})
    endpoint_meta = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
    return {
        "instance_id": str(row["instance_id"]),
        "project_id": str(row["project_id"]),
        "task_id": str(row["task_id"]) if row.get("task_id") is not None else None,
        "provider_kind": str(row["provider_kind"]),
        "state": str(row["state"]),
        "endpoint_meta": endpoint_meta,
        "last_error": str(row.get("last_error") or ""),
        "created_at": _iso(row.get("created_at")),
        "updated_at": _iso(row.get("updated_at")),
    }


def default_project_env(project_id: str) -> dict[str, Any]:
    """Return the safe opt-out defaults for a project with no stored env row."""
    return {
        "project_id": str(project_id),
        "hooks_enabled": False,
        "copy_files": [],
        "setup_command": "",
        "teardown_command": "",
        "hook_timeout_seconds": DEFAULT_HOOK_TIMEOUT_SECONDS,
        "provider_kind": "local",
        "ssh_host": "",
        "remote_workdir": "",
        "create_command": "",
        "resume_command": "",
        "suspend_command": "",
        "destroy_command": "",
        "updated_at": None,
    }


async def get_project_env(project_id: str, *, pool=None) -> dict[str, Any] | None:
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"SELECT {_PROJECT_COLUMNS} FROM project_workspace_envs WHERE project_id = $1",
        project_id,
    )
    return _normalize_project_row(row) if row is not None else None


async def get_project_env_or_default(project_id: str, *, pool=None) -> dict[str, Any]:
    found = await get_project_env(project_id, pool=pool)
    return found if found is not None else default_project_env(project_id)


async def upsert_project_env(
    project_id: str,
    *,
    hooks_enabled: bool | None = None,
    copy_files: Sequence[str] | None = None,
    setup_command: str | None = None,
    teardown_command: str | None = None,
    hook_timeout_seconds: int | None = None,
    provider_kind: str | None = None,
    ssh_host: str | None = None,
    remote_workdir: str | None = None,
    create_command: str | None = None,
    resume_command: str | None = None,
    suspend_command: str | None = None,
    destroy_command: str | None = None,
    pool=None,
) -> dict[str, Any]:
    pool = pool or get_pool()
    current = await get_project_env(project_id, pool=pool) or default_project_env(project_id)

    merged_hooks = current["hooks_enabled"] if hooks_enabled is None else bool(hooks_enabled)
    merged_copy = list(current["copy_files"]) if copy_files is None else [str(item) for item in copy_files]
    merged_setup = current["setup_command"] if setup_command is None else str(setup_command)
    merged_teardown = current["teardown_command"] if teardown_command is None else str(teardown_command)
    merged_timeout = (
        current["hook_timeout_seconds"]
        if hook_timeout_seconds is None
        else int(hook_timeout_seconds)
    )
    merged_provider = current["provider_kind"] if provider_kind is None else str(provider_kind)
    merged_ssh_host = current["ssh_host"] if ssh_host is None else str(ssh_host)
    merged_remote_workdir = current["remote_workdir"] if remote_workdir is None else str(remote_workdir)
    merged_create = current["create_command"] if create_command is None else str(create_command)
    merged_resume = current["resume_command"] if resume_command is None else str(resume_command)
    merged_suspend = current["suspend_command"] if suspend_command is None else str(suspend_command)
    merged_destroy = current["destroy_command"] if destroy_command is None else str(destroy_command)

    if merged_provider not in VALID_PROVIDER_KINDS:
        raise ValueError(f"unsupported provider_kind: {merged_provider!r}")
    if not (MIN_HOOK_TIMEOUT_SECONDS <= merged_timeout <= MAX_HOOK_TIMEOUT_SECONDS):
        raise ValueError(
            f"hook_timeout_seconds must be between {MIN_HOOK_TIMEOUT_SECONDS} and {MAX_HOOK_TIMEOUT_SECONDS}"
        )

    row = await pool.fetchrow(
        f"""
        INSERT INTO project_workspace_envs (
            project_id, hooks_enabled, copy_files, setup_command, teardown_command,
            hook_timeout_seconds, provider_kind, ssh_host, remote_workdir,
            create_command, resume_command, suspend_command, destroy_command, updated_at
        )
        VALUES ($1, $2, $3::jsonb, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, now())
        ON CONFLICT (project_id) DO UPDATE SET
            hooks_enabled = EXCLUDED.hooks_enabled,
            copy_files = EXCLUDED.copy_files,
            setup_command = EXCLUDED.setup_command,
            teardown_command = EXCLUDED.teardown_command,
            hook_timeout_seconds = EXCLUDED.hook_timeout_seconds,
            provider_kind = EXCLUDED.provider_kind,
            ssh_host = EXCLUDED.ssh_host,
            remote_workdir = EXCLUDED.remote_workdir,
            create_command = EXCLUDED.create_command,
            resume_command = EXCLUDED.resume_command,
            suspend_command = EXCLUDED.suspend_command,
            destroy_command = EXCLUDED.destroy_command,
            updated_at = now()
        RETURNING {_PROJECT_COLUMNS}
        """,
        project_id,
        merged_hooks,
        json.dumps(merged_copy, ensure_ascii=False),
        merged_setup,
        merged_teardown,
        merged_timeout,
        merged_provider,
        merged_ssh_host,
        merged_remote_workdir,
        merged_create,
        merged_resume,
        merged_suspend,
        merged_destroy,
    )
    return _normalize_project_row(row)


async def delete_project_env(project_id: str, *, pool=None) -> bool:
    pool = pool or get_pool()
    tag = await pool.execute(
        "DELETE FROM project_workspace_envs WHERE project_id = $1",
        project_id,
    )
    return tag == "DELETE 1"


# --- Write-ahead instance ledger ---


async def create_instance(
    *,
    instance_id: str,
    project_id: str,
    provider_kind: str,
    task_id: str | None = None,
    state: str = "provisioning",
    endpoint_meta: Mapping[str, Any] | None = None,
    last_error: str = "",
    pool=None,
) -> dict[str, Any]:
    if provider_kind not in VALID_PROVIDER_KINDS:
        raise ValueError(f"unsupported provider_kind: {provider_kind!r}")
    if state not in VALID_INSTANCE_STATES:
        raise ValueError(f"unsupported instance state: {state!r}")
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"""
        INSERT INTO workspace_env_instances (
            instance_id, project_id, task_id, provider_kind, state, endpoint_meta, last_error
        )
        VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7)
        RETURNING {_INSTANCE_COLUMNS}
        """,
        instance_id,
        project_id,
        task_id,
        provider_kind,
        state,
        json.dumps(dict(endpoint_meta or {}), ensure_ascii=False),
        str(last_error or "")[:MAX_ERROR_CHARS],
    )
    return _normalize_instance_row(row)


async def get_instance(instance_id: str, *, pool=None) -> dict[str, Any] | None:
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"SELECT {_INSTANCE_COLUMNS} FROM workspace_env_instances WHERE instance_id = $1",
        instance_id,
    )
    return _normalize_instance_row(row) if row is not None else None


async def list_instances(
    *,
    project_id: str | None = None,
    task_id: str | None = None,
    include_destroyed: bool = True,
    limit: int = 100,
    pool=None,
) -> list[dict[str, Any]]:
    pool = pool or get_pool()
    capped = max(1, min(int(limit), 500))
    rows = await pool.fetch(
        f"""
        SELECT {_INSTANCE_COLUMNS}
        FROM workspace_env_instances
        WHERE ($1::text IS NULL OR project_id = $1)
          AND ($2::text IS NULL OR task_id = $2)
          AND ($3::boolean OR state <> 'destroyed')
        ORDER BY created_at DESC, instance_id DESC
        LIMIT $4
        """,
        project_id,
        task_id,
        bool(include_destroyed),
        capped,
    )
    return [_normalize_instance_row(row) for row in rows]


async def transition_instance(
    instance_id: str,
    state: str,
    *,
    endpoint_meta: Mapping[str, Any] | None = None,
    last_error: str | None = None,
    allowed_from: Collection[str] | None = None,
    pool=None,
) -> dict[str, Any] | None:
    """Atomically transition an instance row to ``state`` with optional CAS guard."""
    if state not in VALID_INSTANCE_STATES:
        raise ValueError(f"unsupported instance state: {state!r}")
    sets = ["state = $2", "updated_at = now()"]
    params: list[Any] = [instance_id, state]

    if endpoint_meta is not None:
        params.append(json.dumps(dict(endpoint_meta), ensure_ascii=False))
        sets.append(f"endpoint_meta = ${len(params)}::jsonb")
    if last_error is not None:
        params.append(str(last_error)[:MAX_ERROR_CHARS])
        sets.append(f"last_error = ${len(params)}")

    where = "WHERE instance_id = $1"
    if allowed_from is not None:
        allowed = [str(s) for s in allowed_from]
        for s in allowed:
            if s not in VALID_INSTANCE_STATES:
                raise ValueError(f"unsupported allowed_from state: {s!r}")
        params.append(allowed)
        where += f" AND state = ANY(${len(params)}::text[])"

    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"""
        UPDATE workspace_env_instances
        SET {", ".join(sets)}
        {where}
        RETURNING {_INSTANCE_COLUMNS}
        """,
        *params,
    )
    return _normalize_instance_row(row) if row is not None else None


async def delete_instance(instance_id: str, *, pool=None) -> bool:
    pool = pool or get_pool()
    tag = await pool.execute(
        "DELETE FROM workspace_env_instances WHERE instance_id = $1",
        instance_id,
    )
    return tag == "DELETE 1"
