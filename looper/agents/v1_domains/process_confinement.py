"""Operator-only process-confinement mode and per-project exemption.

The mode is stored and reported. This version does not apply it to a launch.
"""
from ...db import projects, system_settings
from ...db.connection import get_pool
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _NULL_STR, _STR, _array, _object
from ..ops import ErrorCode, OpError
from ..process_confinement import (
    DEFAULT_MODE, MODE_KEY, ConfinementError, ConfinementMode, host_status, parse_mode, policy_view,
)

_MODE = {"type": "string", "enum": ["enforced", "off"]}
_NULL_MODE = {"type": ["string", "null"], "enum": ["enforced", "off", None]}
_EXEMPTION = {"type": ["string", "null"], "enum": ["exempt", None]}
_HOST = _object({"platform": _STR, "mechanism": _STR, "self_check": _STR, "detail": _STR}, closed=True)
_POLICY = _object({"keychain": _STR, "dev_credentials": _STR, "linux": _STR, "docker_socket": _STR,
                   "work_dir_overlap": _STR, "applied_to_launches": _BOOL}, closed=True)
_MODE_VIEW = _object({
    "mode": _MODE, "source": {"type": "string", "enum": ["default", "stored"]}, "host": _HOST,
    "exempt_projects": _array(_object({"project_id": _STR, "name": _STR, "reason": _STR}, closed=True)),
    "policy": _POLICY,
}, closed=True)
_PROJECT_VIEW = _object({"project_id": _STR, "exemption": _EXEMPTION, "reason": _NULL_STR}, closed=True)
RESULTS = {}
OPERATIONS = (
    Operation("process_confinement.get", "POST", "/api/v1/process_confinement/get",
              "Read the process confinement mode.",
              "Read the process confinement mode. Off is the default, and launches are not confined in this version. "
              "The result includes the mode source, the host mechanism, and project exemptions.",
              _object({}, closed=True), _MODE_VIEW, risk="read", operator_only=True,
              level=ActionLevel.INSIDE),
    Operation("process_confinement.update", "POST", "/api/v1/process_confinement/update",
              "Store the process confinement mode.",
              "Store the process confinement mode. Off is the default and leaves launches unchanged. "
              "Enforced is stored for a later release that applies the host policy. Null restores the built-in default.",
              _object({"mode": _NULL_MODE}, closed=True), _MODE_VIEW, risk="high", confirms=True, operator_only=True,
              level=ActionLevel.MACHINE),
    Operation("project_sandbox.get", "POST", "/api/v1/project_sandbox/get",
              "Read a project's process confinement exemption.",
              "Read a project's process confinement exemption. Null means the project follows the global mode.",
              _object({"project_id": _STR}, closed=True), _PROJECT_VIEW, risk="read", operator_only=True,
              level=ActionLevel.INSIDE),
    Operation("project_sandbox.update", "POST", "/api/v1/project_sandbox/update",
              "Set or clear a project's process confinement exemption.",
              "Set or clear a project's process confinement exemption. An exemption requires a reason and is visible "
              "on the project. Null clears it.",
              _object({"project_id": _STR, "exemption": _EXEMPTION, "reason": _NULL_STR}, closed=True),
              _PROJECT_VIEW, risk="high", confirms=True, operator_only=True,
              level=ActionLevel.MACHINE),
)


def _checked_reason(exemption: str | None, reason: str | None) -> str | None:
    if exemption is None:
        if reason is not None:
            raise OpError(ErrorCode.INVALID, "clearing an exemption takes a null reason")
        return None
    if exemption != "exempt":
        raise OpError(ErrorCode.INVALID, "exemption must be exempt or null")
    if not isinstance(reason, str) or not reason.strip() or len(reason.strip()) > 200:
        raise OpError(ErrorCode.INVALID, "reason must be 1 to 200 characters")
    return reason.strip()


async def _exempt_projects() -> list[dict[str, str]]:
    rows = await get_pool().fetch(
        "SELECT id, name, sandbox_exemption_reason FROM projects WHERE sandbox_exemption = 'exempt' "
        "ORDER BY lower(name), id")
    return [{"project_id": row["id"], "name": row["name"], "reason": row["sandbox_exemption_reason"]}
            for row in rows]


async def _mode_view() -> dict[str, object]:
    stored = await system_settings.get_settings([MODE_KEY])
    raw = stored.get(MODE_KEY)
    invalid = raw is not None and raw not in ("enforced", "off")
    mode = DEFAULT_MODE if raw is None or invalid else ConfinementMode(raw)
    host = host_status(enforced=mode is ConfinementMode.ENFORCED and not invalid)
    if invalid:
        host = {**host, "detail": "the stored mode is invalid"}
    return {"mode": mode.value, "source": "default" if MODE_KEY not in stored else "stored", "host": host,
            "exempt_projects": await _exempt_projects(), "policy": policy_view()}


async def _project_view(project_id: str) -> dict[str, str | None]:
    project = await projects.get_project(project_id)
    if project is None:
        raise OpError(ErrorCode.NOT_FOUND, "project not found")
    return {"project_id": project_id, "exemption": project.get("sandbox_exemption"),
            "reason": project.get("sandbox_exemption_reason")}


async def impact(server, operation, arguments, principal, headers):
    if operation.operation_id == "process_confinement.update":
        mode = arguments.get("mode")
        shown = "the built-in default" if mode is None else mode
        return (f"Store process confinement mode {shown}? The default is off, and this version does not confine "
                "launches.")
    if operation.operation_id == "project_sandbox.update":
        project_id = arguments["project_id"]
        if arguments.get("exemption") is None:
            return f"Clear project {project_id}'s process confinement exemption?"
        return (f"Exempt project {project_id} from process confinement? "
                f"Reason: {arguments.get('reason')}")
    return None


async def run(server, operation, arguments, principal, headers):
    if operation.operation_id == "process_confinement.get":
        return await _mode_view()
    if operation.operation_id == "process_confinement.update":
        try:
            mode = parse_mode(arguments["mode"])
        except ConfinementError as exc:
            raise OpError(ErrorCode.INVALID, exc.detail) from None
        await system_settings.put_settings({MODE_KEY: None if mode is None else mode.value})
        return await _mode_view()
    project_id = arguments["project_id"]
    if operation.operation_id == "project_sandbox.get":
        return await _project_view(project_id)
    reason = _checked_reason(arguments.get("exemption"), arguments.get("reason"))
    exemption = None if reason is None else "exempt"
    try:
        stored = await projects.set_sandbox_exemption(project_id, exemption, reason)
    except ValueError as exc:
        raise OpError(ErrorCode.INVALID, str(exc)) from None
    if not stored:
        raise OpError(ErrorCode.NOT_FOUND, "project not found")
    return await _project_view(project_id)
