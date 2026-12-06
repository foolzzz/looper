"""Track answer bodies independently of status messages and card follow-ups."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace

from ...db import channel_outbox
from ..bus import MessageBus
from ..log_redaction import redact
from ..message import MessageEnvelope
from . import outbound
from .base import DeliveryReceipt, PostOutcome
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
        self.state = {**envelope.metadata.get("answer_delivery", {}), "outbox": False}
        self.deadline = asyncio.get_running_loop().time() + outbound.DELIVERY_DEADLINE

    async def save(self, **changes) -> None:
        self.state = {**self.state, **changes}
        await self.bus.checkpoint_answer(self.envelope, self.state)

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
        error_class = ErrorClass.TRANSIENT
        error = "delivery deadline expired"
        for attempt in range(outbound.MAX_RETRIES + 1):
            remaining = self.deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            await self.save(in_flight=True)
            try:
                async with asyncio.timeout(remaining):
                    external_id = await send(formatted)
            except Exception as exc:
                error_class, retry_after = outbound.classify(exc)
                error = redact(str(exc))
                if formatted and error_class == ErrorClass.REJECTED:
                    formatted = False
                    await self.save(in_flight=True, plain=True)
                    try:
                        async with asyncio.timeout_at(self.deadline):
                            external_id = await send(False)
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
        pending = error_class in _RETRYABLE
        logger.warning("%s answer delivery failed (%s): %s", self.channel_id, error_class, error)
        await self.save(in_flight=False, terminal=None if pending else error_class, error=error, alert=True)
        try:
            await channel_outbox.record_answer_failure(self.channel_id, self.key, self.chat, self.preview,
                                                       error_class, error)
        except Exception:
            logger.exception("could not persist an answer delivery failure")
            pending = True
        return DeliveryReceipt(self.channel, False, error=error, pending=pending,
                               outcome=PostOutcome.UNKNOWN if error_class == ErrorClass.UNKNOWN
                               else PostOutcome.REJECTED)
