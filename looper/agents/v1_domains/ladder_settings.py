"""Operator-only escalation ladder settings, separate from the agent-writable project patch."""

from ...db import projects
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _object, _STR
from ..ops import ErrorCode, OpError
from ..project_execution import ladder_mode, ladder_repeat, ladder_strong_profile

_FIELDS = {
    "ladder": {"type": ["string", "null"], "enum": ["off", "on", None]},
    "ladder_strong_profile": {"type": ["string", "null"]},
    "ladder_repeat": {"type": ["integer", "null"]},
}
VIEW = _object({"ladder": _FIELDS["ladder"], "ladder_strong_profile": _FIELDS["ladder_strong_profile"],
                "ladder_repeat": _FIELDS["ladder_repeat"]}, closed=True)
_UPDATE = {**_object({"project_id": _STR, **_FIELDS}, ["project_id"], closed=True), "minProperties": 2}
RESULTS = {}
OPERATIONS = (
    Operation("ladder_settings.get", "POST", "/api/v1/ladder_settings/get",
              "Read a project's escalation ladder settings.",
              "Read a project's escalation ladder settings. The ladder is off by default and the strong profile "
              "is empty by default.",
              _object({"project_id": _STR}, closed=True), VIEW, operator_only=True,
              level=ActionLevel.INSIDE),  # reads only Looper's project configuration
    Operation("ladder_settings.update", "POST", "/api/v1/ladder_settings/update",
              "Set a project's escalation ladder settings.",
              "Set a project's escalation ladder settings. Off by default; when on, repeated failures of a "
              "required check escalate through evidence retry, the advisor and an optional strong profile before "
              "a handoff. Null restores each default; the Planner wiring is separate.",
              _UPDATE, VIEW, risk="high", confirms=True, operator_only=True,
              level=ActionLevel.INSIDE),  # stores project configuration; runs no check or consult itself
)


def _view(row: dict) -> dict:
    return {"ladder": "on" if row.get("ladder") == "on" else "off",
            "ladder_strong_profile": row.get("ladder_strong_profile"),
            "ladder_repeat": row.get("ladder_repeat")}


async def impact(server, operation, arguments, principal, headers):
    if operation.operation_id != "ladder_settings.update":
        return None
    changes = [field for field in _FIELDS if field in arguments]
    return (f"Set project {arguments['project_id']}'s escalation ladder settings ({', '.join(changes)})? "
            "The ladder is off by default; turning it on changes how repeated required-check failures are retried "
            "and when the task is handed back. Stored settings do not affect running turns.")


async def run(server, operation, arguments, principal, headers):
    project_id = arguments["project_id"]
    if operation.operation_id == "ladder_settings.update":
        values = {}
        if "ladder" in arguments:
            mode = ladder_mode(arguments["ladder"])
            values["ladder"] = None if mode.value == "off" else mode.value
        if "ladder_strong_profile" in arguments:
            profile = ladder_strong_profile(arguments["ladder_strong_profile"])
            if profile is not None and not await projects.agent_profile_exists(profile):
                raise OpError(ErrorCode.INVALID, f"ladder_strong_profile names no Agent Profile: {profile}")
            values["ladder_strong_profile"] = profile
        if "ladder_repeat" in arguments:
            values["ladder_repeat"] = ladder_repeat(arguments["ladder_repeat"])
        if not await projects.set_ladder_settings(project_id, **values):
            raise OpError(ErrorCode.NOT_FOUND, "project not found")
    project = await projects.get_project(project_id)
    if project is None:
        raise OpError(ErrorCode.NOT_FOUND, "project not found")
    return _view(project)
