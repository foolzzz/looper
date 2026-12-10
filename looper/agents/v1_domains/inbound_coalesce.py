"""Operator-only control of per-session rapid inbound message coalescing."""

from .. import api_v1, chat_settings
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _object
from ..ops import ErrorCode, OpError

_LOW, _HIGH = chat_settings.INBOUND_COALESCE_WINDOW_MS_RANGE
_WINDOW_MS = {"type": "integer", "minimum": _LOW, "maximum": _HIGH}
VIEW = _object({"enabled": _BOOL, "window_ms": _WINDOW_MS}, closed=True)
UPDATE = _object(
    {
        "enabled": {"type": ["boolean", "null"]},
        "window_ms": {**_WINDOW_MS, "type": ["integer", "null"]},
    },
    [],
    closed=True,
)
RESULTS = {}
OPERATIONS = (
    Operation(
        "inbound_coalesce.get",
        "POST",
        "/api/v1/inbound_coalesce/get",
        "Read the inbound message coalescing setting.",
        "Read the inbound message coalescing setting. Per-session rapid inbound message coalescing is disabled "
        "by default.",
        _object({}, closed=True),
        VIEW,
        operator_only=True,
        level=ActionLevel.INSIDE,  # reads only Looper's own coalescing setting
    ),
    Operation(
        "inbound_coalesce.update",
        "POST",
        "/api/v1/inbound_coalesce/update",
        "Set the inbound message coalescing setting.",
        "Set the inbound message coalescing setting. On, consecutive plain user messages from the same sender "
        "in the same chat arriving within window_ms (100..5000, default 1500) combine into one Manager turn. "
        "Omitted fields stay; null restores the default.",
        UPDATE,
        VIEW,
        risk="high",
        confirms=True,
        operator_only=True,
        level=ActionLevel.INSIDE,  # stores only Looper's coalescing setting; sends nothing outside
    ),
)


def validate_arguments(schema, arguments):
    if schema is UPDATE and isinstance(arguments, dict):
        try:
            chat_settings.checked_inbound_coalesce(arguments)
        except ValueError as exc:
            raise OpError(ErrorCode.INVALID, str(exc)) from None
    return api_v1.validate_arguments(schema, arguments)


async def impact(server, operation, arguments, principal, headers):
    if operation.operation_id != "inbound_coalesce.update":
        return None
    try:
        values = chat_settings.checked_inbound_coalesce(arguments)
    except ValueError as exc:
        raise OpError(ErrorCode.INVALID, str(exc)) from None
    changes = []
    if "enabled" in values:
        value = values["enabled"]
        enabled = chat_settings.DEFAULT_INBOUND_COALESCE_ENABLED if value is None else value
        changes.append(
            f"Set {chat_settings.INBOUND_COALESCE_ENABLED_KEY} to {str(enabled).lower()}"
            f"{' (built-in default)' if value is None else ''}? "
            + (
                "Consecutive rapid messages from the same sender in the same chat will wait briefly and combine "
                "into one Manager turn."
                if enabled
                else "Each incoming user message will start its turn immediately without waiting to coalesce."
            )
        )
    if "window_ms" in values:
        value = values["window_ms"]
        window_ms = chat_settings.DEFAULT_INBOUND_COALESCE_WINDOW_MS if value is None else value
        changes.append(
            f"Set {chat_settings.INBOUND_COALESCE_WINDOW_MS_KEY} to {window_ms} ms"
            f"{' (built-in default)' if value is None else ''}?"
        )
    return " ".join(changes)


async def run(server, operation, arguments, principal, headers):
    if operation.operation_id == "inbound_coalesce.get":
        return chat_settings.inbound_coalesce_snapshot()
    try:
        return await chat_settings.update_inbound_coalesce(arguments)
    except ValueError as exc:
        raise OpError(ErrorCode.INVALID, str(exc)) from None
