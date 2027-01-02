"""A Manager's sessions while its session routing is on (``session_routing``): a worker per session, and the
cap on resident processes.

The Manager's message loop asks ``SessionRouter.target`` for each message. With routing on, a user message goes to
the session its key names and a completion wake-up to the session of the chat it tells; each session has a queue
and a worker task that runs its messages in order, on that session (``ManagerAgent._current``), and settles each
one on the bus once handled, so a message handed on and not finished replays at restart. Sessions run in parallel.
Messages that run no model turn stay in the loop.

The default Manager and ``per_chat`` Managers each use ``session_routing.max_resident()``: idle non-main sessions
make room, busy starts wait, and main never waits (a cap of 1 also admits a non-main turn beside main).
Scoped Managers use a machine-wide cap counting all Managers' processes and reservations: the oldest idle
non-main session makes room with its session id kept for resumption, starts wait when none is idle, main never
waits or gets evicted, and scoped non-main residents are reclaimed after the configured idle timeout.

An API client's messages go to the session of that client (``session_routing.client_key``) with this Manager, the
default one or a scenario Manager, whether routing is on or off; they count toward the same cap, and with routing off
stop with their worker once their queue is empty.

Switched off, new messages go to main again: main's worker keeps the messages it holds in order, the other workers
finish theirs, and their processes stop once idle (``sweep``).
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
import weakref
from collections import deque
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from .. import (
    admission, attention, chat_commands, chat_scopes, chat_settings, gate_commands, gate_routing, intent_routing,
    lanes_settings, mid_turn_input, session_routing, session_visibility,
)
from ..lanes import Lane
from ..message import MessageEnvelope, MessageType
from ..runtimes import CLAUDE_CODE
from ..session_routing import SessionKey, SessionKind
from ..supervisor import cancel_tasks
from .manager_session import MAIN_SESSION, ManagerSession, Retirement
from ..chat_scopes import ScopeInvariantViolation, ScopeUnavailable

if TYPE_CHECKING:
    from .manager import ManagerAgent

logger = logging.getLogger(__name__)

OPERATOR_ID_SECONDS = 30.0  # how long a bot's operator id is reused before it is read again
WAITING_STATUS = "排队中：其他会话正忙"
RESIDENT_WAIT_SECONDS = 60.0  # how long a start waits for a free resident slot before it is refused as busy
TASK_RESIDENT_WAIT_SECONDS = 600.0  # longer wait budget for automated SessionKind.TASK wakes with no human to retry
BUSY_REPLY = "现在同时运行的会话已满，这条消息没有处理，请稍后再发。"
MAX_COALESCE_MESSAGES = 5
MAX_COALESCE_WINDOW_MULTIPLIER = 3


SCOPE_UNAVAILABLE_REPLY = "这个群的能力范围设置现在用不了，没有执行任何操作；请操作者检查这个群的范围。"


OPERATOR_ARCHIVED_REPLY = "这个会话已归档，消息没有处理。恢复它后再发。"
ARCHIVED_ORIGIN_NOTE = ("[Looper] This task was started in a dashboard session that has since been archived; it is "
                        "answered in the main session.")


class CompletionFallback(StrEnum):
    SESSION_ARCHIVED = "session_archived"  # the task's dashboard session was archived: its completion goes to main


@dataclass(frozen=True)
class CompletionRoute:
    key: SessionKey
    fallback: CompletionFallback | None


class RouteOutcome(StrEnum):
    ANSWERED = "answered"
    HELD = "held"


class IdentityUnavailable(Exception):
    """The identity store failed: retain the message instead of choosing main."""


REGISTRY_READ_ATTEMPTS = 3  # reads of the operator session registry for a claimed completion, RETRY_SECONDS apart


class OperatorRegistryUnavailable(Exception):
    """The operator session registry could not be read after the allowed attempts."""


class CompletionState(StrEnum):
    QUEUED = "queued"
    STARTED = "started"
    EXPIRED = "expired"


@dataclass(eq=False)
class _Completion:
    envelope: MessageEnvelope
    rows: list[dict[str, Any]]
    batch: uuid.UUID
    note: str | None = None
    state: CompletionState = CompletionState.QUEUED
    deadline: asyncio.TimerHandle | None = None


class _Queues:
    """Two FIFO lanes; sequence numbers preserve the original FIFO while lanes are off."""

    def __init__(self) -> None:
        self.interactive: deque[tuple[int, MessageEnvelope | _Completion]] = deque()
        self.background: deque[tuple[int, MessageEnvelope | _Completion]] = deque()
        self.ready = asyncio.Event()
        self.sequence = 0

    def put_nowait(self, item: MessageEnvelope | _Completion) -> None:
        background = isinstance(item, _Completion) or item.message_type is MessageType.IDLE_CHECK_DUE
        queue = self.background if background else self.interactive
        queue.append((self.sequence, item))
        self.sequence += 1
        self.ready.set()

    def qsize(self, lane: Lane | None = None) -> int:
        if lane is Lane.INTERACTIVE:
            return len(self.interactive)
        if lane is Lane.BACKGROUND:
            return len(self.background)
        return len(self.interactive) + len(self.background)

    def empty(self) -> bool:
        return not (self.interactive or self.background)

    def _next_queue(self) -> deque[tuple[int, MessageEnvelope | _Completion]] | None:
        if self.empty():
            return None
        queue = self.interactive
        if not queue or (self.background and not lanes_settings.enabled()
                         and self.background[0][0] < queue[0][0]):
            queue = self.background
        return queue

    def peek_nowait(self) -> MessageEnvelope | _Completion | None:
        queue = self._next_queue()
        return None if queue is None else queue[0][1]

    def pop_nowait_entry(self) -> tuple[int, MessageEnvelope | _Completion] | None:
        queue = self._next_queue()
        return None if queue is None else queue.popleft()

    def put_front_entry(self, entry: tuple[int, MessageEnvelope | _Completion]) -> None:
        _, item = entry
        background = isinstance(item, _Completion) or item.message_type is MessageType.IDLE_CHECK_DUE
        queue = self.background if background else self.interactive
        queue.appendleft(entry)
        self.ready.set()

    async def get(self) -> MessageEnvelope | _Completion:
        while self.empty():
            self.ready.clear()
            await self.ready.wait()
        queue = self._next_queue()
        assert queue is not None
        return queue.popleft()[1]

    def remove(self, item: _Completion) -> None:
        for entry in self.background:
            if entry[1] is item:
                self.background.remove(entry)
                break

    def take_idle_checks(self) -> list[MessageEnvelope]:
        """Atomically remove unstarted checks before any asynchronous state writes."""
        checks = [item for _, item in self.background if isinstance(item, MessageEnvelope)
                  and item.message_type is MessageType.IDLE_CHECK_DUE]
        self.background = deque((sequence, item) for sequence, item in self.background
                                if not (isinstance(item, MessageEnvelope)
                                        and item.message_type is MessageType.IDLE_CHECK_DUE))
        return checks


class ResidentPool:
    """All Managers' residents, reservations and ephemeral side runs, serialized for capped starts."""

    def __init__(self) -> None:
        self.routers: weakref.WeakSet[SessionRouter] = weakref.WeakSet()
        self._condition: asyncio.Condition | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._side_runs: dict[str, SessionRouter | None] = {}
        self.waits: deque[tuple[str, float]] = deque(maxlen=256)

    @property
    def condition(self) -> asyncio.Condition:
        loop = asyncio.get_running_loop()
        if self._condition is None or self._loop is not loop:
            self._condition, self._loop = asyncio.Condition(), loop
        return self._condition

    def side_run_count(self, router: SessionRouter | None = None) -> int:
        if router is None:
            return len(self._side_runs)
        return sum(1 for owner in self._side_runs.values() if owner is router or owner is None)

    def count(self, exclude: ManagerSession | None = None) -> int:
        sessions = sum(1 for router in self.routers for session in router._agent._sessions.values()
                       if session is not exclude and (session.claude.started or session.key in router._reservations))
        return sessions + len(self._side_runs)

    async def changed(self) -> None:
        async with self.condition:
            self.condition.notify_all()

    async def _notify_routers(self, router: SessionRouter | None = None) -> None:
        targets = list(self.routers)
        if router is not None and router not in targets:
            targets.append(router)
        for item in targets:
            async with item._resident:
                item._resident.notify_all()

    @asynccontextmanager
    async def side_run_slot(
        self,
        key: str,
        *,
        router: SessionRouter | None = None,
        wait_seconds: float = RESIDENT_WAIT_SECONDS,
    ) -> AsyncIterator[None]:
        """Acquire a bounded resident slot for an ephemeral side run (``manager.background`` or ``gate``).

        Evicts the least-recently-active idle non-main session when at or over the cap, waits when busy
        non-main sessions or other side runs hold the cap, and never deadlocks behind ``MAIN_SESSION`` alone.
        """
        from .manager import TurnFailed

        deadline = time.monotonic() + wait_seconds
        async with self.condition:
            while True:
                scoped = ((router is not None and session_routing.scoped(router._agent.agent_id))
                          or (router is None and any(session_routing.scoped(r._agent.agent_id) for r in self.routers)))
                if scoped or router is None:
                    cap = session_routing.max_resident_total()
                    routers = list(self.routers)
                    active = self.count(exclude=None)
                    other_sides = len(self._side_runs)
                else:
                    cap = session_routing.max_resident()
                    routers = [router]
                    sessions = sum(1 for r in routers for s in r._agent._sessions.values()
                                   if s.claude.started or s.key in r._reservations)
                    other_sides = self.side_run_count(router)
                    active = sessions + other_sides
                if active < cap:
                    self._side_runs[key] = router
                    break
                victims = sorted(
                    ((r, s) for r in routers for s in r._agent._sessions.values()
                     if s.key != MAIN_SESSION and s.claude.started and s.retired is None and r.idle(s)),
                    key=lambda item: item[1].last_activity,
                )
                stopped = False
                for owner, victim in victims:
                    if await owner._stop_idle(victim, notify=False):
                        logger.info("%s: stopped the idle session %s for side run %s",
                                    owner._agent._log, victim.key, key)
                        stopped = True
                        break
                if stopped:
                    continue
                has_non_main = any(
                    s.key != MAIN_SESSION and (s.claude.started or s.key in r._reservations)
                    for r in routers for s in r._agent._sessions.values()
                )
                if not has_non_main and other_sides == 0:
                    # Main sessions are never evicted; admit one side run so it cannot deadlock behind main.
                    self._side_runs[key] = router
                    break
                remaining = deadline - time.monotonic()
                try:
                    if remaining <= 0:
                        raise TimeoutError
                    async with asyncio.timeout(remaining):
                        await self.condition.wait()
                except TimeoutError:
                    logger.warning("side run %s: no resident slot became free within %.0f s", key, wait_seconds)
                    raise TurnFailed(BUSY_REPLY, "resident_busy") from None
        try:
            yield
        finally:
            self._side_runs.pop(key, None)
            async with self.condition:
                self.condition.notify_all()
            await self._notify_routers(router)


pool = ResidentPool()


# Bounded retries when persisting a handled-message settlement mark fails.
_SETTLE_RETRY_ATTEMPTS = 3
_SETTLE_RETRY_DELAY = 0.05


class SessionRouter:
    """The workers of a Manager's sessions, and its resident processes' cap."""

    def __init__(self, agent: ManagerAgent) -> None:
        self._agent = agent
        self._queues: dict[str, _Queues] = {}
        self._expiring: set[asyncio.Task[None]] = set()
        self._deadlines: set[asyncio.TimerHandle] = set()
        self._workers: dict[str, asyncio.Task[None]] = {}
        self._handling: dict[str, MessageEnvelope] = {}
        self._failed_settlements: dict[str, MessageEnvelope] = {}
        self._operator_ids: dict[str, tuple[float, str | None]] = {}
        self._resident = asyncio.Condition()
        self._reservations: set[str] = set()
        self._completion_ids: set[str] = set()
        self._principals: dict[str, tuple[chat_scopes.Principal, chat_scopes.SessionScope]] = {}
        self._completion_scopes: dict[str, chat_scopes.SessionScope] = {}
        self._reconciling: dict[tuple[str, str], asyncio.Lock] = {}
        self._resolving: set[str] = set()
        self._ending: set[str] = set()
        pool.routers.add(self)

    # --- Where a message goes ---

    def _fronts(self) -> bool:
        """Whether this router decides each message's session: routing is on, or the default Manager's group turns
        are kept out of main (``session_routing.group_isolation``). With only the latter, the routed direct chats
        stay in main (``_collapse``)."""
        return session_routing.group_isolation(self._agent.agent_id) is session_routing.GroupIsolation.ISOLATED

    def _collapse(self, key: SessionKey) -> SessionKey:
        """A routed direct chat's session only exists while routing is on; under group isolation alone it is main's."""
        if key.kind is SessionKind.DM and not session_routing.routes(self._agent.agent_id):
            return session_routing.MAIN_KEY
        return key

    async def target(self, envelope: MessageEnvelope) -> ManagerSession | RouteOutcome | None:
        """The session whose worker takes ``envelope``; None when the message loop handles it itself: one that runs
        no model turn, or any message while routing is off and main's worker holds none."""
        kind = envelope.message_type
        main = self._agent._sessions[MAIN_SESSION]
        if kind is MessageType.IDLE_CHECK_DUE:
            return main if (lanes_settings.enabled() or self._fronts()
                            or self.holds(main) or admission.enabled()) else None
        if kind not in (MessageType.USER_MESSAGE, MessageType.COMPLETION_DUE):
            return None
        if kind is MessageType.USER_MESSAGE and (client := self._client_session(envelope)) is not None:
            return client  # an API client has a session of its own, with routing on or off
        if kind is MessageType.USER_MESSAGE and (named := await self._operator_session(envelope)) is not None:
            return named  # a registered dashboard thread has its operator session (or its archived-thread reply)
        if kind is MessageType.USER_MESSAGE and (ws_sess := await self._workspace_session(envelope)) is not None:
            return ws_sess  # a first-class Bot workspace session (workspace:web:ws-<32 hex>) bypasses main
        if kind is MessageType.USER_MESSAGE and (task_sess := await self._task_session(envelope)) is not None:
            return task_sess  # a per-task coordinator session (task:web:<task_id>) bypasses main
        if kind is MessageType.COMPLETION_DUE and (lanes_settings.enabled() or admission.enabled()):
            return None  # claim in the loop; only the claimed batch joins the background lane
        if not self._fronts():
            return main if self.holds(main) or (kind is MessageType.USER_MESSAGE
                and (mid_turn_input.enabled(self._agent.agent_id) or lanes_settings.enabled()
                     or admission.enabled() or chat_settings.inbound_coalesce_enabled())) else None
        if kind is MessageType.COMPLETION_DUE:
            return None  # claim first in the handler; only that event can name the session
        from .. import completion_events

        retried = False
        episode = self._scope_attempt(envelope)
        try:
            while True:
                try:
                    key = self._collapse(await self._user_key(envelope))
                    found = self.session(key, self._scope(envelope))
                    if retried and episode is not None:
                        self._observe_recovered(episode)
                    return found
                except (ScopeUnavailable, ScopeInvariantViolation) as exc:
                    if isinstance(exc, ScopeInvariantViolation):
                        await self._observe_invariant(envelope, exc, default="resolve")
                    return await self._scope_error(envelope, exc)
                except IdentityUnavailable:
                    # Not settled on the bus: shutdown/restart also retries this message.
                    retried = True
                    if episode is not None:
                        await self._observe_retry(envelope, episode)
                    await asyncio.sleep(completion_events.RETRY_SECONDS)
        finally:
            self._finish_scope_attempt(episode)

    def _client_session(self, envelope: MessageEnvelope) -> ManagerSession | None:
        """This Manager's session of the API client ``envelope`` came through, the default Manager's or a scenario
        Manager's (never its main session); None for any other message (the client is named by the web adapter from
        a verified token only: ``manager._message_client``)."""
        from .manager import _message_client, _message_origin

        if _message_origin(envelope)["channel"] != "web":
            return None
        client_id, _name = _message_client(envelope)
        return None if client_id is None else self.session(session_routing.client_key(client_id))

    async def _operator_row(self, origin: dict[str, Any], *, attempts: int | None = None) -> dict[str, Any] | None:
        """The registry row of the operator session a web chat is bound to; None when the chat is not one (another
        channel, or not an ``op-`` thread: no registry read) or has no row. A read error is retried
        until it succeeds: a message is never sent to main because the registry could not be read. With ``attempts``
        (the completion path, which holds claimed events) it gives up after that many reads with
        ``OperatorRegistryUnavailable``; the caller falls back to the recorded notice, never to main."""
        from ...db import operator_sessions
        from .. import completion_events

        chat = origin["chat"]
        if origin["channel"] != session_routing.OPERATOR_CHANNEL \
                or not isinstance(chat, str) or session_routing.OPERATOR_THREAD.fullmatch(chat) is None:
            return None
        tried = 0
        while True:
            try:
                return await operator_sessions.get(self._agent.agent_id, chat)
            except Exception as exc:
                tried += 1
                if attempts is not None and tried >= attempts:
                    raise OperatorRegistryUnavailable(str(exc)) from exc
                logger.warning("%s: cannot read the operator session registry; trying again", self._agent._log,
                               exc_info=True)
                await asyncio.sleep(completion_events.RETRY_SECONDS)

    async def _operator_session(self, envelope: MessageEnvelope) -> ManagerSession | RouteOutcome | None:
        """The operator session a dashboard message belongs to: the default Manager's, for a web message that carries
        no API client and whose thread is registered. Active: that session. Archived: the message gets a reply and
        no session takes it. Not registered: None (main, as before)."""
        from .manager import _message_client, _message_origin

        origin = _message_origin(envelope)
        if _message_client(envelope)[0] is not None:
            return None
        row = await self._operator_row(origin)
        if row is None:
            return None
        if row["state"] == "archived":
            await self._agent._send_reply(envelope, OPERATOR_ARCHIVED_REPLY, error="session_archived")
            return RouteOutcome.ANSWERED
        return self.session(session_routing.operator_key(row["thread_id"]))

    async def _workspace_session(self, envelope: MessageEnvelope) -> ManagerSession | None:
        """Resolve a first-class Bot workspace session (``workspace:web:ws-<32 hex>``) from web chat or metadata."""
        from ...db import bot_sessions as db_bot_sessions
        from .manager import _message_client, _message_origin

        if _message_client(envelope)[0] is not None:
            return None
        origin = _message_origin(envelope)
        chat = origin.get("chat")
        candidate: str | None = None
        if isinstance(envelope.metadata, dict):
            target = envelope.metadata.get("target_session_key")
            if isinstance(target, str) and target.startswith("workspace:web:"):
                candidate = target.removeprefix("workspace:web:")
        if candidate is None and origin.get("channel") == session_routing.OPERATOR_CHANNEL and isinstance(chat, str):
            if chat.startswith("workspace:web:"):
                candidate = chat.removeprefix("workspace:web:")
            elif session_routing.WORKSPACE_THREAD.fullmatch(chat) is not None:
                candidate = chat
        if not candidate or session_routing.WORKSPACE_THREAD.fullmatch(candidate) is None:
            return None
        key = session_routing.workspace_key(candidate)
        row = await db_bot_sessions.get_session(bot_id=self._agent.agent_id, session_key=key.text)
        if row is None:
            return None
        if (ops := getattr(self._agent, "ops", None)) is not None:
            ops.bind_route(key)
        return self.session(key)

    async def _task_session(self, envelope: MessageEnvelope) -> ManagerSession | None:
        """Resolve a per-task coordinator session (``task:web:<task_id>``) from metadata or web origin chat.

        Verifies in the database that the task exists, is owned by this Digital Employee, and runs in
        ``coordinator_mode == 'employee'`` before binding the full-capability route.
        """
        from ...db import live_workers as db_live_workers
        from ..managers_api import DEFAULT_MANAGER_ID
        from .manager import _message_client, _message_origin

        if _message_client(envelope)[0] is not None:
            return None
        candidate: str | None = None
        if isinstance(envelope.metadata, dict):
            target = envelope.metadata.get("target_session_key")
            if isinstance(target, str) and (target.startswith("task:web:") or target.startswith("schedule:")):
                candidate = target
        if candidate is None:
            origin = _message_origin(envelope)
            chat = origin.get("chat")
            if origin.get("channel") == session_routing.OPERATOR_CHANNEL and isinstance(chat, str) and (
                chat.startswith("task:web:") or chat.startswith("schedule:")
            ):
                candidate = chat
        if candidate is None:
            return None
        if candidate.startswith("schedule:"):
            sched_id = candidate.removeprefix("schedule:")
            if not sched_id or session_routing.TASK_THREAD.fullmatch(sched_id) is None:
                return None
            ctx = envelope.payload.get("channel_context") if isinstance(envelope.payload, dict) else None
            tid = str(ctx.get("task_id") or "") if isinstance(ctx, dict) else ""
            if tid and session_routing.TASK_THREAD.fullmatch(tid) is not None:
                task = await db_live_workers.get_task_coordinator(tid)
                if (
                    task is None
                    or (task.get("manager_id") or DEFAULT_MANAGER_ID) != self._agent.agent_id
                    or task.get("coordinator_mode") != "employee"
                ):
                    return None
            else:
                from ...db import schedules as db_schedules
                sched = await db_schedules.get_schedule(sched_id)
                if sched is None or (sched.get("manager_id") or DEFAULT_MANAGER_ID) != self._agent.agent_id:
                    return None
            key = session_routing.task_key(f"schedule-{sched_id}")
            if (ops := getattr(self._agent, "ops", None)) is not None:
                ops.bind_route(key)
            return self.session(key)
        tid = candidate.removeprefix("task:web:")
        if not tid or session_routing.TASK_THREAD.fullmatch(tid) is None:
            return None
        task = await db_live_workers.get_task_coordinator(tid)
        if (
            task is None
            or (task.get("manager_id") or DEFAULT_MANAGER_ID) != self._agent.agent_id
            or task.get("coordinator_mode") != "employee"
        ):
            return None
        key = session_routing.task_key(tid)
        if (ops := getattr(self._agent, "ops", None)) is not None:
            ops.bind_route(key)
        return self.session(key)

    async def completion_route(self, origin: dict[str, Any], *, attempts: int | None = None) -> CompletionRoute:
        """Where the completion of a task started in ``origin`` is told: the operator session its dashboard thread is
        bound to; main with ``SESSION_ARCHIVED`` when that session was archived; else ``completion_key``'s answer.
        The registry is read again every time."""
        row = await self._operator_row(origin, attempts=attempts)
        if row is not None:
            if row["state"] == "archived":
                return CompletionRoute(session_routing.MAIN_KEY, CompletionFallback.SESSION_ARCHIVED)
            return CompletionRoute(session_routing.operator_key(row["thread_id"]), None)
        return CompletionRoute(await self._plain_completion_key(origin), None)

    async def operator_completion(self, row: dict[str, Any], batch: uuid.UUID) -> CompletionRoute | None:
        """The route of a claimed completion whose thread is a registered operator session; None for every other
        completion (no registry read unless the chat is an ``op-`` thread of the default Manager's web channel)."""
        from .manager import _completion_origin

        origin = _completion_origin(row, self._agent.agent_address, batch)
        if await self._operator_row(origin, attempts=REGISTRY_READ_ATTEMPTS) is None:
            return None
        return await self.completion_route(origin, attempts=REGISTRY_READ_ATTEMPTS)

    def dispatch(self, session: ManagerSession, envelope: MessageEnvelope) -> None:
        """Queue ``envelope`` for ``session``'s worker, started on first use."""
        self._enqueue(session, envelope)

    async def void_idle_checks(self, session: ManagerSession) -> None:
        """A user returned to main: checks still queued no longer have an idle period to inspect."""
        if session.key != MAIN_SESSION or (queue := self._queues.get(session.key)) is None:
            return
        from ...db import idle_checks

        for wake in queue.take_idle_checks():
            # A failed write leaves the wake unacknowledged; restart marks its running row failed.
            try:
                await idle_checks.settle(wake.payload["check_id"], "preempted")
            except Exception as exc:
                logger.warning("could not void idle check %s; restart will recover it: %s",
                               wake.payload["check_id"], exc, exc_info=True)
                continue
            if self._agent._bus is not None:
                await self._agent._bus.settle_handled(wake)

    async def _settle_envelopes(self, envelopes: Sequence[MessageEnvelope]) -> bool:
        """Persist handled marks for ``envelopes`` in one batch without letting a transient write error kill the
        session worker. Failed ids stay tracked and are retried with bounded attempts and on later settlements."""
        bus = self._agent._bus
        if bus is None:
            return True
        ordered: dict[str, MessageEnvelope] = dict(self._failed_settlements)
        for env in envelopes:
            ordered[env.message_id] = env
        batch = tuple(ordered.values())
        if not batch:
            return True
        settle_many = getattr(bus, "settle_handled_many", None)
        attempts = max(1, _SETTLE_RETRY_ATTEMPTS)
        for attempt in range(attempts):
            try:
                if len(batch) == 1:
                    await bus.settle_handled(batch[0])
                elif callable(settle_many):
                    await settle_many(batch)
                else:
                    for env in batch:
                        await bus.settle_handled(env)
            except asyncio.CancelledError:
                raise
            except Exception:
                for env in batch:
                    self._failed_settlements[env.message_id] = env
                if attempt + 1 < attempts:
                    logger.warning(
                        "settlement write failed for %d message(s) (attempt %d/%d); retrying",
                        len(batch), attempt + 1, attempts, exc_info=True,
                    )
                    if _SETTLE_RETRY_DELAY > 0:
                        await asyncio.sleep(_SETTLE_RETRY_DELAY * (attempt + 1))
                else:
                    logger.error(
                        "settlement write failed for %d message(s) after %d attempts; keeping worker alive",
                        len(batch), attempts, exc_info=True,
                    )
                    return False
            else:
                for env in batch:
                    self._failed_settlements.pop(env.message_id, None)
                return True
        return False

    def _enqueue(self, session: ManagerSession, item: MessageEnvelope | _Completion) -> None:
        queue = self._queues.setdefault(session.key, _Queues())
        queue.put_nowait(item)
        worker = self._workers.get(session.key)
        if worker is None or worker.done():
            self._workers[session.key] = asyncio.create_task(self._work(session), name=f"manager-session:{session.key}")

    def session(self, key: SessionKey, scope: chat_scopes.SessionScope | None = None) -> ManagerSession:
        """The Manager's session of ``key``, made (not started) on first use; its saved state is read before its
        first turn (``ManagerAgent._load_session_state``)."""
        sessions = self._agent._sessions
        if key.text not in sessions:
            label = session_routing.resident_label(self._agent.agent_id, key)
            sessions[key.text] = ManagerSession(key=key.text, route=key, claude=CLAUDE_CODE.resident_session(label),
                                                claude_runtime=CLAUDE_CODE, last_activity=self._agent._clock(), scope=scope)
            if (ops := self._agent.ops) is not None:
                ops.bind_route(key)
            if scope is not None and scope.mode is chat_scopes.LaunchMode.PLATFORM_TOOLS:
                session_visibility.register_scoped(self._agent.agent_id, key.text,
                                                   session_visibility.inputs_for(scope))
        session = sessions[key.text]
        if (session.scope.fingerprint if session.scope else None) != (scope.fingerprint if scope else None):
            from ..chat_scope_metrics import MarkedInvariant

            raise MarkedInvariant("session", "session scope differs from its key")
        if session.retired is not None or session.key in self._ending:
            raise IdentityUnavailable("the previous session is still retiring")
        return session

    def _scope(self, envelope: MessageEnvelope) -> chat_scopes.SessionScope | None:
        recorded = self._principals.get(envelope.message_id)
        return recorded[1] if recorded else None

    def principal(self, envelope: MessageEnvelope, session: ManagerSession) -> chat_scopes.Principal:
        recorded = self._principals.get(envelope.message_id)
        if recorded is None or session.scope is None or recorded[1].fingerprint != session.scope.fingerprint:
            from ..chat_scope_metrics import MarkedInvariant

            raise MarkedInvariant("prepare", "turn principal differs from its session scope")
        return recorded[0]

    async def _scope_error(self, envelope: MessageEnvelope, exc: Exception) -> RouteOutcome:
        from .manager import _message_origin

        origin = _message_origin(envelope)
        digest = session_routing.key_digest(str(origin["chat"]))
        self._principals.pop(envelope.message_id, None)
        if isinstance(exc, ScopeUnavailable):
            logger.warning("%s: chat %s scope %s unavailable: %s", self._agent.agent_id, digest, exc.scope, exc.reason)
            await self._agent._send_reply(envelope, SCOPE_UNAVAILABLE_REPLY, error="scope_unavailable")
            return RouteOutcome.ANSWERED
        logger.critical("%s: chat %s scope invariant: %s", self._agent.agent_id, digest, exc)
        return RouteOutcome.HELD

    async def _observe_invariant(self, envelope: MessageEnvelope, exc: BaseException, *, default: str,
                                 scope: str | None = None) -> None:
        from .. import chat_scope_alerts, chat_scope_metrics
        from .manager import _message_origin

        where = getattr(exc, "where", default)
        if where not in ("resolve", "launch", "session", "prepare"):
            where = default
        chat_scope_metrics.invariant(self._agent.agent_id, where)
        if scope is None and (recorded := self._principals.get(envelope.message_id)) is not None:
            item = recorded[1]
            scope = f"{item.resolved.scope_id}@{item.version}"
        origin = _message_origin(envelope)
        await chat_scope_alerts.invariant_violation(
            self._agent.agent_id, where, channel_id=origin.get("channel_id"), chat=origin.get("chat"), scope=scope)

    def _scope_attempt(self, envelope: MessageEnvelope) -> str | None:
        """The message id when this delivery resolves a scoped group. Other identity retries stay uncounted."""
        from .manager import _message_origin

        origin = _message_origin(envelope)
        if session_routing.scoped(self._agent.agent_id) and origin["group"]:
            return envelope.message_id
        return None

    def _finish_scope_attempt(self, episode: str | None) -> None:
        if episode is None:
            return
        from .. import chat_scope_alerts

        chat_scope_alerts.clear_retry(self._agent.agent_id, episode)

    async def _observe_retry(self, envelope: MessageEnvelope, episode: str) -> None:
        from .. import chat_scope_alerts, chat_scope_metrics
        from .manager import _message_origin

        chat_scope_metrics.resolution_retry(self._agent.agent_id)
        origin = _message_origin(envelope)
        await chat_scope_alerts.resolution_retrying(
            self._agent.agent_id, episode=episode, channel_id=origin.get("channel_id"), chat=origin.get("chat"))

    def _observe_recovered(self, episode: str) -> None:
        from .. import chat_scope_metrics

        chat_scope_metrics.resolution_recovered(self._agent.agent_id, episode)

    async def _scoped_key(self, envelope: MessageEnvelope) -> SessionKey:
        from .manager import _message_origin, _sender_kind

        origin = _message_origin(envelope)
        key, scope = await self._resolve_scope(
            origin,
            _sender_kind(envelope),
            global_routed=envelope.metadata.get("global_routed") is True,
        )
        resolved = scope.resolved
        self._principals[envelope.message_id] = (chat_scopes.Principal(
            resolved.audience, resolved.principal_kind, resolved.scope_id, scope.version), scope)
        return key

    async def _resolve_scope(self, origin: dict[str, Any], kind: chat_scopes.PrincipalKind | None,
                             *, global_routed: bool = False) -> tuple[SessionKey, chat_scopes.SessionScope]:
        from ...db import chat_admissions, chat_bindings

        channel, chat = origin["channel_id"], origin["chat"]
        operator = await self._operator_id(channel)
        try:
            config = await chat_bindings.scope_config(channel, chat, self._agent.agent_id)
        except Exception as exc:
            raise IdentityUnavailable("cannot read the chat scope") from exc
        if global_routed and not config.bound:
            try:
                admission = await chat_admissions.get_admission(channel, chat)
            except Exception as exc:
                raise IdentityUnavailable("cannot read the chat admission scope") from exc
            resolved_kind = kind if kind is not None else chat_scopes.PrincipalKind.BOT
            if resolved_kind is chat_scopes.PrincipalKind.PERSON and chat_scopes.is_operator_sender(
                origin["sender"], operator
            ):
                resolved = chat_scopes.Resolved(
                    chat_scopes.FULL, chat_scopes.ScopeAudience.OPERATOR, resolved_kind, False
                )
                scope = await self._session_scope(resolved)
            else:
                chat_scope_id = (
                    chat_scopes.CHAT_ONLY
                    if resolved_kind is chat_scopes.PrincipalKind.BOT
                    else ((admission["scope_cap_id"] if admission is not None else None) or chat_scopes.CHAT_ONLY)
                )
                manager_scope_id = getattr(self._agent._definition, "default_scope_id", None) or chat_scopes.CHAT_ONLY
                resolved = chat_scopes.Resolved(
                    chat_scope_id, chat_scopes.ScopeAudience.SHARED, resolved_kind, False
                )
                scope = await self._intersected_session_scope(
                    resolved, manager_scope_id=manager_scope_id, chat_scope_id=chat_scope_id
                )
            key = SessionKey(SessionKind.GROUP, channel, chat, scope_fingerprint=scope.fingerprint)
            return key, scope
        resolved = chat_scopes.resolve_scope(sender=origin["sender"], sender_kind=kind, operator_id=operator, config=config)
        scope = await self._session_scope(resolved)
        key = SessionKey(SessionKind.GROUP, channel, chat, scope_fingerprint=scope.fingerprint)
        await self.reconcile(channel, chat, config=config, operator_id=operator)
        return key, scope

    async def _intersected_session_scope(
        self,
        resolved: chat_scopes.Resolved,
        *,
        manager_scope_id: str,
        chat_scope_id: str,
    ) -> chat_scopes.SessionScope:
        from ...db import capability_sets

        needed = list(dict.fromkeys([manager_scope_id, chat_scope_id]))
        try:
            sets = await capability_sets.current(needed)
        except Exception as exc:
            raise IdentityUnavailable("cannot read the capability set") from exc
        for sid in needed:
            if sid not in sets:
                raise ScopeUnavailable(sid, "set is missing or deleted")
        m_ver, m_items = sets[manager_scope_id]
        c_ver, c_items = sets[chat_scope_id]
        scope = chat_scopes.intersected_session_scope(
            resolved,
            manager_scope_id=manager_scope_id,
            manager_version=m_ver,
            manager_raw_items=m_items,
            chat_scope_id=chat_scope_id,
            chat_version=c_ver,
            chat_raw_items=c_items,
            definition=self._agent._definition,
            supported=frozenset(chat_scopes.LaunchMode),
            inputs_version=0,
        )
        if any(isinstance(item, chat_scopes.FilesRead) and not item.required for item in scope.effective.items):
            raise ScopeUnavailable(resolved.scope_id, "optional items need the session's runtime at routing")
        final_scope = chat_scopes.intersected_session_scope(
            resolved,
            manager_scope_id=manager_scope_id,
            manager_version=m_ver,
            manager_raw_items=m_items,
            chat_scope_id=chat_scope_id,
            chat_version=c_ver,
            chat_raw_items=c_items,
            definition=self._agent._definition,
            supported=frozenset(chat_scopes.LaunchMode),
            inputs_version=session_visibility.inputs_for(scope).version,
        )
        return final_scope

    async def _session_scope(self, resolved: chat_scopes.Resolved) -> chat_scopes.SessionScope:
        from ...db import capability_sets

        try:
            sets = await capability_sets.current([resolved.scope_id])
        except Exception as exc:
            raise IdentityUnavailable("cannot read the capability set") from exc
        if resolved.scope_id not in sets:
            raise ScopeUnavailable(resolved.scope_id, "set is missing or deleted")
        version, items = sets[resolved.scope_id]
        # Resolve the launch mode first; only the final, versioned fingerprint becomes a session key.
        scope = chat_scopes.session_scope(resolved, version, items, self._agent._definition,
            supported=frozenset(chat_scopes.LaunchMode), inputs_version=0)
        if any(isinstance(item, chat_scopes.FilesRead) and not item.required for item in scope.effective.items):
            raise ScopeUnavailable(resolved.scope_id, "optional items need the session's runtime at routing")
        scope = replace(scope, fingerprint=chat_scopes.fingerprint(
            scope_id=resolved.scope_id, version=version, eff=scope.effective, audience=resolved.audience,
            inputs_version=session_visibility.inputs_for(scope).version, mode=scope.mode))
        return scope

    async def reconcile(self, channel_id: str, chat: str, *, config: chat_scopes.ScopeConfig,
                        operator_id: str | None, stop_now: bool = False) -> None:
        from ...db import manager_sessions

        retired = []
        async with self._reconciling.setdefault((channel_id, chat), asyncio.Lock()):
            resolutions = [chat_scopes.resolve_scope(sender=None, sender_kind=kind, operator_id=None, config=config)
                           for kind in chat_scopes.PrincipalKind]
            if operator_id:
                resolutions.append(chat_scopes.resolve_scope(sender=operator_id, sender_kind=chat_scopes.PrincipalKind.PERSON,
                                                             operator_id=operator_id, config=config))
            for sender, override in config.overrides.items():
                resolutions.append(chat_scopes.resolve_scope(sender=sender, sender_kind=override.kind,
                                                             operator_id=operator_id, config=config))
            reachable = {(await self._session_scope(resolved)).fingerprint for resolved in resolutions}
            try:
                rows = await manager_sessions.active_for_chat(self._agent.agent_id, channel_id, chat)
                keys = [key for key, fingerprint in rows if fingerprint not in reachable]
                await manager_sessions.retire(self._agent.agent_id, keys, Retirement.SCOPE_CHANGED.value)
            except Exception as exc:
                raise IdentityUnavailable("cannot retire obsolete sessions") from exc
            from .. import chat_scope_metrics

            for _key, fingerprint in rows:
                if fingerprint is None:
                    chat_scope_metrics.session_opened(self._agent.agent_id, "scope_changed")
            for session in list(self._agent._sessions.values()):
                if session.route.kind is not SessionKind.GROUP or session.route.channel_id != channel_id \
                        or session.route.chat != chat:
                    continue
                if session.scope is None or session.scope.fingerprint not in reachable:
                    session.retired = Retirement.SCOPE_CHANGED
                    if (q := self._queues.get(session.key)) is not None:
                        q.ready.set()
                if session.retired is not None:
                    retired.append(session)
        from .manager import confirm_stop_marks, defer_stop_marks

        with defer_stop_marks() as deferred:
            for session in retired:
                if self.idle(session):
                    await self._end_retired(session)
                elif stop_now and (token := session.running_token) is not None:
                    await self._agent.stop_turn(token.message_id, via="scope_change")
        if deferred:
            await confirm_stop_marks(deferred)

    async def _end_retired(self, session: ManagerSession, first: MessageEnvelope | _Completion | None = None) -> None:
        if session.key in self._ending or self._agent._sessions.get(session.key) is not session:
            return
        from ...db import manager_sessions

        self._ending.add(session.key)
        queue = self._queues.get(session.key)
        pending = [first] if first is not None else []
        while queue is not None and not queue.empty():
            pending.append(await queue.get())
        try:
            # Transfer queues before ending the process. A return to this same key waits until the old tree
            # is gone, so it cannot resume or share the retiring resident.
            deferred = [item for item in pending if not await self._redispatch(item, retiring_key=session.key)]
            async with session.lifecycle_gate:
                await session.claude.stop(kill=True)
            # The last turn may have inserted its first row after reconcile's UPDATE.
            await manager_sessions.retire(self._agent.agent_id, [session.key], Retirement.SCOPE_CHANGED.value)
            if self._agent.ops is not None:
                self._agent.ops.retire_session(session.key)
            session_visibility.forget_scoped(self._agent.agent_id, session.key)
            worker = self._workers.get(session.key)
            if worker is not None and worker is not asyncio.current_task():
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
            if self._workers.get(session.key) is worker:
                self._workers.pop(session.key, None)
            self._agent._sessions.pop(session.key, None)
            self._queues.pop(session.key, None)
            self._completion_scopes.pop(session.key, None)
            for item in deferred:
                if isinstance(item, MessageEnvelope):
                    self._principals.pop(item.message_id, None)
            await self.changed()
            self._ending.discard(session.key)
            for item in deferred:
                await self._redispatch(item)
        finally:
            self._ending.discard(session.key)

    async def _redispatch(self, item: MessageEnvelope | _Completion, *, retiring_key: str | None = None) -> bool:
        from .manager import _completion_origin
        from .. import completion_events

        while True:
            try:
                if not self._fronts():
                    key, scope = session_routing.MAIN_KEY, None
                elif isinstance(item, _Completion):
                    key = self._collapse(await self.completion_key(
                        _completion_origin(item.rows[0], self._agent.agent_address, item.batch)))
                    scope = self._completion_scopes.get(key.text)
                else:
                    key = self._collapse(await self._user_key(item))
                    scope = self._scope(item)
                if key.text == retiring_key:
                    return False
                target = self.session(key, scope)
                break
            except IdentityUnavailable:
                await asyncio.sleep(completion_events.RETRY_SECONDS)
            except (ScopeUnavailable, ScopeInvariantViolation) as exc:
                if isinstance(item, _Completion):
                    logger.critical("%s: completion scope unavailable while retiring: %s", self._agent.agent_id, exc)
                    return True  # held unsettled; restart recovers the claimed batch
                outcome = await self._scope_error(item, exc)
                if outcome is RouteOutcome.ANSWERED and self._agent._bus is not None:
                    await self._agent._bus.settle_handled(item)
                return True
        remaining = item.deadline.when() - asyncio.get_running_loop().time() if isinstance(item, _Completion) \
            and item.deadline else None
        if isinstance(item, _Completion):
            self._cancel_deadline(item)
        self._enqueue(target, item)
        if remaining is not None:
            item.deadline = asyncio.get_running_loop().call_later(max(0, remaining), self._expire_completion, target, item)
            self._deadlines.add(item.deadline)
        return True

    async def completion_key(self, origin: dict[str, Any]) -> SessionKey:
        return (await self.completion_route(origin)).key

    async def _plain_completion_key(self, origin: dict[str, Any]) -> SessionKey:
        if session_routing.scoped(self._agent.agent_id) and origin["group"]:
            kind = chat_scopes.PrincipalKind.PERSON if origin["sender"] else chat_scopes.PrincipalKind.BOT
            key, scope = await self._resolve_scope(origin, kind)
            self._completion_scopes[key.text] = scope
            return key
        from ..managers_api import DEFAULT_MANAGER_ID

        if self._agent.agent_id != DEFAULT_MANAGER_ID and not origin["group"]:
            return session_routing.MAIN_KEY
        operator = await self._operator_id(origin["channel_id"]) if not origin["group"] else None
        return session_routing.session_key_for(origin, client_id=None, operator_id=operator)

    async def _user_key(self, envelope: MessageEnvelope) -> SessionKey:
        from .manager import _message_client, _message_origin

        self._principals.pop(envelope.message_id, None)
        origin = _message_origin(envelope)
        client_id, _ = _message_client(envelope)
        from ..managers_api import DEFAULT_MANAGER_ID

        if self._agent.agent_id != DEFAULT_MANAGER_ID and not origin["group"] \
                and not (client_id and origin["channel"] == "web"):
            return session_routing.MAIN_KEY  # an API client's message is its own session (``session_key_for``)
        if (session_routing.scoped(self._agent.agent_id)
                or envelope.metadata.get("global_routed") is True) and origin["group"]:
            return await self._scoped_key(envelope)
        if session_routing.operator_group_sessions(self._agent.agent_id) and origin["group"] \
                and not (client_id and origin["channel"] == "web"):
            return await self._operator_group_key(envelope, origin)
        operator = await self._operator_id(origin["channel_id"]) if not origin["group"] else None
        return session_routing.session_key_for(origin, client_id=client_id, operator_id=operator)

    async def _operator_group_key(self, envelope: MessageEnvelope, origin: dict[str, Any]) -> SessionKey:
        """The default Manager's group turn while the operator profile is on (never ``main``): the operator's own
        (``operator_identity.group_sender``) runs in the operator group session of this chat, a full-capability session
        that holds only this chat; any other sender in the group's routed session (``session_visibility.NON_MAIN_ALLOWLIST``)."""
        from .. import operator_identity
        from .manager import _sender_kind

        operator = await self._operator_id(origin["channel_id"])
        who = operator_identity.group_sender(channel=origin["channel"], sender=origin["sender"], operator_id=operator,
                                             person=_sender_kind(envelope) is chat_scopes.PrincipalKind.PERSON)
        if who is not operator_identity.GroupSender.OPERATOR:
            return session_routing.session_key_for(origin, client_id=None, operator_id=operator)
        resolved = chat_scopes.Resolved(chat_scopes.FULL, chat_scopes.ScopeAudience.OPERATOR,
                                        chat_scopes.PrincipalKind.PERSON, False)
        scope = await self._session_scope(resolved)
        self._principals[envelope.message_id] = (chat_scopes.Principal(
            resolved.audience, resolved.principal_kind, resolved.scope_id, scope.version), scope)
        return SessionKey(SessionKind.GROUP, origin["channel_id"], origin["chat"], scope_fingerprint=scope.fingerprint)

    async def completion_operator(self, channel_id: str) -> str | None:
        """Resolve identity before claiming: a failed read leaves the events pending for retry."""
        return await self._operator_id(channel_id)

    def dispatch_completion(self, envelope: MessageEnvelope, rows: list[dict[str, Any]], batch: uuid.UUID,
                            operator: str | None, *, key: SessionKey | None = None,
                            fallback: CompletionFallback | None = None) -> None:
        """Queue a claimed batch on the session of the event actually taken, never an earlier peek."""
        from .manager import _completion_origin

        origin = _completion_origin(rows[0], self._agent.agent_address, batch)
        if key is None:
            if origin["sender"] is None and origin["channel"] == "telegram" and not origin["group"]:
                origin["sender"] = origin["chat"]
            if origin["sender"] is None and not origin["group"] and origin["channel"] != "web" \
                    and origin["channel_id"] and origin["chat"]:
                key = SessionKey(SessionKind.DM, origin["channel_id"], origin["chat"])
            else:
                key = self._collapse(session_routing.session_key_for(origin, client_id=None, operator_id=operator))
            from ..managers_api import DEFAULT_MANAGER_ID

            if self._agent.agent_id != DEFAULT_MANAGER_ID and not origin["group"]:
                key = session_routing.MAIN_KEY
        key = self._collapse(key)
        session = (self.session(key, self._completion_scopes.get(key.text))
                   if self._fronts() or session_routing.always_routed(key) else self._agent._sessions[MAIN_SESSION])
        if fallback is not None:
            logger.info("%s: completion batch %s goes to main: %s", self._agent._log, batch, fallback.value)
        item = _Completion(envelope, rows, batch, note=ARCHIVED_ORIGIN_NOTE if fallback is not None else None)
        self._completion_ids.add(envelope.message_id)
        self._enqueue(session, item)
        if lanes_settings.enabled():
            from ...db.manager_events import QUEUE_SECONDS

            remaining = (min(row["created_at"] for row in rows) - datetime.now(timezone.utc)).total_seconds()
            remaining += QUEUE_SECONDS
            if remaining <= 0:
                self._expire_completion(session, item)
            else:
                item.deadline = asyncio.get_running_loop().call_later(remaining, self._expire_completion, session, item)
                self._deadlines.add(item.deadline)

    def _expire_completion(self, session: ManagerSession, item: _Completion) -> None:
        # No await between check and transition: either this callback or the worker owns the batch.
        if item.state is not CompletionState.QUEUED:
            return
        item.state = CompletionState.EXPIRED
        self._cancel_deadline(item)
        self._queues[session.key].remove(item)
        task = asyncio.create_task(self._finish_expired(session, item), name="manager-completion-deadline")
        self._expiring.add(task)
        task.add_done_callback(self._expiring.discard)

    def _cancel_deadline(self, item: _Completion) -> None:
        if item.deadline is not None:
            item.deadline.cancel()
            self._deadlines.discard(item.deadline)
            item.deadline = None

    async def _finish_expired(self, session: ManagerSession, item: _Completion) -> None:
        self._agent._current.set(session)
        try:
            await self._agent._fall_back_completion(item.batch, "queue_deadline", {})
        except Exception:
            logger.exception("could not expire completion batch %s; restart will recover it", item.batch)
            return
        if self._agent._running and self._agent._bus is not None:
            await self._agent._bus.settle_handled(item.envelope)
            self._completion_ids.discard(item.envelope.message_id)

    def holds_completion(self, envelope: MessageEnvelope) -> bool:
        """A claimed wake-up is settled by its session worker when its turn ends."""
        return envelope.message_id in self._completion_ids

    async def _operator_id(self, channel_id: str | None) -> str | None:
        """The bot's identity, cached for ``OPERATOR_ID_SECONDS``. None means successfully read and unconfigured;
        a failed refresh retains a known identity, or pauses routing when none is known."""
        from ..operator_identity import operator_sender_id

        if not channel_id:
            return None
        cached = self._operator_ids.get(channel_id)
        now = time.monotonic()
        if cached is not None and now - cached[0] < OPERATOR_ID_SECONDS:
            return cached[1]
        try:
            value = await operator_sender_id(channel_id)
        except Exception:
            logger.warning("%s: cannot read the operator id of %s", self._agent._log, channel_id, exc_info=True)
            if cached is not None and cached[1] is not None and not session_routing.scoped(self._agent.agent_id):
                return cached[1]
            raise IdentityUnavailable(channel_id) from None
        self._operator_ids[channel_id] = (now, value)
        return value

    # --- The workers ---

    async def _archived_while_queued(self, item: MessageEnvelope | _Completion) -> bool:
        """Whether an item queued for an operator session was overtaken by its archiving, and so was dealt with here:
        a user message gets the archived reply, a completion goes to main with the archived-origin note. The
        registry row is read again for every item; a completion whose read keeps failing is left to its own
        bounded path (``operator_completion``), which never routes to main either."""
        from .manager import _completion_origin, _message_origin

        agent = self._agent
        try:
            if isinstance(item, _Completion):
                origin = _completion_origin(item.rows[0], agent.agent_address, item.batch)
                row = await self._operator_row(origin, attempts=REGISTRY_READ_ATTEMPTS)
            else:
                row = await self._operator_row(_message_origin(item))
        except OperatorRegistryUnavailable:
            return False
        if row is None or row["state"] != "archived":
            return False
        if isinstance(item, _Completion):
            item.note = ARCHIVED_ORIGIN_NOTE
            return await self._redispatch(item)
        await agent._send_reply(item, OPERATOR_ARCHIVED_REPLY, error="session_archived")
        await self._settle_envelopes((item,))
        self._principals.pop(item.message_id, None)
        return True

    async def _work(self, session: ManagerSession) -> None:
        agent = self._agent
        agent._current.set(session)  # this task's turn code reads and writes this session
        queue = self._queues[session.key]
        try:
            while agent._running:
                if queue.empty() and not self._fronts():
                    break  # switched off: nothing left to keep in order here
                item = await queue.get()
                if session.retired is not None:
                    await self._end_retired(session, first=item)
                    break
                if isinstance(item, _Completion) and item.state is not CompletionState.QUEUED:
                    continue
                if session.route.kind is SessionKind.OPERATOR and await self._archived_while_queued(item):
                    continue  # archived after it was queued: no process starts for it
                # The registry read above awaits: the deadline may have expired the batch meanwhile. Check again,
                # with no await between this check and the transition (see _expire_completion).
                if isinstance(item, _Completion) and item.state is not CompletionState.QUEUED:
                    continue
                if isinstance(item, _Completion):
                    item.state = CompletionState.STARTED
                    self._cancel_deadline(item)
                envelope = item.envelope if isinstance(item, _Completion) else item
                if not isinstance(item, _Completion) and envelope.message_type is MessageType.USER_MESSAGE \
                        and session_routing.scoped(agent.agent_id):
                    self._resolving.add(session.key)
                    episode = None
                    try:
                        from .. import completion_events

                        episode = self._scope_attempt(envelope)
                        retried = False
                        while True:
                            try:
                                key = await self._user_key(envelope)
                                if session.retired is not None:
                                    break
                                target = self.session(key, self._scope(envelope))
                                if retried and episode is not None:
                                    self._observe_recovered(episode)
                                break
                            except (ScopeUnavailable, ScopeInvariantViolation) as exc:
                                if isinstance(exc, ScopeInvariantViolation):
                                    await self._observe_invariant(envelope, exc, default="resolve")
                                target = await self._scope_error(envelope, exc)
                                break
                            except IdentityUnavailable:
                                if session.retired is not None:
                                    break
                                retried = True
                                if episode is not None:
                                    await self._observe_retry(envelope, episode)
                                await asyncio.sleep(completion_events.RETRY_SECONDS)
                    finally:
                        self._finish_scope_attempt(episode)
                        self._resolving.discard(session.key)
                    if session.retired is not None:
                        await self._end_retired(session, first=item)
                        break
                    if target is not session:
                        if isinstance(target, ManagerSession):
                            self._enqueue(target, envelope)
                        elif target is RouteOutcome.ANSWERED:
                            await self._settle_envelopes((envelope,))
                        if session.retired is not None and self.idle(session):
                            await self._end_retired(session)
                            break
                        continue
                self._handling[session.key] = envelope
                absorbed: list[MessageEnvelope] = []
                handled_envelope = envelope
                try:
                    if not isinstance(item, _Completion) and envelope.message_type is MessageType.USER_MESSAGE:
                        collected = await self._collect_coalesced(session, envelope)
                        if collected is None:
                            self._handling.pop(session.key, None)
                            if session.retired is not None:
                                await self._end_retired(session, first=item)
                            break
                        absorbed = collected
                        if absorbed:
                            handled_envelope = _merge_coalesced_envelopes([envelope, *absorbed])
                            agent._bind_coalesced(envelope, absorbed)
                    if isinstance(item, _Completion):
                        await agent._tell_completion(item.rows, item.batch, **({"note": item.note} if item.note else {}))
                    else:
                        await agent._handle(handled_envelope)
                except Exception:
                    logger.exception("error handling message %s in session %s", envelope.message_id, session.key)
                finally:
                    if absorbed:
                        agent._unbind_coalesced(envelope.message_id, settle_tokens=True)
                    self._handling.pop(session.key, None)
                    session.last_activity = agent._clock()
                    if isinstance(item, _Completion) or envelope.message_type is MessageType.USER_MESSAGE:
                        session.turn_ended_at = session.last_activity
                if not agent._running:
                    break  # left unsettled: a restart replays it
                if isinstance(item, _Completion) or not self.holds_completion(envelope):
                    await self._settle_envelopes((envelope, *absorbed))
                    self._completion_ids.discard(envelope.message_id)
                self._principals.pop(envelope.message_id, None)
                for absorbed_env in absorbed:
                    self._principals.pop(absorbed_env.message_id, None)
                await self._turn_ended(session)
                if session.retired is not None and self.idle(session):
                    await self._end_retired(session)
                    break
        except asyncio.CancelledError:
            raise
        finally:
            current = asyncio.current_task()
            if self._workers.get(session.key) is current:
                del self._workers[session.key]
            if (
                agent._running
                and session.retired is None
                and not queue.empty()
                and session.key not in self._workers
                and (current is None or not current.cancelling())
            ):
                self._workers[session.key] = asyncio.create_task(
                    self._work(session), name=f"manager-session:{session.key}"
                )
            elif session.key != MAIN_SESSION and not self._fronts():
                await self._stop_idle(session)

    async def _collect_coalesced(
        self, session: ManagerSession, first: MessageEnvelope
    ) -> list[MessageEnvelope] | None:
        """Wait briefly for rapid follow-up plain user messages from the same origin in this session.

        Returns the absorbed follow-up envelopes (possibly empty), or ``None`` if the session retired
        or the Manager stopped during the wait (in which case any absorbed items are restored to the
        queue on retirement so nothing is dropped).
        """
        if not chat_settings.inbound_coalesce_enabled() or not _is_coalesceable(first):
            return []
        origin_key = _coalesce_origin_key(first)
        if origin_key is None:
            return []

        agent = self._agent
        queue = self._queues[session.key]
        first_token = agent._turns.find(first.message_id) or agent._register_turn(first)
        if first_token.cancel.requested:
            return []
        if session.retired is not None or not agent._running:
            return None

        stop_wake = asyncio.Event()
        tokens = [first_token]
        unregisters: list[Callable[[], None]] = [first_token.cancel.on_request(stop_wake.set)]
        absorbed_entries: list[tuple[int, MessageEnvelope]] = []

        window_s = chat_settings.inbound_coalesce_window_ms() / 1000.0
        loop = asyncio.get_running_loop()
        started = loop.time()
        max_deadline = started + MAX_COALESCE_WINDOW_MULTIPLIER * window_s
        next_deadline = min(started + window_s, max_deadline)

        try:
            while 1 + len(absorbed_entries) < MAX_COALESCE_MESSAGES:
                if not agent._running or session.retired is not None or stop_wake.is_set():
                    break
                nxt = queue.peek_nowait()
                if nxt is not None:
                    nxt_existing = agent._turns.find(nxt.message_id) if isinstance(nxt, MessageEnvelope) else None
                    if (
                        isinstance(nxt, MessageEnvelope)
                        and _is_coalesceable(nxt)
                        and _coalesce_origin_key(nxt) == origin_key
                        and (nxt_existing is None or not nxt_existing.cancel.requested)
                    ):
                        entry = queue.pop_nowait_entry()
                        assert entry is not None and isinstance(entry[1], MessageEnvelope)
                        absorbed_env = entry[1]
                        absorbed_entries.append((entry[0], absorbed_env))
                        tok = nxt_existing or agent._register_turn(absorbed_env)
                        tokens.append(tok)
                        unregisters.append(tok.cancel.on_request(stop_wake.set))
                        agent._bind_coalesced(first, [env for _, env in absorbed_entries])
                        if tok.cancel.requested or stop_wake.is_set():
                            break
                        if 1 + len(absorbed_entries) >= MAX_COALESCE_MESSAGES:
                            break
                        next_deadline = min(loop.time() + window_s, max_deadline)
                        continue
                    # Non-matching or pre-stopped item: leave it at the front of the queue in FIFO order
                    # and flush immediately.
                    break
                remaining = min(next_deadline, max_deadline) - loop.time()
                if remaining <= 0:
                    break
                queue.ready.clear()
                if not queue.empty() or stop_wake.is_set() or session.retired is not None or not agent._running:
                    continue
                ready_task = asyncio.create_task(queue.ready.wait())
                stop_task = asyncio.create_task(stop_wake.wait())
                try:
                    done, pending = await asyncio.wait(
                        {ready_task, stop_task},
                        timeout=remaining,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    for waiter in (ready_task, stop_task):
                        if not waiter.done():
                            waiter.cancel()
                    await asyncio.gather(ready_task, stop_task, return_exceptions=True)
                if not done:
                    break
        except BaseException:
            if absorbed_entries:
                agent._unbind_coalesced(first.message_id)
            raise
        finally:
            for unregister in unregisters:
                unregister()

        if session.retired is not None:
            if absorbed_entries:
                agent._unbind_coalesced(first.message_id)
                for entry in reversed(absorbed_entries):
                    queue.put_front_entry(entry)
            return None
        if not agent._running:
            if absorbed_entries:
                agent._unbind_coalesced(first.message_id)
            return None
        if stop_wake.is_set():
            via = next((tok.stop.via for tok in tokens if tok.stop is not None), "chat")
            for tok in tokens:
                tok.request_stop(via)
        return [env for _, env in absorbed_entries]

    def queued(self, session: ManagerSession) -> bool:
        """A queued command or message must run before later input can merge."""
        queue = self._queues.get(session.key)
        return queue is not None and not queue.empty()

    def queued_count(self, session: ManagerSession, lane: Lane | None = None) -> int:
        """How many messages wait in ``session``'s queue. The one a worker has already taken is not in it."""
        queue = self._queues.get(session.key)
        return 0 if queue is None else (queue.qsize() if lane is None else queue.qsize(lane))

    def holds(self, session: ManagerSession) -> bool:
        """Whether ``session``'s worker has a message: queued, or being handled."""
        queue = self._queues.get(session.key)
        return bool(queue is not None and not queue.empty()) or session.key in self._handling

    def handling(self) -> list[MessageEnvelope]:
        """The messages the workers are handling now."""
        return list(self._handling.values())

    def pending(self) -> bool:
        """Whether any worker has a message."""
        return any(self.holds(session) for session in self._agent._sessions.values())

    def _idle_unlocked(self, session: ManagerSession) -> bool:
        """Whether ``session`` runs nothing and holds nothing, excluding ``lifecycle_gate``."""
        return not (session.key in self._reservations or session.key in self._resolving or session.key in self._ending or self.holds(session)
                    or session.turn_lock.locked() or session.running_token is not None)

    def idle(self, session: ManagerSession) -> bool:
        """Whether ``session`` runs nothing and holds nothing: its process may be stopped."""
        return self._idle_unlocked(session) and not session.lifecycle_gate.locked()

    async def stop(self) -> None:
        """Cancel every worker; what one was handling stays unsettled (a restart replays it)."""
        for handle in self._deadlines:
            handle.cancel()
        self._deadlines.clear()
        workers = [*self._workers.values(), *self._expiring]
        await cancel_tasks(workers)
        self._workers.clear()
        self._expiring.clear()
        self._reservations.clear()
        self._completion_ids.clear()

    # --- Resident processes ---

    def wait_seconds(self, session: ManagerSession, envelope: MessageEnvelope | None) -> float:
        """How long ``admit`` waits for a free resident slot for ``session`` / ``envelope``."""
        return TASK_RESIDENT_WAIT_SECONDS if _is_task_background_wake(session, envelope) else RESIDENT_WAIT_SECONDS

    async def admit(self, session: ManagerSession, envelope: MessageEnvelope | None) -> None:
        """Before ``session`` starts its process: make room under the cap, or wait for it (module docstring)."""
        agent = self._agent
        if not self._fronts() and not session_routing.always_routed(session.route):
            return
        if session_routing.scoped(agent.agent_id):
            await self._admit_scoped(session, envelope)
            return
        told = False
        is_task_wake = _is_task_background_wake(session, envelope)
        wait_budget = self.wait_seconds(session, envelope)
        deadline = time.monotonic() + wait_budget
        async with self._resident:
            while True:
                others = [s for s in agent._sessions.values() if s is not session
                          and (s.claude.started or s.key in self._reservations)]
                side_count = pool.side_run_count(self)
                if len(others) + side_count < session_routing.max_resident():
                    self._reservations.add(session.key)
                    return
                idle = sorted((s for s in others if s.key != MAIN_SESSION and self.idle(s)),
                              key=lambda s: s.last_activity)
                stopped = None
                for victim in idle:  # the least recently active first; one whose runtime keeps its process is skipped
                    if await self._stop_idle(victim, notify=False):
                        stopped = victim
                        break
                if stopped is not None:
                    logger.info("%s: stopped the idle session %s for %s", agent._log, stopped.key, session.key)
                    continue
                if session.key == MAIN_SESSION or (not any(s.key != MAIN_SESSION for s in others) and side_count == 0):
                    self._reservations.add(session.key)
                    return  # main never waits; nor does a session when only main holds a process
                if not told:
                    told = True
                    if envelope is not None:
                        await agent._send_status(envelope, WAITING_STATUS, phase=True)
                    if is_task_wake:
                        logger.info(
                            "%s: task wake %s waiting for a free resident slot (budget=%.0fs)",
                            agent._log,
                            session.key,
                            wait_budget,
                        )
                await self._wait_for_room(self._resident, deadline, wait_budget=wait_budget)

    async def _wait_for_room(
        self, condition: asyncio.Condition, deadline: float, *, wait_budget: float | None = None,
    ) -> None:
        """Wait for a turn to end or a process to stop, until ``deadline``; then the start is refused as busy, never
        waited on for ever and never made over the cap."""
        remaining = deadline - time.monotonic()
        try:
            if remaining <= 0:
                raise TimeoutError
            async with asyncio.timeout(remaining):
                await condition.wait()
        except TimeoutError:
            from .manager import TurnFailed

            budget = RESIDENT_WAIT_SECONDS if wait_budget is None else wait_budget
            logger.warning("%s: no resident slot became free within %.0f s", self._agent._log, budget)
            raise TurnFailed(BUSY_REPLY, "resident_busy") from None

    async def _admit_scoped(self, session: ManagerSession, envelope: MessageEnvelope | None) -> None:
        waiting_since = None
        is_task_wake = _is_task_background_wake(session, envelope)
        wait_budget = self.wait_seconds(session, envelope)
        deadline = time.monotonic() + wait_budget
        async with pool.condition:
            while True:
                if pool.count(exclude=session) < session_routing.max_resident_total():
                    break
                victims = sorted(((router, s) for router in pool.routers for s in router._agent._sessions.values()
                                  if s is not session and s.key != MAIN_SESSION and s.claude.started
                                  and s.retired is None and router.idle(s)), key=lambda item: item[1].last_activity)
                # A victim is idle, so its lifecycle gate is free; the pool never awaits another session's turn lock.
                for router, victim in victims:
                    if await router._stop_idle(victim, notify=False):
                        logger.info("%s: stopped the idle session %s for %s", router._agent._log,
                                    victim.key, self._agent.agent_id)
                        break
                else:
                    if session.key == MAIN_SESSION:
                        break
                    if waiting_since is None:
                        waiting_since = time.monotonic()
                        if envelope is not None:
                            await self._agent._send_status(envelope, WAITING_STATUS, phase=True)
                        if is_task_wake:
                            logger.info(
                                "%s: task wake %s waiting for a free resident slot (budget=%.0fs)",
                                self._agent._log,
                                session.key,
                                wait_budget,
                            )
                    await self._wait_for_room(pool.condition, deadline, wait_budget=wait_budget)
            self._reservations.add(session.key)
            if waiting_since is not None:
                pool.waits.append((self._agent.agent_id, time.monotonic() - waiting_since))

    async def release(self, session: ManagerSession) -> None:
        """A start succeeded, failed or was cancelled: release its reservation and wake waiting starts."""
        async with self._resident:
            self._reservations.discard(session.key)
            self._resident.notify_all()
        await pool.changed()

    async def _turn_ended(self, session: ManagerSession) -> None:
        """A message of ``session`` was handled: over the cap (a cap of 1), its own process stops; waiting starts
        are woken."""
        started = [s for s in self._agent._sessions.values() if s.claude.started]
        over_cap = (pool.count(exclude=session) >= session_routing.max_resident_total()
                    if session_routing.scoped(self._agent.agent_id)
                    else len(started) + pool.side_run_count(self) > session_routing.max_resident())
        if session.key != MAIN_SESSION and session.claude.started \
                and over_cap and self.idle(session):
            await self._stop_idle(session, notify=False)
        await self.changed()

    async def changed(self) -> None:
        """A turn ended or a process stopped: a start waiting for room looks again."""
        async with self._resident:
            self._resident.notify_all()
        await pool.changed()

    async def _stop_idle(self, session: ManagerSession, *, notify: bool = True) -> bool:
        """Stop ``session``'s process if it is idle and its runtime agrees (``try_stop_if_idle``): its session id
        stays saved. Whether it stopped."""
        if not session.claude.started or not self.idle(session):
            return False
        close = getattr(session.claude, "try_stop_if_idle", None)
        if close is None:
            return False
        async with session.lifecycle_gate:
            if not session.claude.started or not self._idle_unlocked(session):
                return False
            try:
                stopped = bool(await close())
                if not stopped and _can_evict_idle_acp(session.claude):
                    await session.claude.stop()
                    stopped = True
            except Exception as exc:
                logger.warning("%s: could not stop the idle session %s (%s)", self._agent._log, session.key,
                               type(exc).__name__)
                return False
        if stopped and notify:
            await self.changed()
        return stopped

    async def reclaim_idle(self, now: float) -> None:
        """Stop expired idle child residents, retaining their saved session ids; retirement owns its tree cleanup.

        Scoped Managers reclaim every non-main idle resident; non-scoped Managers reclaim idle workspace, task,
        and operator child sessions while keeping ``per_chat`` group/DM chats under their existing lifecycle.
        """
        timeout = session_routing.idle_reclaim_seconds()
        if not timeout:
            return
        is_scoped = session_routing.scoped(self._agent.agent_id)
        reclaimable_unscoped = (
            session_routing.SessionKind.WORKSPACE,
            session_routing.SessionKind.TASK,
            session_routing.SessionKind.OPERATOR,
        )
        for session in list(self._agent._sessions.values()):
            if session.key == MAIN_SESSION or session.retired is not None or not session.claude.started:
                continue
            if not is_scoped and session.route.kind not in reclaimable_unscoped:
                continue
            if self.idle(session) and now - session.last_activity >= timeout:
                await self._stop_idle(session)

    async def sweep(self) -> None:
        """Routing off: stop the idle processes of the sessions other than main (the Manager's idle sweep)."""
        if self._fronts():
            return
        for session in list(self._agent._sessions.values()):
            if session.key != MAIN_SESSION:
                await self._stop_idle(session)

    def resident_count(self) -> int:
        return sum(1 for session in self._agent._sessions.values() if session.claude.started)


def _is_task_background_wake(session: ManagerSession, envelope: MessageEnvelope | None) -> bool:
    """Whether ``session`` + ``envelope`` is an automated ``SessionKind.TASK`` wake with no human to retry ``BUSY_REPLY``."""
    if session.route.kind is not SessionKind.TASK:
        return False
    if envelope is None:
        return True
    meta = envelope.metadata if isinstance(envelope.metadata, Mapping) else {}
    return bool(meta.get("live_worker_wake") or meta.get("delegated_handoff") or meta.get("task_id"))


def _can_evict_idle_acp(resident: Any) -> bool:
    """Whether an ACP resident session has no turn or prompt in flight and can be evicted when idle.

    ``AcpResidentSession.try_stop_if_idle`` and ``AcpGrok.try_stop_if_idle`` always return False because
    ACP v1 has no background-work quiescence acknowledgement. Routed Manager sessions on ACP run no
    in-process background subagents, so when both the router and the ACP transport have no active turn or
    in-flight prompt it is safe to stop the process and let the next turn resume via ``session/load``.
    """
    from ..runtimes.acp_resident import AcpResidentSession, FallbackAcpResidentSession
    from ..runtimes.grok_acp import AcpGrok

    if isinstance(resident, FallbackAcpResidentSession):
        if resident._fallback_active or resident._done is not None:
            return False
        resident = resident._acp
    if isinstance(resident, AcpResidentSession):
        return (
            resident.started
            and resident._done is None
            and not resident._readying
            and resident._prompt_id is None
            and not resident._prompt_ids
            and not resident._pending
            and resident._interrupting is None
            and not resident._write_lock.locked()
        )
    if isinstance(resident, AcpGrok):
        return (
            resident.started
            and not resident._fallback
            and resident._done is None
            and not resident._readying
            and resident._prompt_id is None
            and not resident._pending
            and resident._interrupting is None
            and resident._writing is None
        )
    return False


def _is_coalesceable(envelope: MessageEnvelope) -> bool:
    """Whether ``envelope`` may join a rapid-message coalescing batch.

    Excludes slash commands, structured gate/intent replies, ``delivery="steer"`` and ``quote_ref`` messages
    so commands and structured reply routing are never swallowed into plain text.
    """
    from .manager import is_new_session_command, is_stop_command, parse_profile_command

    if envelope.message_type is not MessageType.USER_MESSAGE:
        return False
    if envelope.payload.get("delivery") == "steer":
        return False
    if envelope.payload.get("quote_ref") is not None:
        return False
    if gate_routing.references(envelope) is not None:
        return False
    text = envelope.payload.get("text", "")
    if isinstance(text, str) and (
        is_stop_command(text)
        or chat_commands.is_status(text)
        or is_new_session_command(text)
        or chat_commands.is_help(text)
        or parse_profile_command(text) is not None
        or gate_commands.is_command(text)
        or attention.is_command(text)
        or gate_routing.parse_short_id(text) is not None
        or intent_routing.is_reply(text)
    ):
        return False
    return True


def _coalesce_origin_key(envelope: MessageEnvelope) -> tuple[Any, ...] | None:
    """Strict per-origin key for coalescing: same channel, channel_id, chat, sender, client_id and sender kind.

    Returns ``None`` when the origin lacks the identity needed to guarantee two messages came from the same sender
    (for example, a missing chat id, or a non-web message without a sender id).
    """
    from .manager import _message_client, _message_origin, _sender_kind

    origin = _message_origin(envelope)
    client_id, _ = _message_client(envelope)
    channel = origin["channel"]
    channel_id = origin["channel_id"]
    chat = origin["chat"]
    sender = origin["sender"]
    if not channel or not chat:
        return None
    if channel != "web" and not sender:
        return None
    return (channel, channel_id, chat, sender, client_id, _sender_kind(envelope))


def _merge_coalesced_envelopes(batch: Sequence[MessageEnvelope]) -> MessageEnvelope:
    """Combine a batch of rapid same-origin user messages into one primary envelope without mutating originals."""
    primary = batch[0]
    if len(batch) == 1:
        return primary
    payload = dict(primary.payload)
    texts = [text for env in batch if isinstance(text := env.payload.get("text"), str) and text]
    payload["text"] = "\n\n".join(texts)

    attachments: list[Any] = []
    has_attachments = False
    for env in batch:
        raw = env.payload.get("attachments")
        if isinstance(raw, list):
            has_attachments = True
            attachments.extend(raw)
    if has_attachments:
        payload["attachments"] = attachments

    has_quotes_list = any(isinstance(env.payload.get("quotes"), list) for env in batch)
    single_quotes = [env.payload["quote"] for env in batch if env.payload.get("quote") is not None]
    if has_quotes_list:
        merged_quotes: list[Any] = []
        for env in batch:
            raw_quotes = env.payload.get("quotes")
            if isinstance(raw_quotes, list):
                merged_quotes.extend(raw_quotes)
            raw_quote = env.payload.get("quote")
            if raw_quote is not None:
                merged_quotes.append(raw_quote)
        payload["quotes"] = merged_quotes
    elif len(single_quotes) > 1:
        payload["quotes"] = single_quotes
        payload["quote"] = single_quotes[0]
    elif len(single_quotes) == 1:
        payload["quote"] = single_quotes[0]

    return replace(primary, payload=payload)
