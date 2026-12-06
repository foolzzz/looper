"""Run an idle wake on main and commit its result before its worker acknowledges it."""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from ...db import idle_checks as store, llm_records
from .. import idle_checks, lanes, turn_metrics
from ..message import MessageEnvelope, MessageType, channel_address, parse_channel_id
from ..ops import TurnOrigin
from ..turn_metrics import TurnDelivery
from . import background_side_run, background_turn, manager_budget
from .turn_token import TurnStopped

if TYPE_CHECKING:
    from .manager import ManagerAgent

logger = logging.getLogger(__name__)
IDLE_TURN_SECONDS = 90
_post: idle_checks.PostFn | None = None
_INTERRUPTED = ("[Looper] Before this message, your idle check was interrupted so you could answer. "
                "Nothing was sent from it.")


def configure(post: idle_checks.PostFn) -> None:
    global _post
    _post = post


def _context(agent: ManagerAgent, check: dict[str, Any]) -> MessageEnvelope:
    parsed = parse_channel_id(check["channel_id"])
    if parsed is None:
        raise ValueError("idle check has an invalid channel id")
    return MessageEnvelope.create(source=channel_address(parsed.channel_type, check["channel_id"]),
        target=agent.agent_address, message_type=MessageType.IDLE_CHECK_DUE,
        payload={"text": "", "channel_context": {"chat_id": check["chat"], "chat_type": "p2p", "sender_id": check["chat"]}},
        correlation_id=f"idle-{check['id']}", metadata={"origin_channel_id": check["channel_id"]})


def _record_id(state: dict[str, Any]) -> int | None:
    prepared = state.get("prepared")
    recorder = prepared.run.recorder if prepared is not None else None
    return state.get("record_id") or (recorder.record_id if recorder is not None else None)


def _note_preemption(agent: ManagerAgent, state: dict[str, Any]) -> None:
    token = state.get("token")
    if token is not None and not token.preemption_noted:
        session = agent._session_now()
        session.stopped_notes = [*session.stopped_notes, _INTERRUPTED][-3:]
        token.preemption_noted = True


@manager_budget.after_reply
async def handle(agent: ManagerAgent, envelope: MessageEnvelope) -> None:
    from .manager import NoReply, _CompletionNotTaken

    check_id = envelope.payload.get("check_id")
    if type(check_id) is not int or agent.agent_id != idle_checks.MANAGER_ID:
        return
    check = await store.get(check_id)
    if check is None or check["manager_id"] != agent.agent_id or check["state"] != "running":
        return
    if agent._turned_off:
        await idle_checks.settle(check_id, "failed", reason="manager_off")
        return
    if agent._router.queued_count(agent._sessions["main"], lanes.Lane.INTERACTIVE):
        await idle_checks.settle(check_id, "preempted")
        return
    state: dict[str, Any] = {}
    delivery = TurnDelivery.REPLY

    async def fallback(reason: str) -> None:
        await idle_checks.settle(check_id, "failed", reason=reason, record_id=_record_id(state))

    try:
        result = await background_turn.run(agent, origin=TurnOrigin.IDLE_CHECK,
            message=idle_checks.render_message(check["items"], now=datetime.now(timezone.utc)),
            deadline_seconds=IDLE_TURN_SECONDS, fallback=fallback, metadata={"idle_check": {"check_id": check_id}},
            target=_context(agent, check), state=state)
        if result.timed_out:
            delivery = TurnDelivery.FAILED
            return
        try:
            reply = result.value()
            token = state.get("token")
            if token is not None and token.cancel.requested:
                raise TurnStopped()
        except TurnStopped:
            delivery = TurnDelivery.STOPPED
            await idle_checks.settle(check_id, "preempted", record_id=_record_id(state))
            _note_preemption(agent, state)
            return
        except _CompletionNotTaken:
            delivery = TurnDelivery.FAILED
            await fallback("manager_off")
            return
        except NoReply:
            reply = ""  # the reply parser owns empty/INVALID semantics
        except Exception:
            logger.exception("idle check %s: the Manager turn failed", check_id)
            delivery = TurnDelivery.FAILED
            await fallback("turn_failed")
            return
        turn = state.get("turn")
        if turn is not None and turn.refused:
            delivery = TurnDelivery.FAILED
            await fallback("turn_failed")
            return
        kind = idle_checks.parse_reply(reply)
        if kind is idle_checks.IdleReply.MESSAGE and _post is None:
            delivery = TurnDelivery.FAILED
            await fallback("delivery_failed")
            return
        if state.get("side_run"):
            if (commit_err := background_side_run.validate_commit(agent, state, mark_committed=True)) is not None:
                if commit_err in ("turn_stopped", "stale_generation", "session_changed"):
                    delivery = TurnDelivery.STOPPED
                    await idle_checks.settle(check_id, "preempted", record_id=_record_id(state))
                    _note_preemption(agent, state)
                    return
                delivery = TurnDelivery.FAILED
                await fallback("manager_off" if commit_err in ("manager_off", "scope_restricted") else "turn_failed")
                return
        token = state.get("token")
        outcome = await idle_checks.deliver_result(check, reply, post=_post, record_id=_record_id(state),
            cancelled=lambda: token is not None and token.cancel.requested)
        if outcome == "preempted":
            delivery = TurnDelivery.STOPPED
            _note_preemption(agent, state)
        if outcome == "failed":
            delivery = TurnDelivery.FAILED
        if state.get("side_run") and outcome in ("sent", "silent"):
            background_side_run.record_committed_summary(
                agent, state, origin=TurnOrigin.IDLE_CHECK, reply=reply, delivered=(outcome == "sent"))
    finally:
        token, record_id = state.get("token"), _record_id(state)
        if token is not None and token.times is not None and record_id is not None:
            writing = turn_metrics.background(llm_records.add_metadata(record_id, {
                "turn_metrics": token.times.to_metadata(delivery, TurnOrigin.IDLE_CHECK, False)}))
            if writing is not None and manager_budget.holds_lock(agent._session_now(), token):
                await writing
