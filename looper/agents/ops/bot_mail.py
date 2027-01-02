"""Agent tools for Async Bot Mail, Peer Directory Discovery, and shared Work Item reading.

Mounted dynamically by ``ManagerOps._with_bot_mail_tools`` only when ``bot_collab.mail.enabled``
is true (static ``MANAGER_TOOLS`` stays untouched).
"""

from __future__ import annotations

from typing import Any

from .. import bot_mail as bot_mail_service
from . import Call, ErrorCode, OpError, PublicOpError, Risk, Tool

BOT_LIST_TOOL_NAME = "looper_bot_list"
BOT_MAIL_SEND_TOOL_NAME = "looper_bot_mail_send"
BOT_MAIL_REPLY_TOOL_NAME = "looper_bot_mail_reply"
BOT_WORK_ITEM_READ_TOOL_NAME = "looper_bot_work_item_read"

BOT_MAIL_CONTRACT = """\
## Async Bot Mail & Shared Work Items (looper_bot_list / looper_bot_mail_send / looper_bot_mail_reply / looper_bot_work_item_read)
- Use `looper_bot_list` to discover active peer Bots and their scope/specialties.
- Use `looper_bot_mail_send(to_bot, type, subject, body, work_item_id?)` ONLY for:
  - `type="question"`: non-blocking async question (you keep ownership; the peer's reply wakes you).
  - `type="handoff"`: formal ownership transfer to the peer Bot (attaches/transfers the linked Work Item).
- NEVER mail status or progress updates (`type="status"` is rejected); record progress on the linked Work Item
  and read peers' progress with `looper_bot_work_item_read(work_item_id)`.
- Use `looper_bot_mail_reply(message_id, body)` to answer an incoming Bot Mail. Do NOT send pure polite
  acknowledgements ("收到"/"thanks"/"ok")—they are suppressed and waste turns.
"""


def _rethrow_op_error(exc: PublicOpError) -> None:
    raise OpError(exc.code, str(exc), details=exc.details, field=exc.field) from None


async def _run_bot_list(call: Call) -> dict[str, Any]:
    try:
        await bot_mail_service.require_enabled()
        query = call.arguments.get("query")
        bots = await bot_mail_service.list_peer_bot_directory(
            exclude_bot_id=call.scope.manager_id,
            query=str(query) if isinstance(query, str) else None,
        )
        return {"bots": bots, "total": len(bots)}
    except PublicOpError as exc:
        _rethrow_op_error(exc)
        raise  # pragma: no cover


async def _run_bot_mail_send(call: Call) -> dict[str, Any]:
    args = call.arguments
    try:
        res = await bot_mail_service.send_mail(
            from_bot_id=call.scope.manager_id,
            to_bot_id=str(args["to_bot"]),
            kind=str(args["type"]),
            subject=str(args["subject"]),
            body=str(args["body"]),
            caller_tier="manager",
            work_item_id=args.get("work_item_id"),
            target_host_id=args.get("target_host_id"),
            idempotency_key=args.get("idempotency_key"),
            bus=call.platform.bus,
            broadcaster=getattr(call.platform, "broadcaster", None),
        )
        thread = res["thread"]
        message = res["message"]
        return {
            "thread_id": thread["thread_id"],
            "message_id": message["message_id"],
            "status": thread["status"],
            "work_item_id": thread.get("work_item_id"),
            "wakes_target": message["wakes_target"],
            "deduplicated": bool(res["deduplicated"]),
        }
    except PublicOpError as exc:
        _rethrow_op_error(exc)
        raise  # pragma: no cover


async def _run_bot_mail_reply(call: Call) -> dict[str, Any]:
    args = call.arguments
    try:
        res = await bot_mail_service.reply_mail(
            message_id=str(args["message_id"]),
            from_bot_id=call.scope.manager_id,
            body=str(args["body"]),
            caller_tier="manager",
            idempotency_key=args.get("idempotency_key"),
            bus=call.platform.bus,
            broadcaster=getattr(call.platform, "broadcaster", None),
        )
        thread = res["thread"]
        message = res["message"]
        return {
            "thread_id": thread["thread_id"],
            "message_id": message["message_id"],
            "hop_no": message["hop_no"],
            "thread_status": thread["status"],
            "wakes_target": message["wakes_target"],
            "wake_suppressed_reason": message.get("wake_suppressed_reason"),
            "deduplicated": bool(res["deduplicated"]),
        }
    except PublicOpError as exc:
        _rethrow_op_error(exc)
        raise  # pragma: no cover


async def _run_bot_work_item_read(call: Call) -> dict[str, Any]:
    try:
        return await bot_mail_service.read_work_item_for_bot(str(call.arguments["work_item_id"]))
    except PublicOpError as exc:
        _rethrow_op_error(exc)
        raise  # pragma: no cover


BOT_LIST_TOOL = Tool(
    name=BOT_LIST_TOOL_NAME,
    description="List active, non-archived peer Bots in the directory (id, name, description, routing_hint, scope, aliases).",
    schema={
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "query": {"type": "string", "maxLength": 120},
        },
    },
    risk=Risk.READ,
    run=_run_bot_list,
)

BOT_MAIL_SEND_TOOL = Tool(
    name=BOT_MAIL_SEND_TOOL_NAME,
    description=(
        "Send an async Bot Mail to an active peer Bot. Allowed types: 'question' (keeps ownership, wakes peer) "
        "or 'handoff' (transfers ownership and links Work Item). Never send 'status' via mail; write status "
        "comments to the linked Work Item instead."
    ),
    schema={
        "type": "object",
        "required": ["to_bot", "type", "subject", "body"],
        "additionalProperties": False,
        "properties": {
            "to_bot": {"type": "string", "minLength": 1, "maxLength": 128},
            "type": {"type": "string", "enum": ["question", "handoff"]},
            "subject": {"type": "string", "minLength": 1, "maxLength": 200},
            "body": {"type": "string", "minLength": 1, "maxLength": 16000},
            "work_item_id": {"type": ["string", "null"]},
            "target_host_id": {"type": ["string", "null"]},
            "idempotency_key": {"type": ["string", "null"], "maxLength": 128},
        },
    },
    risk=Risk.WRITE,
    run=_run_bot_mail_send,
)

BOT_MAIL_REPLY_TOOL = Tool(
    name=BOT_MAIL_REPLY_TOOL_NAME,
    description=(
        "Reply to a received Bot Mail message. Automatically wakes the sender unless the reply is a pure "
        "polite acknowledgement or the thread's hop limit is reached."
    ),
    schema={
        "type": "object",
        "required": ["message_id", "body"],
        "additionalProperties": False,
        "properties": {
            "message_id": {"type": "string", "minLength": 1, "maxLength": 128},
            "body": {"type": "string", "minLength": 1, "maxLength": 16000},
            "idempotency_key": {"type": ["string", "null"], "maxLength": 128},
        },
    },
    risk=Risk.WRITE,
    run=_run_bot_mail_reply,
)

BOT_WORK_ITEM_READ_TOOL = Tool(
    name=BOT_WORK_ITEM_READ_TOOL_NAME,
    description=(
        "Read a shared Work Item's status, summary, recent events (including peer status updates), and links "
        "without waking other Bots."
    ),
    schema={
        "type": "object",
        "required": ["work_item_id"],
        "additionalProperties": False,
        "properties": {
            "work_item_id": {"type": "string", "minLength": 1, "maxLength": 128},
        },
    },
    risk=Risk.READ,
    run=_run_bot_work_item_read,
)

TOOLS: tuple[Tool, ...] = (
    BOT_LIST_TOOL,
    BOT_MAIL_SEND_TOOL,
    BOT_MAIL_REPLY_TOOL,
    BOT_WORK_ITEM_READ_TOOL,
)
TOOL_NAMES: frozenset[str] = frozenset(tool.name for tool in TOOLS)


async def enabled(*, pool: Any = None) -> bool:
    return await bot_mail_service.enabled(pool=pool)
