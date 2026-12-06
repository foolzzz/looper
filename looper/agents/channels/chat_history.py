"""Telegram and Lark answers in chat_messages, stored once their channel has tried to send them.

The Manager stores the user's message when it comes in and names the record of
its answer in the answer's metadata (``CHAT_RECORD``: the chat's session and the
message id); the channel's outbound loop stores the answer after sending it, as
sent, or as not delivered with why (``DeliveryFailure``) and the channel's
error. An answer without a record is not stored: one about a user gate (its
discussion keeps it) or a Telegram group's. The web channel stores its own.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from ...db import chat as db_chat
from ...db.connection import PoolNotInitializedError
from ..message import MessageEnvelope
from .. import chat_attachments
from .base import DeliveryFailure, DeliveryReceipt

logger = logging.getLogger(__name__)

CHAT_RECORD = "chat_record"
# What is kept of the channel's error with an answer it did not deliver.
DELIVERY_ERROR_MAX_CHARS = 500


def chat_record(session_id: str, message_id: str, *, manager_session: str | None = None) -> dict[str, str]:
    """The metadata entry that has the channel store an answer under ``session_id`` as ``message_id``."""
    return {"session_id": session_id, "message_id": message_id,
            **({"manager_session": manager_session} if manager_session is not None else {})}


async def record_reply(channel: str, envelope: MessageEnvelope, receipt: DeliveryReceipt, *,
                       runtime_root: Path | None = None) -> None:
    """Store the answer ``envelope`` as ``receipt`` says the channel delivered it, when the Manager named its
    record. A storage failure is logged, never raised: the channel goes on."""
    from .. import gate_commands

    gate_commands.settle(envelope.metadata.get(gate_commands.SNAPSHOT_TOKEN), receipt.success)
    record: Any = envelope.metadata.get(CHAT_RECORD)
    text = str(envelope.payload.get("text") or "")
    if runtime_root is not None:
        text = chat_attachments.redact(text, runtime_root, paths=envelope.metadata.get("attachment_paths", ()))
    if not isinstance(record, dict) or not record.get("session_id") or not record.get("message_id") or not text:
        return
    if envelope.source.agent_type != "manager":
        return
    failure = None if receipt.success else receipt.failure or DeliveryFailure.SEND_FAILED
    error = None if receipt.success or not receipt.error else receipt.error[:DELIVERY_ERROR_MAX_CHARS]
    try:
        await db_chat.save_channel_message(session_id=record["session_id"], message_id=record["message_id"],
                                           role="assistant", content=text, channel=channel,
                                           manager_id=envelope.source.agent_id, delivery_failure=failure,
                                           delivery_error=error, manager_session=record.get("manager_session"))
    except Exception:
        logger.warning("could not store a %s answer in %s", channel, record["session_id"], exc_info=True)


def _missing_mask(indexes: list[int]) -> int:
    """One bit per missing card index. Indexes past 30 do not fit the integer column and are left out."""
    mask = 0
    for index in indexes:
        if 0 <= index < 31:
            mask |= 1 << index
    return mask


async def note_cards_undelivered(envelope: MessageEnvelope, indexes: list[int]) -> None:
    """Record which cards of a delivered answer did not go out, on the same chat row. The column is a bitset, never
    text in the body. A storage failure is logged, never raised."""
    record: Any = envelope.metadata.get(CHAT_RECORD)
    mask = _missing_mask(indexes)
    if mask <= 0 or not isinstance(record, dict) or not record.get("session_id") or not record.get("message_id"):
        return
    try:
        await db_chat.set_cards_undelivered(record["session_id"], record["message_id"], mask)
    except Exception:
        logger.warning("could not note undelivered cards on %s", record.get("session_id"), exc_info=True)


async def reconcile_delivered_card(follow: dict[str, Any]) -> bool:
    """A replayed card arrived: clear its index on the parent's missing-card bitset. Clearing it again is a no-op.

    True when there is nothing to clear or the clear landed. A storage failure is logged and returns False, never
    raised, so the caller can leave the card unmarked and try the clear again.
    """
    record: Any = follow.get("record")
    index = follow.get("index")
    if not isinstance(record, dict) or not isinstance(index, int):
        return True
    if not record.get("session_id") or not record.get("message_id"):
        return True
    try:
        await db_chat.clear_delivered_card(record["session_id"], record["message_id"], index)
    except PoolNotInitializedError:
        # This process has no chat database, so the missing-card bit was never stored.
        return True
    except Exception:
        logger.warning("could not clear delivered card %s on %s", index, record.get("session_id"), exc_info=True)
        return False
    return True
