"""Bounded operator additions and ownership of their native next turns.

The bus keeps each addition unacknowledged until the original turn has handed its
reply to every participating chat. A failed write leaves the normal queue in charge.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import TYPE_CHECKING, Any

from . import (
    attention, chat_attachments, chat_commands, chat_settings, gate_commands, gate_routing, intent_routing,
    operator_identity, session_routing, turn_metrics,
)
from .message import MessageEnvelope, MessageType, is_lark
from .ops import Turn, TurnOrigin
from .runtimes import Capability, MidTurnInput
from .supervisor import cancel_tasks
from .tiers.turn_token import TurnPhase, TurnToken

if TYPE_CHECKING:
    from .claude_cli import ResidentClaude
    from .turn_admission import ManagerLease
    from .tiers.manager import ManagerAgent, Prepared, ReplyOutcome
    from .tiers.manager_session import ManagerSession

logger = logging.getLogger(__name__)
MAX_MERGED = 3
MERGED_REPLY = "（已并入上一条的回复）"


class MidTurnMode(str, Enum):
    OFF = "off"  # nothing joins a running turn
    ON_DEMAND = "on_demand"  # only a message sent with delivery=steer may join
    ALL = "all"  # every eligible operator message may join, with or without the field


def mode(manager_id: str) -> MidTurnMode:
    if not manager_id or not str(manager_id).strip():
        return MidTurnMode.OFF
    if chat_settings.mid_turn_input_enabled():
        return MidTurnMode.ALL
    return MidTurnMode.ON_DEMAND if chat_settings.mid_turn_on_demand() else MidTurnMode.OFF


def enabled(manager_id: str) -> bool:
    return mode(manager_id) is not MidTurnMode.OFF


def _delivery(envelope: MessageEnvelope) -> str | None:
    value = envelope.payload.get("delivery")
    return value if value in ("queue", "steer") else None


def is_im_steer_channel(envelope: MessageEnvelope) -> bool:
    """True for Lark / Telegram user envelopes that support live mid-turn steer delivery."""
    from .tiers.manager import _message_origin

    channel = _message_origin(envelope)["channel"]
    return is_lark(channel) or channel == "telegram"


def _is_im_steer(envelope: MessageEnvelope) -> bool:
    return _delivery(envelope) == "steer" and is_im_steer_channel(envelope)


def _session_for_token(agent: ManagerAgent, token: TurnToken | None) -> ManagerSession | None:
    if token is not None:
        sessions = getattr(agent, "_sessions", None)
        if isinstance(sessions, dict):
            for candidate in sessions.values():
                running = getattr(candidate, "running_token", None)
                if running is token or (running is not None and running.message_id == token.message_id):
                    return candidate
    session_now = getattr(agent, "_session_now", None)
    return session_now() if session_now is not None else None


def can_steer(agent: ManagerAgent, *, token: TurnToken | None = None) -> bool:
    """Whether a message sent with delivery=steer to this Manager may join its running turn right now."""
    session = _session_for_token(agent, token)
    if session is None or session.claude_runtime is None:
        return False
    return (enabled(agent.agent_id) and Capability.MID_TURN_INPUT in session.claude_runtime.capabilities
            and isinstance(session.claude, MidTurnInput))


class MergedKind(str, Enum):
    OPERATOR_MESSAGE = "operator_message"


class InputState(str, Enum):
    PENDING_CONFIRMATION = "pending_confirmation"
    CONFIRMED = "confirmed"
    QUEUED = "queued"


@dataclass
class PendingInput:
    item: MergedInput
    state: InputState = InputState.PENDING_CONFIRMATION
    settled: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass
class MergedInput:
    envelope: MessageEnvelope
    token: TurnToken
    chat: str
    input_text: str
    kind: MergedKind = MergedKind.OPERATOR_MESSAGE
    delivered: bool = False
    delivery: str | None = None

    def metadata(self, *, delivery: turn_metrics.TurnDelivery, started_at: datetime) -> dict[str, Any]:
        result = {"message_id": self.envelope.message_id, "chat": self.chat,
                  "received_at": self.envelope.timestamp, "kind": self.kind.value}
        if self.delivery is not None:
            result["delivery"] = self.delivery
        times = self.token.times
        if times is not None:
            from .tiers.manager import _message_origin

            origin = _message_origin(self.envelope)
            if is_lark(origin["channel"]) or origin["channel"] == "telegram":
                context = self.envelope.payload.get("channel_context") or {}
                key = origin["channel_id"], str(context.get("message_id") or "")
                known = turn_metrics.ack_board.contains(*key)
                times.ack_at = turn_metrics.ack_board.take(*key)
                times.ack = (turn_metrics.AckKind.REACTION if times.ack_at else
                             turn_metrics.AckKind.NONE if known else turn_metrics.AckKind.PENDING)
            # Its first reply waits for the user turn it was merged into.
            times.queued_behind = turn_metrics.QueuedBehind.USER
            result["turn_metrics"] = times.to_metadata(delivery, TurnOrigin.USER, times.received_at < started_at)
        return result


@dataclass
class RunningInput:
    token: TurnToken
    prepared: Prepared
    session: ManagerSession
    accepting: bool = True
    inputs: list[MergedInput] = field(default_factory=list)
    pending: dict[str, PendingInput] = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass
class _NativeInput:
    token: TurnToken
    session: ManagerSession
    expected: set[str] = field(default_factory=set)
    completed: bool = False


class MidTurnInputs:
    def __init__(self, agent: ManagerAgent) -> None:
        self.agent = agent
        self._turns: dict[str, RunningInput] = {}
        self._parents: dict[str, str] = {}
        self._settlers: dict[str, asyncio.Task[None]] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._native: dict[str, _NativeInput] = {}
        self._admissions: dict[str, ManagerLease] = {}

    def claim_admission(self, token: TurnToken, provider_id: str) -> ManagerLease | None:
        lease = self._admissions.get(token.message_id)
        if lease is not None and lease.provider_id == provider_id:
            return self._admissions.pop(token.message_id)  # transfer the reservation's reference to its caller
        return None

    async def _release_admission(self, message_id: str) -> None:
        if (lease := self._admissions.pop(message_id, None)) is not None:
            await lease.release()

    def native_completed(self, token: TurnToken, prepared: Prepared) -> bool:
        native = self._native.get(token.message_id)
        if native is None or not native.completed:
            return False
        resident = prepared.session.claude
        return bool(prepared.switch is None
                    and prepared.launch.runtime is prepared.session.claude_runtime
                    and not resident.stale(prepared.signature)
                    and resident.reserved_input_text(token.message_id) is not None)

    def release_binding(self, token: TurnToken) -> None:
        """A's cleanup must not erase B's already running native tool binding."""
        self._native.pop(token.message_id, None)
        session = self.agent._session_now()
        native = next((item for item in self._native.values() if item.session is session and not item.completed), None)
        self.agent._publish_binding(native.token if native is not None else None)

    async def release_binding_async(self, token: TurnToken) -> None:
        """Async variant of ``release_binding`` that updates the binding file off the event loop.

        Holds any ``CancelledError`` arriving during cleanup (for example ``cancel_and_wait``
        re-cancelling a retiring Manager task) until the atomic write completes, then re-raises.
        """
        self._native.pop(token.message_id, None)
        session = self.agent._session_now()
        native = next((item for item in self._native.values() if item.session is session and not item.completed), None)
        write_task = asyncio.create_task(
            self.agent._publish_binding_async(native.token if native is not None else None)
        )
        cancelled = False
        while not write_task.done():
            try:
                await asyncio.shield(write_task)
            except asyncio.CancelledError:
                cancelled = True
        write_task.result()
        if cancelled:
            raise asyncio.CancelledError()

    def expected(self, token: TurnToken, call_id: Any) -> bool:
        """A replayed tool_use was already offered to the bridge while B was buffered."""
        native = self._native.get(token.message_id)
        if native is None or call_id not in native.expected:
            return False
        native.expected.remove(call_id)
        return True

    def native_started(self, token: TurnToken) -> bool:
        return token.message_id in self._native

    def _discard_native(self, resident: ResidentClaude, token: TurnToken) -> None:
        if resident.reserved_input_text(token.message_id) is None:
            return
        task = asyncio.create_task(resident.discard_reserved_input(token.message_id))
        self._tasks.add(task)

        def finished(done: asyncio.Task[None]) -> None:
            self._tasks.discard(done)
            if not done.cancelled() and (exc := done.exception()) is not None:
                logger.error("native input cleanup failed for %s", token.message_id,
                             exc_info=(type(exc), exc, exc.__traceback__))

        task.add_done_callback(finished)

    def open(self, token: TurnToken, prepared: Prepared, text: str) -> str:
        accepts = (
            bool(self.agent.agent_id and str(self.agent.agent_id).strip())
            and prepared.turn is not None
            and prepared.turn.origin is TurnOrigin.USER
            and Capability.MID_TURN_INPUT in prepared.launch.runtime.capabilities
            and isinstance(prepared.session.claude, MidTurnInput)
        )
        previous = self._turns.get(token.message_id)
        if previous is not None:  # a failed resume retries inputs already accepted, even after switching off
            previous.prepared, previous.session, previous.accepting = prepared, prepared.session, accepts
            if previous.inputs and not prepared.delivery_followup:
                text += "\n\n" + "\n\n".join(item.input_text for item in previous.inputs)
        elif accepts:
            self._turns[token.message_id] = RunningInput(token, prepared, prepared.session)
        return text

    async def close(self, token: TurnToken) -> None:
        if (running := self._turns.get(token.message_id)) is not None:
            async with running.lock:
                running.accepting = False
                waiters = tuple(item.settled.wait() for item in running.pending.values())
            # Only the turn owner waits for its receipts, outside the admission lock.
            if waiters:
                await asyncio.gather(*waiters)

    async def shutdown(self) -> None:
        tasks = tuple(self._tasks)
        try:
            await cancel_tasks(tasks)
        finally:
            for message_id in tuple(self._admissions):
                await self._release_admission(message_id)

    def parent(self, message_id: str) -> str:
        return self._parents.get(message_id, message_id)

    def additions(self, token: TurnToken) -> list[str]:
        """The ids of the messages merged into ``token``'s turn."""
        return [message_id for message_id, parent in self._parents.items() if parent == token.message_id]

    def stop(self, token: TurnToken) -> list[str]:
        """Withdraw every addition too: a restart must not resurrect a stopped request. Never awaits (a stop takes
        effect before anything else runs); the caller settles the returned ids."""
        withdrawn = self.additions(token)
        for message_id in withdrawn:
            if (addition := self.agent._turns.find(message_id)) is not None:
                addition.request_stop(token.stop.via if token.stop else "chat")
        return withdrawn

    async def _operator(self, envelope: MessageEnvelope) -> bool:
        from .tiers.manager import _message_client, _message_origin

        origin = _message_origin(envelope)
        if origin["channel"] == "web":
            return _message_client(envelope)[0] is None
        if not (is_lark(origin["channel"]) or origin["channel"] == "telegram"):
            return False
        operator = await operator_identity.operator_sender_id(origin["channel_id"])
        return bool(operator and origin["sender"] == operator)

    @staticmethod
    def _chat(envelope: MessageEnvelope) -> tuple[str | None, str | None, str | None]:
        from .tiers.manager import _message_origin

        origin = _message_origin(envelope)
        return origin["channel"], origin["channel_id"], origin["chat"]

    def _pending(self, envelope: MessageEnvelope) -> bool:
        return self.agent.ops is not None and self.agent.ops.has_confirmation(self._chat(envelope))

    async def merge(self, session: ManagerSession, envelope: MessageEnvelope) -> bool:
        """Hand admission to a session's ordered settler; never await a fold in the inbox loop."""
        if envelope.message_type is not MessageType.USER_MESSAGE:
            return False
        previous = self._settlers.get(session.key)
        token = session.running_token
        if previous is None and (
            not (enabled(self.agent.agent_id) or _is_im_steer(envelope))
            or token is None
            or token.message_id not in self._turns
        ):
            return False

        async def settle() -> None:
            if previous is not None:
                await asyncio.shield(previous)
            if not await self._try_merge(session, envelope) and self.agent._running:
                if _delivery(envelope) == "steer":
                    logger.info("steer message %s was not merged; queued for its own turn", envelope.message_id)
                    try:
                        async with asyncio.timeout(5):
                            await self.agent._send_status(envelope, "已排队", phase=True, steer="queued")
                    except Exception:
                        logger.warning("could not show that steer message %s is queued", envelope.message_id,
                                       exc_info=True)
                self.agent._router.dispatch(session, envelope)

        task = asyncio.create_task(settle())
        self._settlers[session.key] = task
        self._tasks.add(task)

        def finished(done: asyncio.Task[None]) -> None:
            self._tasks.discard(done)
            if self._settlers.get(session.key) is done:
                self._settlers.pop(session.key)
            if not done.cancelled() and (exc := done.exception()) is not None:
                logger.error("mid-turn settlement failed for %s", envelope.message_id,
                             exc_info=(type(exc), exc, exc.__traceback__))

        task.add_done_callback(finished)
        return True  # this task now owns dispatch or merged delivery

    async def _mark_consumed(self, envelope: MessageEnvelope, token: TurnToken) -> None:
        """Make the consumption durable; a failure leaves today's at-least-once replay in charge."""
        bus = getattr(self.agent, "_bus", None)
        if bus is None:
            return
        try:
            await bus.mark_consumed(envelope, token.message_id)
        except Exception:
            logger.warning("could not record that %s was consumed into %s", envelope.message_id, token.message_id,
                           exc_info=True)

    async def _try_merge(self, session: ManagerSession, envelope: MessageEnvelope) -> bool:
        try:
            return await self._merge(session, envelope)
        except Exception:
            logger.exception("mid-turn admission failed for %s; keeping message queued", envelope.message_id)
            return False

    async def _merge(self, session: ManagerSession, envelope: MessageEnvelope) -> bool:
        current = mode(self.agent.agent_id)
        delivery = _delivery(envelope)
        im_steer = _is_im_steer(envelope)
        # Decided here, behind the settlement chain, so a message queued behind an unsettled steer keeps its order.
        if (
            envelope.message_type is not MessageType.USER_MESSAGE
            or delivery == "queue"
            or (not im_steer and (current is MidTurnMode.OFF or (delivery is None and current is not MidTurnMode.ALL)))
        ):
            return False
        token = session.running_token
        running = self._turns.get(token.message_id) if token is not None else None
        if running is None or not running.accepting or self.agent._router.queued(session):
            return False
        merged_token = self.agent._turns.find(envelope.message_id)
        if merged_token is not None and merged_token.cancel.requested:
            return False
        text = envelope.payload.get("text")
        from .tiers.manager import is_new_session_command, is_stop_command, parse_profile_command

        # Use the same exact command boundaries as normal message handling.
        # References are queued even when the quoted gate/intent has since closed.
        if (not isinstance(text, str) or not text.strip()
                or is_new_session_command(text) or is_stop_command(text) or chat_commands.is_help(text)
                or parse_profile_command(text) is not None or gate_commands.is_command(text)
                or attention.is_command(text)
                or envelope.payload.get("attachments") or envelope.payload.get("quote_ref")
                or gate_routing.references(envelope) is not None
                or gate_routing.parse_short_id(text) is not None
                or intent_routing.is_reply(text)):
            return False
        if await intent_routing.is_bound_revoke(text):
            return False
        original = running.prepared.envelope
        if not session_routing.routes(self.agent.agent_id) and self._chat(envelope) != self._chat(original):
            return False
        try:
            async with asyncio.timeout(5):
                if not await self._operator(original) or not await self._operator(envelope):
                    return False
        except Exception:
            logger.warning("mid-turn identity unavailable; keeping message queued")
            return False
        async with running.lock:
            # Recheck after identity I/O: result/stop/confirmation may have arrived meanwhile.
            if (not running.accepting or token.phase is not TurnPhase.RUNNING or token.cancel.requested
                    or running.prepared.turn.origin is not TurnOrigin.USER
                    or len(running.inputs) + len(running.pending) >= MAX_MERGED
                    or self._pending(original) or self._pending(envelope)
                    or (merged_token is not None and merged_token.cancel.requested)):
                return False
            from .tiers.manager import channel_line

            line = channel_line(envelope)
            message = (f"[Looper] Another message from the user arrived while you were working ({line}). "
                       f"Answer it in this same reply.\n{text}")
            merged_token = self.agent._turns.find(envelope.message_id) or self.agent._register_turn(envelope)
            # A stop from the addition's chat must reach the original even while stdin drains.
            self._parents[envelope.message_id] = token.message_id
            item = MergedInput(envelope, merged_token, self._chat(envelope)[2] or "", message, delivery=delivery)
            pending = PendingInput(item)
            running.pending[envelope.message_id] = pending
        written = False
        try:
            from .claude_cli import ResidentClaude
            resident = session.claude
            if (lease := token.admission_lease) is not None:
                lease.retain()  # before stdin.write: B can start before the write receipt returns
                self._admissions[envelope.message_id] = lease

            async def unfolded(event: dict[str, Any]) -> None:
                from .tiers.manager import _looper_call, _message_client, _message_origin

                if event.get("type") == "reservation_discarded":
                    await self._release_admission(envelope.message_id)
                    native = self._native.pop(envelope.message_id, None)
                    if native is not None and self.agent.ops is not None:
                        self.agent.ops.end_turn(native.token.ops_turn)
                        clear_async = getattr(self.agent.ops, "clear_binding_async", None)
                        if clear_async is not None:
                            await clear_async(native.token.binding, session_key=session.key)
                        else:
                            self.agent.ops.clear_binding(native.token.binding, session_key=session.key)
                    return
                native = self._native.get(envelope.message_id)
                if native is None:
                    origin = _message_origin(envelope)
                    client_id, client_name = _message_client(envelope)
                    turn = Turn(channel=origin["channel"], chat=origin["chat"], channel_id=origin["channel_id"],
                                message_id=envelope.message_id, envelope=envelope, sender=origin["sender"],
                                group=origin["group"], client_id=client_id, client_name=client_name,
                                require_match=session.claude.shares_bridge,
                                runtime=running.prepared.launch.runtime.type,
                                speaker=running.prepared.turn.speaker)
                    merged_token.ops_turn = turn
                    native = self._native[envelope.message_id] = _NativeInput(merged_token, session)
                    previous_settle = merged_token.on_settle

                    def settled(ended: TurnToken) -> None:
                        if previous_settle is not None:
                            previous_settle(ended)
                        self._discard_native(resident, ended)

                    merged_token.on_settle = settled
                    if not merged_token.live:
                        self._discard_native(resident, merged_token)
                    if self.agent.ops is not None:
                        if merged_token.cancel.requested or not merged_token.live:
                            self.agent.ops.stop_turn(turn)
                        self.agent.ops.begin_turn(turn, merged_token.binding, session_key=session.key)
                        publish_async = getattr(self.agent.ops, "publish_binding_async", None)
                        if publish_async is not None:
                            await publish_async(merged_token.binding, session_key=session.key)
                        else:
                            self.agent.ops.publish_binding(merged_token.binding, session_key=session.key)
                    # Once B's tool binding exists: a restart from here on must not replay what B already ran.
                    await self._mark_consumed(envelope, token)
                if event.get("type") == "result" and event.get("parent_tool_use_id") is None:
                    native.completed = True
                    await self._release_admission(envelope.message_id)
                body = event.get("message") if event.get("type") == "assistant" else None
                if self.agent.ops is not None and isinstance(body, dict):
                    for block in body.get("content") or []:
                        if isinstance(block, dict) and block.get("type") == "tool_use":
                            unwrapped = _looper_call(block.get("name"), block.get("input"))
                            if unwrapped is None:
                                continue
                            bare, arguments = unwrapped
                            self.agent.ops.expect(merged_token.binding, bare, arguments, call_id=block.get("id"),
                                                  parent_call_id=event.get("parent_tool_use_id"))
                            if isinstance(block.get("id"), str):
                                native.expected.add(block["id"])

            if isinstance(session.claude, ResidentClaude):
                written = await session.claude.write_mid_turn(message, message_id=envelope.message_id,
                                                             on_unfolded=unfolded)
            else:
                written = await session.claude.write_mid_turn(message, message_id=envelope.message_id)
            if not written:
                return False
            pending.state = InputState.CONFIRMED
            running.inputs.append(item)
            await self._mark_consumed(envelope, token)
            # After confirmed consumption, never queue a duplicate because a chat/metrics write failed.
            try:
                async with asyncio.timeout(10):
                    await self.agent._persist_user(envelope, text)
                    await self.agent._send_status(
                        envelope,
                        "已并入当前回复",
                        phase=False,
                        merged_ack=True,
                        **({"steer": "merged"} if delivery == "steer" else {}),
                    )
            except Exception:
                logger.warning("could not persist/show merged input %s", envelope.message_id, exc_info=True)
            if chat_settings.metrics_enabled():
                turn_metrics.background(self.agent._mark_metrics_replied(envelope))
            return True
        finally:
            if (written or not isinstance(session.claude, ResidentClaude)
                    or session.claude.reserved_input_text(envelope.message_id) is None):
                await self._release_admission(envelope.message_id)
            if not written:
                pending.state = InputState.QUEUED
                self._parents.pop(envelope.message_id, None)
                if token.cancel.requested:
                    merged_token.request_stop(token.stop.via if token.stop else "chat")
            pending.settled.set()
            running.pending.pop(envelope.message_id, None)

    async def reply(self, original: MessageEnvelope, text: str, *, error: str | None,
                    outcome: ReplyOutcome) -> None:
        from .tiers.manager import ReplyOutcome

        running = self._turns.get(original.message_id)
        if running is None:
            return
        paths = [item["path"] for item in original.payload.get("attachments", ())
                 if isinstance(item, dict) and isinstance(item.get("path"), str)]
        relayed_text = chat_attachments.redact(text, self.agent._runtime_root, paths=paths)
        for item in running.inputs:
            if item.delivered:
                continue
            same = self._chat(original) == self._chat(item.envelope)
            # A stopped addition always gets the stopped reply; a web stream always needs its terminal event.
            if not same or self._chat(item.envelope)[0] == "web" or outcome is ReplyOutcome.STOPPED:
                merged_notice = same and outcome is ReplyOutcome.ANSWERED
                await self.agent._send_reply(
                    item.envelope,
                    MERGED_REPLY if merged_notice else relayed_text,
                    error=error,
                    outcome=outcome,
                    persist=not merged_notice,
                    ephemeral=merged_notice,
                )
            item.delivered = True
            if item.token.times is not None and text and error is None:
                item.token.times.first_reply_at = datetime.now(timezone.utc)

    async def finish(self, token: TurnToken) -> None:
        running = self._turns.pop(token.message_id, None)
        if running is None:
            return
        try:
            if running.inputs:
                async with asyncio.timeout(10):
                    await running.prepared.run.recorder.annotate({"merged": [item.metadata(
                        delivery=token.metrics_delivery, started_at=self.agent._metrics_started_at)
                        for item in running.inputs]})
        except Exception:
            logger.warning("could not record merged inputs for %s", token.message_id, exc_info=True)
        finally:
            handled = []
            for item in running.inputs:
                self._parents.pop(item.envelope.message_id, None)
                item.token.settle(token.outcome)
                self.agent._persisted.discard(item.envelope.message_id)
                if item.delivered:
                    handled.append(item.envelope)
            # Marks last and in one write: a cancellation during it cannot skip the cleanup above.
            if handled and self.agent._bus is not None:
                await self.agent._bus.settle_handled_many(handled)
