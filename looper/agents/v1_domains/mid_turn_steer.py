"""Operator-only control of per-message steering: only a message sent with ``delivery=steer`` may join a running turn."""

from .. import chat_settings
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _object

VIEW = _object({"on_demand": _BOOL}, closed=True)
RESULTS = {}
OPERATIONS = (
    Operation("mid_turn_steer.get", "POST", "/api/v1/mid_turn_steer/get",
              "Read the per-message steer setting.",
              "Read the per-message steer setting. It is disabled by default.",
              _object({}, closed=True), VIEW, operator_only=True,
              level=ActionLevel.INSIDE),  # reads only Looper's own merge setting
    Operation("mid_turn_steer.update", "POST", "/api/v1/mid_turn_steer/update",
              "Set the per-message steer setting.",
              "Set the per-message steer setting. On, a dashboard message sent with delivery=steer joins a running "
              "user turn on a supporting runtime; other messages queue. Null restores the disabled default.",
              _object({"on_demand": {"type": ["boolean", "null"]}}, closed=True), VIEW,
              risk="high", confirms=True, operator_only=True,
              level=ActionLevel.INSIDE),  # stores only Looper's merge setting; sends no message
)


async def impact(server, operation, arguments, principal, headers):
    if operation.operation_id != "mid_turn_steer.update":
        return None
    value = arguments["on_demand"]
    on_demand = chat_settings.DEFAULT_MID_TURN_ON_DEMAND if value is None else value
    return (f"Set {chat_settings.MID_TURN_ON_DEMAND_KEY} to {str(on_demand).lower()}"
            f"{' (built-in default)' if value is None else ''}? "
            "On, a message sent with delivery=steer joins the default Manager's running user turn on a "
            "supporting runtime; messages without it queue for the next turn unless the global "
            "mid-turn input setting is on.")


async def run(server, operation, arguments, principal, headers):
    if operation.operation_id == "mid_turn_steer.get":
        return chat_settings.mid_turn_steer_view()
    return await chat_settings.update_mid_turn_steer(arguments["on_demand"])
