"""Scenario Manager definitions and task templates, using the existing service invariants."""

from .. import managers_api
from ..api_v1 import Operation, _array, _object, _STR, _NULL_STR, _INT, _BOOL
from ..ops import OPERATOR, SELF
from ..ops.config import answered
from ..ops.service import _plain

ORDER = 10


def _enum(*values):
    return {"type": "string", "enum": list(values)}


_ID = {"type": "string", "minLength": 1}
_INPUT_FIELDS = {"key": _STR, "label": _STR, "kind": _enum("text", "url"),
                 "required": _BOOL, "pattern": _STR, "hint": _STR}
_PROFILES = _object({role: _STR for role in ("planner", "worker", "reviewer")}, [], closed=True)
_TEMPLATE_FIELDS = {
    "name": _STR, "description": _STR, "project_id": _NULL_STR, "work_dir": _STR,
    "workspace_mode": {"type": ["string", "null"], "enum": ["worktree", "in_place", None]},
    "requirement": _STR, "planner_instructions": _STR, "profiles": _PROFILES,
    "role_templates": _array(_STR), "inputs": _array(_object(_INPUT_FIELDS)),
}
TASK_TEMPLATE = _object({"key": _STR, **_TEMPLATE_FIELDS, "updated_at": _STR})
_MANAGER_FIELDS = {
    "name": _STR, "description": _STR, "system_prompt": _NULL_STR, "profile_id": _NULL_STR,
    "tools": _enum("all", "tasks"), "task_scope": _enum("all", "own", "projects"),
    "scope_project_ids": {"type": "array", "items": _ID, "maxItems": 20,
                          "description": "With task_scope projects: the ids of the projects this Manager works in."},
    "task_policy": _enum("free", "templates_only"), "enabled": _BOOL,
    "idle_timeout_seconds": {"type": "integer", "anyOf": [{"const": 0}, {"minimum": 60, "maximum": 86400}]},
    "routing_aliases": {"type": "array", "items": _ID, "maxItems": 12,
                        "description": "Short unique aliases for explicit #alias or /as <alias> routing."},
    "routing_hint": {"type": "string", "maxLength": 300,
                     "description": "Single-line routing hint describing which messages this Manager handles."},
    "routing_mode": _enum("global", "explicit_only", "off"),
    "access_scope": _enum("operator_only", "all_admitted"),
    "default_scope_id": {**_NULL_STR,
                         "description": "Default capability set id for non-operator global-routed sessions (cannot be full or legacy)."},
    "routing_priority": {"type": "integer", "minimum": 0, "maximum": 1000},
}
_VIEW_FIELDS = {
    "id": _STR, **_MANAGER_FIELDS, "builtin": _BOOL, "profile_name": _NULL_STR,
    "templates": _array(TASK_TEMPLATE), "revision": _INT, "created_at": _STR, "updated_at": _STR,
}
MANAGER_VIEW = _object({**_VIEW_FIELDS, "archived": _BOOL,
    "state": _object({"running": _BOOL, "busy": _BOOL, "healthy": _BOOL, "sync": _enum("ok", "pending"),
                      "sync_error": _STR}, ["running", "busy", "healthy", "sync"]),
    "spend": _object({"today_usd": {"type": "number"}, "last_7d_usd": {"type": "number"}, "runs_today": _INT,
                      "cost_status": {"type": "string", "enum": ["known", "unknown"]}, "unpriced_runs": _INT}),
}, list(_VIEW_FIELDS))
MANAGERS = _object({"managers": _array(MANAGER_VIEW), "max_enabled": _INT})
_PATCH_FIELDS = {**_MANAGER_FIELDS, "archived": _BOOL}
_PATCH = {**_object(_PATCH_FIELDS, [], closed=True),
          "anyOf": [{"required": [field]} for field in _PATCH_FIELDS]}
# The service supplies omitted template/input defaults, just as the dashboard does today.
_TEMPLATE_REQUEST = {**_TEMPLATE_FIELDS, "inputs": _array(_object(_INPUT_FIELDS, ["key", "label"], closed=True))}


def _op(name, summary, request, result, *, risk="high", client_confirm=SELF):
    return Operation(name, "POST", "/api/v1/" + name.replace(".", "/"), summary, summary,
                     request, result, risk=risk, confirms=risk == "high", client_confirm=client_confirm)


OPERATIONS = (
    _op("managers.list", "List Managers with task templates, live synchronization state and spend.",
        _object({}, closed=True), MANAGERS, risk="read"),
    _op("managers.create", "Create a scenario Manager definition.",
        _object({"key": _STR, **_MANAGER_FIELDS}, ["key", "name", "system_prompt"], closed=True),
        _object({"manager": MANAGER_VIEW}), client_confirm=OPERATOR()),
    _op("managers.update", "Change the given fields of a Manager definition.",
        _object({"manager_id": _ID, "fields": _PATCH}, closed=True), _object({"manager": MANAGER_VIEW}),
        client_confirm=OPERATOR()),
    _op("managers.delete", "Retire a scenario Manager without tasks or bots.",
        _object({"manager_id": _ID, "reassign_dependents": _BOOL}, ["manager_id"], closed=True), MANAGERS),
    _op("manager_templates.put", "Create or replace a Manager's task template.",
        _object({"manager_id": _ID, "key": _STR, **_TEMPLATE_REQUEST},
                ["manager_id", "key", "name"], closed=True), MANAGERS, client_confirm=OPERATOR()),
    _op("manager_templates.delete", "Delete a Manager's task template.",
        _object({"manager_id": _ID, "key": _STR}, closed=True), MANAGERS),
)
RESULTS = {}


async def impact(server, operation, arguments, principal, headers, confirmation=None):
    name = operation.operation_id
    if name == "managers.create":
        return (f"Create Manager manager-{arguments['key']} with the supplied definition? "
                f"enabled={arguments.get('enabled', True)}, tools={arguments.get('tools', 'tasks')}, "
                f"task_scope={arguments.get('task_scope', 'own')}, "
                + (f"scope_project_ids={arguments['scope_project_ids']}, " if "scope_project_ids" in arguments else "")
                + f"task_policy={arguments.get('task_policy', 'free')}. "
                "When enabled it can receive messages using the supplied prompt and profile.")
    manager_id = arguments["manager_id"]
    if name == "managers.update":
        fields = arguments["fields"]
        changes = ", ".join(f"{key}={fields[key]}" if key in ("tools", "task_scope", "task_policy", "enabled", "profile_id", "scope_project_ids")
                            else key for key in sorted(fields))
        open_chats = []
        if fields.get("tools") == "all":
            open_chats = await managers_api.open_chats(manager_id)
            if confirmation is not None:
                confirmation["open_chats"] = open_chats
        if open_chats:
            chats = ", ".join(f"{channel}/{chat}" for channel, chat in open_chats)
            return (f"{len(open_chats)} chats are open to everyone; anyone in them can then reach a Manager with all tools. "
                    f"Open chats: {chats}. Change Manager {manager_id} fields: {changes}? "
                    "This Manager can run commands on this machine.")
        if fields.get("access_scope") == "all_admitted":
            from ...db import managers as db_managers

            current_row = await db_managers.get_manager(manager_id)
            if current_row is not None and current_row.get("access_scope") != "all_admitted":
                return (
                    f"Widen Manager {manager_id} access_scope to all_admitted? "
                    "Admitted non-operator senders in global-router chats will be able to reach this Manager "
                    "within the intersection of its default_scope_id and each chat's scope_cap_id."
                )
        if principal.kind == "operator":
            return None
        return (f"Change Manager {manager_id} fields: {changes}? "
                "The supplied definition, tool/task permissions and enabled state apply to its runtime; "
                "existing tasks and threads keep their attribution.")
    if name == "managers.delete":
        if arguments.get("reassign_dependents"):
            return (f"Retire disabled Manager {manager_id}, stop its runtime, remove its task templates and chat bindings, "
                    "and reassign its historical tasks and schedules (disabled) to the default Digital Employee? "
                    "Its key stays reserved; active tasks or channel bots still block deletion.")
        return (f"Retire Manager {manager_id}, stop its runtime and remove all its task templates? "
                "Its key stays reserved and existing threads keep their owner; tasks or bots block deletion.")
    key = arguments["key"]
    action = "Replace or create" if name == "manager_templates.put" else "Delete"
    return (f"{action} task template {key!r} on Manager {manager_id}? "
            "This changes its future task creation; tasks already created retain their saved configuration.")


async def run(server, operation, arguments, principal, headers, confirmation=None):
    name = operation.operation_id
    if name == "managers.list":
        return _plain(await answered(managers_api.managers_view(
            extra=server._managers.state if server._managers else None)))
    if name == "managers.create":
        return await answered(managers_api.create_manager(arguments))
    manager_id = arguments["manager_id"]
    if name == "managers.update":
        return await answered(managers_api.update_manager(manager_id, arguments["fields"],
            expected_open_chats=(confirmation or {}).get("open_chats")))
    if name == "managers.delete":
        return await answered(managers_api.delete_manager(
            manager_id,
            fleet=server._managers,
            reassign_dependents=bool(arguments.get("reassign_dependents", False)),
        ))
    if name == "manager_templates.put":
        return await answered(managers_api.put_template(manager_id, arguments["key"],
                              {k: v for k, v in arguments.items() if k not in ("manager_id", "key")}))
    return await answered(managers_api.delete_template(manager_id, arguments["key"]))
