"""Track answer bodies and card fallback independently of status messages."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace

from ...db import channel_outbox
from ..bus import MessageBus
from ..card_actions import Card
from ..log_redaction import redact
from ..message import MessageEnvelope
from . import outbound
from .base import DeliveryReceipt, PostOutcome, transport_receipt
from .outbound import ErrorClass

logger = logging.getLogger(__name__)

_RETRYABLE = {ErrorClass.RATE_LIMITED, ErrorClass.TRANSIENT}
_delivery_bus: ContextVar[MessageBus | None] = ContextVar("answer_delivery_bus", default=None)


@contextmanager
def journal_answer(bus: MessageBus):
    token = _delivery_bus.set(bus)
    try:
        yield
    finally:
        _delivery_bus.reset(token)


def answer_journal() -> MessageBus | None:
    return _delivery_bus.get()


def first_line(text: str) -> str:
    return text.partition("\n")[0][:200]


async def answer_uses_outbox(bus: MessageBus, envelope: MessageEnvelope, enabled: bool) -> bool:
    # Keep an in-progress answer on the same sender even when the operator changes the setting.
    state = envelope.metadata.get("answer_delivery", {})
    if "outbox" in state:
        return state["outbox"]
    if enabled:
        await bus.checkpoint_answer(envelope, {**state, "outbox": True})
    return enabled


class DirectAnswer:
    """Resume a legacy answer at its first unsent part; never repeat a possible send."""

    def __init__(self, bus: MessageBus, envelope: MessageEnvelope, channel: str, chat: str, text: str):
        self.bus, self.envelope = bus, envelope
        self.channel, self.chat = channel, chat
        self.channel_id = envelope.target.agent_id
        self.preview = first_line(text)
        self.key = outbound.derived_key(self.channel_id, f"direct-failure:{envelope.message_id}", 0)
        self.state = {"outbox": False, **envelope.metadata.get("answer_delivery", {})}
        self.deadline = asyncio.get_running_loop().time() + outbound.DELIVERY_DEADLINE

    async def save(self, **changes) -> None:
        self.state = {**self.state, **changes}
        await self.bus.checkpoint_answer(self.envelope, self.state)

    async def _send_with_receipt(self, part: int, send: Callable[[bool], Awaitable[str | None]],
                                 formatted: bool, *, save_after_send: bool) -> str | None:
        checkpoint: asyncio.Task[None] | None = None

        def accepted() -> None:
            nonlocal checkpoint
            if checkpoint is None:
                self.state = {**self.state, "next_part": part + 1, "in_flight": False}
                checkpoint = self.bus.checkpoint_answer_receipt(self.envelope, self.state)

        returned = False
        try:
            with transport_receipt(accepted):
                external_id = await send(formatted)
            returned = True
            return external_id
        finally:
            # Wait on interruption or before a later checkpoint for this part. A final send can
            # return directly to settlement while the bus owns its queued receipt.
            if checkpoint is not None and (not returned or save_after_send):
                await asyncio.shield(checkpoint)

    async def send_part(self, part: int, send: Callable[[bool], Awaitable[str | None]], *,
                        formatted: bool = False, checkpoint_success: bool = True) -> DeliveryReceipt:
        if part < self.state.get("next_part", 0):
            return DeliveryReceipt(self.channel, True, external_id=self.state.get("external_id"))
        failure = self.state.get("terminal")
        if failure is not None:
            return await self.fail(ErrorClass(failure), self.state["error"])
        if self.state.get("in_flight"):
            return await self.fail(ErrorClass.UNKNOWN, "interrupted while sending")

        formatted = formatted and not self.state.get("plain")
        save_after_send = checkpoint_success or bool(self.state.get("alert"))
        error_class = ErrorClass.TRANSIENT
        error = "delivery deadline expired"
        for attempt in range(outbound.MAX_RETRIES + 1):
            remaining = self.deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            if part < self.state.get("next_part", 0):
                return DeliveryReceipt(self.channel, True, external_id=self.state.get("external_id"))
            await self.save(in_flight=True)
            try:
                async with asyncio.timeout(remaining):
                    external_id = await self._send_with_receipt(
                        part, send, formatted, save_after_send=save_after_send)
            except Exception as exc:
                error_class, retry_after = outbound.classify(exc)
                error = redact(str(exc))
                if formatted and error_class == ErrorClass.REJECTED:
                    formatted = False
                    if part < self.state.get("next_part", 0):
                        return DeliveryReceipt(self.channel, True, external_id=self.state.get("external_id"))
                    await self.save(in_flight=True, plain=True)
                    try:
                        async with asyncio.timeout_at(self.deadline):
                            external_id = await self._send_with_receipt(
                                part, send, False, save_after_send=save_after_send)
                    except Exception as fallback:
                        error_class, retry_after = outbound.classify(fallback)
                        error = redact(str(fallback))
                    else:
                        return await self.sent(part, external_id, checkpoint_success)
                if error_class not in _RETRYABLE:
                    break
                await self.save(in_flight=False)
                delay = outbound.backoff(attempt + 1, retry_after)
                if attempt == outbound.MAX_RETRIES or asyncio.get_running_loop().time() + delay >= self.deadline:
                    break
                await asyncio.sleep(delay)
            else:
                return await self.sent(part, external_id, checkpoint_success)
        return await self.fail(error_class, error)

    async def sent(self, part: int, external_id: str | None, checkpoint: bool) -> DeliveryReceipt:
        if checkpoint or self.state.get("alert"):
            await self.save(next_part=part + 1, external_id=external_id, in_flight=False)
        return DeliveryReceipt(self.channel, True, external_id=external_id)

    async def complete(self, receipt: DeliveryReceipt) -> DeliveryReceipt:
        if receipt.success and self.state.get("alert"):
            try:
                await channel_outbox.clear_answer_failure(self.channel_id, self.key)
            except Exception:
                logger.exception("could not clear a recovered answer's failure record")
                return replace(receipt, pending=True)
        return receipt

    async def fail(self, error_class: ErrorClass, error: str) -> DeliveryReceipt:
        first_failure = not bool(self.state.get("alert_recorded"))
        if first_failure:
            logger.warning("%s answer delivery failed (%s): %s", self.channel_id, error_class, error)
            await self.save(in_flight=False, terminal=error_class, error=error, alert=True)
            try:
                await channel_outbox.record_answer_failure(self.channel_id, self.key, self.chat, self.preview,
                                                           error_class, error)
            except Exception:
                logger.exception("could not persist an answer delivery failure")
                return DeliveryReceipt(self.channel, False, error=error, pending=True)
            await self.save(alert_recorded=True)
        return DeliveryReceipt(self.channel, False, error=error,
                               outcome=PostOutcome.UNKNOWN if error_class == ErrorClass.UNKNOWN
                               else PostOutcome.REJECTED,
                               attempted=first_failure)


async def outbox_answer(bus: MessageBus, envelope: MessageEnvelope, channel: str,
                        send: Callable[[], Awaitable[DeliveryReceipt]]) -> DeliveryReceipt:
    """Keep the terminal receipt after the outbox row ages out."""
    state = envelope.metadata.get("answer_delivery", {})
    if (failure := state.get("outbox_failure")) is not None:
        return DeliveryReceipt(
            channel,
            False,
            error=failure["error"],
            outcome=PostOutcome(failure["outcome"]),
            attempted=False,
        )
    receipt = await send()
    if not receipt.success and not receipt.pending:
        await bus.checkpoint_answer(envelope, {**state, "outbox_failure": {
            "error": redact(receipt.error) if receipt.error else None, "outcome": receipt.result,
        }})
    return receipt


async def deliver_cards(
    bus: MessageBus, envelope: MessageEnvelope, channel: str, chat: str, cards: list[Card],
    send_card: Callable[[Card, int, bool], Awaitable[DeliveryReceipt]],
    send_text: Callable[[str, int], Awaitable[DeliveryReceipt]],
    *, body: DeliveryReceipt | None, enabled: bool, durable_cards: bool = False,
) -> DeliveryReceipt:
    """Preserve the sent body, completed cards and the decision to use a card's text on replay."""
    state = envelope.metadata.get("answer_delivery", {})
    if "card_index" not in state:
        state = {"card_index": 0, "outbox": state.get("outbox", enabled),
                 "body_external_id": body.external_id if body is not None else None}
        await bus.checkpoint_answer(envelope, state)
    use_outbox = state["outbox"]
    receipt = DeliveryReceipt(channel, True, external_id=state.get("card_external_id"))
    for index in range(state["card_index"], len(cards)):
        card = cards[index]
        if state.get("card_fallback"):
            receipt = await send_text(card.text, index)
        elif state.get("card_in_flight") or state.get("terminal"):
            failure = DirectAnswer(bus, envelope, channel, chat, card.text)
            return await failure.fail(ErrorClass.UNKNOWN, state.get("error") or "interrupted while sending a card")
        else:
            if not (durable_cards and use_outbox):
                await bus.checkpoint_answer(envelope, {**state, "card_in_flight": True})
            receipt = await send_card(card, index, use_outbox)
            if receipt.pending:
                return receipt
            if receipt.result == PostOutcome.REJECTED:
                state = {**state, "card_fallback": True}
                await bus.checkpoint_answer(envelope, state)
                receipt = await send_text(card.text, index)
            elif not receipt.success:
                failure = DirectAnswer(bus, envelope, channel, chat, card.text)
                return await failure.fail(ErrorClass.UNKNOWN, redact(receipt.error or "card delivery failed"))
        if not receipt.success or receipt.pending:
            return receipt
        state = {"card_index": index + 1, "outbox": use_outbox, "card_external_id": receipt.external_id,
                 "body_external_id": state["body_external_id"]}
        await bus.checkpoint_answer(envelope, state)
    if body is not None:
        return replace(body, external_id=state["body_external_id"])
    return receipt
