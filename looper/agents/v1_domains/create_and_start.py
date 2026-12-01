"""Operator-only switch of the Manager's create-and-start, separate from agent-accessible chat settings."""

from .. import chat_settings
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _object

VIEW = _object({"enabled": _BOOL}, closed=True)
RESULTS = {}
OPERATIONS = (
    Operation("create_and_start.get", "POST", "/api/v1/create_and_start/get",
              "Read the Manager create-and-start setting.",
              "Read the Manager create-and-start setting. It is disabled by default.",
              _object({}, closed=True), VIEW, operator_only=True,
              level=ActionLevel.INSIDE),  # reads only Looper's own setting
    Operation("create_and_start.update", "POST", "/api/v1/create_and_start/update",
              "Set the Manager create-and-start setting.",
              "Set the Manager create-and-start setting. It says whether the Manager starts a task it creates for the "
              "operator's clear request. Null restores the disabled default.",
              _object({"enabled": {"type": ["boolean", "null"]}}, closed=True), VIEW,
              risk="high", confirms=True, operator_only=True,
              level=ActionLevel.INSIDE),  # changes only how Looper's own Manager creates tasks
)


async def impact(server, operation, arguments, principal, headers):
    if operation.operation_id != "create_and_start.update":
        return None
    value = arguments["enabled"]
    enabled = chat_settings.DEFAULT_CREATE_AND_START_ENABLED if value is None else value
    return (f"Set {chat_settings.CREATE_AND_START_KEY} to {str(enabled).lower()}"
            f"{' (built-in default)' if value is None else ''}? "
            "While on, the Manager starts a task it creates for your clear request in the same turn, without asking.")


async def run(server, operation, arguments, principal, headers):
    if operation.operation_id == "create_and_start.get":
        return chat_settings.create_and_start_view()
    return await chat_settings.update_create_and_start(arguments["enabled"])
