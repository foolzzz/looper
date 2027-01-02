"""HTTP v1 domain for Async Bot Mail & Peer Bot Directory (Track A, v2.19.0)."""

from __future__ import annotations

from typing import Any

from ...db import bot_mail as db_bot_mail
from .. import bot_collab_guards as guards
from .. import bot_mail as bot_mail_service
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _STR, _array, _object
from ..ops import ErrorCode, PublicOpError

_NON_EMPTY = {"type": "string", "minLength": 1}
_STATUS_ENUM = {"type": "string", "enum": sorted(guards.VALID_MAIL_THREAD_STATUSES)}

BOT_DIRECTORY_ENTRY_VIEW = _object(
    {
        "id": _STR,
        "name": _STR,
        "description": _STR,
        "routing_hint": _STR,
        "scope": _STR,
        "aliases": _array(_STR),
    },
    closed=True,
)

BOT_MAIL_THREAD_VIEW = _object(
    {
        "thread_id": _STR,
        "subject": _STR,
        "kind": _STR,
        "status": _STR,
        "initiator_bot_id": _STR,
        "current_owner_bot_id": _STR,
        "work_item_id": _NULL_STR,
        "target_host_id": _NULL_STR,
        "hop_count": _INT,
        "max_hops": _INT,
        "effective_capabilities": _array(_STR),
        "circuit_break_reason": _NULL_STR,
        "created_at": _NULL_STR,
        "updated_at": _NULL_STR,
        "closed_at": _NULL_STR,
    },
    closed=True,
)

BOT_MAIL_MESSAGE_VIEW = _object(
    {
        "message_id": _STR,
        "thread_id": _STR,
        "parent_message_id": _NULL_STR,
        "from_bot_id": _STR,
        "to_bot_id": _STR,
        "message_kind": _STR,
        "caller_tier": _STR,
        "body": _STR,
        "hop_no": _INT,
        "target_host_id": _NULL_STR,
        "idempotency_key": _NULL_STR,
        "wakes_target": _BOOL,
        "wake_suppressed_reason": _NULL_STR,
        "read_at": _NULL_STR,
        "created_at": _NULL_STR,
    },
    closed=True,
)

BOT_MAIL_SETTINGS_VIEW = _object(
    {
        "enabled": _BOOL,
        "max_hops": _INT,
    },
    closed=True,
)

RESULTS: dict[str, Any] = {}

OPERATIONS = (
    Operation(
        "bot_mail.settings_get",
        "POST",
        "/api/v1/bot_mail/settings/get",
        "Get Async Bot Mail settings.",
        "Get Async Bot Mail settings. Returns bot_collab.mail.enabled and max_hops.",
        _object({}, [], closed=True),
        BOT_MAIL_SETTINGS_VIEW,
        risk="read",
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "bot_mail.settings_set",
        "POST",
        "/api/v1/bot_mail/settings/set",
        "Update Async Bot Mail settings.",
        "Update Async Bot Mail settings. Configures bot_collab.mail.enabled and/or max_hops (1..10).",
        _object(
            {
                "enabled": _BOOL,
                "max_hops": {"type": "integer", "minimum": guards.MIN_MAX_HOPS, "maximum": guards.MAX_MAX_HOPS},
            },
            [],
            closed=True,
        ),
        BOT_MAIL_SETTINGS_VIEW,
        risk="write",
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "bot_mail.directory",
        "POST",
        "/api/v1/bot_mail/directory",
        "List active peer Bots in the Bot Mail directory.",
        "List active peer Bots in the Bot Mail directory. Supports an optional search query.",
        _object({"query": _NULL_STR}, [], closed=True),
        _object({"bots": _array(BOT_DIRECTORY_ENTRY_VIEW), "total": _INT}, closed=True),
        risk="read",
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "bot_mail.threads_list",
        "POST",
        "/api/v1/bot_mail/threads/list",
        "List Bot Mail threads.",
        "List Bot Mail threads. Supports bot_id, status, work_item_id filters and cursor pagination.",
        _object(
            {
                "bot_id": _NULL_STR,
                "status": {"type": ["string", "null"], "enum": [*sorted(guards.VALID_MAIL_THREAD_STATUSES), None]},
                "work_item_id": _NULL_STR,
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                "cursor": _NULL_STR,
            },
            [],
            closed=True,
        ),
        _object({"threads": _array(BOT_MAIL_THREAD_VIEW), "next_cursor": _NULL_STR}, closed=True),
        risk="read",
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "bot_mail.thread_get",
        "POST",
        "/api/v1/bot_mail/threads/get",
        "Get a Bot Mail thread and its messages.",
        "Get a Bot Mail thread and its messages. Returns thread metadata and ordered message history.",
        _object({"thread_id": _NON_EMPTY}, ["thread_id"], closed=True),
        _object({"thread": BOT_MAIL_THREAD_VIEW, "messages": _array(BOT_MAIL_MESSAGE_VIEW)}, closed=True),
        risk="read",
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "bot_mail.send",
        "POST",
        "/api/v1/bot_mail/send",
        "Send a Bot Mail message.",
        "Send a Bot Mail message. Supports async 'question' or 'handoff'; rejects 'status' (use Work Items).",
        _object(
            {
                "from_bot_id": _NON_EMPTY,
                "to_bot_id": _NON_EMPTY,
                "kind": _NON_EMPTY,
                "subject": {"type": "string", "minLength": 1, "maxLength": guards.MAX_SUBJECT_CHARS},
                "body": {"type": "string", "minLength": 1, "maxLength": guards.MAX_BODY_CHARS},
                "caller_tier": _NULL_STR,
                "work_item_id": _NULL_STR,
                "target_host_id": _NULL_STR,
                "idempotency_key": _NULL_STR,
            },
            ["from_bot_id", "to_bot_id", "kind", "subject", "body"],
            closed=True,
        ),
        _object(
            {
                "thread": BOT_MAIL_THREAD_VIEW,
                "message": BOT_MAIL_MESSAGE_VIEW,
                "deduplicated": _BOOL,
            },
            closed=True,
        ),
        risk="write",
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "bot_mail.reply",
        "POST",
        "/api/v1/bot_mail/reply",
        "Reply to a Bot Mail message.",
        "Reply to a Bot Mail message. Applies anti-echo suppression and hop-cap circuit breaking.",
        _object(
            {
                "message_id": _NON_EMPTY,
                "from_bot_id": _NON_EMPTY,
                "body": {"type": "string", "minLength": 1, "maxLength": guards.MAX_BODY_CHARS},
                "caller_tier": _NULL_STR,
                "idempotency_key": _NULL_STR,
            },
            ["message_id", "from_bot_id", "body"],
            closed=True,
        ),
        _object(
            {
                "thread": BOT_MAIL_THREAD_VIEW,
                "message": BOT_MAIL_MESSAGE_VIEW,
                "deduplicated": _BOOL,
            },
            closed=True,
        ),
        risk="write",
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "bot_mail.thread_close",
        "POST",
        "/api/v1/bot_mail/threads/close",
        "Close a Bot Mail thread.",
        "Close a Bot Mail thread. Marks the thread closed so no further automatic wakeups occur.",
        _object(
            {
                "thread_id": _NON_EMPTY,
                "reason": _NULL_STR,
            },
            ["thread_id"],
            closed=True,
        ),
        _object({"thread": BOT_MAIL_THREAD_VIEW}, closed=True),
        risk="write",
        level=ActionLevel.INSIDE,
    ),
)


async def run(server, operation, arguments, principal, headers):
    del principal, headers
    op_id = operation.operation_id
    broadcaster = getattr(server, "_broadcaster", None) or getattr(server, "broadcaster", None)
    bus = (
        getattr(server, "_bus", None)
        or getattr(server, "bus", None)
        or getattr(getattr(server, "_web_adapter", None), "_bus", None)
    )

    try:
        if op_id == "bot_mail.settings_get":
            return await bot_mail_service.get_settings()

        if op_id == "bot_mail.settings_set":
            return await bot_mail_service.set_settings(
                enabled_value=arguments.get("enabled"),
                max_hops=arguments.get("max_hops"),
            )

        # All other operations fail-closed with 403 feature_disabled when bot_collab.mail.enabled is false.
        await bot_mail_service.require_enabled()

        if op_id == "bot_mail.directory":
            bots = await bot_mail_service.list_peer_bot_directory(
                exclude_bot_id=None,
                query=arguments.get("query"),
            )
            return {"bots": bots, "total": len(bots)}

        if op_id == "bot_mail.threads_list":
            return await db_bot_mail.list_threads(
                bot_id=arguments.get("bot_id"),
                status=arguments.get("status"),
                work_item_id=arguments.get("work_item_id"),
                limit=int(arguments.get("limit", 50)),
                cursor=arguments.get("cursor"),
            )

        if op_id == "bot_mail.thread_get":
            return await db_bot_mail.get_thread(arguments["thread_id"], include_messages=True)

        if op_id == "bot_mail.send":
            return await bot_mail_service.send_mail(
                from_bot_id=arguments["from_bot_id"],
                to_bot_id=arguments["to_bot_id"],
                kind=arguments["kind"],
                subject=arguments["subject"],
                body=arguments["body"],
                caller_tier=arguments.get("caller_tier") or "operator",
                work_item_id=arguments.get("work_item_id"),
                target_host_id=arguments.get("target_host_id"),
                idempotency_key=arguments.get("idempotency_key"),
                bus=bus,
                broadcaster=broadcaster,
            )

        if op_id == "bot_mail.reply":
            return await bot_mail_service.reply_mail(
                message_id=arguments["message_id"],
                from_bot_id=arguments["from_bot_id"],
                body=arguments["body"],
                caller_tier=arguments.get("caller_tier") or "operator",
                idempotency_key=arguments.get("idempotency_key"),
                bus=bus,
                broadcaster=broadcaster,
            )

        if op_id == "bot_mail.thread_close":
            thread = await bot_mail_service.close_thread(
                arguments["thread_id"],
                reason=arguments.get("reason"),
                broadcaster=broadcaster,
            )
            return {"thread": thread}

        raise PublicOpError(ErrorCode.INVALID, f"unknown operation: {op_id}")
    except PublicOpError:
        raise
    except db_bot_mail.BotMailNotFound as exc:
        raise PublicOpError(ErrorCode.NOT_FOUND, str(exc), details={"reason": exc.reason}) from None
    except db_bot_mail.BotMailConflict as exc:
        raise PublicOpError(ErrorCode.CONFLICT, str(exc), details={"reason": exc.reason}) from None
    except ValueError as exc:
        raise PublicOpError(ErrorCode.INVALID, str(exc), details={"reason": "invalid"}) from None
