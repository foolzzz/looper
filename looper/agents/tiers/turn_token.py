"""The token a user message carries through its whole turn: typed phases and one cancellation primitive."""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import TYPE_CHECKING, Any, TypeVar

from ..runtimes.cancel import TurnCancel, TurnCancelled, abandon

if TYPE_CHECKING:
    from ..turn_admission import ManagerLease
    from ..turn_metrics import TurnTimes, TurnDelivery
    from ..message import MessageEnvelope
    from ..ops import Turn
    from .manager import Ask, Prepared

T = TypeVar("T")
logger = logging.getLogger(__name__)

# Tests only: awaited with a step's name before the step runs, to stop the turn at that exact point.
FAULTS: Callable[[str], Awaitable[None]] | None = None


class TurnStopped(Exception):
    """The user stopped the turn; ``partial`` is what Claude had written."""

    def __init__(self, partial: str = "") -> None:
        super().__init__("stopped by the user")
        self.partial = partial


class TurnPhase(str, Enum):
    RECEIVED = "received"
    PREPARING = "preparing"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    ENDED = "ended"


class TurnKind(str, Enum):
    MODEL = "model"
    CODE = "code"


@dataclass(frozen=True)
class StopRequest:
    """A user's request to stop the running turn: where it came from, when, and the phase it found the turn in."""

    via: str
    at: datetime
    phase: TurnPhase | None = None


_ALLOWED = {
    (TurnPhase.RECEIVED, TurnPhase.PREPARING),
    (TurnPhase.PREPARING, TurnPhase.STARTING),
    (TurnPhase.STARTING, TurnPhase.RUNNING),
}


@dataclass(eq=False)
class TurnToken:
    message_id: str
    client_message_id: str | None
    channel: str
    chat: str
    received_at: datetime
    channel_id: str | None = None
    prepared_ask: Ask | None = field(default=None, repr=False)  # reuse the admitted message and lock on startup retry
    failed_step: str | None = None
    partial: str = ""  # top-level text already sent to the chat, independent of event persistence
    binding: str = field(default_factory=lambda: secrets.token_urlsafe(18))
    phase: TurnPhase = TurnPhase.RECEIVED
    stop: StopRequest | None = None
    cancel: TurnCancel = field(default_factory=TurnCancel)
    ops_turn: Turn | None = None
    kind: TurnKind = TurnKind.MODEL
    outcome: Any = None  # ReplyOutcome
    method: Any = None  # StopMethod: how the runtime ended the turn; None until known
    preempted_by: str | None = None  # the user message that stopped a background turn
    admission_waiting: bool = False
    admission_lease: ManagerLease | None = field(default=None, repr=False)
    preemption_noted: bool = False  # its fallback note was handed to the session, once
    envelope: MessageEnvelope | None = field(default=None, repr=False)  # what the stop's status is published for
    # The Manager let go of the turn (a completion turn past its deadline that did not end): whenever it ends, it
    # writes only its own record, never the Manager's session, runtime, binding or another turn's token.
    times: TurnTimes | None = field(default=None, repr=False)
    metrics_prepared: Prepared | None = field(default=None, repr=False)
    metrics_delivery: TurnDelivery | None = None
    abandoned: bool = False
    stop_settlement: Any = field(default=None, repr=False)  # bus-owned Settlement for this stop's restart marker
    on_settle: Callable[[TurnToken], None] | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        self.cancel.on_sent(self._prompt_sent)

    def _prompt_sent(self) -> None:
        if self.phase is TurnPhase.STARTING:
            self.phase = TurnPhase.RUNNING

    @property
    def live(self) -> bool:
        return self.phase is not TurnPhase.ENDED

    def advance(self, to: TurnPhase) -> None:
        if self.phase is TurnPhase.STOPPING:
            raise TurnStopped()
        if (self.phase, to) not in _ALLOWED:
            raise AssertionError(f"turn {self.message_id}: {self.phase.value} -> {to.value} is not a transition")
        self.phase = to

    def restart(self) -> None:
        """The resume retry: running goes back to starting."""
        if self.phase is TurnPhase.STOPPING:
            raise TurnStopped()
        if self.phase is not TurnPhase.RUNNING:
            raise AssertionError(f"turn {self.message_id}: restart from {self.phase.value}")
        self.phase = TurnPhase.STARTING
        self.cancel.prompt_sent = False  # the second start sends its prompt again: starting -> running

    def request_stop(self, via: str) -> bool:
        if self.phase in (TurnPhase.ENDED, TurnPhase.STOPPING):
            return False
        self.stop = StopRequest(via=via, at=datetime.now(timezone.utc), phase=self.phase)
        self.phase = TurnPhase.STOPPING
        self.cancel.request()
        return True

    def settle(self, outcome: Any = None) -> None:
        if self.phase is TurnPhase.ENDED:
            return
        self.phase = TurnPhase.ENDED
        self.outcome = outcome
        if self.on_settle is not None:
            self.on_settle(self)

    def check(self) -> None:
        if self.phase is TurnPhase.STOPPING:
            raise TurnStopped()

    async def step(self, name: str, aw: Awaitable[T]) -> T:
        """Await ``aw`` unless the turn is stopped first: a stop abandons it and raises ``TurnStopped``."""
        try:
            if FAULTS is not None:
                await FAULTS(name)
            return await self.cancel.race(aw)
        except TurnCancelled:
            raise TurnStopped() from None

    async def keep(self, name: str, aw: Awaitable[T], timeout: float, *,
                   undo: Callable[[], Awaitable[None]] | None = None) -> T:
        """Await ``aw`` to completion (bounded by ``timeout``), then look at the stop: a stop never cuts it short.

        The step stays the turn's: when the turn's task is cancelled (the Manager closes) or the step runs past
        ``timeout``, it is cancelled and waited for, and ``undo`` reverts what it did (a started process is
        ended), before the cancel or the ``TimeoutError`` propagates. Nothing of it runs on after the turn."""
        if FAULTS is not None:
            await FAULTS(name)
        task = asyncio.ensure_future(aw)
        try:
            async with asyncio.timeout(timeout):
                result = await asyncio.shield(task)
        except BaseException:
            self.failed_step = name
            await abandon(task, undo)
            raise
        self.check()
        return result


class TurnRegistry:
    def __init__(self) -> None:
        self._tokens: dict[str, TurnToken] = {}

    def receive(self, envelope: MessageEnvelope, *, channel: str, chat: str,
                channel_id: str | None = None, client_message_id: str | None = None) -> TurnToken:
        token = TurnToken(
            message_id=envelope.message_id,
            client_message_id=client_message_id,
            channel=channel,
            channel_id=channel_id,
            chat=chat,
            received_at=datetime.now(timezone.utc),
            envelope=envelope,
            on_settle=self.drop,
        )
        self._tokens[token.message_id] = token
        return token

    def find(self, id: str) -> TurnToken | None:
        token = self._tokens.get(id)
        if token is not None and token.live:
            return token
        for token in self._tokens.values():
            if token.live and token.client_message_id == id:
                return token
        return None

    def live(self) -> list[TurnToken]:
        return [t for t in self._tokens.values() if t.live]

    def live_for(self, channel: str, chat: str) -> list[TurnToken]:
        return [t for t in self._tokens.values() if t.live and (t.channel_id or t.channel) == channel and t.chat == chat]

    def oldest_for(self, channel: str, chat: str) -> TurnToken | None:
        return next((t for t in self._tokens.values() if t.live and t.channel == channel and t.chat == chat), None)

    def drop(self, token: TurnToken) -> None:
        if self._tokens.get(token.message_id) is token:
            del self._tokens[token.message_id]

    def clear(self) -> None:
        self._tokens.clear()
