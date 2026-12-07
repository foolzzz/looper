"""Operator-only switch of the default Manager's optional shell sandbox, and the domains its shell may reach."""

import asyncio

from .. import chat_settings, manager_shell_sandbox
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _STR, _array, _object
from ..ops import ErrorCode, OpError

VIEW = _object({"enabled": _BOOL, "allowed_domains": _array(_STR),
                "work_dir_isolated": {"type": ["boolean", "null"]}, "work_dir_problem": {"type": ["string", "null"]}},
               closed=True)
RESULTS = {}
OPERATIONS = (
    Operation("manager_shell_sandbox.get", "POST", "/api/v1/manager_shell_sandbox/get",
              "Read the default Manager's shell sandbox setting.",
              "Read the default Manager's shell sandbox setting. It is disabled by default.",
              _object({}, closed=True), VIEW, operator_only=True,
              level=ActionLevel.INSIDE),  # reads only Looper's own sandbox setting
    Operation("manager_shell_sandbox.update", "POST", "/api/v1/manager_shell_sandbox/update",
              "Set the default Manager's shell sandbox.",
              "Set the default Manager's shell sandbox. On, its Claude Code shell runs inside Claude Code's sandbox "
              "from the next message, and a turn that cannot be sandboxed or checked is refused. allowed_domains "
              "replaces the domains the sandboxed shell may reach (\"*\", the default, means every domain; Looper's "
              "own service stays unreachable). An omitted field stays; null restores its default.",
              _object({"enabled": {"type": ["boolean", "null"]},
                       "allowed_domains": {**_array(_STR), "type": ["array", "null"]}}, [], closed=True),
              VIEW, risk="high", confirms=True, operator_only=True,
              level=ActionLevel.INSIDE),  # stores only Looper's sandbox setting; sends nothing outside
)


def _changes(arguments):
    if (domains := arguments.get("allowed_domains")) is not None:
        try:
            chat_settings.checked_shell_sandbox_domains(domains)
        except ValueError as exc:
            raise OpError(ErrorCode.INVALID, str(exc)) from None
    return arguments


async def impact(server, operation, arguments, principal, headers):
    if operation.operation_id != "manager_shell_sandbox.update":
        return None
    changes = _changes(arguments)
    stored = ", ".join(f"{name} = {'built-in default' if value is None else value}" for name, value in changes.items())
    return (f"Change the default Manager's shell sandbox ({stored or 'nothing'})? On, its shell cannot reach Looper's "
            "service or read credentials, and can write only in its working and temporary directories; off, its shell "
            "runs without a sandbox.")


async def run(server, operation, arguments, principal, headers):
    if operation.operation_id == "manager_shell_sandbox.get":
        return await asyncio.to_thread(manager_shell_sandbox.view)
    await chat_settings.update_manager_shell_sandbox(_changes(arguments))
    return await asyncio.to_thread(manager_shell_sandbox.view)
