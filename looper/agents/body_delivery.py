"""Send a long stored step summary after its notice, one part at a time.

A summary of at most 1,000 characters never reaches this sender. A task with no notification target never
reaches it either: the body is already on the task page, and the task completes as it did before this channel.
Parts go out through ``ChannelRegistry.post``, which applies the group guard and the channel's own throttle.
A part that may have been accepted is not asked again.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone

from ..db.connection import PoolNotInitializedError
from . import delivery_state
from .channels.base import PostOutcome, PostReceipt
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
)

from .task_notice import (
    NotifyChannel,
    NotifyTarget,
    TargetKind,
    notice_text,
    notify_channel,
    split_message,
)

logger = logging.getLogger(__name__)

Send = Callable[..., Awaitable[PartOutcome]]
Save = Callable[[DeliveryRecord], Awaitable[None]]

# Set from serve once the channel registry exists. Tests inject ``agent._body_sender`` or ``agent._channels``.
channels = None
_bus = None
_dashboard_url = ""
RESUME_EVENT = "body_delivery_resumed"


def bind_channels(registry, *, bus=None, dashboard_url: str = "") -> None:
    global channels, _bus, _dashboard_url
    channels, _bus, _dashboard_url = registry, bus, dashboard_url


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
        if outcome.result is PostOutcome.SUPERSEDED:
            return PartOutcome.SUPERSEDED
        if outcome.replaced:
            return PartOutcome.REPLACED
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


def _read_record(raw) -> DeliveryRecord | None:
    record = DeliveryRecord.from_json(raw)
    if raw is not None and record is None:
        raise ValueError("cannot interpret the stored delivery state")
    return record


class DeliverySuperseded(ValueError):
    """The task restarted after this request selected its run."""


class _ClaimLost(Exception):
    pass


async def _persist(agent, record: DeliveryRecord, save: Save | None, expected: DeliveryRecord | None) -> None:
    """Keep the durable snapshot authoritative, including if another sender wins the update."""
    if save is not None:
        await save(record)
    else:
        from ..db import task_delivery

        try:
            wrote = await task_delivery.write_delivery(agent._task_id, record.to_json(),
                                                       expected=expected.to_json() if expected else None)
            if not wrote:
                raise _ClaimLost
        except PoolNotInitializedError:
            if _bus is not None:
                raise
    agent._delivery_record = record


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


def opening_notice(agent) -> str:
    """Use the normal notice renderer and task link for an in-progress delivery."""
    from ..db.tasks import task_name

    row = getattr(agent, "_task_row", None) or {}
    plan = getattr(agent, "_delivery_plan", None)
    name = task_name(title=row.get("title"), goal_id=row.get("goal_id"),
                     requirement=row.get("requirement") or getattr(plan, "requirement", ""),
                     task_id=agent._task_id)
    if row.get("origin_thread"):
        return f"任务「{name}」正在发送结果。"
    channel = notify_channel(row.get("origin_channel_id") or getattr(plan, "origin_channel_id", None))
    target = NotifyTarget.from_columns(row)
    rendered = notice_text(agent._task_id, name, "completed", None, channel=channel or NotifyChannel.TELEGRAM,
                           dashboard_url=_dashboard_url, group=bool(target and target.group))
    # Reuse the task name and link from the original renderer. Only the opening header changes.
    _, separator, details = rendered.partition(" · ")
    return f"正在发送任务结果{separator}{details}"


async def _tell_operator(agent, record: DeliveryRecord) -> DeliveryRecord:
    """One operator notice per exhausted delivery. A missing pool does not pretend the notice was sent."""
    if record.operator_notified:
        return record
    text = failure_reason(record)
    hook = getattr(agent, "_operator_notice", None)
    if hook is not None:
        notified = await hook(text) is True
    else:
        from ..db.connection import get_pool
        from .admission_notices import NoticeReceipt, operator_notice_receipt

        try:
            get_pool()
        except PoolNotInitializedError:
            return record
        receipt = await operator_notice_receipt(
            f"body-delivery:{agent._task_id}:{record.run_no}:{record.failed_message}", text)
        notified = receipt in (NoticeReceipt.CONFIRMED, NoticeReceipt.PREVIOUSLY_CONFIRMED)
    if not notified:
        return record
    return replace(record, operator_notified=True)


async def deliver(agent, body: str, sender: Send, *, final_text: str = "", prior: DeliveryRecord | None = None,
                  save: Save | None = None, run_no: int, manual: bool = False,
                  budget_seconds: float | None = None, wind_down_seconds: float | None = None,
                  clock: Callable[[], float] | None = None,
                  wall_clock: Callable[[], datetime] | None = None) -> DeliveryRecord:
    """Send ``body`` and return the typed state. ``sender`` is awaited once per message, never gathered.

    ``run_no`` is this run's number. A previous run's record is not a reason to skip, even when the body matches:
    the user restarted, so this run's result is this run's delivery. ``manual`` re-sends failed or missing parts
    after automatic retries are exhausted, and still does not resend a sent or unconfirmed part.
    An overall wall-clock budget (``budget_seconds``) with a tail wind-down margin (``wind_down_seconds``)
    bounds the entire multi-part delivery chain.
    """
    try:
        return await _deliver(
            agent, body, sender, final_text, prior, save, run_no, manual,
            budget_seconds=budget_seconds, wind_down_seconds=wind_down_seconds,
            clock=clock, wall_clock=wall_clock,
        )
    except _ClaimLost:
        if manual:
            from ..db.task_delivery import is_current_run

            if not await is_current_run(agent._task_id, run_no):
                raise DeliverySuperseded("the task restarted before its body could be delivered") from None
        return _record(body, run_no=run_no, uncertain=True)


async def _deliver(
    agent, body, sender, final_text, prior, save, run_no, manual, *,
    budget_seconds: float | None = None,
    wind_down_seconds: float | None = None,
    clock: Callable[[], float] | None = None,
    wall_clock: Callable[[], datetime] | None = None,
) -> DeliveryRecord:
    from .channels import outbound

    slices = body_slices(body)
    count = len(slices)
    bound = prior if _binds(prior, body, run_no) else None

    expected = prior

    async def keep(record: DeliveryRecord) -> DeliveryRecord:
        nonlocal expected
        await _persist(agent, record, save, expected)
        expected = record
        return record

    if prior is not None and bound is None and prior.run_no >= run_no:
        # This run already claimed a different or unverifiable body.
        return _record(body, run_no=run_no, uncertain=True)
    if bound is not None and bound.inflight:
        # This can be a live sender or a crash. Neither allows another send or write.
        return replace(bound, uncertain=True, failed_message=bound.failed_message or bound.inflight)
    if bound is not None and bound.replaced:
        return bound
    if bound is not None and bound.uncertain:
        return bound
    if bound is not None and bound.state in (DeliveryState.DELIVERED_FULL, DeliveryState.DELIVERED_PARTIAL):
        return bound
    sends = outbound.MAX_RETRIES + 1
    if (bound is not None and not manual and bound.state is DeliveryState.DELIVERY_FAILED
            and (bound.budget_exhausted or bound.attempts >= sends)
            and (bound.failed_part or bound.failed_message)):
        if not bound.operator_notified:
            return await keep(await _tell_operator(agent, bound))
        return bound

    mono = clock or time.monotonic
    wall = wall_clock or (lambda: datetime.now(timezone.utc))
    total_budget = max(0.0, float(delivery_state.DELIVERY_BUDGET_SECONDS if budget_seconds is None else budget_seconds))
    wind_down = max(0.0, min(total_budget, float(
        delivery_state.DELIVERY_WIND_DOWN_SECONDS if wind_down_seconds is None else wind_down_seconds)))
    now_wall = wall()
    elapsed = 0.0
    if not manual and bound is not None and bound.started_at:
        try:
            prior_started = datetime.fromisoformat(bound.started_at)
            if prior_started.tzinfo is None:
                prior_started = prior_started.replace(tzinfo=timezone.utc)
            current_wall = now_wall if now_wall.tzinfo is not None else now_wall.replace(tzinfo=timezone.utc)
            elapsed = max(0.0, (current_wall - prior_started).total_seconds())
            started_at_iso = bound.started_at
        except ValueError:
            started_at_iso = now_wall.isoformat()
    else:
        started_at_iso = now_wall.isoformat()
    started_mono = mono() - elapsed
    hard_deadline = started_mono + total_budget
    wind_down_at = started_mono + max(0.0, total_budget - wind_down)

    if bound is not None and bound.failed_part:
        start = bound.failed_part
    elif bound is not None and bound.parts_sent:
        start = bound.parts_sent + 1
    else:
        start = 1
    parts_sent = bound.parts_sent if bound is not None and start > 1 else 0
    chars_sent = bound.chars_sent if bound is not None and start > 1 else 0
    notice_sent = bool(bound and bound.notice_sent)
    notice_parts_sent = bound.notice_parts_sent if bound else 0
    opening_parts = bound.opening_parts if bound else ()
    if not opening_parts and not notice_sent and start == 1 and (final_text or getattr(agent, "_task_row", None)):
        opening_parts = tuple(split_message(opening_notice(agent), delivery_state.TELEGRAM_LIMIT))
    attempts = bound.attempts if bound and not manual else 0

    def stamp(*, inflight: str | None = None, failed_part: int | None = None,
              failed_message: str | None = None, uncertain: bool = False, replaced: bool = False,
              budget_exhausted: bool = False) -> DeliveryRecord:
        record = _record(body, run_no=run_no, parts_sent=parts_sent, chars_sent=chars_sent, failed_part=failed_part,
                         uncertain=uncertain, inflight=inflight, failed_message=failed_message, notice_sent=notice_sent,
                         attempts=attempts)
        return replace(
            record,
            notice_parts_sent=notice_parts_sent,
            opening_parts=opening_parts,
            replaced=replaced,
            started_at=started_at_iso,
            budget_seconds=total_budget,
            wind_down_seconds=wind_down,
            budget_exhausted=budget_exhausted,
        )

    async def one(name: str, text: str, *, failed_part: int | None = None) -> tuple[PartOutcome, DeliveryRecord]:
        """Claim the exact snapshot before asking the platform to send this message."""
        nonlocal attempts
        part: int | str = int(name.removeprefix("part:")) if name.startswith("part:") else name
        key = idempotency_key(agent._task_id, run_no, part)
        while True:
            if outbound.is_send_revoked(agent._task_id, run_no):
                return PartOutcome.SUPERSEDED, await keep(stamp(failed_part=failed_part, failed_message=name))
            now_mono = mono()
            if now_mono >= wind_down_at or now_mono >= hard_deadline:
                exhausted = await keep(stamp(
                    failed_part=failed_part, failed_message=name, budget_exhausted=True,
                ))
                return PartOutcome.FAILED, await keep(await _tell_operator(agent, exhausted))
            retry = expected is not None and expected.failed_message == name
            await keep(stamp(inflight=name, failed_message=name if retry else None, failed_part=failed_part))
            send_remaining = max(0.001, hard_deadline - mono())
            # Only pass the real monotonic deadline to outbound when using the real clock.
            outbound_deadline = hard_deadline if clock is None else (time.monotonic() + send_remaining)
            try:
                with outbound.body_post(retry_rejected=retry, owner=(agent._task_id, run_no),
                                        deadline=outbound_deadline):
                    async with asyncio.timeout(send_remaining):
                        outcome = _normalize(await sender(text, key=key))
            except TimeoutError:
                timed_out = await keep(stamp(
                    inflight=name, uncertain=True, failed_message=name, failed_part=failed_part,
                    budget_exhausted=True,
                ))
                return PartOutcome.UNCERTAIN, await keep(await _tell_operator(agent, timed_out))
            except Exception:
                await keep(stamp(inflight=name, uncertain=True, failed_message=name, failed_part=failed_part))
                raise
            if outcome is PartOutcome.SENT:
                return outcome, stamp()
            if outcome in (PartOutcome.UNCERTAIN, PartOutcome.SUPERSEDED):
                exhausted_flag = outcome is PartOutcome.UNCERTAIN and mono() >= hard_deadline
                recorded = await keep(stamp(
                    inflight=name, uncertain=True, failed_message=name,
                    failed_part=failed_part if exhausted_flag else None,
                    budget_exhausted=exhausted_flag,
                ))
                if exhausted_flag:
                    recorded = await keep(await _tell_operator(agent, recorded))
                return outcome, recorded
            if outcome is PartOutcome.REPLACED:
                return outcome, await keep(stamp(failed_part=failed_part, failed_message=name, replaced=True))
            attempts += 1
            failed = await keep(stamp(failed_part=failed_part, failed_message=name))
            if attempts >= sends:
                return outcome, await keep(await _tell_operator(agent, failed))
            delay = outbound.backoff(attempts)
            active_remaining = wind_down_at - mono()
            if active_remaining <= 0 or delay >= active_remaining:
                exhausted = await keep(stamp(
                    failed_part=failed_part, failed_message=name, budget_exhausted=True,
                ))
                return PartOutcome.FAILED, await keep(await _tell_operator(agent, exhausted))
            await _pause(delay)

    if start == 1 and not notice_sent:
        for index in range(notice_parts_sent, len(opening_parts)):
            part_name = "notice" if index == 0 else f"notice-{index + 1}"
            outcome, record = await one(part_name, opening_parts[index])
            if outcome is not PartOutcome.SENT:
                return record
            notice_parts_sent = index + 1
            notice_sent = notice_parts_sent == len(opening_parts)
            attempts = 0
            await keep(stamp())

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
    prospective = replace(stamp(), state=state, parts_sent=count, chars_sent=chars_sent, attempts=0)
    line = code_line(prospective)
    part_name = "pointer" if state is DeliveryState.DELIVERED_PARTIAL else "line"
    if line and start <= count + 1:
        outcome, record = await one(part_name, line, failed_part=count + 1)
        if outcome is not PartOutcome.SENT:
            return record
    return await keep(prospective)


async def prepare(agent, plan) -> Prepared:
    """Prepare the current run's stored body before completion."""
    from ..db import task_delivery

    run_no = agent._run_no
    try:
        row = await task_delivery.load_delivery_inputs(agent._task_id)
    except PoolNotInitializedError:
        if _bus is None and not opens_body(step_summary(plan)):
            return Prepared(None, False)
        return Prepared(None, True)
    except Exception:
        logger.warning("task %s: cannot read its delivery inputs", agent._task_id, exc_info=True)
        return Prepared(None, True)
    if row is None or row["run_no"] != run_no:
        return Prepared(None, True)
    body = row["summary"] or ""
    if not opens_body(body):
        return Prepared(None, False)
    try:
        prior = _read_record(row["delivery"])
    except ValueError:
        return Prepared(_record(body, run_no=run_no, uncertain=True), True)
    agent._task_row = row
    agent._delivery_plan = plan
    if not has_target(row):
        record = _record(body, run_no=run_no, state=DeliveryState.NOT_APPLICABLE)
        try:
            await _persist(agent, record, None, prior)
        except _ClaimLost:
            return Prepared(_record(body, run_no=run_no, uncertain=True), True)
        return Prepared(record, False)
    sender = getattr(agent, "_body_sender", None) or _production_sender(agent, plan)
    final_text = plan.final_summary or ""
    record = await deliver(agent, body, sender, final_text=final_text, prior=prior, run_no=run_no)
    return Prepared(record, record.state is DeliveryState.DELIVERY_FAILED)


def _production_sender(agent, plan) -> Send:
    """One message through ``ChannelRegistry.post``. Web uses the web adapter and the idempotency key."""

    async def send(text: str, *, key: str) -> PartOutcome:
        row = getattr(agent, "_task_row", None)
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

    target = await db_tasks.get_task(task_id)
    if target is None:
        raise LookupError(task_id)
    if target.get("status") in ("stopped", "cancelled"):
        raise DeliverySuperseded("the task was stopped before its body could be re-sent")
    run_no = target["run_no"]
    row = await task_delivery.load_delivery_inputs(task_id)
    if row is None or row["run_no"] != run_no:
        raise DeliverySuperseded("the task restarted before its body could be loaded")
    body = row["summary"] or ""
    prior = _read_record(row["delivery"])
    if (not has_target(row) or not opens_body(body) or not _binds(prior, body, run_no)
            or prior.state is DeliveryState.NOT_APPLICABLE):
        raise ValueError("the current run has no body registered for re-send")
    agent = SimpleNamespace(_task_id=task_id, _task_row=row, _run_no=run_no, _channels=channels)
    plan = SimpleNamespace(origin_channel_id=row.get("origin_channel_id"), correlation_id=None, final_summary="")
    sender = _production_sender(agent, plan)
    record = await deliver(agent, body, sender, prior=prior, run_no=agent._run_no, manual=True)
    if _bus is not None and record.state in (DeliveryState.DELIVERED_FULL, DeliveryState.DELIVERED_PARTIAL):
        from .message import TASK_ROUTER_ADDRESS, MessageEnvelope, MessageType, planner_address

        await _bus.publish(MessageEnvelope.create(
            source=TASK_ROUTER_ADDRESS, target=planner_address(task_id), message_type=MessageType.SYSTEM_EVENT,
            payload={"type": RESUME_EVENT, "task_id": task_id, "run_no": record.run_no,
                     "body_sha256": record.body_sha256},
        ))
    return record
