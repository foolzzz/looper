"""Built-in System Incidents Ledger API (``/api/v1/incidents/*``)."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

import asyncpg

from ...db import attention_acks as db_acks
from ...db import system_incidents as db_incidents
from ...db.connection import PoolFencedError, PoolNotInitializedError
from .. import incident_recorder
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _INT, _NULL_STR, _STR, _array, _object
from ..ops import ErrorCode, PublicOpError

logger = logging.getLogger(__name__)

_SEVERITY = {"type": "string", "enum": sorted(db_incidents.VALID_SEVERITIES)}
_STATE = {"type": "string", "enum": sorted(db_incidents.VALID_STATES)}
_STATE_FILTER = {"type": "string", "enum": sorted(db_incidents.VALID_STATE_FILTERS)}

INCIDENT_VIEW = _object(
    {
        "incident_id": _STR,
        "dedup_key": _STR,
        "source": _STR,
        "component": _STR,
        "severity": _SEVERITY,
        "state": _STATE,
        "summary": _STR,
        "detail_json": _STR,
        "remediation": _STR,
        "occurrences": _INT,
        "first_seen_at": _STR,
        "last_seen_at": _STR,
        "acknowledged_at": _NULL_STR,
        "acknowledged_by": _NULL_STR,
        "resolved_at": _NULL_STR,
        "resolution_note": _NULL_STR,
    },
    closed=True,
)

INCIDENT_SUMMARY = _object(
    {
        "open": _INT,
        "acknowledged": _INT,
        "resolved": _INT,
        "active": _INT,
        "latest_active": {**INCIDENT_VIEW, "type": ["object", "null"]},
    },
    closed=True,
)

SCHEMAS = {
    "SystemIncident": INCIDENT_VIEW,
    "SystemIncidentSummary": INCIDENT_SUMMARY,
}
RESULTS: dict[str, dict] = {}


def _op(action: str, summary: str, description: str, request: dict, result: dict, *, risk: str) -> Operation:
    return Operation(
        f"incidents.{action}",
        "POST",
        f"/api/v1/incidents/{action}",
        summary,
        description,
        request,
        result,
        risk=risk,
        level=ActionLevel.INSIDE,
    )


OPERATIONS = (
    _op(
        "list",
        "List system incidents ordered active-first then by most recent occurrence.",
        "List system incidents ordered active-first then by most recent occurrence. "
        "Supports filtering by state or component with a hard cap of 200 rows.",
        _object(
            {
                "state": _STATE_FILTER,
                "component": _STR,
                "limit": {"type": "integer", "minimum": 1, "maximum": db_incidents.MAX_LIST_LIMIT},
            },
            [],
            closed=True,
        ),
        _object(
            {
                "incidents": _array(INCIDENT_VIEW),
                "summary": INCIDENT_SUMMARY,
            },
            closed=True,
        ),
        risk="read",
    ),
    _op(
        "summary",
        "Summarize system incident counts by state and latest active alert.",
        "Summarize system incident counts by state and latest active alert.",
        _object({}, [], closed=True),
        INCIDENT_SUMMARY,
        risk="read",
    ),
    _op(
        "acknowledge",
        "Acknowledge an active system incident.",
        "Acknowledge an active system incident. Preserves occurrence tracking until resolved.",
        _object(
            {
                "incident_id": {"type": "string", "minLength": 1, "maxLength": 128},
                "actor": {"type": "string", "maxLength": 120},
            },
            ["incident_id"],
            closed=True,
        ),
        _object({"incident": INCIDENT_VIEW}, closed=True),
        risk="write",
    ),
    _op(
        "resolve",
        "Resolve a system incident with an optional resolution note.",
        "Resolve a system incident with an optional resolution note.",
        _object(
            {
                "incident_id": {"type": "string", "minLength": 1, "maxLength": 128},
                "note": {"type": "string", "maxLength": 1000},
            },
            ["incident_id"],
            closed=True,
        ),
        _object({"incident": INCIDENT_VIEW}, closed=True),
        risk="write",
    ),
)


async def run(server, operation, arguments, principal, headers):
    action = operation.operation_id.rsplit(".", 1)[1]
    try:
        if action == "list":
            rows = await db_incidents.list_incidents(
                state=arguments.get("state"),
                component=arguments.get("component"),
                limit=int(arguments.get("limit", db_incidents.DEFAULT_LIST_LIMIT)),
            )
            summary = await db_incidents.summarize_incidents()
            return {
                "incidents": [incident_recorder.serialize_incident(row) for row in rows],
                "summary": incident_recorder.serialize_summary(summary),
            }

        if action == "summary":
            summary = await db_incidents.summarize_incidents()
            return incident_recorder.serialize_summary(summary)

        if action == "acknowledge":
            default_actor = principal.client_name or principal.key
            actor = arguments.get("actor") or default_actor
            row = await db_incidents.acknowledge_incident(arguments["incident_id"], actor=actor)
            if row is None:
                raise PublicOpError(ErrorCode.NOT_FOUND, "incident not found")
            return {"incident": incident_recorder.serialize_incident(row)}

        # resolve
        row = await db_incidents.resolve_incident(
            arguments["incident_id"],
            note=arguments.get("note"),
        )
        if row is None:
            raise PublicOpError(ErrorCode.NOT_FOUND, "incident not found")
        await _settle_resolved_lark_catchup_ack(row, actor=str(principal.client_name or principal.key or "operator"))
        return {"incident": incident_recorder.serialize_incident(row)}
    except PublicOpError:
        raise
    except db_incidents.IncidentStateError as exc:
        raise PublicOpError(ErrorCode.CONFLICT, str(exc)) from None
    except ValueError as exc:
        raise PublicOpError(ErrorCode.INVALID, str(exc)) from None
    except (PoolNotInitializedError, PoolFencedError, asyncpg.PostgresError):
        raise PublicOpError(ErrorCode.UNAVAILABLE, "incident ledger database is unavailable") from None


async def _settle_resolved_lark_catchup_ack(row: dict[str, object], *, actor: str) -> None:
    """Best-effort: resolving a fail-grade ``lark_catchup:*`` incident also acknowledges it in Needs you
    so ``attention.settle_catchup_checks`` stops re-opening the static dropped-window record on the next poll."""
    try:
        payload = json.loads(str(row.get("detail_json") or "{}"))
    except ValueError:
        return
    if not isinstance(payload, dict):
        return
    check_id = str(payload.get("check_id") or "").strip()
    if not check_id.startswith("lark_catchup:") or str(payload.get("status") or "").strip().lower() != "fail":
        return
    detail = str(payload.get("detail") or "").strip()
    try:
        await db_acks.upsert(
            [
                {
                    "item_key": check_id,
                    "kind": "deliveries",
                    "fingerprint": {"detail": detail},
                    "title": (detail or check_id)[:240],
                    "acked_at": datetime.now(timezone.utc),
                    "operator": actor,
                    "via": "incidents.resolve",
                    "batch_id": str(row.get("incident_id") or check_id),
                    "filter": None,
                }
            ]
        )
    except Exception:
        logger.debug("incidents.resolve: could not persist delivery ack for %s", check_id, exc_info=True)
