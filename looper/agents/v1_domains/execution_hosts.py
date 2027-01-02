"""Operator-only remote execution hosts, doctor, and orphan reaper API (``/api/v1/execution_hosts/*``)."""

from __future__ import annotations

from .. import env_doctor, env_provider, env_reaper, remote_exec
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _array, _object, _BOOL, _INT, _NULL_STR, _STR
from ..ops import ErrorCode, PublicOpError
from ...db import execution_hosts as db_execution_hosts
from ...db import projects as db_projects

_HOST_KIND = {"type": "string", "enum": ["local", "ssh_devbox", "container_runner", "recipe"]}
_DOCTOR_STATUS = {"type": "string", "enum": ["unknown", "pass", "warn", "fail"]}
_CHECK_STATUS = {"type": "string", "enum": ["pass", "warn", "fail"]}
_OPEN_OBJECT = {"type": "object", "additionalProperties": True}

EXECUTION_HOST = _object(
    {
        "host_id": _STR,
        "name": _STR,
        "host_kind": _HOST_KIND,
        "ssh_host": _STR,
        "remote_workdir": _STR,
        "container_image": _STR,
        "recipe_config_json": _OPEN_OBJECT,
        "broker_tunnel_required": _BOOL,
        "max_concurrent_runs": _INT,
        "enabled": _BOOL,
        "last_doctor_status": _DOCTOR_STATUS,
        "last_doctor_at": _NULL_STR,
        "last_doctor_json": _OPEN_OBJECT,
        "created_at": _NULL_STR,
        "updated_at": _NULL_STR,
    },
    closed=True,
)

DOCTOR_CHECK = _object(
    {
        "check_id": _STR,
        "status": _CHECK_STATUS,
        "summary": _STR,
        "fix_hint": _STR,
        "details": _OPEN_OBJECT,
        "duration_ms": _INT,
    },
    closed=True,
)

DOCTOR_REPORT = _object(
    {
        "host_id": _NULL_STR,
        "host_name": _STR,
        "host_kind": _HOST_KIND,
        "status": _CHECK_STATUS,
        "duration_ms": _INT,
        "checks": _array(DOCTOR_CHECK),
    },
    closed=True,
)

REAP_REPORT = _object(
    {
        "dry_run": _BOOL,
        "scanned": _INT,
        "reaped": _INT,
        "failed": _INT,
        "skipped": _INT,
        "escalated": _INT,
        "candidates": _array(_OPEN_OBJECT),
        "results": _array(_OPEN_OBJECT),
    },
    closed=True,
)

SCHEMAS = {
    "ExecutionHost": EXECUTION_HOST,
    "ExecutionHostDoctorCheck": DOCTOR_CHECK,
    "ExecutionHostDoctorReport": DOCTOR_REPORT,
    "ExecutionHostReapReport": REAP_REPORT,
}
RESULTS: dict[str, dict] = {}


def _op(action, summary, request, result, *, risk="write", level=ActionLevel.INSIDE):
    return Operation(
        "execution_hosts." + action,
        "POST",
        "/api/v1/execution_hosts/" + action,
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
        "list",
        "List registered execution hosts and their latest doctor status; operator only.",
        _object(
            {
                "enabled_only": _BOOL,
                "host_kind": _HOST_KIND,
            },
            [],
            closed=True,
        ),
        _object(
            {
                "remote_execution_enabled": _BOOL,
                "hosts": _array(EXECUTION_HOST),
            },
            closed=True,
        ),
        risk="read",
        level=ActionLevel.INSIDE,
    ),
    _op(
        "upsert",
        "Register or update a named execution host (local, SSH DevBox, container runner, or recipe); operator only.",
        _object(
            {
                "name": _STR,
                "host_kind": _HOST_KIND,
                "ssh_host": _STR,
                "remote_workdir": _STR,
                "container_image": _STR,
                "recipe_config_json": _OPEN_OBJECT,
                "broker_tunnel_required": _BOOL,
                "max_concurrent_runs": _INT,
                "enabled": _BOOL,
            },
            ["name", "host_kind"],
            closed=True,
        ),
        _object({"host": EXECUTION_HOST}, closed=True),
        risk="write",
        level=ActionLevel.MACHINE,
    ),
    _op(
        "delete",
        "Delete a registered execution host when no active unreaped instances remain; operator only.",
        _object({"host": _STR}, ["host"], closed=True),
        _object({"deleted": _BOOL}, closed=True),
        risk="write",
        level=ActionLevel.MACHINE,
    ),
    _op(
        "doctor",
        "Run 6-point remote execution diagnostics (SSH, toolchain, Broker tunnel, disk, hooks, orphans); operator only.",
        _object(
            {
                "host": _STR,
                "project_id": _STR,
                "persist": _BOOL,
            },
            [],
            closed=True,
        ),
        DOCTOR_REPORT,
        risk="read",
        level=ActionLevel.INSIDE,
    ),
    _op(
        "reap_orphans",
        "Scan and reap orphaned remote workspace environment instances (supports dry_run); operator only.",
        _object(
            {
                "host": _STR,
                "stale_minutes": _INT,
                "dry_run": _BOOL,
                "force": _BOOL,
                "limit": _INT,
            },
            [],
            closed=True,
        ),
        REAP_REPORT,
        risk="write",
        level=ActionLevel.MACHINE,
    ),
)


async def run(server, operation, arguments, principal, headers):
    del server, principal, headers
    action = operation.operation_id.rsplit(".", 1)[1]
    try:
        if action == "list":
            hosts = await db_execution_hosts.list_hosts(
                enabled_only=bool(arguments.get("enabled_only", False)),
                host_kind=arguments.get("host_kind"),
            )
            remote_enabled = await db_execution_hosts.is_remote_execution_enabled()
            return {"remote_execution_enabled": remote_enabled, "hosts": hosts}

        if action == "upsert":
            host_kind = str(arguments["host_kind"])
            ssh_host = str(arguments.get("ssh_host") or "").strip()
            remote_workdir = str(arguments.get("remote_workdir") or "").strip()
            container_image = str(arguments.get("container_image") or "").strip()

            if host_kind == "ssh_devbox" or ssh_host:
                env_provider.validate_ssh_host(ssh_host)
                env_provider.parse_ssh_transport_options(arguments.get("recipe_config_json"))
            if host_kind == "container_runner":
                env_provider.validate_container_image(container_image)
            if remote_workdir:
                remote_workdir = env_provider.validate_remote_workdir(remote_workdir)

            saved = await db_execution_hosts.upsert_host(
                name=arguments["name"],
                host_kind=host_kind,
                ssh_host=ssh_host,
                remote_workdir=remote_workdir,
                container_image=container_image,
                recipe_config_json=arguments.get("recipe_config_json"),
                broker_tunnel_required=bool(arguments.get("broker_tunnel_required", True)),
                max_concurrent_runs=int(
                    arguments.get("max_concurrent_runs", db_execution_hosts.DEFAULT_MAX_CONCURRENT_RUNS)
                ),
                enabled=bool(arguments.get("enabled", True)),
            )
            return {"host": saved}

        if action == "delete":
            existing = await db_execution_hosts.get_host(arguments["host"])
            deleted = await db_execution_hosts.delete_host(arguments["host"])
            if not deleted:
                raise PublicOpError(ErrorCode.NOT_FOUND, f"execution host not found: {arguments['host']!r}")
            if existing is not None:
                from .. import remote_worktree as _remote_worktree

                mgr = _remote_worktree.get_port_forward_manager()
                await mgr.stop_for_host(str(existing.get("host_id") or ""))
                await mgr.stop_for_host(str(existing.get("name") or ""))
            return {"deleted": True}

        if action == "doctor":
            project_id = arguments.get("project_id")
            project_work_dir = None
            if project_id:
                project = await db_projects.get_project(project_id)
                if project is None:
                    raise PublicOpError(ErrorCode.NOT_FOUND, "project not found")
                project_work_dir = str(project.get("work_dir") or "")
            return await env_doctor.run_env_doctor(
                host_ref=arguments.get("host"),
                project_id=project_id,
                project_work_dir=project_work_dir,
                persist=bool(arguments.get("persist", True)),
            )

        if action == "reap_orphans":
            host_ref = arguments.get("host")
            host_id = None
            if host_ref:
                host_row = await db_execution_hosts.get_host(host_ref)
                if host_row is None:
                    raise PublicOpError(ErrorCode.NOT_FOUND, f"execution host not found: {host_ref!r}")
                host_id = host_row["host_id"]
            report = await env_reaper.reap_orphan_instances(
                host_id=host_id,
                stale_minutes=arguments.get("stale_minutes"),
                trigger_reason="operator_manual",
                dry_run=bool(arguments.get("dry_run", False)),
                force=bool(arguments.get("force", False)),
                limit=int(arguments.get("limit", 100)),
            )
            if not bool(arguments.get("dry_run", False)):
                await db_execution_hosts.reconcile_host_run_slots(host_id=host_id)
            report.setdefault("candidates", [])
            return report
    except PublicOpError:
        raise
    except remote_exec.RemoteHostNotFoundError as exc:
        raise PublicOpError(ErrorCode.NOT_FOUND, str(exc)) from None
    except remote_exec.RemoteHostCapacityError as exc:
        raise PublicOpError(
            ErrorCode.CONFLICT,
            str(exc),
            details={
                "reason": exc.code,
                "host_id": exc.host_id,
                "host_name": exc.host_name,
                "active_runs": exc.active_runs,
                "max_concurrent_runs": exc.max_concurrent_runs,
            },
        ) from None
    except (env_provider.EnvProviderError, remote_exec.RemoteExecutionError, ValueError) as exc:
        raise PublicOpError(ErrorCode.INVALID, str(exc)) from None

    raise PublicOpError(ErrorCode.NOT_FOUND, f"unknown execution_hosts action: {action}")
