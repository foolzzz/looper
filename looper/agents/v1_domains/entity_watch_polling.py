"""Operator-only EntityWatch exponential-backoff polling trigger API.

Exposes:
- ``POST /api/v1/digital_employees/watches_poll`` (``digital_employees.watches_poll``)
"""

from __future__ import annotations

from .. import entity_watch_poller
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _STR, _array, _object
from ..ops import ErrorCode, PublicOpError

_NON_EMPTY = {"type": "string", "minLength": 1}
_NULL_NUMBER = {"type": ["number", "null"]}
_POLL_STATUS = {
    "type": "string",
    "enum": [
        "changed",
        "unchanged",
        "resolved",
        "human_takeover_paused",
        "skipped",
        "error",
    ],
}

ENTITY_WATCH_POLL_ITEM_VIEW = _object(
    {
        "watch_id": _STR,
        "entity_ref": _STR,
        "status": _POLL_STATUS,
        "changed": _BOOL,
        "state": _STR,
        "dispatched_events": _INT,
        "next_interval_seconds": _NULL_NUMBER,
        "next_poll_at": _NULL_STR,
        "reason": _NULL_STR,
    },
    closed=True,
)

ENTITY_WATCH_POLL_SUMMARY_VIEW = _object(
    {
        "polled": _INT,
        "changed": _INT,
        "resolved": _INT,
        "paused": _INT,
        "skipped": _INT,
        "errors": _INT,
        "results": _array(ENTITY_WATCH_POLL_ITEM_VIEW),
    },
    closed=True,
)

SCHEMAS = {
    "EntityWatchPollItem": ENTITY_WATCH_POLL_ITEM_VIEW,
    "EntityWatchPollSummary": ENTITY_WATCH_POLL_SUMMARY_VIEW,
}
RESULTS: dict[str, dict] = {}

_SUMMARY = "Poll active GitHub PR EntityWatch records with exponential backoff."

OPERATIONS = (
    Operation(
        "digital_employees.watches_poll",
        "POST",
        "/api/v1/digital_employees/watches_poll",
        _SUMMARY,
        (
            f"{_SUMMARY} Evaluates due watches (or forces an immediate poll), "
            "auto-resolves merged or closed PRs, detects human takeover commits, "
            "and dispatches actionable CI or review events to the InboundEvent bus. Operator only."
        ),
        _object(
            {
                "watch_id": _NON_EMPTY,
                "manager_id": _STR,
                "force": _BOOL,
            },
            [],
            closed=True,
        ),
        ENTITY_WATCH_POLL_SUMMARY_VIEW,
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
)


def _project_item(item: dict) -> dict:
    return {
        "watch_id": str(item.get("watch_id") or ""),
        "entity_ref": str(item.get("entity_ref") or ""),
        "status": str(item.get("status") or "skipped"),
        "changed": bool(item.get("changed", False)),
        "state": str(item.get("state") or ""),
        "dispatched_events": int(item.get("dispatched_events", 0)),
        "next_interval_seconds": item.get("next_interval_seconds"),
        "next_poll_at": item.get("next_poll_at"),
        "reason": item.get("reason"),
    }


async def run(server, operation, arguments, principal, headers):
    if operation.operation_id != "digital_employees.watches_poll":
        raise PublicOpError(ErrorCode.INVALID, f"unknown operation: {operation.operation_id}")
    poller = getattr(server, "_entity_watch_poller", None) if server is not None else None
    if poller is None:
        poller = entity_watch_poller.EntityWatchPoller()
    try:
        summary = await poller.poll_now(
            watch_id=arguments.get("watch_id"),
            manager_id=arguments.get("manager_id"),
            force=bool(arguments.get("force", False)),
        )
    except LookupError as exc:
        raise PublicOpError(ErrorCode.NOT_FOUND, str(exc)) from None
    except ValueError as exc:
        raise PublicOpError(ErrorCode.INVALID, str(exc)) from None
    return {
        "polled": int(summary["polled"]),
        "changed": int(summary["changed"]),
        "resolved": int(summary["resolved"]),
        "paused": int(summary["paused"]),
        "skipped": int(summary["skipped"]),
        "errors": int(summary["errors"]),
        "results": [_project_item(item) for item in summary["results"]],
    }
