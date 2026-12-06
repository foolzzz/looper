"""Follow-up cards of an answer, each its own journaled unit.

A restart then sends only the cards that did not go out, never the answer text again. Units are appended for replay
and are not queued in this process: this process sends them itself, right after the append.
"""

from __future__ import annotations

import logging
from dataclasses import replace

from ..bus import MessageBus
from ..message import MessageEnvelope
from ..card_actions import Card
from .base import DeliveryReceipt
from .outbound import derived_key

logger = logging.getLogger(__name__)

CARD_FOLLOW_UP = "card_follow_up"


def card_message_id(parent_id: str, index: int) -> str:
    return f"{parent_id}:card:{index}"


def card_key(channel_id: str, parent_id: str, index: int) -> str:
    """The same key a gated Telegram card already uses, so a replay is one platform send."""
    return derived_key(channel_id, f"card:{parent_id}", index)


def follow_up(envelope: MessageEnvelope) -> dict | None:
    raw = envelope.metadata.get(CARD_FOLLOW_UP)
    if not isinstance(raw, dict) or not isinstance(raw.get("card"), dict):
        return None
    return raw


def failed_card(envelope: MessageEnvelope, receipt: DeliveryReceipt) -> bool:
    """A card unit that did not go out stays unmarked, so the next start sends it."""
    return follow_up(envelope) is not None and not receipt.success


def units(parent: MessageEnvelope, cards: list[Card], channel_id: str, *,
          reply_in_thread: bool = False) -> list[MessageEnvelope]:
    """One envelope per card. The card body lives here: a graceful shutdown compacts the marked parent away.

    ``record`` is only the chat row's ids, so a replay that delivers the card can clear that one index on the row.
    The row itself is not copied: a replay must not store the answer a second time. ``reply_in_thread`` is stored
    only when the answer was in a thread, so a replay can send the card there. Absence means it was not.
    """
    route = parent.metadata.get("reply_route")
    base = {"reply_route": dict(route)} if isinstance(route, dict) else {}
    record = parent.metadata.get("chat_record")
    stored = ({"session_id": record["session_id"], "message_id": record["message_id"]}
              if isinstance(record, dict) and record.get("session_id") and record.get("message_id") else None)
    thread = {"reply_in_thread": True} if reply_in_thread else {}
    return [replace(parent, message_id=card_message_id(parent.message_id, index), payload={},
                    metadata={**base, CARD_FOLLOW_UP: {"parent_id": parent.message_id, "index": index,
                                                       "card": card.to_dict(),
                                                       "key": card_key(channel_id, parent.message_id, index),
                                                       **thread,
                                                       **({"record": stored} if stored is not None else {})}})
            for index, card in enumerate(cards)]


async def remember(bus: MessageBus | None, envelopes: list[MessageEnvelope]) -> None:
    """Append ``envelopes`` for a later restart. A storage error is logged and the send still happens; a stop is not
    swallowed, so it cannot land between the append and the send without the caller seeing it."""
    if bus is None or not envelopes:
        return
    try:
        await bus.remember_for_replay(envelopes)
    except Exception:
        logger.warning("could not journal %d card follow-ups; this process still sends them", len(envelopes),
                       exc_info=True)
