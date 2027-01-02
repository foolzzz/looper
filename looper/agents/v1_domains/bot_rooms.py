"""HTTP v1 domain for Multi-Bot Group Rooms (Track B, v2.19.0)."""

from __future__ import annotations

from typing import Any

from ...db import bot_rooms as db_bot_rooms
from .. import bot_collab_guards as guards
from .. import bot_rooms as bot_rooms_service
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _STR, _array, _object
from ..ops import ErrorCode, PublicOpError

_NON_EMPTY = {"type": "string", "minLength": 1}

BOT_ROOM_SETTINGS_VIEW = _object(
    {
        "enabled": _BOOL,
        "default_max_wakes_per_message": _INT,
        "default_max_auto_rounds": _INT,
    },
    closed=True,
)

BOT_GROUP_ROOM_VIEW = _object(
    {
        "room_id": _STR,
        "name": _STR,
        "topic": _STR,
        "status": _STR,
        "work_item_id": _NULL_STR,
        "target_host_id": _NULL_STR,
        "max_wakes_per_message": _INT,
        "max_auto_rounds": _INT,
        "auto_round_count": _INT,
        "created_by": _STR,
        "created_at": _NULL_STR,
        "updated_at": _NULL_STR,
        "archived_at": _NULL_STR,
    },
    closed=True,
)

BOT_GROUP_ROOM_MEMBER_VIEW = _object(
    {
        "room_id": _STR,
        "bot_id": _STR,
        "name": _STR,
        "role": _STR,
        "muted": _BOOL,
        "enabled": _BOOL,
        "joined_at": _NULL_STR,
    },
    closed=True,
)

BOT_GROUP_ROOM_MESSAGE_VIEW = _object(
    {
        "message_id": _STR,
        "room_id": _STR,
        "sender_kind": _STR,
        "sender_id": _STR,
        "body": _STR,
        "mentions": _array(_STR),
        "woken_bots": _array(_STR),
        "suppressed_bots": _array(_STR),
        "wake_suppressed_reason": _NULL_STR,
        "reply_to_message_id": _NULL_STR,
        "idempotency_key": _NULL_STR,
        "round_no": _INT,
        "created_at": _NULL_STR,
    },
    closed=True,
)

RESULTS: dict[str, Any] = {}

OPERATIONS = (
    Operation(
        "bot_rooms.settings_get",
        "POST",
        "/api/v1/bot_rooms/settings/get",
        "Get Multi-Bot Group Rooms settings.",
        "Get Multi-Bot Group Rooms settings. Returns bot_collab.rooms.enabled and default fanout/round limits.",
        _object({}, [], closed=True),
        BOT_ROOM_SETTINGS_VIEW,
        risk="read",
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "bot_rooms.settings_set",
        "POST",
        "/api/v1/bot_rooms/settings/set",
        "Update Multi-Bot Group Rooms settings.",
        "Update Multi-Bot Group Rooms settings. Configures enabled, default_max_wakes_per_message, and default_max_auto_rounds.",
        _object(
            {
                "enabled": _BOOL,
                "default_max_wakes_per_message": {
                    "type": "integer",
                    "minimum": bot_rooms_service.MIN_MAX_WAKES_PER_MESSAGE,
                    "maximum": bot_rooms_service.MAX_MAX_WAKES_PER_MESSAGE,
                },
                "default_max_auto_rounds": {
                    "type": "integer",
                    "minimum": bot_rooms_service.MIN_MAX_AUTO_ROUNDS,
                    "maximum": bot_rooms_service.MAX_MAX_AUTO_ROUNDS,
                },
            },
            [],
            closed=True,
        ),
        BOT_ROOM_SETTINGS_VIEW,
        risk="write",
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "bot_rooms.list",
        "POST",
        "/api/v1/bot_rooms/list",
        "List Multi-Bot Group Rooms.",
        "List Multi-Bot Group Rooms. Supports optional status, bot_id, work_item_id, and limit filters.",
        _object(
            {
                "status": {"type": ["string", "null"], "enum": [*sorted(bot_rooms_service.VALID_ROOM_STATUSES), None]},
                "bot_id": _NULL_STR,
                "work_item_id": _NULL_STR,
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
            },
            [],
            closed=True,
        ),
        _object({"rooms": _array(BOT_GROUP_ROOM_VIEW)}, closed=True),
        risk="read",
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "bot_rooms.create",
        "POST",
        "/api/v1/bot_rooms/create",
        "Create a Multi-Bot Group Room.",
        "Create a Multi-Bot Group Room. Registers initial active bot members, optional coordinator, and Work Item link.",
        _object(
            {
                "name": {"type": "string", "minLength": 1, "maxLength": bot_rooms_service.MAX_ROOM_NAME_CHARS},
                "topic": {"type": ["string", "null"], "maxLength": bot_rooms_service.MAX_ROOM_TOPIC_CHARS},
                "member_bot_ids": _array(_NON_EMPTY),
                "coordinator_bot_id": _NULL_STR,
                "work_item_id": _NULL_STR,
                "target_host_id": _NULL_STR,
                "max_wakes_per_message": {
                    "type": "integer",
                    "minimum": bot_rooms_service.MIN_MAX_WAKES_PER_MESSAGE,
                    "maximum": bot_rooms_service.MAX_MAX_WAKES_PER_MESSAGE,
                },
                "max_auto_rounds": {
                    "type": "integer",
                    "minimum": bot_rooms_service.MIN_MAX_AUTO_ROUNDS,
                    "maximum": bot_rooms_service.MAX_MAX_AUTO_ROUNDS,
                },
            },
            ["name", "member_bot_ids"],
            closed=True,
        ),
        _object({"room": BOT_GROUP_ROOM_VIEW, "members": _array(BOT_GROUP_ROOM_MEMBER_VIEW)}, closed=True),
        risk="write",
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "bot_rooms.get",
        "POST",
        "/api/v1/bot_rooms/get",
        "Get a Multi-Bot Group Room, members, and messages.",
        "Get a Multi-Bot Group Room, members, and messages. Returns room metadata, member list, and ordered messages.",
        _object(
            {
                "room_id": _NON_EMPTY,
                "after_message_id": _NULL_STR,
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            ["room_id"],
            closed=True,
        ),
        _object(
            {
                "room": BOT_GROUP_ROOM_VIEW,
                "members": _array(BOT_GROUP_ROOM_MEMBER_VIEW),
                "messages": _array(BOT_GROUP_ROOM_MESSAGE_VIEW),
            },
            closed=True,
        ),
        risk="read",
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "bot_rooms.members_update",
        "POST",
        "/api/v1/bot_rooms/members/update",
        "Update Multi-Bot Group Room membership.",
        "Update Multi-Bot Group Room membership. Supports adding/removing bots and updating roles or muted flags.",
        _object(
            {
                "room_id": _NON_EMPTY,
                "add_bot_ids": _array(_NON_EMPTY),
                "remove_bot_ids": _array(_NON_EMPTY),
                "roles": {
                    "type": "object",
                    "additionalProperties": {"type": "string", "enum": sorted(bot_rooms_service.VALID_MEMBER_ROLES)},
                },
                "muted": {
                    "type": "object",
                    "additionalProperties": _BOOL,
                },
            },
            ["room_id"],
            closed=True,
        ),
        _object({"room_id": _STR, "members": _array(BOT_GROUP_ROOM_MEMBER_VIEW)}, closed=True),
        risk="write",
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "bot_rooms.post",
        "POST",
        "/api/v1/bot_rooms/post",
        "Post an operator message to a Multi-Bot Group Room.",
        "Post an operator message to a Multi-Bot Group Room. Resets auto_round_count and wakes mentioned bots or coordinator.",
        _object(
            {
                "room_id": _NON_EMPTY,
                "body": {"type": "string", "minLength": 1, "maxLength": guards.MAX_BODY_CHARS},
                "reply_to_message_id": _NULL_STR,
                "idempotency_key": _NULL_STR,
            },
            ["room_id", "body"],
            closed=True,
        ),
        _object(
            {
                "message": BOT_GROUP_ROOM_MESSAGE_VIEW,
                "woken_bots": _array(_STR),
                "suppressed_bots": _array(_STR),
            },
            closed=True,
        ),
        risk="write",
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "bot_rooms.archive",
        "POST",
        "/api/v1/bot_rooms/archive",
        "Archive a Multi-Bot Group Room.",
        "Archive a Multi-Bot Group Room. Marks the room archived so no further posts or member changes occur.",
        _object({"room_id": _NON_EMPTY}, ["room_id"], closed=True),
        _object({"room": BOT_GROUP_ROOM_VIEW}, closed=True),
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
        if op_id == "bot_rooms.settings_get":
            return await bot_rooms_service.get_settings()

        if op_id == "bot_rooms.settings_set":
            return await bot_rooms_service.set_settings(
                enabled_value=arguments.get("enabled"),
                default_max_wakes_per_message=arguments.get("default_max_wakes_per_message"),
                default_max_auto_rounds=arguments.get("default_max_auto_rounds"),
            )

        # All other operations fail-closed with 403 feature_disabled when bot_collab.rooms.enabled is false.
        await bot_rooms_service.require_enabled()

        if op_id == "bot_rooms.list":
            rooms = await db_bot_rooms.list_rooms(
                status=arguments.get("status"),
                bot_id=arguments.get("bot_id"),
                work_item_id=arguments.get("work_item_id"),
                limit=int(arguments.get("limit", 50)),
            )
            return {"rooms": rooms}

        if op_id == "bot_rooms.create":
            return await bot_rooms_service.create_room(
                name=arguments["name"],
                topic=arguments.get("topic") or "",
                member_bot_ids=arguments["member_bot_ids"],
                coordinator_bot_id=arguments.get("coordinator_bot_id"),
                work_item_id=arguments.get("work_item_id"),
                target_host_id=arguments.get("target_host_id"),
                max_wakes_per_message=arguments.get("max_wakes_per_message"),
                max_auto_rounds=arguments.get("max_auto_rounds"),
                created_by="operator",
            )

        if op_id == "bot_rooms.get":
            return await db_bot_rooms.get_room(
                arguments["room_id"],
                include_members=True,
                include_messages=True,
                after_message_id=arguments.get("after_message_id"),
                limit=int(arguments.get("limit", 50)),
            )

        if op_id == "bot_rooms.members_update":
            return await bot_rooms_service.update_room_members(
                room_id=arguments["room_id"],
                add_bot_ids=arguments.get("add_bot_ids") or (),
                remove_bot_ids=arguments.get("remove_bot_ids") or (),
                roles=arguments.get("roles"),
                muted=arguments.get("muted"),
            )

        if op_id == "bot_rooms.post":
            res = await bot_rooms_service.post_message(
                room_id=arguments["room_id"],
                sender_kind="operator",
                sender_id="operator",
                body=arguments["body"],
                reply_to_message_id=arguments.get("reply_to_message_id"),
                idempotency_key=arguments.get("idempotency_key"),
                bus=bus,
                broadcaster=broadcaster,
            )
            return {
                "message": res["message"],
                "woken_bots": res["woken_bots"],
                "suppressed_bots": res["suppressed_bots"],
            }

        if op_id == "bot_rooms.archive":
            room = await bot_rooms_service.archive_room(arguments["room_id"])
            return {"room": room}

        raise PublicOpError(ErrorCode.INVALID, f"unknown operation: {op_id}")
    except PublicOpError:
        raise
    except db_bot_rooms.BotRoomNotFound as exc:
        raise PublicOpError(ErrorCode.NOT_FOUND, str(exc), details={"reason": exc.reason}) from None
    except db_bot_rooms.BotRoomConflict as exc:
        raise PublicOpError(ErrorCode.CONFLICT, str(exc), details={"reason": exc.reason}) from None
    except ValueError as exc:
        raise PublicOpError(ErrorCode.INVALID, str(exc), details={"reason": "invalid"}) from None
