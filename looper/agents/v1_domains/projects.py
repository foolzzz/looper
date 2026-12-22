"""Full project administration and typed results for the existing compact operations."""

from ...db import projects as db_projects
from .. import projects as core
from ..api_v1 import Operation, _array, _object, _STR, _NULL_STR, _INT, _BOOL, _summary
from ..ops import OPERATOR, SELF, Call, ErrorCode, OpError, Turn
from ..ops.config import _deleting_project, answered, directory_change_impact, project_named
from ..project_execution import (ADVISOR_BUDGETS, ADVISOR_COUNTS, ADVISOR_FIELDS, FIELDS, ROOM_LIMITS,
                                 SUBAGENT_BUDGETS, SUBAGENT_COUNTS, SUBAGENT_FIELDS)


def _choice(*values):
    return {"type": ["string", "null"], "enum": [*values, None]}


# Enumerate the stored execution columns once; input compatibility is derived below.
EXECUTION = {
    "task_budget_usd": {"type": ["number", "null"]},
    "room_consult_budget_usd": {"type": ["number", "null"]},
    **dict.fromkeys((*ADVISOR_BUDGETS, *SUBAGENT_BUDGETS), {"type": ["number", "null"]}),
    **dict.fromkeys(("supervise_interval_seconds", "max_step_retries", "role_text_max_chars",
                     "gate_reminder_hours", *ROOM_LIMITS, *ADVISOR_COUNTS, *SUBAGENT_COUNTS), {"type": ["integer", "null"]}),
    "task_budget_action": _choice("wrap_up", "fail", "ask"), "review_policy": _choice("planner", "all"),
    "step_workspaces": _choice("shared", "worktree"), "task_workspaces": _choice("in_place", "worktree"),
    **dict.fromkeys(("planner_roles", "wait_commands", "user_gates", "agent_room", "operator_notes", "vault",
                    "dependency_conditions", "advisor", "subagents", "memory_lessons"),
                    _choice("off", "on")),
    **dict.fromkeys(("workspace_links", "verification_paths", "advisor_internal_domains"),
                    {"type": ["array", "null"], "items": _STR}),
    "advisor_fallback_profile": {"type": ["string", "null"]},
    "distill_lessons": {"type": "string", "enum": ["off", "draft", "write"]},
}
assert set(EXECUTION) == set(FIELDS)
ACCEPTANCE_CHECKS = {"type": "string", "enum": ["local", "network"]}
PROJECT = _object({"project_id": _STR, "name": _STR, "description": _STR, "work_dir": _STR,
    "default_workflow": _NULL_STR,
    "background": _STR, "created_at": _STR, "updated_at": _STR,
    "task_count": _INT, "active_count": _INT, "schedule_count": _INT, **EXECUTION})
PROJECT["required"] = [name for name in PROJECT["required"] if name not in (*SUBAGENT_FIELDS, "memory_lessons")]
PROJECT["properties"]["acceptance_checks"] = ACCEPTANCE_CHECKS
PROJECT["properties"]["sandbox_exemption"] = {"type": "string", "enum": ["exempt"]}
PROJECT["properties"]["sandbox_exemption_reason"] = _STR
PROJECT["properties"]["knowledge_dir"] = _NULL_STR
PROJECT["properties"]["default_manager_id"] = _NULL_STR
PROJECT["properties"]["default_manager_name"] = _NULL_STR
INPUT_EXECUTION = {}
for field, schema in EXECUTION.items():
    if field in ("task_budget_usd", "room_consult_budget_usd"):
        schema = {"type": ["number", "string", "null"]}
    elif field == "distill_lessons":
        schema = {"type": ["string", "boolean", "null"],
                  "enum": ["off", "draft", "write", "", True, False, None],
                  "description": "Lessons mode; true maps to write, false, null and empty string map to off."}
    elif field != "memory_lessons" and ("enum" in schema or field in ("workspace_links", "verification_paths")):
        schema = {"anyOf": [schema, {"const": ""}]}
    INPUT_EXECUTION[field] = schema
PATCH_FIELDS = {"name": _STR, "description": _STR, "work_dir": _STR, "background": _STR,
                "default_workflow": _NULL_STR, "default_manager_id": _NULL_STR, "knowledge_dir": _NULL_STR,
                **INPUT_EXECUTION}
PATCH = {**_object(PATCH_FIELDS, [], closed=True), "minProperties": 1}
PROJECT_RESULT = _object({"project": PROJECT})
DELETED = _object({"deleted": _STR})
MOVED = _object({"project": PROJECT, "old_dir": _STR, "new_dir": _STR, "link_old": _BOOL,
    "repairs": _array(_object({"repository": _STR, "ok": _BOOL, "output": _STR})),
    "notes": _object({"moved": _BOOL, "from": _STR, "to": _STR, "reason": _STR}, required=("moved",))})
# The Manager's compact project leaves out the advisor's settings while the project's advisor is off (the advisor
# RFC, section 13: what the model sees stays as it was).
COMPACT_PROJECT = _object({key: value for key, value in PROJECT["properties"].items() if key != "knowledge_dir"}, [name for name in PROJECT["properties"] if name not in (*ADVISOR_FIELDS, *SUBAGENT_FIELDS, "acceptance_checks", "memory_lessons", "knowledge_dir", "default_manager_id", "default_manager_name", "sandbox_exemption", "sandbox_exemption_reason")])
COMPACT_PROJECT_RESULT = _object({"project": COMPACT_PROJECT})
COMPACT_MOVED = {**MOVED, "properties": {**MOVED["properties"], "project": COMPACT_PROJECT}}
MOVE_PREVIEW = _object({"old_dir": _STR, "new_dir": _STR, "impact": _STR, "move_version": _STR})
MOVE_REQUEST = {"project": _STR, "to": _STR, "link_old": _BOOL}
SCHEMAS = {"Project": PROJECT, "ProjectExecution": _object(EXECUTION, [field for field in EXECUTION if field not in (*SUBAGENT_FIELDS, "memory_lessons")]), "ProjectPatch": PATCH}
RESULTS = {
    # The compact Manager list omits the root when unset to preserve its model-visible result.
    "projects.list": _object({"projects": _array(_object({"project": _STR, "work_dir": _NULL_STR,
        "tasks": _INT, "active_tasks": _INT, "schedules": _INT, "background": _NULL_STR,
        "dependency_conditions": _choice("off", "on")})),
        "projects_root": _STR}, ["projects"]),
    **dict.fromkeys(("projects.get", "projects.create", "projects.update"), COMPACT_PROJECT_RESULT),
    "projects.delete": DELETED,
    "projects.move": COMPACT_MOVED,
}


def _op(action, request, result, risk, *, client_confirm=SELF):
    description = f"{action.capitalize()} projects." if action == "list" else f"{action.capitalize()} a project."
    if action == "delete":
        description = ("Delete a project with its tasks and schedules, stopping its running tasks first "
                       "(the user confirms first).")
    if action == "move_dir":
        description = ("Move a project's directory and files, rewriting schedule directories and preserving the old "
                       "path as a symbolic link by default; refuses active work and asks clients to confirm first.")
    if action == "preview_delete":
        description = "Preview deleting a project and its Manager-scope impact without changing anything."
    if action == "preview_move_dir":
        description = "Preview a project's directory move and its confirmation impact without moving files."
    return Operation(f"project_admin.{action}", "POST", f"/api/v1/project_admin/{action}",
                     _summary(description), description, request, result, risk=risk,
                     confirms=risk == "high" or action == "update", client_confirm=client_confirm)


OPERATIONS = (
    _op("list", _object({}, closed=True), _object({"projects": _array(PROJECT), "projects_root": _STR}), "read"),
    _op("create", _object(PATCH_FIELDS, ["name"], closed=True), PROJECT_RESULT, "write",
        client_confirm=OPERATOR("background")),
    _op("update", _object({"project_id": _STR, "fields": PATCH}, closed=True), PROJECT_RESULT, "write",
        client_confirm=OPERATOR("background")),
    _op("delete", _object({"project_id": _STR}, closed=True), DELETED, "high"),
    _op("preview_delete", _object({"project_id": _STR}, closed=True), _object({"impact": _STR}), "read"),
    _op("preview_move_dir", _object(MOVE_REQUEST, ["project"], closed=True), MOVE_PREVIEW, "read"),
    _op("move_dir", _object({**MOVE_REQUEST, "move_version": _STR}, ["project"], closed=True), MOVED, "high"),
)


async def _move_project(arguments):
    if arguments.get("_move_project_id"):
        return await answered(core._existing_project(arguments["_move_project_id"]))
    project = await db_projects.get_project(arguments["project"])
    return project if project is not None else await project_named(arguments["project"])


async def impact(server, operation, arguments, principal, headers, confirmation=None):
    if operation.operation_id == "project_admin.move_dir":
        project = await _move_project(arguments)
        move = await core.preview_project_move(project, arguments)
        arguments["_move_project_id"] = project["id"]
        arguments["_move_version"] = (move.version if principal.kind == "client" else
                                      arguments.get("move_version", move.version))
        return core.project_move_impact(project, move)
    if operation.operation_id == "project_admin.update":
        if "work_dir" not in arguments["fields"]:
            return None
        project = await answered(core._existing_project(arguments["project_id"]))
        change = await answered(core.directory_change(project, arguments["fields"]["work_dir"]))
        # Bind even an empty preview; execution rechecks it after taking the project lock.
        if change.old != change.new:
            if confirmation is not None:
                confirmation["directory_version"] = change.version
            else:
                arguments["_directory_version"] = change.version
        if not change.schedules:
            return None
        return directory_change_impact(project, change, arguments["fields"])
    if operation.operation_id not in ("project_admin.delete", "project_admin.preview_delete"):
        return None
    project = await answered(core.deletable_project(arguments["project_id"]))
    # Use the compact operation's impact and occupancy checks without changing its Tool contract.
    return await _deleting_project(Call({"action": "delete", "project": project["name"]}, Turn(None, None), None))


def _input_fields(fields):
    fields = dict(fields)
    # Only budgets accept numeric strings; the core retains range/precision validation.
    for field in ("task_budget_usd", "room_consult_budget_usd"):
        if isinstance(fields.get(field), str) and fields[field] != "":
            try:
                fields[field] = float(fields[field])
            except ValueError:
                raise OpError(ErrorCode.INVALID, f"{field} must be a number of US dollars") from None
    return fields


async def run(server, operation, arguments, principal, headers, confirmation=None):
    action = operation.operation_id.rsplit(".", 1)[1]
    if action == "list":
        return await core.list_projects(include_knowledge_dir=True)
    if action == "create":
        return {"project": await answered(core.create_project(_input_fields(arguments), include_knowledge_dir=True))}
    if action == "preview_delete":
        return {"impact": await impact(server, operation, arguments, principal, headers)}
    if action == "preview_move_dir":
        project = await _move_project(arguments)
        move = await core.preview_project_move(project, arguments)
        return {"old_dir": move.old, "new_dir": move.new, "impact": core.project_move_impact(project, move),
                "move_version": move.version}
    if action == "move_dir":
        project = await _move_project(arguments)
        result = await core.move_project_dir(project["id"], arguments,
            expected_move_version=arguments.get("_move_version", arguments.get("move_version")))
        result["project"] = core.project_view(await core._existing_project(project["id"]), include_knowledge_dir=True)
        return result
    project_id = arguments["project_id"]
    if action == "delete":
        return await answered(core.delete_project(
            project_id, server._supervisor.bus, server._web_adapter._address, server._runtime_root,
            task_router=server._task_router))
    fields = _input_fields(arguments["fields"])
    try:
        normalized = core._project_fields(fields, update=True)
    except core.RequestError as exc:
        raise OpError(ErrorCode.INVALID, str(exc)) from None
    changes = {key: value for key, value in normalized.items() if key != "execution"}
    changes.update(normalized.get("execution", {}))
    before = core.project_view(await answered(core._existing_project(project_id)), include_knowledge_dir=True)
    # A confirmed directory update must reach the version check even if another writer set the same target.
    directory_version = (confirmation or {}).get("directory_version", arguments.get("_directory_version"))
    if directory_version is None and (
            not changes or all(before.get(key) == value for key, value in changes.items())):
        raise OpError(ErrorCode.INVALID, "give at least one changed project field")
    return {"project": await answered(core.update_project(
        project_id, fields, expected_directory_version=directory_version, include_knowledge_dir=True))}
