"""HTTP v1 domain for unified Work Items, Needs You decision cards, and Waiting wakeups."""

from __future__ import annotations

from typing import Any

from ...db import work_items as db_work_items
from .. import work_items as work_items_service
from .. import work_items_validator as validator
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _OBJ, _STR, _array, _object
from ..ops import ErrorCode, PublicOpError

_NON_EMPTY = {"type": "string", "minLength": 1}
_NULL_INT: dict[str, Any] = {"type": ["integer", "null"]}
_STATUS_ENUM = {"type": "string", "enum": sorted(db_work_items.VALID_STATUSES)}
_PRIORITY_ENUM = {"type": "string", "enum": sorted(db_work_items.VALID_PRIORITIES)}
_SOURCE_KIND_ENUM = {"type": ["string", "null"], "enum": [*sorted(db_work_items.VALID_SOURCE_KINDS), None]}
_WAKE_SOURCE_ENUM = {"type": ["string", "null"], "enum": [*sorted(db_work_items.VALID_WAKE_SOURCE_KINDS), None]}
_VIA_ENUM = {"type": "string", "enum": sorted(db_work_items.VALID_VIAS)}
_TARGET_KIND_ENUM = {"type": "string", "enum": sorted(db_work_items.VALID_TARGET_KINDS)}
_RELATION_ENUM = {"type": "string", "enum": sorted(db_work_items.VALID_RELATIONS)}

_ASK_OPTION_SCHEMA = _object(
    {
        "key": _NON_EMPTY,
        "label": _NON_EMPTY,
        "description": _NULL_STR,
    },
    ["key", "label"],
    closed=True,
)

_ASK_SCHEMA = _object(
    {
        "id": _NON_EMPTY,
        "question": _NON_EMPTY,
        "options": _array(_ASK_OPTION_SCHEMA),
        "recommended_index": _NULL_INT,
        "multi_select": _BOOL,
        "allow_free_text": _BOOL,
    },
    ["id", "question"],
    closed=True,
)

_ANSWER_INPUT_SCHEMA = _object(
    {
        "ask_id": _NON_EMPTY,
        "selected": {"type": ["array", "string", "null"], "items": _STR},
        "free_text": _NULL_STR,
    },
    ["ask_id"],
    closed=True,
)

_LINK_INPUT_SCHEMA = _object(
    {
        "target_kind": _TARGET_KIND_ENUM,
        "target_ref": _NON_EMPTY,
        "relation": _RELATION_ENUM,
        "metadata": _OBJ,
    },
    ["target_kind", "target_ref"],
    closed=True,
)

WORK_ITEM_VIEW = _object(
    {
        "item_id": _STR,
        "title": _STR,
        "summary": _STR,
        "status": _STR,
        "priority": _STR,
        "manager_id": _STR,
        "project_id": _NULL_STR,
        "session_key": _NULL_STR,
        "worker_dispatch_id": _NULL_STR,
        "source_kind": _NULL_STR,
        "source_ref": _NULL_STR,
        "asks": _array(_OBJ),
        "answers": _array(_OBJ),
        "needs_you_since": _NULL_STR,
        "wake_source_kind": _NULL_STR,
        "wake_source_id": _NULL_STR,
        "wake_at": _NULL_STR,
        "wake_reason": _STR,
        "wake_fired_at": _NULL_STR,
        "version": _INT,
        "created_by": _STR,
        "created_at": _NULL_STR,
        "updated_at": _NULL_STR,
        "closed_at": _NULL_STR,
    },
    closed=True,
)

WORK_ITEM_EVENT_VIEW = _object(
    {
        "event_id": _INT,
        "item_id": _STR,
        "event_type": _STR,
        "actor_kind": _STR,
        "actor_id": _STR,
        "via": _STR,
        "from_status": _NULL_STR,
        "to_status": _NULL_STR,
        "payload": _OBJ,
        "created_at": _NULL_STR,
    },
    closed=True,
)

WORK_ITEM_LINK_VIEW = _object(
    {
        "link_id": _INT,
        "item_id": _STR,
        "target_kind": _STR,
        "target_ref": _STR,
        "relation": _STR,
        "metadata": _OBJ,
        "created_at": _NULL_STR,
    },
    closed=True,
)

RESULTS: dict[str, Any] = {}

OPERATIONS = (
    Operation(
        "work_items.create",
        "POST",
        "/api/v1/work_items/create",
        "Create a unified Work Item.",
        "Create a unified Work Item. Supports optional Needs You asks, Waiting wake source binding, and links.",
        _object(
            {
                "title": {"type": "string", "minLength": 1, "maxLength": 200},
                "summary": {"type": "string", "maxLength": 2000},
                "status": _STATUS_ENUM,
                "priority": _PRIORITY_ENUM,
                "manager_id": _NON_EMPTY,
                "project_id": _NULL_STR,
                "session_key": _NULL_STR,
                "worker_dispatch_id": _NULL_STR,
                "source_kind": _SOURCE_KIND_ENUM,
                "source_ref": _NULL_STR,
                "asks": _array(_ASK_SCHEMA),
                "wake_source_kind": _WAKE_SOURCE_ENUM,
                "wake_source_id": _NULL_STR,
                "wake_at": _NULL_STR,
                "wake_reason": _STR,
                "links": _array(_LINK_INPUT_SCHEMA),
                "idempotent_source": _BOOL,
            },
            ["title"],
            closed=True,
        ),
        _object({"item": WORK_ITEM_VIEW, "created": _BOOL}, closed=True),
        risk="write",
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "work_items.list",
        "POST",
        "/api/v1/work_items/list",
        "List Work Items.",
        "List Work Items. Supports optional status, manager, project, and needs_you_only filters.",
        _object(
            {
                "status": _array(_STATUS_ENUM),
                "manager_id": _NULL_STR,
                "project_id": _NULL_STR,
                "needs_you_only": _BOOL,
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                "cursor": _NULL_STR,
            },
            [],
            closed=True,
        ),
        _object(
            {
                "items": _array(WORK_ITEM_VIEW),
                "total": _INT,
                "next_cursor": _NULL_STR,
            },
            closed=True,
        ),
        risk="read",
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "work_items.get",
        "POST",
        "/api/v1/work_items/get",
        "Get a Work Item by ID.",
        "Get a Work Item by ID. Optionally includes event history and polymorphic links.",
        _object(
            {
                "item_id": _NON_EMPTY,
                "include_events": _BOOL,
                "include_links": _BOOL,
            },
            ["item_id"],
            closed=True,
        ),
        _object(
            {
                "item": WORK_ITEM_VIEW,
                "events": _array(WORK_ITEM_EVENT_VIEW),
                "links": _array(WORK_ITEM_LINK_VIEW),
            },
            required=["item"],
            closed=True,
        ),
        risk="read",
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "work_items.update",
        "POST",
        "/api/v1/work_items/update",
        "Update a Work Item with optional optimistic locking.",
        "Update a Work Item with optional optimistic locking. Modifies title, summary, priority, asks, or wake_at and returns 409 on version mismatch.",
        _object(
            {
                "item_id": _NON_EMPTY,
                "expected_version": _NULL_INT,
                "title": {"type": "string", "minLength": 1, "maxLength": 200},
                "summary": {"type": "string", "maxLength": 2000},
                "priority": _PRIORITY_ENUM,
                "asks": _array(_ASK_SCHEMA),
                "wake_at": _NULL_STR,
            },
            ["item_id"],
            closed=True,
        ),
        _object({"item": WORK_ITEM_VIEW}, closed=True),
        risk="write",
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "work_items.comment",
        "POST",
        "/api/v1/work_items/comment",
        "Add a comment event to a Work Item.",
        "Add a comment event to a Work Item. Appends to the immutable event log.",
        _object(
            {
                "item_id": _NON_EMPTY,
                "text": {"type": "string", "minLength": 1, "maxLength": 4000},
                "via": _VIA_ENUM,
            },
            ["item_id", "text"],
            closed=True,
        ),
        _object({"event": WORK_ITEM_EVENT_VIEW}, closed=True),
        risk="write",
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "work_items.link",
        "POST",
        "/api/v1/work_items/link",
        "Attach a polymorphic link to a Work Item.",
        "Attach a polymorphic link to a Work Item. Supports task, session, pr, watch, url, and other target kinds.",
        _object(
            {
                "item_id": _NON_EMPTY,
                "target_kind": _TARGET_KIND_ENUM,
                "target_ref": {"type": "string", "minLength": 1, "maxLength": 512},
                "relation": _RELATION_ENUM,
                "metadata": _OBJ,
            },
            ["item_id", "target_kind", "target_ref"],
            closed=True,
        ),
        _object({"link": WORK_ITEM_LINK_VIEW}, closed=True),
        risk="write",
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "work_items.set_status",
        "POST",
        "/api/v1/work_items/set_status",
        "Transition a Work Item's status.",
        "Transition a Work Item's status. Enforces the state machine, Needs You validation, and Waiting wake binding.",
        _object(
            {
                "item_id": _NON_EMPTY,
                "status": _STATUS_ENUM,
                "expected_version": _NULL_INT,
                "asks": _array(_ASK_SCHEMA),
                "wake_source_kind": _WAKE_SOURCE_ENUM,
                "wake_source_id": _NULL_STR,
                "wake_at": _NULL_STR,
                "wake_reason": _STR,
                "note": _STR,
                "reopen": _BOOL,
            },
            ["item_id", "status"],
            closed=True,
        ),
        _object({"item": WORK_ITEM_VIEW, "event": WORK_ITEM_EVENT_VIEW}, closed=True),
        risk="write",
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "work_items.answer",
        "POST",
        "/api/v1/work_items/answer",
        "Submit human answers to a Needs You Work Item.",
        "Submit human answers to a Needs You Work Item. Advances status and wakes the bound Worker or Manager.",
        _object(
            {
                "item_id": _NON_EMPTY,
                "answers": _array(_ANSWER_INPUT_SCHEMA),
                "expected_version": _NULL_INT,
                "next_status": {"type": "string", "enum": ["in_progress", "done", "cancelled"]},
                "via": _VIA_ENUM,
            },
            ["item_id", "answers"],
            closed=True,
        ),
        _object(
            {
                "item": WORK_ITEM_VIEW,
                "event": WORK_ITEM_EVENT_VIEW,
                "woke": _BOOL,
            },
            closed=True,
        ),
        risk="write",
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "work_items.done",
        "POST",
        "/api/v1/work_items/done",
        "Mark a Work Item as done.",
        "Mark a Work Item as done. Syncs terminal status to bridged sources.",
        _object(
            {
                "item_id": _NON_EMPTY,
                "expected_version": _NULL_INT,
                "resolution": _STR,
            },
            ["item_id"],
            closed=True,
        ),
        _object({"item": WORK_ITEM_VIEW, "event": WORK_ITEM_EVENT_VIEW}, closed=True),
        risk="write",
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "work_items.cancel",
        "POST",
        "/api/v1/work_items/cancel",
        "Cancel a Work Item.",
        "Cancel a Work Item. Syncs terminal status to bridged sources.",
        _object(
            {
                "item_id": _NON_EMPTY,
                "expected_version": _NULL_INT,
                "reason": _STR,
            },
            ["item_id"],
            closed=True,
        ),
        _object({"item": WORK_ITEM_VIEW, "event": WORK_ITEM_EVENT_VIEW}, closed=True),
        risk="write",
        level=ActionLevel.INSIDE,
    ),
)


async def run(server, operation, arguments, principal, headers):
    del principal, headers
    op_id = operation.operation_id
    broadcaster = getattr(server, "_broadcaster", None) or getattr(server, "broadcaster", None)
    live_workers = getattr(server, "_live_workers", None) or getattr(server, "live_workers", None)
    bus = getattr(server, "_bus", None) or getattr(server, "bus", None)

    try:
        if op_id == "work_items.create":
            item, created = await work_items_service.create_work_item(
                title=arguments["title"],
                summary=str(arguments.get("summary") or ""),
                status=str(arguments.get("status") or "planned"),
                priority=str(arguments.get("priority") or "normal"),
                manager_id=str(arguments.get("manager_id") or "manager"),
                project_id=arguments.get("project_id"),
                session_key=arguments.get("session_key"),
                worker_dispatch_id=arguments.get("worker_dispatch_id"),
                source_kind=arguments.get("source_kind"),
                source_ref=arguments.get("source_ref"),
                asks=arguments.get("asks"),
                wake_source_kind=arguments.get("wake_source_kind"),
                wake_source_id=arguments.get("wake_source_id"),
                wake_at=arguments.get("wake_at"),
                wake_reason=str(arguments.get("wake_reason") or ""),
                links=arguments.get("links") or (),
                idempotent_source=bool(arguments.get("idempotent_source", False)),
                broadcaster=broadcaster,
            )
            return {"item": item, "created": created}

        if op_id == "work_items.list":
            return await db_work_items.list_items(
                statuses=arguments.get("status"),
                manager_id=arguments.get("manager_id"),
                project_id=arguments.get("project_id"),
                needs_you_only=bool(arguments.get("needs_you_only", False)),
                limit=int(arguments.get("limit", 50)),
                cursor=arguments.get("cursor"),
            )

        if op_id == "work_items.get":
            return await db_work_items.get_item(
                arguments["item_id"],
                include_events=bool(arguments.get("include_events", False)),
                include_links=bool(arguments.get("include_links", False)),
            )

        if op_id == "work_items.update":
            item = await work_items_service.update_work_item(
                arguments["item_id"],
                expected_version=arguments.get("expected_version"),
                title=arguments.get("title"),
                summary=arguments.get("summary"),
                priority=arguments.get("priority"),
                asks=arguments.get("asks"),
                wake_at=arguments.get("wake_at"),
                broadcaster=broadcaster,
            )
            return {"item": item}

        if op_id == "work_items.comment":
            event = await db_work_items.add_comment(
                arguments["item_id"],
                arguments["text"],
                via=str(arguments.get("via") or "api"),
            )
            return {"event": event}

        if op_id == "work_items.link":
            link = await db_work_items.add_link(
                arguments["item_id"],
                target_kind=arguments["target_kind"],
                target_ref=arguments["target_ref"].strip(),
                relation=str(arguments.get("relation") or "related"),
                metadata=arguments.get("metadata") or {},
            )
            return {"link": link}

        if op_id == "work_items.set_status":
            item, event = await work_items_service.set_work_item_status(
                arguments["item_id"],
                arguments["status"],
                expected_version=arguments.get("expected_version"),
                asks=arguments.get("asks"),
                wake_source_kind=arguments.get("wake_source_kind"),
                wake_source_id=arguments.get("wake_source_id"),
                wake_at=arguments.get("wake_at"),
                wake_reason=arguments.get("wake_reason"),
                note=str(arguments.get("note") or ""),
                reopen=bool(arguments.get("reopen", False)),
                broadcaster=broadcaster,
            )
            return {"item": item, "event": event}

        if op_id == "work_items.answer":
            item, event, woke = await work_items_service.answer_work_item(
                arguments["item_id"],
                arguments["answers"],
                expected_version=arguments.get("expected_version"),
                next_status=str(arguments.get("next_status") or "in_progress"),
                via=str(arguments.get("via") or "api"),
                broadcaster=broadcaster,
                live_workers=live_workers,
                bus=bus,
            )
            return {"item": item, "event": event, "woke": woke}

        if op_id == "work_items.done":
            item, event = await work_items_service.done_work_item(
                arguments["item_id"],
                expected_version=arguments.get("expected_version"),
                resolution=str(arguments.get("resolution") or ""),
                broadcaster=broadcaster,
            )
            return {"item": item, "event": event}

        if op_id == "work_items.cancel":
            item, event = await work_items_service.cancel_work_item(
                arguments["item_id"],
                expected_version=arguments.get("expected_version"),
                reason=str(arguments.get("reason") or ""),
                broadcaster=broadcaster,
            )
            return {"item": item, "event": event}

        raise PublicOpError(ErrorCode.INVALID, f"unknown operation: {op_id}")
    except PublicOpError:
        raise
    except db_work_items.WorkItemNotFound as exc:
        raise PublicOpError(ErrorCode.NOT_FOUND, str(exc)) from None
    except db_work_items.WorkItemConflict as exc:
        details: dict[str, Any] = {"reason": exc.reason}
        if exc.current_version is not None:
            details["current_version"] = exc.current_version
        if exc.current_status is not None:
            details["state"] = exc.current_status
        if exc.current_asks is not None:
            details["asks"] = exc.current_asks
        raise PublicOpError(ErrorCode.CONFLICT, str(exc), details=details) from None
    except validator.NeedsYouValidationError as exc:
        raise PublicOpError(
            ErrorCode.INVALID,
            str(exc),
            details={"reason": "needs_you_validation_failed", "violations": exc.violations},
        ) from None
    except (db_work_items.WorkItemValidationError, ValueError) as exc:
        reason = getattr(exc, "reason", "invalid")
        raise PublicOpError(ErrorCode.INVALID, str(exc), details={"reason": reason}) from None
