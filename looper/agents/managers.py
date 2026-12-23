"""The Managers that run: the default one and every enabled scenario Manager (scenario Managers RFC §3, §4 D2, D6,
§6). A ``ManagerFleet`` builds a ``ManagerAgent`` and its ``ManagerOps`` (with a token and a binding file of their
own) for each, registers them with the supervisor, and starts, stops or refreshes one when the API changed its
definition. A change that cannot be applied is retried until it is in force.
"""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import logging
import os
import time
from collections.abc import Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from ..db import managers as db_managers
from . import admission, card_actions, chat_settings, completion_events, intent_cards, ledger_cards
from .channels.chat_routing import boundary_log
from .channels.lark_quote import ReadQuote
from .bus import MessageBus
from .drain import DrainState
from .managers_api import DEFAULT_MANAGER_ID, MAX_ENABLED_MANAGERS, ManagerDefinition
from .message import MANAGER_ADDRESS, MessageEnvelope, MessageType, manager_address
from .ops.service import ManagerOps, Platform, scope_for
from .supervisor import RECANCEL_SEC, AgentSupervisor, cancel_tasks
from .tiers.manager import (
    STOP_DONE_REPLY, STOP_IDLE_REPLY, STOP_UNCONFIRMED_REPLY, STOP_UNSUPPORTED_REPLY, TURNED_OFF_REPLY,
    DeferredStopMark, ManagerAgent, ManagerConfig, ReplyOutcome, StopResult, confirm_stop_marks,
    default_definition, defer_stop_marks, reply_envelope, stopped_reply,
)
from .tiers.turn_token import TurnToken
from .tiers.manager_session import MAIN_SESSION

logger = logging.getLogger(__name__)

# A failed apply is retried after these many seconds, then every RETRY_LATER_SECONDS.
RETRY_DELAYS = (2, 5, 15, 30, 60)
RETRY_LATER_SECONDS = 60
IDLE_SWEEP_SECONDS = 5


class _DeletionBusy(Exception):
    pass


_TASK_REPORTS = (MessageType.GOAL_STATUS, MessageType.TASK_ACCEPTED, MessageType.WORK_RESULT)


@dataclass
class SyncState:
    error: str
    attempt: int


@dataclass
class ChatStopSummary:
    state: Literal["enabled", "disabled"] = "enabled"
    stopping: int = 0
    already_stopping: int = 0
    unsupported: int = 0
    unconfirmed: int = 0
    failures: list[str] = field(default_factory=list)  # owning Manager ids; details stay in the log
    matched: int = 0  # includes tokens that settled after the snapshot
    managers: int = 0


def chat_stop_reply(summary: ChatStopSummary) -> str:
    """Code-owned acknowledgement, also usable when the routed Manager does not run."""
    if summary.state == "disabled":
        return chat_settings.STOP_DISABLED_REPLY
    stopped = summary.stopping + summary.already_stopping
    if summary.failures:
        return "未能完整停止当前聊天的回复，部分回复可能仍会继续，请重试。"
    if summary.unconfirmed:
        return STOP_UNCONFIRMED_REPLY
    if summary.unsupported:
        if stopped:
            return "已请求停止可中断的回复；部分运行时不能中断，相关回复会照常完成。"
        return STOP_UNSUPPORTED_REPLY
    if stopped > 1:
        if summary.managers > 1:
            return f"已请求停止当前聊天的 {stopped} 条回复。"
        return f"已停止当前回复，另取消了 {stopped - 1} 条排队的消息。"
    return STOP_DONE_REPLY if stopped else STOP_IDLE_REPLY


class ManagerFleet:
    def __init__(self, *, platform: Platform, supervisor: AgentSupervisor, runtime_root: Path, url: str,
                 config: ManagerConfig, broadcaster: Any | None, clock: Callable[[], float] = time.monotonic,
                 drain: DrainState | None = None, tools_ready: asyncio.Event | None = None,
                 read_quote: ReadQuote | None = None) -> None:
        self._drain = drain
        self._tools_ready = tools_ready
        self._read_quote = read_quote
        if drain is not None:
            drain.add_source(self.drain_waiting)
        self._platform = platform
        self._supervisor = supervisor
        self._runtime_root = runtime_root
        self._url = url
        self._config = config
        self._broadcaster = broadcaster
        self._agents: dict[str, ManagerAgent] = {}
        self._ops: dict[str, ManagerOps] = {}
        self._retiring: set[str] = set()
        self._sync: dict[str, SyncState] = {}
        self._retries: dict[str, asyncio.Task[None]] = {}
        self._turned_off_tasks: set[asyncio.Task[Any]] = set()
        self._lock = asyncio.Lock()
        self._delete_lock = asyncio.Lock()  # Serialize deletes without holding the lock a turn may need.
        self._deleting: str | None = None
        self._clock = clock
        self._idle_task: asyncio.Task[None] | None = None

    @property
    def _bus(self) -> MessageBus:
        return self._supervisor.bus

    # --- Building ---

    def _build(self, definition: ManagerDefinition, template_keys: Sequence[str] = ()) -> ManagerAgent:
        agent = ManagerAgent(config=self._config, runtime_root=self._runtime_root, broadcaster=self._broadcaster,
                             definition=definition, clock=self._clock, drain=self._drain, tools_ready=self._tools_ready)
        ops = ManagerOps(dataclasses.replace(self._platform, manager=agent, managers=self), url=self._url,
                         scope=scope_for(definition, template_keys),
                         turn_file=self._runtime_root / ".local" / f"{definition.id}-turn.json")
        agent.ops = ops
        agent.on_turned_off = self._turned_off
        agent.stop_chat = self.stop_chat
        agent.read_quote = self._read_quote
        self._agents[definition.id] = agent
        self._ops[definition.id] = ops
        return agent

    async def _restore(self, manager_id: str) -> None:
        """The Manager's confirmations a restart dropped, back from their cards (``ManagerOps.restore_confirmations``)."""
        try:
            restored = await self._ops[manager_id].restore_confirmations()
        except Exception:
            logger.warning("could not restore the confirmations of Manager %s", manager_id, exc_info=True)
            return
        if restored:
            logger.info("Manager %s: %d confirmation(s) restored from their cards", manager_id, restored)

    async def _press_confirmation(self, row: dict[str, Any], event: card_actions.Press,
                                  choice: str) -> card_actions.Answer:
        ops = self._ops.get(row.get("manager_id") or DEFAULT_MANAGER_ID)
        if ops is None:
            return card_actions.Answer("这个管家没有在运行", "warning")
        return await ops.press(row, event, choice)

    async def _press_gate(self, row: dict[str, Any], event: card_actions.Press, choice: str) -> card_actions.Answer:
        return await card_actions.press_gate(row, event, choice, bus=self._bus,
                                             has_planner=self._platform.task_router.has_planner)

    def _turned_off(self, manager_id: str) -> None:
        task = asyncio.create_task(self.apply(manager_id))
        self._turned_off_tasks.add(task)
        task.add_done_callback(self._turned_off_tasks.discard)

    def _drop(self, manager_id: str) -> None:
        self._agents.pop(manager_id, None)
        self._ops.pop(manager_id, None)

    async def load(self) -> None:
        """Build the default Manager and every enabled scenario Manager (at most MAX_ENABLED_MANAGERS) and register
        them; the default one is built even when the definitions cannot be read."""
        try:
            rows = await db_managers.list_managers()
        except Exception:
            logger.exception("could not read the Manager definitions; only the default Manager runs")
            rows = []
        default_row = next((row for row in rows if row["id"] == DEFAULT_MANAGER_ID), None)
        default = ManagerDefinition.from_row(default_row) if default_row else default_definition()
        card_actions.install("confirmation", self._press_confirmation)
        card_actions.install("gate", self._press_gate)
        intent_cards.install(self._platform)
        ledger_cards.install()
        self._supervisor.register(self._build(default))
        await self._restore(default.id)
        for row in rows:
            if row["id"] == DEFAULT_MANAGER_ID or not row.get("enabled"):
                continue
            if len(self._agents) >= MAX_ENABLED_MANAGERS:
                logger.error("Manager %s not started: at most %d Managers run at once", row["id"],
                             MAX_ENABLED_MANAGERS)
                continue
            self._supervisor.register(self._build(ManagerDefinition.from_row(row), await self._template_keys(row["id"])))
            await self._restore(row["id"])
        if self._idle_task is None:
            self._idle_task = asyncio.create_task(self._idle_loop())
        if "PYTEST_CURRENT_TEST" not in os.environ:
            for ops in self._ops.values():
                ops.prewarm_probe()
            default_agent = self._agents.get(DEFAULT_MANAGER_ID)
            if default_agent is not None:
                default_agent.schedule_prime_session()

    async def _idle_loop(self) -> None:
        """One fleet-owned sweep; shutdown joins an idle close already admitted before cancelling the sweep."""
        while True:
            await asyncio.sleep(IDLE_SWEEP_SECONDS)
            for agent in self.agents():
                check = asyncio.create_task(agent.try_suspend_idle(self._clock()))
                try:
                    await asyncio.shield(check)
                except asyncio.CancelledError:
                    await check
                    raise
                except Exception:
                    logger.warning("Manager %s idle check failed", agent.agent_id)

    @staticmethod
    async def _template_keys(manager_id: str) -> list[str]:
        try:
            return await ManagerFleet._read_template_keys(manager_id)
        except Exception:
            logger.exception("could not read the task templates of Manager %s", manager_id)
            return []

    async def stop(self) -> None:
        """The service shuts down: no retry goes on."""
        idle, self._idle_task = self._idle_task, None
        retries = list(self._retries.values())
        # The idle close can take longer than a second and may be reaping a session, so it uses the process-class
        # interval. Retries are ordinary service tasks. They run at the same time, so the two waits overlap.
        close_probes = [
            close()
            for ops in getattr(self, "_ops", {}).values()
            if inspect.iscoroutinefunction(close := getattr(ops, "close_probe", None))
        ]
        await asyncio.gather(
            cancel_tasks([idle], again_after=RECANCEL_SEC),
            cancel_tasks(retries),
            *close_probes,
        )
        self._retries.clear()

    # --- Lookup ---

    def get(self, manager_id: str) -> ManagerAgent | None:
        return self._agents.get(manager_id)

    @property
    def default(self) -> ManagerAgent:
        return self._agents[DEFAULT_MANAGER_ID]

    def ops(self, manager_id: str) -> ManagerOps | None:
        return self._ops.get(manager_id)

    def ops_for(self, authorization: str | None) -> ManagerOps | None:
        return next((ops for ops in list(self._ops.values()) if ops.authorized(authorization)), None)

    async def rotate_session_account(self, session_key: str) -> list[dict[str, Any]]:
        """Trigger zero-kill targeted account rotation only on the Manager(s) owning ``session_key``."""
        key = (session_key or "").strip()
        if not key:
            return []
        prefix, sep, _ = key.partition(":")
        if sep and prefix in self._agents:
            targets = [self._agents[prefix]]
        else:
            targets = list(self._agents.values())
        outcomes: list[dict[str, Any]] = []
        for agent in targets:
            outcomes.append(await agent.rotate_session_account(key))
        return outcomes

    async def rotate_provider_accounts(self, provider_id: str) -> list[dict[str, Any]]:
        """Trigger zero-kill rotation across all Managers after a provider's OAuth auth mode changes."""
        outcomes: list[dict[str, Any]] = []
        for agent in list(self._agents.values()):
            if hasattr(agent, "rotate_provider_accounts"):
                outcomes.append(await agent.rotate_provider_accounts(provider_id))
        return outcomes

    def drain_waiting(self) -> dict[str, Any]:
        if admission.enabled():
            def busy(agent: ManagerAgent) -> bool:
                waiting = {session.key: session.lock_owner.message_id
                           for session in agent._sessions.values()
                           if session.lock_owner is not None and session.lock_owner.admission_waiting}
                # These messages have no run yet and remain in the journal for restart.
                return bool(agent._stop_tasks
                    or (agent._handling is not None and agent._handling.message_id not in waiting.values())
                    or any((session.turn_lock.locked() or agent._router.holds(session))
                           and session.key not in waiting for session in agent._sessions.values()))

            return {"manager_turns": [agent.agent_id for agent in self.agents() if busy(agent)]}
        return {"manager_turns": [agent.agent_id for agent in self.agents()
                                  if agent.busy or agent._handling is not None or agent._stop_tasks
                                  or agent._router.pending()]}

    async def require_tool_hooks(self) -> None:
        """The outbound review was turned on: every Manager's process started without its hook stops."""
        failures: list[Exception] = []
        for agent in self.agents():
            try:
                await agent.require_tool_hook()
            except Exception as exc:
                logger.warning("cannot stop %s's process without the outbound review hook", agent.agent_id,
                               exc_info=True)
                failures.append(exc)
        if failures:
            raise ExceptionGroup("Manager process cleanup failed while enabling outbound review", failures)

    def agents(self) -> list[ManagerAgent]:
        return [self._agents[i] for i in sorted(self._agents, key=lambda i: (i != DEFAULT_MANAGER_ID, i))]

    def turn_for(self, message_id: str) -> tuple[ManagerAgent, TurnToken] | None:
        for agent in self.agents():
            token = agent.turn_for(message_id)
            if token is not None:
                return agent, token
        return None

    async def stop_coordinator_session(self, manager_id: str, session_key: str, *, via: str = "task_stop") -> bool:
        """Stop an employee coordinator's in-flight turn and resident process for ``session_key``."""
        agent = self._agents.get(manager_id) or self._agents.get(DEFAULT_MANAGER_ID)
        if agent is None:
            return False
        try:
            return await agent.stop_coordinator_session(session_key, via=via)
        except Exception:
            logger.warning("Manager %s failed to stop coordinator session %s", agent.agent_id, session_key, exc_info=True)
            return False

    async def stop_chat(self, channel_id: str, chat_id: str, *, via: str,
                        sender_id: str | None = None, exclude_operator_sessions: bool = False) -> ChatStopSummary:
        """Stop this bot/chat's live turns, including queued turns, in every owning Manager."""
        if not chat_settings.stop_enabled():
            boundary_log(logger, "chat_stop", channel_id=channel_id, chat_id=chat_id, owners=[],
                         stopped=0, cannot_interrupt=0, failed=0, action="stop", outcome="disabled")
            return ChatStopSummary(state="disabled")
        # Snapshot every owner and its tokens before the first await: a turn may settle or the fleet change.
        snapshot = [(agent, agent.live_for_chat(channel_id, chat_id, sender_id=sender_id,
                     **({"exclude_operator_sessions": True} if exclude_operator_sessions else {})))
                    for agent in self.agents()]
        summary = ChatStopSummary(matched=sum(len(tokens) for _, tokens in snapshot),
                                  managers=sum(bool(tokens) for _, tokens in snapshot))
        entries: list[tuple[StopResult, DeferredStopMark | None]] = []
        with defer_stop_marks() as deferred:
            for agent, tokens in snapshot:
                for token in tokens:
                    before = len(deferred)
                    try:
                        result = await agent.stop_turn(token.message_id, via=via)
                    except Exception:
                        logger.exception("Manager %s could not stop chat turn %s", agent.agent_id, token.message_id)
                        summary.failures.append(agent.agent_id)
                        continue
                    mark = deferred[-1] if len(deferred) > before else None
                    entries.append((result, mark))
        await confirm_stop_marks(deferred)
        for result, mark in entries:
            if result is StopResult.STOPPING:
                if mark is not None and not mark.confirmed:
                    summary.unconfirmed += 1
                else:
                    summary.stopping += 1
            elif result is StopResult.ALREADY_STOPPING:
                if mark is not None and not mark.confirmed:
                    summary.unconfirmed += 1
                else:
                    summary.already_stopping += 1
            elif result is StopResult.UNCONFIRMED:
                summary.unconfirmed += 1
            elif result is StopResult.CANNOT_INTERRUPT:
                summary.unsupported += 1
        boundary_log(logger, "chat_stop", channel_id=channel_id, chat_id=chat_id,
                     owners=[agent.agent_id for agent, tokens in snapshot if tokens],
                     stopped=summary.stopping + summary.already_stopping, cannot_interrupt=summary.unsupported,
                     failed=len(summary.failures), action="stop",
                     outcome="partial" if summary.failures or summary.unsupported or summary.unconfirmed else "completed")
        return summary

    def binding_report(self) -> dict[str, Any]:
        reports = [(agent.agent_id, self._ops[agent.agent_id].binding_report()) for agent in self.agents()
                   if agent.agent_id in self._ops]
        return {"enforced": any(report["enforced"] for _, report in reports),
                "mismatches": sum(report["mismatches"] for _, report in reports),
                "by": [{**item, "manager": manager_id} for manager_id, report in reports for item in report["by"]]}

    def state(self, manager_id: str) -> dict[str, Any]:
        agent = self._agents.get(manager_id)
        state: dict[str, Any] = {
            "running": agent.process_started if agent else False,
            "busy": agent.busy if agent else False,
            "healthy": agent.is_healthy() if agent else False,
        }
        if withheld := getattr(agent, "leads_withheld", 0):  # group replies not sent: they quoted a searched lead
            state["leads_withheld"] = withheld
        sync = self._sync.get(manager_id)
        state["sync"] = "pending" if sync else "ok"
        if sync:
            state["sync_error"] = sync.error
        return state

    def is_running(self, manager_id: str) -> bool:
        return manager_id in self._agents and manager_id not in self._retiring

    def cleanup_blockers(self, manager_id: str) -> list[str]:
        """A suspended process still owns a live agent; history cleanup requires full retirement."""
        blockers = []
        if manager_id in self._agents or manager_id in self._supervisor._agents:
            blockers.append("The Manager still has a live agent or turn.")
        if manager_id in self._retiring:
            blockers.append("The Manager is still retiring.")
        if manager_id in self._sync or manager_id in self._retries:
            blockers.append("The Manager still has pending synchronization or retries.")
        if self._bus.pending_count(manager_id):
            blockers.append("The Manager still has pending messages.")
        # subscribe() settles after channel delivery and history storage, including an in-flight reply.
        if any(envelope.source == manager_address(manager_id) for envelope in self._bus.journal.undelivered()):
            blockers.append("The Manager still has undelivered outbound messages.")
        return blockers

    @asynccontextmanager
    async def cleanup_guard(self, manager_id: str):
        # Same ordering as deletion: fleet lock, then Manager row lock. No apply/retry may launch a writer.
        async with self._lock:
            yield

    # --- Applying a change ---

    async def apply(self, manager_id: str) -> None:
        """Start, stop or refresh one Manager after a change; a failure is retried until it succeeds or a newer
        change supersedes it."""
        pending = self._retries.pop(manager_id, None)
        if pending is not None:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        try:
            async with self._lock:
                await self._apply_once(manager_id)
        except Exception as exc:
            self._failed(manager_id, exc, attempt=1)
        else:
            self._sync.pop(manager_id, None)

    def _failed(self, manager_id: str, exc: BaseException, *, attempt: int) -> None:
        logger.exception("applying the change of Manager %s failed; retrying", manager_id, exc_info=exc)
        self._sync[manager_id] = SyncState(error=str(exc) or type(exc).__name__, attempt=attempt)
        if manager_id not in self._retries:
            self._retries[manager_id] = asyncio.create_task(self._retry(manager_id))

    async def _retry(self, manager_id: str) -> None:
        me = asyncio.current_task()
        try:
            attempt = 0
            while True:
                delay = RETRY_DELAYS[attempt] if attempt < len(RETRY_DELAYS) else RETRY_LATER_SECONDS
                attempt += 1
                await asyncio.sleep(delay)
                try:
                    async with self._lock:
                        await self._apply_once(manager_id)
                except Exception as exc:
                    logger.warning("retry %d of applying Manager %s failed: %s", attempt, manager_id, exc)
                    self._sync[manager_id] = SyncState(error=str(exc) or type(exc).__name__, attempt=attempt + 1)
                    continue
                self._sync.pop(manager_id, None)
                return
        finally:
            if self._retries.get(manager_id) is me:
                del self._retries[manager_id]

    async def _apply_once(self, manager_id: str) -> None:
        if manager_id == self._deleting:
            return  # The deleting caller reconciles the latest definition after commit or rollback.
        row = await db_managers.get_manager(manager_id)
        enabled = row is not None and bool(row.get("enabled"))
        running = manager_id in self._agents
        if manager_id == DEFAULT_MANAGER_ID:
            return  # always on
        if not enabled:
            if running:
                await self._retire(manager_id)
        elif not running:
            if len(self._agents) >= MAX_ENABLED_MANAGERS:
                # Raising keeps the sync pending and the retry going: a Manager retiring meanwhile frees a place.
                raise RuntimeError(f"Manager {manager_id} not started: at most {MAX_ENABLED_MANAGERS} Managers "
                                   "run at once")
            agent = self._build(ManagerDefinition.from_row(row), await self._read_template_keys(manager_id))
            await self._restore(manager_id)
            await self._supervisor.start_agent(agent)
        else:
            # Running and still enabled: the definition (tools, task scope, task policy, templates) may have changed.
            agent = self._agents[manager_id]
            agent._definition = dataclasses.replace(agent._definition, idle_timeout_seconds=row["idle_timeout_seconds"])
            from . import session_routing

            session_routing.set_scenario_routing(manager_id, row.get("session_routing", "off"))
            ops = self._ops.get(manager_id)
            if ops is not None and ops.scope.revision != row.get("revision"):
                ops.set_scope(scope_for(ManagerDefinition.from_row(row), await self._read_template_keys(manager_id)))

    @staticmethod
    async def _read_template_keys(manager_id: str) -> list[str]:
        """The keys of the Manager's templates; a failure propagates, so the apply is retried."""
        return [template["key"] for template in await db_managers.list_templates(manager_id)]

    # --- Retiring ---

    async def delete_manager(self, manager_id: str, *, reassign_dependents: bool = False) -> str:
        """Refuse first, drain without holding the fleet or row lock, then settle only after commit."""
        async with self._delete_lock:
            agent = None
            stopped = False
            result = None

            async def stop() -> None:
                nonlocal agent, stopped
                async with self._lock:
                    agent = self._agents.get(manager_id)
                    ops = self._ops.get(manager_id)
                    if ((agent is not None and agent.deletion_blocked) or (ops is not None and ops.executing)
                            or self._bus.pending_count(manager_id)):
                        raise _DeletionBusy
                    # No await between the last admission check and retirement, as with message dispatch.
                    self._deleting = manager_id
                    self._retiring.add(manager_id)
                if agent is None:
                    return
                await self._supervisor.stop_agent(manager_id, strict=True)
                stopped = True
                async with self._lock:
                    self._drop(manager_id)

            try:
                result = await (
                    db_managers.delete_manager(manager_id, before_delete=stop, reassign_dependents=True)
                    if reassign_dependents
                    else db_managers.delete_manager(manager_id, before_delete=stop)
                )
                if result == "deleted" and agent is not None:
                    async with self._lock:
                        await self._settle_retired(manager_id, agent)
                return result
            except _DeletionBusy:
                return "busy"
            finally:
                async with self._lock:
                    if stopped and result != "deleted" and agent is not None:
                        # Rollback or a new dependent during drain: replay the interrupted turn before the queue,
                        # without journaling it again or settling any of the user's pending messages.
                        # Read the journal first: nothing may await between taking the queue and putting it back, or a
                        # message published meanwhile would jump ahead of the interrupted turn and the older queue.
                        pending = {envelope.message_id
                                   for envelope in await self._bus.journal.run_exclusive(self._bus.journal.undelivered)}
                        taken = self._bus.take_queue(manager_id)
                        queued = {envelope.message_id for envelope in taken}
                        queue = self._bus.get_queue(manager_id)
                        for envelope, _ in agent.stopped_in_flight:
                            if envelope.message_id in pending and envelope.message_id not in queued:
                                queue.put_nowait(envelope)
                        for envelope in taken:
                            queue.put_nowait(envelope)
                    # A refused or rolled-back deletion must leave an enabled Manager running.
                    self._deleting = None
                    self._retiring.discard(manager_id)
                    await self._apply_once(manager_id)

    async def _retire(self, manager_id: str) -> None:
        self._retiring.add(manager_id)
        agent = self._agents.get(manager_id)
        await self._supervisor.stop_agent(manager_id)
        await self._settle_retired(manager_id, agent)

    async def _settle_retired(self, manager_id: str, agent: ManagerAgent | None) -> None:
        bus = self._bus
        taken = bus.take_queue(manager_id)
        queued = {envelope.message_id for envelope in taken}
        for envelope, partial in (agent.stopped_in_flight if agent else ()):
            if envelope.message_id in queued:
                continue
            if envelope.message_type in _TASK_REPORTS:
                await self._hand_over(envelope)
            elif envelope.message_type == MessageType.COMPLETION_DUE:
                # Its completion turn was cut short: the chat gets the notices of every event it had left.
                await self._completion_off(envelope, ("pending", "running"))
            else:
                # The stopped turn's final reply first: the chat waits for it, and settling alone ends no stream.
                await bus.publish(reply_envelope(envelope, stopped_reply(partial, []), manager_address(manager_id),
                                                 outcome=ReplyOutcome.STOPPED,
                                                 manager_session=agent.stopped_in_flight_sessions.get(
                                                     envelope.message_id, MAIN_SESSION)))
                await bus.settle(envelope.message_id)  # a user message's token ended as stopped
        await self._deal_with(manager_id, taken)
        self._retiring.discard(manager_id)
        self._drop(manager_id)

    async def _deal_with(self, manager_id: str, taken: list[MessageEnvelope], *, defer_notices: bool = False) -> None:
        source = manager_address(manager_id)
        for envelope in taken:
            if envelope.message_type == MessageType.USER_MESSAGE:
                # No session has taken this queued message: the fleet answers on main.
                await self._bus.publish(reply_envelope(envelope, TURNED_OFF_REPLY, source,
                                                       manager_session=MAIN_SESSION))
                await self._bus.settle(envelope.message_id)
            elif envelope.message_type in _TASK_REPORTS:
                await self._hand_over(envelope, manager_id)
            elif envelope.message_type == MessageType.COMPLETION_DUE:
                await self._completion_off(envelope, ("pending",), defer_notice=defer_notices)
            else:
                await self._bus.settle(envelope.message_id)

    async def _completion_off(self, envelope: MessageEnvelope, states: Sequence[str], *,
                              defer_notice: bool = False) -> None:
        """A Manager that no longer runs cannot tell its chats that their tasks ended: their notices go instead
        (``completion_events``, reason ``manager_off``), and only then is the wake-up settled."""
        target = completion_events.Target.from_payload(envelope.payload)
        if target is not None:
            try:
                await completion_events.fall_back(self._bus, manager_address(target.manager_id), target=target,
                                                  reason="manager_off", states=states, defer_notice=defer_notice)
            except Exception:
                logger.exception("could not send the notices of %s's completion events", target.manager_id)
        await self._bus.settle(envelope.message_id)

    async def _hand_over(self, envelope: MessageEnvelope, manager_id: str | None = None) -> None:
        """Pass a task's report to the default Manager (a new message), and only then settle the original: a crash
        between the two repeats the report, never loses it."""
        origin = manager_id or envelope.target.agent_id
        await self._bus.publish(MessageEnvelope.create(
            source=envelope.source, target=MANAGER_ADDRESS, message_type=envelope.message_type,
            payload=envelope.payload, correlation_id=envelope.correlation_id,
            metadata={**envelope.metadata, "handed_over_from": origin}))
        await self._bus.settle(envelope.message_id)

    async def sweep(self) -> None:
        """After the supervisor started: deal with what the bus replayed to a Manager that does not run (turned
        off, deleted, or not started past the cap)."""
        ids = {name for name in self._bus.queue_ids() if name.startswith("manager-")}
        try:
            ids |= {row["id"] for row in await db_managers.list_managers(include_deleted=True)}
        except Exception:
            logger.exception("could not read the Manager definitions to sweep their queues")
        for manager_id in sorted(ids):
            if manager_id == DEFAULT_MANAGER_ID or manager_id in self._agents:
                continue
            if self._bus.pending_count(manager_id) == 0:
                continue
            logger.warning("Manager %s does not run; dealing with its %d queued message(s)", manager_id,
                           self._bus.pending_count(manager_id))
            # The completion service will deliver any notices once the startup gate opens.
            await self._deal_with(manager_id, self._bus.take_queue(manager_id), defer_notices=True)
