"""Agent tools for Multi-Bot Group Rooms.

Mounted dynamically by ``ManagerOps._with_bot_room_tools`` only when ``bot_collab.rooms.enabled``
is true (static ``MANAGER_TOOLS`` stays untouched).
"""

from __future__ import annotations

from typing import Any

from ...db import bot_rooms as db_bot_rooms
from .. import bot_rooms as bot_rooms_service
from . import Call, ErrorCode, OpError, PublicOpError, Risk, Tool

BOT_ROOM_POST_TOOL_NAME = "looper_bot_room_post"
BOT_ROOM_READ_TOOL_NAME = "looper_bot_room_read"
BOT_ROOM_MEMBERS_TOOL_NAME = "looper_bot_room_members"

BOT_ROOMS_CONTRACT = """\
## Multi-Bot Group Rooms (looper_bot_room_post / looper_bot_room_read / looper_bot_room_members)
- Use `looper_bot_room_read(room_id, after_message_id?, limit?)` to inspect room state, members, and messages.
- Use `looper_bot_room_members(room_id)` to list room members and their roles/muted flags.
- Use `looper_bot_room_post(room_id, body, reply_to_message_id?, idempotency_key?)` to post in an active room
  where you are a non-observer member:
  - Only explicitly `@mentioned` peer Bots are woken (up to `max_wakes_per_message`, default 2).
  - Never post pure polite acknowledgements ("收到"/"thanks"/"ok")—they are suppressed and do not wake peers.
  - Respect `[CONVERGENCE NUDGE]` notices and conclude or escalate to the operator rather than looping.
"""


def _rethrow_op_error(exc: PublicOpError) -> None:
    raise OpError(exc.code, str(exc), details=exc.details) from None


async def _run_bot_room_post(call: Call) -> dict[str, Any]:
    args = call.arguments
    try:
        res = await bot_rooms_service.post_message(
            room_id=str(args["room_id"]),
            sender_kind="bot",
            sender_id=call.scope.manager_id,
            body=str(args["body"]),
            reply_to_message_id=args.get("reply_to_message_id"),
            idempotency_key=args.get("idempotency_key"),
            bus=call.platform.bus,
            broadcaster=getattr(call.platform, "broadcaster", None),
        )
        msg = res["message"]
        room = res["room"]
        return {
            "message_id": msg["message_id"],
            "room_id": msg["room_id"],
            "woken_bots": res["woken_bots"],
            "suppressed_bots": res["suppressed_bots"],
            "wake_suppressed_reason": msg.get("wake_suppressed_reason"),
            "auto_round_count": int(room["auto_round_count"]),
            "deduplicated": bool(res["deduplicated"]),
        }
    except PublicOpError as exc:
        _rethrow_op_error(exc)
        raise  # pragma: no cover


async def _run_bot_room_read(call: Call) -> dict[str, Any]:
    args = call.arguments
    try:
        await bot_rooms_service.require_enabled()
        raw_limit = args.get("limit", 20)
        limit = max(1, min(int(raw_limit), 50))
        return await db_bot_rooms.get_room(
            str(args["room_id"]),
            include_members=True,
            include_messages=True,
            after_message_id=args.get("after_message_id"),
            limit=limit,
        )
    except PublicOpError as exc:
        _rethrow_op_error(exc)
        raise  # pragma: no cover
    except db_bot_rooms.BotRoomNotFound as exc:
        raise OpError(ErrorCode.NOT_FOUND, str(exc), details={"reason": exc.reason}) from None


async def _run_bot_room_members(call: Call) -> dict[str, Any]:
    args = call.arguments
    try:
        await bot_rooms_service.require_enabled()
        room_id = str(args["room_id"])
        members = await db_bot_rooms.list_members(room_id)
        return {"room_id": room_id, "members": members}
    except PublicOpError as exc:
        _rethrow_op_error(exc)
        raise  # pragma: no cover
    except db_bot_rooms.BotRoomNotFound as exc:
        raise OpError(ErrorCode.NOT_FOUND, str(exc), details={"reason": exc.reason}) from None


BOT_ROOM_POST_TOOL = Tool(
    name=BOT_ROOM_POST_TOOL_NAME,
    description=(
        "Post a message to an active Multi-Bot Group Room as a non-observer member. "
        "Explicitly @mention peer Bots to wake them (bounded by max_wakes_per_message). "
        "Pure polite acknowledgements never wake peers."
    ),
    schema={
        "type": "object",
        "required": ["room_id", "body"],
        "additionalProperties": False,
        "properties": {
            "room_id": {"type": "string", "minLength": 1, "maxLength": 128},
            "body": {"type": "string", "minLength": 1, "maxLength": 16000},
            "reply_to_message_id": {"type": ["string", "null"], "maxLength": 128},
            "idempotency_key": {"type": ["string", "null"], "maxLength": 128},
        },
    },
    risk=Risk.WRITE,
    run=_run_bot_room_post,
)

BOT_ROOM_READ_TOOL = Tool(
    name=BOT_ROOM_READ_TOOL_NAME,
    description=(
        "Read a Multi-Bot Group Room's metadata, members, and recent messages (default 20, max 50)."
    ),
    schema={
        "type": "object",
        "required": ["room_id"],
        "additionalProperties": False,
        "properties": {
            "room_id": {"type": "string", "minLength": 1, "maxLength": 128},
            "after_message_id": {"type": ["string", "null"], "maxLength": 128},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50},
        },
    },
    risk=Risk.READ,
    run=_run_bot_room_read,
)

BOT_ROOM_MEMBERS_TOOL = Tool(
    name=BOT_ROOM_MEMBERS_TOOL_NAME,
    description="List members of a Multi-Bot Group Room along with their role, muted, and enabled status.",
    schema={
        "type": "object",
        "required": ["room_id"],
        "additionalProperties": False,
        "properties": {
            "room_id": {"type": "string", "minLength": 1, "maxLength": 128},
        },
    },
    risk=Risk.READ,
    run=_run_bot_room_members,
)

TOOLS: tuple[Tool, ...] = (
    BOT_ROOM_POST_TOOL,
    BOT_ROOM_READ_TOOL,
    BOT_ROOM_MEMBERS_TOOL,
)
TOOL_NAMES: frozenset[str] = frozenset(tool.name for tool in TOOLS)


async def enabled(*, pool: Any = None) -> bool:
    return await bot_rooms_service.enabled(pool=pool)
