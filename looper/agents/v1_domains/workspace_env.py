"""Operator-only workspace lifecycle hooks and remote environment provider API (``/api/v1/workspace_env/*``)."""

from __future__ import annotations

import asyncio

from .. import env_provider, workspace_hooks
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _array, _object, _BOOL, _INT, _NULL_STR, _STR
from ..ops import ErrorCode, PublicOpError
from ...db import projects as db_projects, workspace_env as db_workspace_env

_PROVIDER_KIND = {"type": "string", "enum": ["local", "ssh_devbox", "recipe"]}
_INSTANCE_STATE = {
    "type": "string",
    "enum": ["provisioning", "ready", "suspended", "destroying", "destroyed", "failed"],
}
_OPEN_OBJECT = {"type": "object", "additionalProperties": True}

WORKSPACE_ENV_CONFIG = _object(
    {
        "project_id": _STR,
        "hooks_enabled": _BOOL,
        "copy_files": _array(_STR),
        "setup_command": _STR,
        "teardown_command": _STR,
        "hook_timeout_seconds": _INT,
        "provider_kind": _PROVIDER_KIND,
        "ssh_host": _STR,
        "remote_workdir": _STR,
        "create_command": _STR,
        "resume_command": _STR,
        "suspend_command": _STR,
        "destroy_command": _STR,
        "updated_at": _NULL_STR,
    },
    closed=True,
)

REPO_YAML_SUMMARY = _object(
    {
        "found": _BOOL,
        "source": _NULL_STR,
        "error": _NULL_STR,
    },
    closed=True,
)

WORKSPACE_ENV_INSTANCE = _object(
    {
        "instance_id": _STR,
        "project_id": _STR,
        "task_id": _NULL_STR,
        "provider_kind": _PROVIDER_KIND,
        "state": _INSTANCE_STATE,
        "endpoint_meta": _OPEN_OBJECT,
        "last_error": _STR,
        "created_at": _NULL_STR,
        "updated_at": _NULL_STR,
    },
    closed=True,
)

SCHEMAS = {
    "WorkspaceEnvConfig": WORKSPACE_ENV_CONFIG,
    "WorkspaceEnvRepoYamlSummary": REPO_YAML_SUMMARY,
    "WorkspaceEnvInstance": WORKSPACE_ENV_INSTANCE,
}
RESULTS: dict[str, dict] = {}


def _op(action, summary, request, result, *, risk="write", level=ActionLevel.INSIDE):
    return Operation(
        "workspace_env." + action,
        "POST",
        "/api/v1/workspace_env/" + action,
        summary,
        summary,
        request,
        result,
        risk=risk,
        operator_only=True,
        level=level,
    )


OPERATIONS = (
    _op(
        "get_project",
        "Get a project's worktree hooks and environment provider settings; operator only.",
        _object({"project_id": _STR}, ["project_id"], closed=True),
        _object({"config": WORKSPACE_ENV_CONFIG, "repo_yaml": REPO_YAML_SUMMARY}, closed=True),
        risk="read",
        level=ActionLevel.INSIDE,
    ),
    _op(
        "update_project",
        "Update a project's worktree hooks and environment provider settings; operator only.",
        _object(
            {
                "project_id": _STR,
                "hooks_enabled": _BOOL,
                "copy_files": _array(_STR),
                "setup_command": _STR,
                "teardown_command": _STR,
                "hook_timeout_seconds": _INT,
                "provider_kind": _PROVIDER_KIND,
                "ssh_host": _STR,
                "remote_workdir": _STR,
                "create_command": _STR,
                "resume_command": _STR,
                "suspend_command": _STR,
                "destroy_command": _STR,
            },
            ["project_id"],
            closed=True,
        ),
        _object({"config": WORKSPACE_ENV_CONFIG}, closed=True),
        risk="write",
        level=ActionLevel.INSIDE,
    ),
    _op(
        "list_instances",
        "List write-ahead workspace environment instances for a project or task; operator only.",
        _object(
            {
                "project_id": _STR,
                "task_id": _STR,
                "include_destroyed": _BOOL,
                "limit": _INT,
            },
            [],
            closed=True,
        ),
        _object({"instances": _array(WORKSPACE_ENV_INSTANCE)}, closed=True),
        risk="read",
        level=ActionLevel.INSIDE,
    ),
    _op(
        "provision_test",
        "Provision and connectivity-check a workspace environment instance; operator only.",
        _object({"project_id": _STR, "task_id": _NULL_STR}, ["project_id"], closed=True),
        _object(
            {
                "ok": _BOOL,
                "instance": WORKSPACE_ENV_INSTANCE,
                "stdout": _STR,
                "stderr": _STR,
                "error": _STR,
                "duration_ms": _INT,
            },
            closed=True,
        ),
        risk="write",
        level=ActionLevel.MACHINE,
    ),
    _op(
        "reap_instance",
        "Destroy and reap a tracked workspace environment instance; operator only.",
        _object({"instance_id": _STR}, ["instance_id"], closed=True),
        _object(
            {
                "ok": _BOOL,
                "instance": WORKSPACE_ENV_INSTANCE,
                "stdout": _STR,
                "stderr": _STR,
                "error": _STR,
            },
            closed=True,
        ),
        risk="write",
        level=ActionLevel.MACHINE,
    ),
)


async def _inspect_repo_yaml(work_dir: str, *, hooks_enabled: bool) -> dict:
    """Report optional repo workspace.yaml presence only when hooks are enabled."""
    if not hooks_enabled or not work_dir:
        return {"found": False, "source": None, "error": None}
    try:
        parsed = await asyncio.to_thread(workspace_hooks.load_repo_workspace_yaml, work_dir)
    except workspace_hooks.WorkspaceHookError as exc:
        return {"found": True, "source": None, "error": str(exc)}
    source = parsed.get("source")
    return {"found": bool(source), "source": source, "error": None}


async def run(server, operation, arguments, principal, headers):
    action = operation.operation_id.rsplit(".", 1)[1]
    try:
        if action == "get_project":
            project_id = arguments["project_id"]
            project = await db_projects.get_project(project_id)
            if project is None:
                raise PublicOpError(ErrorCode.NOT_FOUND, "project not found")
            config = await db_workspace_env.get_project_env_or_default(project_id)
            repo_yaml = await _inspect_repo_yaml(
                str(project.get("work_dir") or ""),
                hooks_enabled=bool(config.get("hooks_enabled")),
            )
            return {"config": config, "repo_yaml": repo_yaml}

        if action == "update_project":
            project_id = arguments["project_id"]
            project = await db_projects.get_project(project_id)
            if project is None:
                raise PublicOpError(ErrorCode.NOT_FOUND, "project not found")
            current = await db_workspace_env.get_project_env_or_default(project_id)
            merged = dict(current)
            for field in (
                "hooks_enabled",
                "copy_files",
                "setup_command",
                "teardown_command",
                "hook_timeout_seconds",
                "provider_kind",
                "ssh_host",
                "remote_workdir",
                "create_command",
                "resume_command",
                "suspend_command",
                "destroy_command",
            ):
                if field in arguments:
                    merged[field] = arguments[field]
            env_provider.validate_project_env_config(merged)
            saved = await db_workspace_env.upsert_project_env(
                project_id,
                hooks_enabled=merged["hooks_enabled"],
                copy_files=merged["copy_files"],
                setup_command=merged["setup_command"],
                teardown_command=merged["teardown_command"],
                hook_timeout_seconds=merged["hook_timeout_seconds"],
                provider_kind=merged["provider_kind"],
                ssh_host=merged["ssh_host"],
                remote_workdir=merged["remote_workdir"],
                create_command=merged["create_command"],
                resume_command=merged["resume_command"],
                suspend_command=merged["suspend_command"],
                destroy_command=merged["destroy_command"],
            )
            return {"config": saved}

        if action == "list_instances":
            instances = await db_workspace_env.list_instances(
                project_id=arguments.get("project_id"),
                task_id=arguments.get("task_id"),
                include_destroyed=bool(arguments.get("include_destroyed", True)),
                limit=int(arguments.get("limit", 100)),
            )
            return {"instances": instances}

        if action == "provision_test":
            project_id = arguments["project_id"]
            project = await db_projects.get_project(project_id)
            if project is None:
                raise PublicOpError(ErrorCode.NOT_FOUND, "project not found")
            return await env_provider.provision_instance(
                project_id,
                task_id=arguments.get("task_id"),
                project_work_dir=str(project.get("work_dir") or ""),
            )

        # reap_instance
        instance_id = arguments["instance_id"]
        existing = await db_workspace_env.get_instance(instance_id)
        if existing is None:
            raise PublicOpError(ErrorCode.NOT_FOUND, "workspace environment instance not found")
        project = await db_projects.get_project(existing["project_id"])
        return await env_provider.reap_instance(
            instance_id,
            project_work_dir=str((project or {}).get("work_dir") or ""),
        )
    except PublicOpError:
        raise
    except env_provider.EnvInstanceNotFoundError as exc:
        raise PublicOpError(ErrorCode.NOT_FOUND, str(exc)) from None
    except (env_provider.EnvProviderError, workspace_hooks.WorkspaceHookError, ValueError) as exc:
        raise PublicOpError(ErrorCode.INVALID, str(exc)) from None
