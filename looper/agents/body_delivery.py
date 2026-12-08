"""Send a long stored step summary after its notice, one part at a time.

A summary of at most 1,000 characters never reaches this sender. A task with no notification target never
reaches it either: the body is already on the task page, and the task completes as it did before this channel.
Parts go out through ``ChannelRegistry.post``, which applies the group guard and the channel's own throttle.
A part that may have been accepted is not asked again.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace

from ..db.connection import PoolNotInitializedError
from . import delivery_state
from .channels.base import PostReceipt
from .delivery_state import (
    DeliveryRecord,
    DeliveryState,
    PartOutcome,
    body_digest,
    body_slices,
    code_line,
    failure_reason,
    idempotency_key,
    opens_body,
    parts_total_for,
    prefixed,
    user_visible,
)

from .task_notice import (
    NotifyChannel,
    NotifyTarget,
    TargetKind,
    notice_text,
    notify_channel,
    split_message,
    web_end_text,
)

logger = logging.getLogger(__name__)

Send = Callable[..., Awaitable[PartOutcome]]
Save = Callable[[DeliveryRecord], Awaitable[None]]

# Set from serve once the channel registry exists. Tests inject ``agent._body_sender`` or ``agent._channels``.
channels = None

# Process-local keys of notices this process already handed to a channel. The manager still updates its snapshot
# and still walks the notification branches; it skips only a second platform send of the same key.
_handed_notices: set[str] = set()


def bind_channels(registry) -> None:
    global channels
    channels = registry


def remember_notice(key: str) -> None:
    _handed_notices.add(key)


def notice_handed(key: str | None) -> bool:
    return bool(key) and key in _handed_notices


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


def has_target(row: Mapping | None) -> bool:
    """A web thread or a chat notice target. A task with neither does not use the body channel."""
    if not row:
        return False
    thread = row.get("origin_thread")
    if isinstance(thread, str) and thread:
        return True
    return NotifyTarget.from_columns(row) is not None


def _normalize(outcome) -> PartOutcome:
    if isinstance(outcome, PartOutcome):
        return outcome
    if isinstance(outcome, PostReceipt):
        outcome = outcome.result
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


async def _pause(delay: float) -> None:
    """The wait between explicit rejections. Tests replace this; the delay comes from ``outbound.backoff``."""
    import asyncio

    await asyncio.sleep(delay)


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


async def _load_row(agent):
    injected = getattr(agent, "_task_row", None)
    if injected is not None:
        return injected
    from ..db import tasks as db_tasks

    try:
        return await db_tasks.get_task(agent._task_id)
    except PoolNotInitializedError:
        return None
    except Exception:
        logger.warning("task %s: cannot read its notice target", agent._task_id, exc_info=True)
        return None


def _run_no_of(row, agent) -> int:
    if row is not None and row.get("run_no") is not None:
        try:
            return int(row["run_no"])
        except (TypeError, ValueError):
            pass
    explicit = getattr(agent, "_run_no", None)
    if explicit is not None:
        return int(explicit)
    return 1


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
    """Store ``record`` before the caller continues. A database error stops the delivery."""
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
        raise


def _record(body: str, *, run_no: int, state: DeliveryState = DeliveryState.DELIVERY_FAILED,
            parts_sent: int = 0, chars_sent: int = 0, failed_part: int | None = None,
            uncertain: bool = False, inflight: str | None = None, failed_message: str | None = None,
            operator_notified: bool = False, notice_sent: bool = False, attempts: int = 0) -> DeliveryRecord:
    return DeliveryRecord(
        state, parts_sent, parts_total_for(body), chars_sent, len(body), failed_part, run_no, uncertain,
        body_digest(body), inflight, failed_message, operator_notified, notice_sent, attempts,
    )


def _binds(prior: DeliveryRecord | None, body: str, run_no: int) -> bool:
    """Same run and the same body. An empty hash (a row from before the hash was stored) does not match."""
    if prior is None or prior.run_no != run_no or not prior.body_sha256:
        return False
    return prior.body_sha256 == body_digest(body)


def _prospective(body: str, run_no: int) -> DeliveryRecord:
    """The state a send of every slice would record. Known from the length, before any send."""
    slices = body_slices(body)
    state = (DeliveryState.DELIVERED_FULL if len(body) <= delivery_state.MAX_CHARS
             else DeliveryState.DELIVERED_PARTIAL)
    return _record(body, run_no=run_no, state=state, parts_sent=len(slices),
                   chars_sent=min(len(body), delivery_state.MAX_CHARS))


def opening_notice(agent, summary: str) -> str:
    """The end-of-task notice the router would build, or the web end line when the task has a web thread.

    ``summary`` already carries the delivery fact at the end of its first section when this run expects one.
    """
    task_id = agent._task_id
    row = getattr(agent, "_task_row", None) or {}
    plan = getattr(agent, "_delivery_plan", None)
    thread = row.get("origin_thread") if isinstance(row, Mapping) else None
    title = ""
    if isinstance(row, Mapping) and isinstance(row.get("title"), str):
        title = row["title"]
    if not title and plan is not None:
        title = getattr(plan, "requirement", "") or ""
    name = title or task_id
    if isinstance(thread, str) and thread:
        return web_end_text("completed", title or name, summary)
    origin = None
    if isinstance(row, Mapping):
        origin = row.get("origin_channel_id")
    if not origin and plan is not None:
        origin = getattr(plan, "origin_channel_id", None)
    channel = notify_channel(origin) or NotifyChannel.TELEGRAM
    target = NotifyTarget.from_columns(row) if isinstance(row, Mapping) else None
    group = bool(target and target.group)
    extra = getattr(agent, "_branch_line", None)
    return notice_text(task_id, name, "completed", summary, channel=channel, extra=extra, group=group)


async def _tell_operator(agent, record: DeliveryRecord) -> DeliveryRecord:
    """One operator notice per exhausted delivery. A missing pool does not pretend the notice was sent."""
    if record.operator_notified:
        return record
    text = failure_reason(record)
    hook = getattr(agent, "_operator_notice", None)
    notified = False
    if hook is not None:
        await hook(text)
        notified = True
    else:
        from ..db.connection import get_pool

        try:
            get_pool()
        except PoolNotInitializedError:
            notified = False
        else:
            try:
                from .admission_notices import operator_notice
                await operator_notice(f"body-delivery:{agent._task_id}:{record.run_no}:{record.failed_message}", text)
                notified = True
            except Exception:
                logger.warning("task %s: cannot notify the operator of a failed body delivery", agent._task_id,
                               exc_info=True)
    if not notified:
        return record
    return replace(record, operator_notified=True)


async def deliver(agent, body: str, sender: Send, *, final_text: str = "", prior: DeliveryRecord | None = None,
                  save: Save | None = None, run_no: int | None = None, manual: bool = False) -> DeliveryRecord:
    """Send ``body`` and return the typed state. ``sender`` is awaited once per message, never gathered.

    ``run_no`` is this run's number. A previous run's record is not a reason to skip, even when the body matches:
    the user restarted, so this run's result is this run's delivery. ``manual`` re-sends failed or missing parts
    after automatic retries are exhausted, and still does not resend a sent or unconfirmed part.
    """
    from .channels import outbound

    slices = body_slices(body)
    count = len(slices)
    run_no = int(run_no if run_no is not None else _run_no_of(getattr(agent, "_task_row", None), agent))
    bound = prior if _binds(prior, body, run_no) else None

    async def keep(record: DeliveryRecord) -> DeliveryRecord:
        await _persist(agent, record, save)
        return record

    if bound is not None and bound.inflight:
        # The process stopped after the in-flight write and before the resolved one. Do not send it again.
        stopped = replace(bound, state=DeliveryState.DELIVERY_FAILED, uncertain=True,
                          failed_message=bound.failed_message or bound.inflight)
        return await keep(stopped)
    if bound is not None and bound.uncertain:
        return bound
    if bound is not None and bound.state in (DeliveryState.DELIVERED_FULL, DeliveryState.DELIVERED_PARTIAL):
        return bound
    sends = outbound.MAX_RETRIES + 1
    if (bound is not None and not manual and bound.state is DeliveryState.DELIVERY_FAILED
            and bound.attempts >= sends and (bound.failed_part or bound.failed_message)):
        if not bound.operator_notified:
            return await keep(await _tell_operator(agent, bound))
        return bound

    if bound is not None and bound.failed_part:
        start = bound.failed_part
    elif bound is not None and bound.parts_sent:
        start = bound.parts_sent + 1
    else:
        start = 1
    parts_sent = bound.parts_sent if bound is not None and start > 1 else 0
    chars_sent = bound.chars_sent if bound is not None and start > 1 else 0
    notice_sent = bool(bound and bound.notice_sent and start > 1)
    attempts = bound.attempts if bound is not None and start > 1 else 0
    base_notice = bool(bound and bound.notice_sent)

    def stamp(**kwargs) -> DeliveryRecord:
        return _record(
            body, run_no=run_no, parts_sent=kwargs.get("parts_sent", parts_sent),
            chars_sent=kwargs.get("chars_sent", chars_sent), failed_part=kwargs.get("failed_part"),
            uncertain=kwargs.get("uncertain", False), inflight=kwargs.get("inflight"),
            failed_message=kwargs.get("failed_message"), state=kwargs.get("state", DeliveryState.DELIVERY_FAILED),
            operator_notified=kwargs.get("operator_notified", False),
            notice_sent=kwargs.get("notice_sent", notice_sent), attempts=kwargs.get("attempts", attempts),
        )

    async def one(name: str, text: str, *, failed_part: int | None = None) -> tuple[PartOutcome, DeliveryRecord]:
        """Persist the in-flight name, send, then resolve. An explicit rejection retries; uncertain stops."""
        nonlocal attempts
        part: int | str = int(name.split(":", 1)[1]) if name.startswith("part:") else name
        key = idempotency_key(agent._task_id, run_no, part)
        current = stamp(inflight=name, failed_message=None, failed_part=None)
        await keep(current)
        while True:
            try:
                outcome = _normalize(await sender(text, key=key))
            except Exception:
                uncertain = stamp(inflight=name, uncertain=True, failed_message=name, failed_part=failed_part)
                await keep(uncertain)
                raise
            if outcome is PartOutcome.SENT:
                return outcome, stamp(inflight=None)
            if outcome is PartOutcome.UNCERTAIN:
                uncertain = stamp(inflight=name, uncertain=True, failed_message=name)
                return outcome, await keep(uncertain)
            attempts += 1
            failed = stamp(inflight=None, failed_part=failed_part, failed_message=name, attempts=attempts)
            await keep(failed)
            if attempts >= sends:
                failed = await _tell_operator(agent, failed)
                return outcome, await keep(failed)
            await _pause(outbound.backoff(attempts))
            await keep(stamp(inflight=name, failed_part=failed_part, failed_message=name, attempts=attempts))

    if start == 1 and not base_notice:
        prospective = _prospective(body, run_no)
        shown = user_visible(final_text, prospective)
        notice = opening_notice(agent, shown) if shown else ""
        pieces = split_message(notice, delivery_state.TELEGRAM_LIMIT) if len(notice) > delivery_state.TELEGRAM_LIMIT else ([notice] if notice else [])
        for index, piece in enumerate(pieces):
            part_name = "notice" if index == 0 else f"notice-{index + 1}"
            outcome, record = await one(part_name, piece)
            if outcome is not PartOutcome.SENT:
                return record
            notice_sent = True
            attempts = 0
            remember_notice(idempotency_key(agent._task_id, run_no, part_name))
            await keep(stamp(notice_sent=True))

    if start <= count:
        capped = min(len(body), delivery_state.MAX_CHARS)
        for index in range(max(start, 1), count + 1):
            text = prefixed(index, count, slices[index - 1])
            outcome, record = await one(f"part:{index}", text, failed_part=index)
            if outcome is not PartOutcome.SENT:
                return record
            parts_sent = index
            chars_sent = min(index * delivery_state.PART_CHARS, capped)
            attempts = 0
            await keep(stamp())

    state = (DeliveryState.DELIVERED_FULL if len(body) <= delivery_state.MAX_CHARS
             else DeliveryState.DELIVERED_PARTIAL)
    # chars_sent counts original slice characters. Fence markers are extra and are not part of the body budget.
    chars_sent = min(len(body), delivery_state.MAX_CHARS) if parts_sent == count else chars_sent
    prospective = _record(body, run_no=run_no, state=state, parts_sent=count, chars_sent=chars_sent,
                          notice_sent=notice_sent)
    line = code_line(prospective)
    part_name = "pointer" if state is DeliveryState.DELIVERED_PARTIAL else "line"
    if line and start <= count + 1:
        outcome, record = await one(part_name, line, failed_part=count + 1)
        if outcome is not PartOutcome.SENT:
            return record
    return await keep(prospective)


async def prepare(agent, plan) -> Prepared:
    """Decide whether completion may proceed. A short summary does not touch the database or the sender.

    A long summary on a task with no notification target records ``not_applicable`` and does not block: the task
    completes with the same payload it had before the body channel existed.
    """
    memory = step_summary(plan)
    if not opens_body(memory):
        return Prepared(None, False)
    body = await _stored_body(agent._task_id, memory)
    if not opens_body(body):
        return Prepared(None, False)
    row = await _load_row(agent)
    if row is not None:
        agent._task_row = row
    agent._delivery_plan = plan
    run_no = _run_no_of(row, agent)
    prior = await _prior(agent)
    if row is not None and not has_target(row):
        record = _record(body, run_no=run_no, state=DeliveryState.NOT_APPLICABLE)
        await _persist(agent, record, None)
        return Prepared(record, False)
    sender = getattr(agent, "_body_sender", None) or _production_sender(agent, plan)
    if sender is None:
        record = _record(body, run_no=run_no, failed_part=1, failed_message="part:1")
        await _persist(agent, record, None)
        return Prepared(record, True)
    final_text = plan.final_summary or ""
    record = await deliver(agent, body, sender, final_text=final_text, prior=prior, run_no=run_no)
    return Prepared(record, record.state is DeliveryState.DELIVERY_FAILED)


def _production_sender(agent, plan) -> Send:
    """One message through ``ChannelRegistry.post``. Web uses the web adapter and the idempotency key."""

    async def send(text: str, *, key: str) -> PartOutcome:
        row = getattr(agent, "_task_row", None)
        if row is None:
            row = await _load_row(agent)
        if not row:
            return PartOutcome.FAILED
        thread = row.get("origin_thread")
        channel_id = row.get("origin_channel_id") or getattr(plan, "origin_channel_id", None)
        if isinstance(thread, str) and thread:
            target = NotifyTarget(TargetKind.WEB_SESSION, thread)
            channel_id = channel_id or "channel-web"
        else:
            target = NotifyTarget.from_columns(row)
        registry = getattr(agent, "_channels", None) or channels
        if target is None or registry is None or not channel_id:
            return PartOutcome.FAILED
        last = key.rsplit(":", 1)[-1]
        # The notice is the only body-path message that @-mentions. Part 1 does not.
        if last != "notice":
            target = replace(target, mention=None)
        receipt = await registry.post(channel_id, target, text, idempotency_key=key)
        return _normalize(receipt)

    return send


async def resend_missing(task_id: str) -> DeliveryRecord:
    """Operator re-send of failed or not-yet-sent parts. Sent and unconfirmed parts are left alone."""
    from types import SimpleNamespace

    from ..db import task_delivery
    from ..db import tasks as db_tasks

    row = await db_tasks.get_task(task_id)
    if not row:
        raise LookupError(task_id)
    body = await task_delivery.load_step_summary(task_id) or ""
    prior = DeliveryRecord.from_json(await task_delivery.read_delivery(task_id))
    agent = SimpleNamespace(_task_id=task_id, _task_row=dict(row), _delivery_record=prior,
                            _run_no=int(row.get("run_no") or 1), _channels=channels, _bus=None)
    if not has_target(row):
        record = _record(body, run_no=agent._run_no, state=DeliveryState.NOT_APPLICABLE)
        await _persist(agent, record, None)
        return record
    if not opens_body(body):
        raise ValueError("task has no long body to re-send")
    plan = SimpleNamespace(origin_channel_id=row.get("origin_channel_id"), correlation_id=None, final_summary="")
    sender = _production_sender(agent, plan)
    return await deliver(agent, body, sender, prior=prior, run_no=agent._run_no, manual=True)
