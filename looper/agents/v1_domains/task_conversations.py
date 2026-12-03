"""Operator-only controls for work-mode draft creation."""

from .. import task_conversations_settings as settings
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _object

_MAX = {"type": "integer", "minimum": 1, "maximum": 20}
_SERVERS = {"type": "array", "maxItems": settings.MAX_MANAGER_MCP, "uniqueItems": True,
            "items": {"type": "string", "pattern": settings.MCP_NAME.pattern}}
VIEW = _object({"enabled": _BOOL, "manager_answers": _BOOL, "max_resident": _MAX, "manager_mcp": _SERVERS},
               closed=True)
RESULTS = {}
OPERATIONS = (
    Operation("task_conversations.get", "POST", "/api/v1/task_conversations/get",
              "Read the work-mode setting.",
              "Read the work-mode setting. It is enabled by default; an explicit false turns it off. Operator-only.",
              _object({}, closed=True), VIEW, risk="read", operator_only=True,
              level=ActionLevel.INSIDE),  # reads only Looper's own setting
    Operation("task_conversations.update", "POST", "/api/v1/task_conversations/update",
              "Set the work-mode setting.",
              "Set the work-mode setting. On, the dashboard can create draft tasks; nothing else changes yet. "
              "manager_answers (default off) is a separate switch: on, a message to a task is answered by the task Manager "
              "instead of being refused. Max resident sets the task Manager process cap (1–20). "
              "manager_mcp lists the names of your own MCP servers (user scope only) the task Manager's "
              "direct session may load beside Looper's; it loads no others, and a name that is not configured "
              "stops it from starting. Null restores defaults: enabled, off, 6 and none.",
              _object({"enabled": {"type": ["boolean", "null"]},
                       "manager_answers": {"type": ["boolean", "null"]},
                       "max_resident": {**_MAX, "type": ["integer", "null"]},
                       "manager_mcp": {**_SERVERS, "type": ["array", "null"]}}, [], closed=True), VIEW,
              risk="high", confirms=True, operator_only=True,
              level=ActionLevel.INSIDE),  # changes only Looper's own setting
)


async def impact(server, operation, arguments, principal, headers):
    if operation.operation_id != "task_conversations.update":
        return None
    changes = []
    if "enabled" in arguments:
        value = settings.DEFAULT_ENABLED if arguments["enabled"] is None else arguments["enabled"]
        changes.append(f"Set {settings.KEY} to {str(value).lower()}? "
                       "On, the dashboard can create draft tasks; nothing else changes yet.")
    if "manager_answers" in arguments:
        value = False if arguments["manager_answers"] is None else arguments["manager_answers"]
        changes.append(f"Set {settings.MANAGER_ANSWERS_KEY} to {str(value).lower()}? "
                       "On, a message to a task starts a task Manager process that calls a model.")
    if "max_resident" in arguments:
        value = settings.DEFAULT_MAX_RESIDENT if arguments["max_resident"] is None else arguments["max_resident"]
        changes.append(f"Set {settings.MAX_RESIDENT_KEY} to {value}?")
    if "manager_mcp" in arguments:
        names = arguments["manager_mcp"] or []
        changes.append(f"Set {settings.MANAGER_MCP_KEY} to [{', '.join(names)}]? The task Manager's direct session "
                       "will load these MCP servers of yours, with the permissions they hold, besides Looper's own.")
    return " ".join(changes)


async def run(server, operation, arguments, principal, headers):
    if operation.operation_id == "task_conversations.get":
        return settings.view()
    return await settings.update(**{"value" if key == "enabled" else key: value
                                    for key, value in arguments.items()})
