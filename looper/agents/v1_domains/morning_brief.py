"""The morning brief's switches (``morning_brief.enabled``, ``morning_brief.time``, ``morning_brief.cutoff``,
``morning_brief.task_sections``): operator-only, separate from the chat settings clients see."""

from .. import chat_settings, morning_brief as brief_service
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _STR, _array, _object

_TIME = {"type": ["string", "null"], "pattern": "^([01][0-9]|2[0-3]):[0-5][0-9]$"}
_DELIVERY_TARGET = _object({"channel_id": _STR, "channel_type": _STR, "name": _STR}, closed=True)
_DELIVERY = _object({
    "ready": _BOOL,
    "targets": _array(_DELIVERY_TARGET),
    "missing_operator_ids": _array(_DELIVERY_TARGET),
}, closed=True)
VIEW = _object({"enabled": _BOOL, "time": {"type": "string", "pattern": "^([01][0-9]|2[0-3]):[0-5][0-9]$"},
                "cutoff": {"oneOf": [{"type": "string", "pattern": "^([01][0-9]|2[0-3]):[0-5][0-9]$"},
                                     _object({"kind": {"const": "end_of_day"}}, closed=True)]},
                "cutoff_source": {"type": "string", "enum": ["stored", "derived"]},
                "task_sections": _BOOL,
                "delivery": _DELIVERY},
               required=["enabled", "time", "cutoff", "cutoff_source", "task_sections"],
               closed=True)
RESULTS = {}
OPERATIONS = (
    Operation("morning_brief.get", "POST", "/api/v1/morning_brief/get",
              "Read the morning brief: its switch, local send time, catch-up cutoff and task sections.",
              "Read the morning brief: its switch, local send time, catch-up cutoff and task sections. "
              "It is off by default, with send time 09:15 and cutoff 12:00. cutoff_source is stored or derived. "
              'An end-of-day cutoff is {"kind":"end_of_day"}, meaning local 24:00, exclusive.',
              _object({}, closed=True), VIEW, operator_only=True,
              level=ActionLevel.INSIDE),  # Reads Looper's own morning-brief setting.
    Operation("morning_brief.update", "POST", "/api/v1/morning_brief/update",
              "Change the morning brief switch, local send time, catch-up cutoff or task sections.",
              "Change the morning brief switch, local send time, catch-up cutoff or task sections. "
              "Cutoff must be later than send time. Null cutoff derives noon for sends before noon, otherwise "
              "send time plus three hours, capped at local 24:00 (exclusive), read back as "
              '{"kind":"end_of_day"}. task_sections adds the code-written anomalies and ended-tasks sections, '
              "off by default. Other null fields restore defaults. Off sends nothing.",
              _object({"enabled": {"type": ["boolean", "null"]}, "time": _TIME, "cutoff": _TIME,
                       "task_sections": {"type": ["boolean", "null"]}}, required=[], closed=True), VIEW,
              risk="high", confirms=True, operator_only=True,
              level=ActionLevel.INSIDE),  # Stores only Looper's own morning-brief setting; sends nothing.
)


async def impact(server, operation, arguments, principal, headers):
    if operation.operation_id != "morning_brief.update":
        return None
    try:
        checked = chat_settings.checked_morning_brief(arguments)
    except ValueError as exc:
        from ..ops import ErrorCode, OpError

        raise OpError(ErrorCode.INVALID, str(exc)) from None
    enabled, when, cutoff = checked["enabled"], checked["time"], checked["cutoff"]
    task_sections = checked["task_sections"]
    if isinstance(cutoff, dict):
        cutoff = "end of local day (24:00, exclusive)"
    return (f"Set morning_brief.enabled to {str(enabled).lower()} and morning_brief.time to {when}, "
            f"morning_brief.cutoff to {cutoff}, morning_brief.task_sections to {str(task_sections).lower()}? "
            + ("On workdays at that local time, before the cutoff and outside quiet hours, one brief goes to the operator's direct chat." if enabled else
               "The morning brief stops; nothing is sent for it."))


async def _with_delivery(view: dict) -> dict:
    status = await brief_service.delivery_status()
    return {**view, "delivery": status} if status is not None else view


async def run(server, operation, arguments, principal, headers):
    if operation.operation_id == "morning_brief.get":
        return await _with_delivery(chat_settings.morning_brief_view())
    try:
        return await _with_delivery(await chat_settings.update_morning_brief(arguments))
    except ValueError as exc:
        from ..ops import ErrorCode, OpError

        raise OpError(ErrorCode.INVALID, str(exc)) from None
