"""Pinned gate and manager.background side runs use the main turn's account admission.

A frozen window or a held provider lease delays the side session's start. A side
run whose pin names another account is not delayed. With admission switched off,
the side run launches at once, the same way the turn it replaces does.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import admission
from looper.agents.agent_settings import AgentSettings
from looper.agents.claude_cli import ResidentTurn
from looper.agents.drain import DrainScope, DrainState
from looper.agents.lanes import Lane
from looper.agents.managers import ManagerFleet
from looper.agents.message import MANAGER_ADDRESS, MessageEnvelope, MessageType, channel_address
from looper.agents.ops import TurnOrigin
from looper.agents.profile_registry import (
    Endpoint,
    ModelSpec,
    ProviderSpec,
    ResolvedAgentProfile,
    ResolvedModel,
    RuntimeSpec,
)
from looper.agents.run_usage import Usage
from looper.agents.runtimes import ADAPTERS, ApiProtocol, AuthKind, VendorType
from looper.agents.tiers import background_side_run, background_turn, gate_side_run
from looper.agents.tiers.manager import ManagerAgent, ManagerConfig, StopResult
from looper.agents.tiers.planner import PlannerAgent, PlannerTurnError
from looper.agents.tiers.planner_protocol import ProtocolError
from looper.agents.tiers.turn_token import TurnStopped

NOW = datetime(2026, 11, 23, 12, tzinfo=timezone.utc)
_HOLDS = ("frozen", "lease")
_ORIGINS = (TurnOrigin.COMPLETION, TurnOrigin.IDLE_CHECK, TurnOrigin.TRIAGE)


class _Recorder:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.record_id = 7
        self.cap_stop = None

    async def __aenter__(self) -> _Recorder:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def annotate(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def finish(self, **kwargs: Any) -> None:
        return None

    async def record(self, event: dict[str, Any]) -> None:
        return None


class _Session:
    def __init__(self, label: str, starts: list[str]) -> None:
        self.label = label
        self._starts = starts
        self.started = False
        self.shares_bridge = False
        self.pid: int | None = None
        self.command: list[str] = []

    @property
    def totals(self) -> Usage:
        return Usage()

    def stale(self, signature: Any) -> bool:
        return False

    async def start(self, command: list[str], **kwargs: Any) -> None:
        self.started = True
        self.command = list(command)
        self.pid = 4242
        self._starts.append(self.label)

    async def run_turn(self, text: str, on_event: Any, **kwargs: Any) -> ResidentTurn:
        event = {"type": "result", "subtype": "success", "is_error": False, "result": "side reply",
                 "total_cost_usd": 0}
        return ResidentTurn(result_event=event, usage=Usage())

    async def stop(self, *, kill: bool = False) -> None:
        self.started = False


def _settings(provider_id: str) -> AgentSettings:
    adapter = ADAPTERS["claude-code"]
    provider = ProviderSpec(provider_id, "Side", VendorType.CUSTOM, AuthKind.API_KEY, api_key="synthetic-key")
    model = ModelSpec(f"model-{provider_id}", provider.id, "claude-sonnet-5-5", ApiProtocol.ANTHROPIC_MESSAGES)
    resolved = ResolvedModel(
        model, provider, Endpoint(provider.id, ApiProtocol.ANTHROPIC_MESSAGES, "https://example.invalid/v1"),
    )
    profile = ResolvedAgentProfile(
        f"prof-{provider_id}", f"claude-code/{provider_id}",
        RuntimeSpec(f"rt-{provider_id}", "claude-code", "claude-code", capabilities=adapter.capabilities),
        model.id, resolved_model=resolved,
    )
    return AgentSettings(profile=profile)


@pytest.fixture
def controller(monkeypatch: pytest.MonkeyPatch):
    from looper.db import profile_registry, provider_admission, provider_limits

    monkeypatch.setattr(profile_registry, "get_provider", AsyncMock(return_value={
        "id": "synthetic", "name": "Synthetic", "max_concurrency": 1, "vendor_type": "anthropic"}))
    monkeypatch.setattr(provider_limits, "windows", AsyncMock(return_value=[]))
    monkeypatch.setattr(provider_admission, "save", AsyncMock(return_value=1))
    monkeypatch.setattr(admission, "_freeze_alert", AsyncMock())
    held = admission.Controller(now=lambda: NOW)
    held.active = True
    monkeypatch.setattr(admission, "_controller", held)
    for name in ("slot", "wake", "snapshot"):
        monkeypatch.setattr(admission, name, getattr(held, name))
    monkeypatch.setattr(admission, "worker_lane", AsyncMock(return_value=Lane.BACKGROUND))
    return held


def _install_sessions(monkeypatch: pytest.MonkeyPatch, starts: list[str]) -> None:
    adapter = ADAPTERS["claude-code"]
    real_resident = adapter.resident_session

    def make_resident(label: str):
        if ".gate." in label or ".bg." in label:
            return _Session(label, starts)
        return real_resident(label)

    monkeypatch.setattr(adapter, "resident_session", make_resident)
    monkeypatch.setattr(adapter, "resident_command", lambda *args, **kwargs: ["synthetic-runtime"])


async def _wait_for(held: Any, count: int, task: asyncio.Task[Any] | None = None) -> None:
    async with asyncio.timeout(2):
        while len(held.waiters) != count:
            if task is not None and task.done():
                task.result()
            await asyncio.sleep(0)


async def _hold(held: Any, provider_id: str, kind: str):
    """Freeze ``provider_id`` or occupy its only lease. The lease is already entered."""
    if kind == "frozen":
        await held.transition(provider_id, admission.QuotaFailure(NOW + timedelta(hours=1), None))
        return None
    lease = held.slot(provider_id, Lane.USER_TASK, owner="holder")
    await lease.__aenter__()
    return lease


async def _release(held: Any, provider_id: str, kind: str, lease: Any) -> None:
    if kind == "frozen":
        await held.transition(provider_id, admission.OperatorClear())
        await held.wake()
        return
    await lease.__aexit__(None, None, None)


def _planner(tmp_path, monkeypatch: pytest.MonkeyPatch) -> PlannerAgent:
    agent = PlannerAgent(task_id="synthetic", runtime_root=tmp_path)
    agent._activity = AsyncMock()

    async def ask(kind, message, parse, run=None):
        agent._turn_kind = kind
        return parse(await run(message))

    monkeypatch.setattr(agent, "_ask", ask)
    from looper.agents.agent_settings import EMPTY_KNOWLEDGE
    from looper.agents.system_prompt import SystemPrompt
    from looper.agents.tiers import planner as planner_mod

    monkeypatch.setattr(agent, "_load_knowledge", AsyncMock(return_value=EMPTY_KNOWLEDGE))
    monkeypatch.setattr(agent, "_system_prompt", lambda *args, **kwargs: SystemPrompt("gate"))
    monkeypatch.setattr(agent, "_claude_command", lambda *args, **kwargs: ["synthetic-runtime"])
    monkeypatch.setattr(agent, "_directory_label", lambda plan: "task")
    monkeypatch.setattr(planner_mod, "load_settings", AsyncMock(return_value=SimpleNamespace(timeout_seconds=30)))
    monkeypatch.setattr(gate_side_run.llmrec, "attach", AsyncMock(side_effect=lambda launch, **kwargs: launch))
    monkeypatch.setattr(gate_side_run.untrusted, "enabled", AsyncMock(return_value=False))
    monkeypatch.setattr(gate_side_run, "build_gate_prompt", AsyncMock(return_value="gate prompt"))
    monkeypatch.setattr(gate_side_run, "parse_gate", lambda *args, **kwargs: SimpleNamespace(verdict="continue"))
    monkeypatch.setattr(gate_side_run, "ClaudeRunRecorder", _Recorder)
    return agent


async def _ask_gate(agent: PlannerAgent, tmp_path, provider_id: str):
    plan = SimpleNamespace(steps=(), work_dir=str(tmp_path), project_id=None)
    step = SimpleNamespace(step_id="g1", label="g1")
    return await gate_side_run.ask_gate(
        agent, plan, step, [], SimpleNamespace(), SimpleNamespace(), override_settings=_settings(provider_id),
    )


def _manager(tmp_path, monkeypatch: pytest.MonkeyPatch, provider_id: str) -> ManagerAgent:
    agent = ManagerAgent(config=ManagerConfig(work_dir=tmp_path), runtime_root=tmp_path)
    chosen = {"settings": _settings(provider_id)}

    async def override(use_id: str, role: Any, **kwargs: Any):
        return chosen["settings"]

    monkeypatch.setattr(background_turn, "load_override_settings", override)
    monkeypatch.setattr(background_side_run.llmrec, "attach", AsyncMock(side_effect=lambda launch, **kwargs: launch))
    monkeypatch.setattr(background_side_run.untrusted, "enabled", AsyncMock(return_value=False))
    monkeypatch.setattr(background_side_run, "ClaudeRunRecorder", _Recorder)
    agent._provider_choice = chosen  # type: ignore[attr-defined]
    return agent


def _target() -> MessageEnvelope:
    return MessageEnvelope.create(
        source=channel_address("web", "channel-web"), target=MANAGER_ADDRESS,
        message_type=MessageType.COMPLETION_DUE,
        payload={"text": "", "channel_context": {"chat_id": "side-chat"}},
        metadata={"origin_channel_id": "channel-web"},
    )


async def _background(agent: ManagerAgent, origin: TurnOrigin, provider_id: str):
    agent._provider_choice["settings"] = _settings(provider_id)  # type: ignore[attr-defined]
    return await background_turn.turn(
        agent, origin_kind=origin, message="facts", metadata={}, target=_target(), state={},
    )


@pytest.mark.parametrize("hold", _HOLDS)
def test_pinned_gate_side_run_waits_for_its_account_and_another_account_does_not(
    controller, tmp_path, monkeypatch, hold: str,
) -> None:
    async def run() -> None:
        starts: list[str] = []
        _install_sessions(monkeypatch, starts)
        agent = _planner(tmp_path, monkeypatch)
        lease = await _hold(controller, "synthetic", hold)
        waiting = asyncio.create_task(_ask_gate(agent, tmp_path, "synthetic"))
        try:
            await _wait_for(controller, 1, waiting)
            async with asyncio.timeout(2):
                while agent._activity.await_count < 1:
                    await asyncio.sleep(0)
            assert starts == []
            assert controller.waiters[0].provider_id == "synthetic"
            assert controller.waiters[0].lane is Lane.INTERACTIVE
            other = asyncio.create_task(_ask_gate(agent, tmp_path, "other"))
            assert await asyncio.wait_for(other, 2)
            assert len(starts) == 1 and not waiting.done()
            assert controller.waiters[0].provider_id == "synthetic"
            await _release(controller, "synthetic", hold, lease)
            lease = None
            assert await asyncio.wait_for(waiting, 2)
            assert len(starts) == 2
        finally:
            if lease is not None and hold == "lease":
                await lease.__aexit__(None, None, None)
            if not waiting.done():
                waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
            await controller.stop()

    asyncio.run(run())


@pytest.mark.parametrize("origin", _ORIGINS)
@pytest.mark.parametrize("hold", _HOLDS)
def test_pinned_background_side_run_waits_for_its_account_and_another_account_does_not(
    controller, tmp_path, monkeypatch, caplog, origin: TurnOrigin, hold: str,
) -> None:
    async def run() -> None:
        starts: list[str] = []
        _install_sessions(monkeypatch, starts)
        agent = _manager(tmp_path, monkeypatch, "synthetic")
        lease = await _hold(controller, "synthetic", hold)
        waiting: asyncio.Task[Any] | None = None
        other: asyncio.Task[Any] | None = None
        try:
            with caplog.at_level(logging.INFO, logger="looper.agents.turn_admission"):
                waiting = asyncio.create_task(_background(agent, origin, "synthetic"))
                await _wait_for(controller, 1, waiting)
                token = agent._turns.live()[0]
                async with asyncio.timeout(2):
                    while not any(token.message_id in record.message for record in caplog.records):
                        await asyncio.sleep(0)
                assert starts == []
                assert controller.waiters[0].provider_id == "synthetic"
                assert controller.waiters[0].lane is Lane.BACKGROUND
                assert token.admission_waiting
                other = asyncio.create_task(_background(agent, origin, "other"))
                assert await asyncio.wait_for(other, 2) == "side reply"
                assert len(starts) == 1 and not waiting.done()
                assert [waiter.provider_id for waiter in controller.waiters] == ["synthetic"]
            await _release(controller, "synthetic", hold, lease)
            lease = None
            assert await asyncio.wait_for(waiting, 2) == "side reply"
            assert len(starts) == 2
            assert not token.admission_waiting
        finally:
            if lease is not None and hold == "lease":
                await lease.__aexit__(None, None, None)
            for task in (waiting, other):
                if task is not None and not task.done():
                    task.cancel()
            await asyncio.gather(*(task for task in (waiting, other) if task is not None),
                                 return_exceptions=True)
            await agent.stop()
            await controller.stop()

    asyncio.run(run())


def test_pinned_side_runs_launch_without_waiting_when_admission_is_off(
    controller, tmp_path, monkeypatch,
) -> None:
    async def run() -> None:
        controller.active = False
        starts: list[str] = []
        _install_sessions(monkeypatch, starts)
        gate = _planner(tmp_path, monkeypatch)
        assert await asyncio.wait_for(_ask_gate(gate, tmp_path, "synthetic"), 2)
        manager = _manager(tmp_path, monkeypatch, "synthetic")
        try:
            assert await asyncio.wait_for(_background(manager, TurnOrigin.COMPLETION, "synthetic"), 2) == "side reply"
        finally:
            await manager.stop()
        assert len(starts) == 2 and not controller.waiters
        assert manager._lock_owner is None
        await controller.stop()

    asyncio.run(run())


def test_pinned_background_waiter_is_visible_to_drain_and_a_stop_ends_it(
    controller, tmp_path, monkeypatch,
) -> None:
    """A pinned background side run waits without ``turn_lock``. Drain still sees it,
    and a stop ends it before the side session starts."""

    async def run() -> None:
        starts: list[str] = []
        _install_sessions(monkeypatch, starts)
        agent = _manager(tmp_path, monkeypatch, "synthetic")
        session = agent._session_now()
        agent._router._handling[session.key] = _target()
        await _hold(controller, "synthetic", "frozen")
        waiting = asyncio.create_task(_background(agent, TurnOrigin.COMPLETION, "synthetic"))
        try:
            await _wait_for(controller, 1, waiting)
            token = agent._turns.live()[0]
            async with asyncio.timeout(2):
                while not token.admission_waiting:
                    await asyncio.sleep(0)
            assert starts == []
            assert session.lock_owner is token and not session.turn_lock.locked()
            fleet = object.__new__(ManagerFleet)
            fleet.agents = lambda: [agent]
            assert fleet.drain_waiting() == {"manager_turns": []}
            drain = DrainState()
            drain.add_source(fleet.drain_waiting)
            assert drain.begin(DrainScope.TURNS, 1)["phase"] == "drained"
            assert not waiting.done() and controller.waiters
            assert await agent.stop_turn(token.message_id, via="stop") is StopResult.STOPPING
            with pytest.raises(TurnStopped):
                await asyncio.wait_for(waiting, 2)
            assert starts == [] and controller.waiters == []
            assert session.lock_owner is None and not session.turn_lock.locked()
        finally:
            if not waiting.done():
                waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
            await agent.stop()
            await controller.stop()

    asyncio.run(run())


def test_gate_timeout_starts_only_after_the_account_slot_is_acquired(
    controller, tmp_path, monkeypatch,
) -> None:
    async def run() -> None:
        starts: list[str] = []
        _install_sessions(monkeypatch, starts)
        entered: list[float] = []
        original = _Session.run_turn

        async def slow(self: _Session, text: str, on_event: Any, **kwargs: Any) -> ResidentTurn:
            entered.append(asyncio.get_running_loop().time())
            await asyncio.sleep(5)
            return await original(self, text, on_event, **kwargs)

        monkeypatch.setattr(_Session, "run_turn", slow)
        from looper.agents.tiers import planner as planner_mod

        agent = _planner(tmp_path, monkeypatch)
        monkeypatch.setattr(planner_mod, "load_settings", AsyncMock(
            return_value=SimpleNamespace(timeout_seconds=1)))
        await _hold(controller, "synthetic", "frozen")
        waiting = asyncio.create_task(_ask_gate(agent, tmp_path, "synthetic"))
        try:
            await _wait_for(controller, 1, waiting)
            await asyncio.sleep(1.5)
            assert not waiting.done() and starts == [] and entered == []
            await _release(controller, "synthetic", "frozen", None)
            with pytest.raises(PlannerTurnError, match="timeout_seconds"):
                await asyncio.wait_for(waiting, 4)
            assert len(starts) == 1 and len(entered) == 1
            assert asyncio.get_running_loop().time() - entered[0] < 3
        finally:
            if not waiting.done():
                waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
            await controller.stop()

    asyncio.run(run())


def test_gate_protocol_repair_turn_acquires_the_account_slot_again(
    controller, tmp_path, monkeypatch,
) -> None:
    async def run() -> None:
        starts: list[str] = []
        _install_sessions(monkeypatch, starts)
        agent = _planner(tmp_path, monkeypatch)
        from looper.agents.tiers import planner as planner_mod

        async def ask(kind, message, parse, run=None):
            return await PlannerAgent._ask(agent, kind, message, parse, run)

        monkeypatch.setattr(agent, "_ask", ask)
        monkeypatch.setattr(agent, "_wait_network", AsyncMock())
        monkeypatch.setattr(agent, "_read_roles", AsyncMock())
        monkeypatch.setattr(planner_mod.attempts, "count_contract_rejection", AsyncMock())
        parses = {"n": 0}

        def parse(*args: Any, **kwargs: Any):
            parses["n"] += 1
            if parses["n"] == 1:
                raise ProtocolError("synthetic contract")
            return SimpleNamespace(verdict="continue")

        monkeypatch.setattr(gate_side_run, "parse_gate", parse)
        calls: list[str] = []
        second = asyncio.Event()
        release_second = asyncio.Event()
        real_acquire = controller.acquire

        async def acquire(provider_id: str, lane: Lane, owner: str, **kwargs: Any):
            calls.append(provider_id)
            if len(calls) == 2:
                second.set()
                await release_second.wait()
            return await real_acquire(provider_id, lane, owner, **kwargs)

        controller.acquire = acquire  # type: ignore[method-assign]
        waiting = asyncio.create_task(_ask_gate(agent, tmp_path, "synthetic"))
        try:
            await asyncio.wait_for(second.wait(), 3)
            assert calls == ["synthetic", "synthetic"]
            assert len(starts) == 1 and not waiting.done()
            assert controller.waiters == [] or all(waiter.provider_id == "synthetic" for waiter in controller.waiters)
            release_second.set()
            await asyncio.wait_for(waiting, 3)
            assert parses["n"] == 2 and len(starts) == 1
        finally:
            release_second.set()
            if not waiting.done():
                waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
            await controller.stop()

    asyncio.run(run())


def test_background_caller_deadline_while_waiting_does_not_start_the_side_session(
    controller, tmp_path, monkeypatch,
) -> None:
    async def run() -> None:
        starts: list[str] = []
        _install_sessions(monkeypatch, starts)
        agent = _manager(tmp_path, monkeypatch, "synthetic")
        reasons: list[str] = []

        async def fallback(reason: str) -> None:
            reasons.append(reason)

        await _hold(controller, "synthetic", "frozen")
        waiting = asyncio.create_task(background_turn.run(
            agent, origin=TurnOrigin.COMPLETION, deadline_seconds=3, fallback=fallback,
            state={}, message="facts", target=_target(),
        ))
        try:
            await _wait_for(controller, 1, waiting)
            assert not waiting.done() and starts == []
            result = await asyncio.wait_for(waiting, 12)
            assert result.timed_out and reasons == ["turn_timeout"]
            assert isinstance(result.task.exception(), TurnStopped)
            assert starts == [] and controller.waiters == []
        finally:
            if not waiting.done():
                waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
            await agent.stop()
            await controller.stop()

    asyncio.run(run())


def test_background_lane_freeze_does_not_send_a_user_visible_notice(
    controller, tmp_path, monkeypatch, caplog,
) -> None:
    async def run() -> None:
        starts: list[str] = []
        _install_sessions(monkeypatch, starts)
        agent = _manager(tmp_path, monkeypatch, "synthetic")
        notices: list[Any] = []

        async def notice(*args: Any, **kwargs: Any) -> None:
            notices.append(args)

        agent._freeze_notice_once = notice  # type: ignore[method-assign]
        await _hold(controller, "synthetic", "frozen")
        waiting = asyncio.create_task(_background(agent, TurnOrigin.COMPLETION, "synthetic"))
        try:
            with caplog.at_level(logging.INFO, logger="looper.agents.turn_admission"):
                await _wait_for(controller, 1, waiting)
                token = agent._turns.live()[0]
                async with asyncio.timeout(2):
                    while not any(token.message_id in record.message for record in caplog.records):
                        await asyncio.sleep(0)
            assert token.admission_waiting and controller.waiters[0].lane is Lane.BACKGROUND
            assert notices == [] and starts == []
        finally:
            if not waiting.done():
                waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
            await agent.stop()
            await controller.stop()

    asyncio.run(run())


def test_side_runs_respect_resident_cap_evict_idle_and_do_not_deadlock_behind_main(
    controller, tmp_path, monkeypatch,
) -> None:
    """Ephemeral side runs count toward the resident cap, evict idle non-main sessions, wait when another
    side run holds the cap, and never deadlock when only MAIN_SESSION is running under cap=1."""
    from looper.agents import session_routing
    from looper.agents.tiers import manager_routing
    from looper.agents.tiers.manager_session import MAIN_SESSION, ManagerSession

    async def run() -> None:
        controller.active = False
        starts: list[str] = []
        _install_sessions(monkeypatch, starts)
        monkeypatch.setattr(session_routing, "_max_resident", 2)
        agent = _manager(tmp_path, monkeypatch, "synthetic")
        try:
            # Mark main started and add an idle non-main session with a stoppable fake resident.
            main_session = agent._session_now()
            main_resident = _Session("main", starts)
            main_resident.started = True
            main_session.claude = main_resident  # type: ignore[assignment]
            evicted: list[str] = []

            class _IdleResident:
                started = True

                async def try_stop_if_idle(self) -> bool:
                    self.started = False
                    evicted.append("chat-1")
                    return True

                async def stop(self, *, kill: bool = False) -> None:
                    self.started = False

            idle_route = session_routing.SessionKey(session_routing.SessionKind.DM, "channel-web", "chat-1")
            idle_session = ManagerSession(
                key=idle_route.text, route=idle_route, claude=_IdleResident(), claude_runtime=ADAPTERS["claude-code"],
                last_activity=1.0,
            )
            agent._sessions[idle_session.key] = idle_session

            # Cap=2 is full (main + idle non-main). Background side run evicts the idle non-main session.
            reply = await asyncio.wait_for(_background(agent, TurnOrigin.COMPLETION, "synthetic"), 3)
            assert reply == "side reply"
            assert evicted == ["chat-1"]
            assert manager_routing.pool.side_run_count(agent._router) == 0

            # With cap=1 and only MAIN_SESSION running, a side run still proceeds (no deadlock), while a second
            # concurrent side run waits until the first finishes.
            monkeypatch.setattr(session_routing, "_max_resident", 1)
            monkeypatch.setattr(session_routing, "_max_resident_total", 1)
            first_entered = asyncio.Event()
            release_first = asyncio.Event()
            real_run_turn = _Session.run_turn

            async def gated_run_turn(self: _Session, text: str, on_event: Any, **kwargs: Any) -> ResidentTurn:
                if not first_entered.is_set():
                    first_entered.set()
                    await release_first.wait()
                return await real_run_turn(self, text, on_event, **kwargs)

            monkeypatch.setattr(_Session, "run_turn", gated_run_turn)
            planner = _planner(tmp_path, monkeypatch)
            first = asyncio.create_task(_background(agent, TurnOrigin.COMPLETION, "synthetic"))
            await asyncio.wait_for(first_entered.wait(), 3)
            assert manager_routing.pool.side_run_count(agent._router) == 1
            second = asyncio.create_task(_ask_gate(planner, tmp_path, "synthetic"))
            await asyncio.sleep(0.05)
            # Second side run is held behind the resident cap while the first side run holds the slot.
            assert not second.done()
            assert len(starts) == 2  # 1 from earlier eviction run + 1 from first; second has not started
            release_first.set()
            assert await asyncio.wait_for(first, 3) == "side reply"
            assert await asyncio.wait_for(second, 3)
            assert len(starts) == 3
            assert manager_routing.pool.side_run_count(None) == 0
        finally:
            await agent.stop()
            await controller.stop()

    asyncio.run(run())


def test_background_side_run_enforces_manager_budget_per_turn_cap(
    controller, tmp_path, monkeypatch,
) -> None:
    """When session_budget.turn_budget_usd() is set, background_side_run passes RunSpend to ClaudeRunRecorder,
    wires stop=lambda: recorder.cap_stop to side_session.run_turn, and handles over-cap replies without mutating
    main session.budget."""
    from looper.agents import session_budget
    from looper.agents.tiers.manager import OverCap

    async def run() -> None:
        controller.active = False
        starts: list[str] = []
        _install_sessions(monkeypatch, starts)
        seen_recorder_kwargs: list[dict[str, Any]] = []
        seen_run_turn_kwargs: list[dict[str, Any]] = []

        class _BudgetRecorder(_Recorder):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                seen_recorder_kwargs.append(kwargs)

        async def over_cap_turn(self: _Session, text: str, on_event: Any, **kwargs: Any) -> ResidentTurn:
            seen_run_turn_kwargs.append(kwargs)
            event = {"type": "result", "subtype": "error_max_budget_usd", "is_error": True, "result": "",
                     "total_cost_usd": 0.50}
            return ResidentTurn(result_event=event, usage=Usage())

        monkeypatch.setattr(_Session, "run_turn", over_cap_turn)
        monkeypatch.setattr(session_budget, "turn_budget_usd", AsyncMock(return_value=0.25))
        agent = _manager(tmp_path, monkeypatch, "synthetic")
        monkeypatch.setattr(background_side_run, "ClaudeRunRecorder", _BudgetRecorder)
        try:
            # Completion origin returns the fixed manager_budget over-cap reply without mutating main session.budget.
            reply = await asyncio.wait_for(_background(agent, TurnOrigin.COMPLETION, "synthetic"), 3)
            assert "$0.25" in reply or "0.25" in reply
            assert agent._session_now().budget is None
            assert "spend" in seen_recorder_kwargs[0]
            assert seen_recorder_kwargs[0]["spend"].cap == 0.25
            assert callable(seen_run_turn_kwargs[0].get("stop"))

            # Idle-check / non-completion origin raises OverCap.
            with pytest.raises(OverCap):
                await asyncio.wait_for(_background(agent, TurnOrigin.IDLE_CHECK, "synthetic"), 3)
            assert agent._session_now().budget is None
        finally:
            await agent.stop()
            await controller.stop()

    asyncio.run(run())
