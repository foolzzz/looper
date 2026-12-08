"""Send a long stored step summary after its notice, one part at a time.

A summary of at most 1,000 characters never reaches this sender. Parts are awaited one after another
(the outbound throttle stays in the channel). A part that may have been accepted is not asked again.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace

from ..db.connection import PoolNotInitializedError
from . import delivery_state
from .delivery_state import (
    DeliveryRecord,
    DeliveryState,
    PartOutcome,
    body_slices,
    code_line,
    idempotency_key,
    opens_body,
    parts_total_for,
    prefixed,
    strip_claims,
)
from .message import MessageEnvelope, MessageType, channel_address
from .task_notice import NotifyTarget, lead

logger = logging.getLogger(__name__)

Send = Callable[..., Awaitable[PartOutcome]]
Save = Callable[[DeliveryRecord], Awaitable[None]]

# Set from serve once the channel registry exists. Tests inject ``agent._body_sender`` instead.
channels = None


def bind_channels(registry) -> None:
    global channels
    channels = registry


@dataclass(frozen=True)
class Prepared:
    record: DeliveryRecord | None
    blocked: bool


def step_summary(plan) -> str:
    """The in-memory copy of the last verified step with a non-empty summary."""
    chosen, index = "", -1
    for step in plan.steps:
        if step.status != "verified" or not isinstance(step.result, dict):
            continue
        summary = step.result.get("summary")
        if not isinstance(summary, str) or not summary:
            continue
        if step.index >= index:
            chosen, index = summary, step.index
    return chosen


def _normalize(outcome) -> PartOutcome:
    if isinstance(outcome, PartOutcome):
        return outcome
    value = getattr(outcome, "value", outcome)
    if value in (PartOutcome.SENT.value, "sent", True):
        return PartOutcome.SENT
    if value in ("rejected", PartOutcome.FAILED.value):
        return PartOutcome.FAILED
    if value in ("unknown", PartOutcome.UNCERTAIN.value):
        return PartOutcome.UNCERTAIN
    if outcome is False:
        return PartOutcome.FAILED
    return PartOutcome.UNCERTAIN


async def _stored_body(task_id: str, fallback: str) -> str:
    """The stored summary when the pool can answer. A missing pool keeps the plan's own copy."""
    from ..db import task_delivery

    try:
        loaded = await task_delivery.load_step_summary(task_id)
    except PoolNotInitializedError:
        return fallback
    except Exception:
        logger.warning("task %s: cannot read the stored step summary", task_id, exc_info=True)
        return fallback
    return loaded if isinstance(loaded, str) and loaded else fallback


async def _prior(agent) -> DeliveryRecord | None:
    current = getattr(agent, "_delivery_record", None)
    if isinstance(current, DeliveryRecord):
        return current
    from ..db import task_delivery

    try:
        raw = await task_delivery.read_delivery(agent._task_id)
    except PoolNotInitializedError:
        return None
    except Exception:
        logger.warning("task %s: cannot read its delivery state", agent._task_id, exc_info=True)
        return None
    return DeliveryRecord.from_json(raw)


async def _persist(agent, record: DeliveryRecord, save: Save | None) -> None:
    agent._delivery_record = record
    if save is not None:
        await save(record)
        return
    from ..db import task_delivery

    try:
        await task_delivery.write_delivery(agent._task_id, record.to_json())
    except PoolNotInitializedError:
        return
    except Exception:
        logger.warning("task %s: cannot store its delivery state", agent._task_id, exc_info=True)


def _blank(body: str, *, run_no: int, state: DeliveryState = DeliveryState.DELIVERY_FAILED,
           parts_sent: int = 0, chars_sent: int = 0, failed_part: int | None = None,
           uncertain: bool = False) -> DeliveryRecord:
    return DeliveryRecord(
        state, parts_sent, parts_total_for(body), chars_sent, len(body), failed_part, run_no, uncertain,
    )


async def deliver(agent, body: str, sender: Send, *, final_text: str = "", prior: DeliveryRecord | None = None,
                  save: Save | None = None) -> DeliveryRecord:
    """Send ``body`` and return the typed state. ``sender`` is awaited once per message, never gathered."""
    slices = body_slices(body)
    count = len(slices)
    run_no = prior.run_no if prior is not None else 1
    if prior is not None and prior.state in (DeliveryState.DELIVERED_FULL, DeliveryState.DELIVERED_PARTIAL):
        return prior
    if prior is not None and prior.uncertain and prior.failed_part is None and prior.parts_sent >= count:
        return prior

    if prior is not None and prior.failed_part:
        start = prior.failed_part
    elif prior is not None:
        start = prior.parts_sent + 1
    else:
        start = 1
    if prior is not None and start > count + 1:
        return prior

    parts_sent = prior.parts_sent if prior is not None else 0
    chars_sent = prior.chars_sent if prior is not None else 0
    uncertain = bool(prior and prior.uncertain)

    async def keep(record: DeliveryRecord) -> DeliveryRecord:
        await _persist(agent, record, save)
        return record

    if start == 1:
        notice = lead(strip_claims(final_text)) if final_text else ""
        if notice:
            outcome = await _send(sender, notice, key=idempotency_key(agent._task_id, run_no, "notice"))
            if outcome is PartOutcome.FAILED:
                return await keep(_blank(body, run_no=run_no))
            if outcome is PartOutcome.UNCERTAIN:
                uncertain = True

    if start <= count:
        for index in range(max(start, 1), count + 1):
            text = prefixed(index, count, slices[index - 1])
            key = idempotency_key(agent._task_id, run_no, index)
            try:
                outcome = await _send(sender, text, key=key)
            except Exception:
                outcome = PartOutcome.UNCERTAIN
                uncertain = True
                parts_sent = index
                chars_sent += len(slices[index - 1])
                await keep(_blank(body, run_no=run_no, parts_sent=parts_sent, chars_sent=chars_sent,
                                  uncertain=True))
                raise
            if outcome is PartOutcome.FAILED:
                return await keep(_blank(
                    body, run_no=run_no, parts_sent=parts_sent, chars_sent=chars_sent,
                    failed_part=index, uncertain=uncertain,
                ))
            if outcome is PartOutcome.UNCERTAIN:
                uncertain = True
            parts_sent = index
            chars_sent += len(slices[index - 1])
            await keep(_blank(body, run_no=run_no, parts_sent=parts_sent, chars_sent=chars_sent,
                              uncertain=uncertain))

    if uncertain:
        return await keep(_blank(body, run_no=run_no, parts_sent=parts_sent, chars_sent=chars_sent, uncertain=True))

    state = (DeliveryState.DELIVERED_FULL if len(body) <= delivery_state.MAX_CHARS
             else DeliveryState.DELIVERED_PARTIAL)
    prospective = _blank(body, run_no=run_no, state=state, parts_sent=count, chars_sent=chars_sent)
    line = code_line(prospective)
    part_name = "pointer" if state is DeliveryState.DELIVERED_PARTIAL else "line"
    if line and start <= count + 1:
        outcome = await _send(sender, line, key=idempotency_key(agent._task_id, run_no, part_name))
        if outcome is PartOutcome.FAILED:
            return await keep(_blank(body, run_no=run_no, parts_sent=parts_sent, chars_sent=chars_sent,
                                     failed_part=count + 1))
        if outcome is PartOutcome.UNCERTAIN:
            return await keep(_blank(body, run_no=run_no, parts_sent=count + 1, chars_sent=chars_sent,
                                     uncertain=True))
    return await keep(replace(prospective, parts_sent=count, chars_sent=chars_sent))


async def _send(sender: Send, text: str, *, key: str) -> PartOutcome:
    return _normalize(await sender(text, key=key))


async def prepare(agent, plan) -> Prepared:
    """Decide whether completion may proceed. A short summary does not touch the database or the sender."""
    memory = step_summary(plan)
    if not opens_body(memory):
        return Prepared(None, False)
    body = await _stored_body(agent._task_id, memory)
    if not opens_body(body):
        return Prepared(None, False)
    prior = await _prior(agent)
    sender = getattr(agent, "_body_sender", None) or _production_sender(agent, plan)
    if sender is None:
        record = _blank(body, run_no=prior.run_no if prior else 1, failed_part=1)
        await _persist(agent, record, None)
        return Prepared(record, True)
    final_text = plan.final_summary or ""
    record = await deliver(agent, body, sender, final_text=final_text, prior=prior)
    return Prepared(record, record.state is DeliveryState.DELIVERY_FAILED)


def _production_sender(agent, plan) -> Send | None:
    """One part through the task's existing notice target. Web publishes; it does not use ``notify``."""

    async def send(text: str, *, key: str) -> PartOutcome:
        from ..db import tasks as db_tasks

        try:
            row = await db_tasks.get_task(agent._task_id)
        except PoolNotInitializedError:
            return PartOutcome.FAILED
        except Exception:
            logger.warning("task %s: cannot read its notice target", agent._task_id, exc_info=True)
            return PartOutcome.FAILED
        if not row:
            return PartOutcome.FAILED
        thread = row.get("origin_thread")
        if isinstance(thread, str) and thread:
            if agent._bus is None:
                return PartOutcome.FAILED
            await agent._bus.publish(MessageEnvelope.create(
                source=agent.agent_address,
                target=channel_address("web"),
                message_type=MessageType.AGENT_REPLY,
                payload={"text": text, "chat_session_id": thread},
                correlation_id=plan.correlation_id,
                metadata={"origin_channel_id": plan.origin_channel_id},
            ))
            return PartOutcome.SENT
        target = NotifyTarget.from_columns(row)
        channel_id = row.get("origin_channel_id") or plan.origin_channel_id
        registry = channels
        if target is None or registry is None or not channel_id:
            return PartOutcome.FAILED
        adapter = registry.get(channel_id)
        if adapter is None:
            return PartOutcome.FAILED
        await _throttle(adapter)
        last = key.rsplit(":", 1)[-1]
        if last not in {"1", "notice"}:
            target = replace(target, mention=None)
        receipt = await adapter.post(target, text, idempotency_key=key)
        result = receipt.result
        if result.value == "sent":
            return PartOutcome.SENT
        if result.value == "rejected":
            return PartOutcome.FAILED
        return PartOutcome.UNCERTAIN

    return send


async def _throttle(adapter) -> None:
    for owner_name in ("_gateway", "_app", "_transport"):
        owner = getattr(adapter, owner_name, None)
        bucket = getattr(owner, "send_bucket", None) if owner is not None else None
        if bucket is not None:
            await bucket.acquire()
            return
