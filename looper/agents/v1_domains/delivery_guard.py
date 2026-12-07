"""Operator-only delivery guard settings, separate from agent-accessible chat settings."""

from .. import chat_settings
from ..api_v1 import Operation, _BOOL, _object

VIEW = _object({"enabled": _BOOL, "enabled_is_default": _BOOL}, closed=True)
RESULTS = {}
OPERATIONS = (
    Operation("delivery_guard.get", "POST", "/api/v1/delivery_guard/get",
              "Read the delivery guard setting.", "Read the delivery guard setting. It is enabled by default.",
              _object({}, closed=True), VIEW, operator_only=True),
    Operation("delivery_guard.update", "POST", "/api/v1/delivery_guard/update",
              "Set the delivery guard setting.",
              "Set the delivery guard setting. Null restores the default, enabled. A successful empty reply to a user "
              "turn continues the same Manager session, at most twice.",
              _object({"enabled": {"type": ["boolean", "null"]}}, closed=True), VIEW,
              risk="high", confirms=True, operator_only=True),
)


async def impact(server, operation, arguments, principal, headers):
    if operation.operation_id != "delivery_guard.update":
        return None
    value = arguments["enabled"]
    enabled = chat_settings.DEFAULT_DELIVERY_GUARD_ENABLED if value is None else value
    return (f"Set {chat_settings.DELIVERY_GUARD_KEY} to {str(enabled).lower()}"
            f"{' (built-in default)' if value is None else ''}? "
            "A successful empty reply to a user turn continues the same Manager session, at most twice. "
            "A reply that already has text is unchanged.")


async def run(server, operation, arguments, principal, headers):
    if operation.operation_id == "delivery_guard.get":
        return chat_settings.delivery_guard_view()
    return await chat_settings.update_delivery_guard(arguments["enabled"])
