"""One-click Digital Employee proactive governance presets and stale attention bulk-acknowledgement."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from ...db import attention_acks as db_acks, schedules as db_schedules, system_settings as db_settings
from .. import attention, attention_acks, chat_settings, session_routing, triage_settings
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _STR, _array, _object
from ..ops import ErrorCode, OpError
from ..ops.service import _plain

logger = logging.getLogger(__name__)

PRESET_BALANCED = "digital_employee_balanced"
PRESET_QUIET_ONLY = "quiet_only"
PRESETS = (PRESET_BALANCED, PRESET_QUIET_ONLY)

_CHANGE = _object({
    "key": _STR,
    "before": _NULL_STR,
    "after": _STR,
    "changed": _BOOL,
}, closed=True)

PRESET_REQUEST = _object({
    "preset": {"type": "string", "enum": list(PRESETS)},
    "quiet_start_hour": {"type": "integer", "minimum": 0, "maximum": 23},
    "quiet_end_hour": {"type": "integer", "minimum": 0, "maximum": 23},
    "daily_dm_cap": {"type": "integer", "minimum": 0, "maximum": 100},
    "morning_brief_enabled": _BOOL,
    "dry_run": _BOOL,
}, ["preset"], closed=True)

PRESET_RESULT = _object({
    "applied": _BOOL,
    "dry_run": _BOOL,
    "preset": {"type": "string", "enum": list(PRESETS)},
    "changes": _array(_CHANGE),
}, closed=True)

_STALE_ITEM = _object({"key": _STR, "kind": _STR, "title": _STR}, closed=True)
_SKIPPED_SECTION = _object({"kind": _STR, "state": _STR}, closed=True)

STALE_ACK_REQUEST = _object({
    "older_than_hours": {"type": "integer", "minimum": 1, "maximum": 8760},
    "kinds": {
        "type": "array",
        "items": {"type": "string", "enum": list(attention_acks.ACKABLE)},
        "minItems": 1,
        "uniqueItems": True,
    },
    "dry_run": _BOOL,
}, [], closed=True)

STALE_ACK_RESULT = _object({
    "applied": _BOOL,
    "dry_run": _BOOL,
    "older_than_hours": _INT,
    "cutoff": _STR,
    "batch_id": _NULL_STR,
    "count": _INT,
    "by_kind": {"type": "object", "additionalProperties": _INT},
    "acknowledged": _array(_STALE_ITEM),
    "skipped_sections": _array(_SKIPPED_SECTION),
}, closed=True)

RESULTS: dict[str, Any] = {}
OPERATIONS = (
    Operation(
        "proactive_delivery.apply_preset",
        "POST",
        "/api/v1/proactive_delivery/apply_preset",
        "Apply a one-click proactive governance preset.",
        "Apply a one-click proactive governance preset. Updates delivery, morning brief, event triage, "
        "session routing, inbound coalescing, and mid-turn input atomically (digital_employee_balanced or quiet_only). "
        "Pass dry_run=true to preview the exact setting changes without writing.",
        PRESET_REQUEST,
        PRESET_RESULT,
        risk="write",
        operator_only=True,
        cli=False,
        level=ActionLevel.INSIDE,  # updates Looper's own local settings only; sends no external messages
    ),
    Operation(
        "attention.acknowledge_stale",
        "POST",
        "/api/v1/attention/acknowledge_stale",
        "Bulk-acknowledge stale historical attention items.",
        "Bulk-acknowledge stale historical attention items. Marks ackable needs-you items older than "
        "older_than_hours (default 72) in the reminder layer with a full audit batch_id. Never deletes underlying "
        "tasks, gates, intents, or schedules. Pass dry_run=true to preview what would be acknowledged.",
        STALE_ACK_REQUEST,
        STALE_ACK_RESULT,
        risk="write",
        operator_only=True,
        cli=False,
        level=ActionLevel.INSIDE,  # writes only Looper's own attention_acks reminder rows
    ),
)


def _preset_settings(arguments: dict[str, Any]) -> dict[str, str]:
    preset = arguments["preset"]
    quiet_start = arguments.get("quiet_start_hour", chat_settings.DEFAULT_DELIVERY_QUIET_START_HOUR)
    quiet_end = arguments.get("quiet_end_hour", chat_settings.DEFAULT_DELIVERY_QUIET_END_HOUR)
    daily_cap = arguments.get("daily_dm_cap", chat_settings.DEFAULT_DELIVERY_DM_DAILY_CAP)
    if quiet_start == quiet_end:
        raise OpError(ErrorCode.INVALID, "quiet_start_hour and quiet_end_hour must differ", field="quiet_end_hour")

    if preset == PRESET_BALANCED:
        brief_on = arguments.get("morning_brief_enabled", True)
        return {
            chat_settings.DELIVERY_ENABLED_KEY: "true",
            chat_settings.DELIVERY_QUIET_START_HOUR_KEY: str(quiet_start),
            chat_settings.DELIVERY_QUIET_END_HOUR_KEY: str(quiet_end),
            chat_settings.DELIVERY_DM_DAILY_CAP_KEY: str(daily_cap),
            chat_settings.MORNING_BRIEF_ENABLED_KEY: "true" if brief_on else "false",
            chat_settings.MORNING_BRIEF_TASK_SECTIONS_KEY: "true" if brief_on else "false",
            triage_settings.KEY: "true",
            session_routing.ROUTING_KEY: "true",
            chat_settings.INBOUND_COALESCE_ENABLED_KEY: "true",
            chat_settings.MID_TURN_INPUT_KEY: "true",
        }

    # PRESET_QUIET_ONLY: enforce quiet hours and DM cap without turning on autonomous triage/routing/coalescing.
    brief_on = arguments.get("morning_brief_enabled", False)
    return {
        chat_settings.DELIVERY_ENABLED_KEY: "true",
        chat_settings.DELIVERY_QUIET_START_HOUR_KEY: str(quiet_start),
        chat_settings.DELIVERY_QUIET_END_HOUR_KEY: str(quiet_end),
        chat_settings.DELIVERY_DM_DAILY_CAP_KEY: str(daily_cap),
        chat_settings.MORNING_BRIEF_ENABLED_KEY: "true" if brief_on else "false",
        chat_settings.MORNING_BRIEF_TASK_SECTIONS_KEY: "false",
        triage_settings.KEY: "false",
        session_routing.ROUTING_KEY: "false",
        chat_settings.INBOUND_COALESCE_ENABLED_KEY: "false",
        chat_settings.MID_TURN_INPUT_KEY: "false",
    }


async def apply_preset(arguments: dict[str, Any]) -> dict[str, Any]:
    """Compute and optionally atomically persist a proactive governance preset."""
    desired = _preset_settings(arguments)
    dry_run = bool(arguments.get("dry_run", False))
    current = await db_settings.get_settings(list(desired))
    changes = [
        {
            "key": key,
            "before": current.get(key),
            "after": desired[key],
            "changed": current.get(key) != desired[key],
        }
        for key in sorted(desired)
    ]
    if dry_run:
        return {
            "applied": False,
            "dry_run": True,
            "preset": arguments["preset"],
            "changes": changes,
        }
    await db_settings.put_settings(desired)
    await chat_settings.load()
    logger.info(
        "proactive_preset applied preset=%s changed=%d",
        arguments["preset"],
        sum(1 for item in changes if item["changed"]),
    )
    return {
        "applied": True,
        "dry_run": False,
        "preset": arguments["preset"],
        "changes": changes,
    }


def _parse_since(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
    return None


async def acknowledge_stale(
    arguments: dict[str, Any],
    *,
    operator: str = "operator",
    managers: Any = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Bulk-acknowledge stale historical ackable attention items without deleting underlying records."""
    if not await attention.enabled():
        raise OpError(ErrorCode.CONFLICT, "the needs-you summary is not enabled (system setting attention.enabled)")
    older_than_hours = arguments.get("older_than_hours", 72)
    explicit_kinds = "kinds" in arguments and arguments["kinds"] is not None
    kinds = list(arguments["kinds"]) if explicit_kinds else list(attention_acks.ACKABLE)
    dry_run = bool(arguments.get("dry_run", False))
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=older_than_hours)

    sections = await attention_acks._read(kinds, managers)
    skipped_sections: list[dict[str, str]] = []
    chosen: list[tuple[str, dict[str, Any]]] = []
    by_kind: dict[str, int] = {}

    for kind in kinds:
        read = sections[kind]
        if read["state"] != "ok":
            if read["state"] == "error" and explicit_kinds:
                raise OpError(ErrorCode.CONFLICT, f"cannot read: {kind}")
            skipped_sections.append({"kind": kind, "state": read["state"]})
            continue
        for item in read["pending"]:
            since = _parse_since(item.get("since"))
            if since is not None and since <= cutoff:
                chosen.append((kind, item))
                by_kind[kind] = by_kind.get(kind, 0) + 1

    preview_items = [
        {
            "key": item["key"],
            "kind": kind,
            "title": attention._plain(item["title"])[:attention.TEXT_MAX_CHARS],
        }
        for kind, item in chosen[:attention_acks.RESULT_SHOWN]
    ]

    if dry_run:
        return {
            "applied": False,
            "dry_run": True,
            "older_than_hours": older_than_hours,
            "cutoff": cutoff.isoformat(),
            "batch_id": None,
            "count": len(chosen),
            "by_kind": by_kind,
            "acknowledged": preview_items,
            "skipped_sections": skipped_sections,
        }

    batch = uuid.uuid4().hex if chosen else None
    failed_runs: dict[str, str] = {}
    schedule_ids = [item["key"].removeprefix("schedule:") for kind, item in chosen if kind == "schedules"]
    if schedule_ids:
        failed_runs = await db_acks.last_failed_runs(schedule_ids, db_schedules.FAILURES)

    audit_filter = {"kinds": kinds, "older_than_hours": older_than_hours}
    rows = [
        {
            "item_key": item["key"],
            "kind": kind,
            "fingerprint": attention_acks.fingerprint(
                kind,
                item,
                failed_run=failed_runs.get(item["key"].removeprefix("schedule:")),
            ),
            "title": attention._plain(item["title"])[:attention.TEXT_MAX_CHARS],
            "acked_at": now,
            "operator": operator,
            "via": "stale_bulk_ack",
            "batch_id": batch,
            "filter": audit_filter,
        }
        for kind, item in chosen
    ]
    if rows:
        await db_acks.upsert(rows)
    logger.info(
        "needs-you: bulk acknowledged %d stale items (>%dh) batch=%s",
        len(rows),
        older_than_hours,
        batch,
    )
    return {
        "applied": True,
        "dry_run": False,
        "older_than_hours": older_than_hours,
        "cutoff": cutoff.isoformat(),
        "batch_id": batch,
        "count": len(rows),
        "by_kind": by_kind,
        "acknowledged": preview_items,
        "skipped_sections": skipped_sections,
    }


async def run(server, operation, arguments, principal, headers):
    if principal.kind != "operator":
        raise OpError(ErrorCode.FORBIDDEN, "only the operator may use proactive governance operations")
    if operation.operation_id == "proactive_delivery.apply_preset":
        return _plain(await apply_preset(arguments))
    managers = getattr(server, "_managers", None)
    return _plain(await acknowledge_stale(arguments, operator=principal.key, managers=managers))
