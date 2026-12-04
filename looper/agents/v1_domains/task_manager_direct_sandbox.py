"""Operator-only setting: whether a runtime must give the task Manager's direct session a shell sandbox."""

from .. import chat_settings
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _object

_VALUE = {"type": "string", "enum": list(chat_settings.DIRECT_SANDBOX_VALUES)}
VIEW = _object({"value": _VALUE, "source": {"type": "string", "enum": ["default", "stored"]}, "default": _VALUE},
               closed=True)
UPDATED = _object({"value": _VALUE, "source": {"type": "string", "enum": ["default", "stored"]},
                   "default": _VALUE, "previous": _VALUE}, closed=True)
RESULTS = {}
OPERATIONS = (
    Operation("task_manager_direct_sandbox.get", "POST", "/api/v1/task_manager_direct_sandbox/get",
              "Read whether the task Manager's runtime must have a shell sandbox.",
              "Read whether the task Manager's runtime must have a shell sandbox. It says whether a runtime must "
              "provide an OS shell sandbox for the task Manager's direct session (required or not_required). Not set means not_required. Claude Code always starts sandboxed.",
              _object({}, closed=True), VIEW, operator_only=True,
              level=ActionLevel.INSIDE),  # reads only Looper's own setting
    Operation("task_manager_direct_sandbox.update", "POST", "/api/v1/task_manager_direct_sandbox/update",
              "Relaxes a security boundary: set whether the task Manager's runtime needs a shell sandbox.",
              "Relaxes a security boundary: set whether the task Manager's runtime needs a shell sandbox. "
              "required decides whether a runtime must provide an OS shell sandbox for the direct session. required refuses a profile whose runtime cannot sandbox, at save and at "
              "launch, and stops a running unsandboxed session before its next turn. not_required lets such a "
              "runtime run the task Manager with an unrestricted shell in the operator's checkout; it never "
              "turns off Claude Code's sandbox. Null removes the stored value (not_required applies).",
              _object({"value": {"type": ["string", "null"], "enum": [*chat_settings.DIRECT_SANDBOX_VALUES, None]}},
                      ["value"], closed=True),
              UPDATED, risk="high", confirms=True, operator_only=True,
              level=ActionLevel.MACHINE),  # changes whether commands run unsandboxed on this machine
)


async def impact(server, operation, arguments, principal, headers):
    if operation.operation_id != "task_manager_direct_sandbox.update":
        return None
    value = arguments["value"]
    shown = chat_settings.DEFAULT_TASK_MANAGER_DIRECT_SANDBOX if value is None else value
    return (f"Set task_manager_direct_sandbox to {shown}{' (default)' if value is None else ''}? "
            "required: a runtime without a shell sandbox cannot run the task Manager, and a running unsandboxed "
            "session stops before its next turn. not_required: such a runtime may run it with an unrestricted shell "
            "in the operator's checkout; the tool policy and MCP boundary still apply. Claude Code is unchanged.")


async def run(server, operation, arguments, principal, headers):
    if operation.operation_id == "task_manager_direct_sandbox.get":
        return chat_settings.task_manager_direct_sandbox_view()
    return await chat_settings.update_task_manager_direct_sandbox(arguments["value"])
