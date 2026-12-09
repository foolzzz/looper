"""Regression tests for Manager turn lock release, resident restore cancellation, and goal snapshot cleanup."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from looper.agents import chat_scopes, session_switch, session_visibility
from looper.agents.session_visibility import Input as SessionInput, InputAllowlist
from looper.agents.agent_settings import AgentSettings
from looper.agents.message import AgentAddress, MessageEnvelope, MessageType
from looper.agents.ops import TurnOrigin
from looper.agents.profile_registry import builtin_resolved_profile
from looper.agents.runtimes import CLAUDE_CODE
from looper.agents.tiers import background_side_run, background_turn, manager as manager_module, turn_token
from looper.agents.tiers.manager import (
    Ask,
    GoalSnapshot,
    ManagerAgent,
    TurnFailed,
    acquire_session_turn_lock,
)
from looper.agents.tiers.turn_token import TurnStopped, TurnToken
from tests.test_manager_new_session import _web
from tests.test_manager_stop import _Session, _manager


def _goal_envelope(goal_id: str, status: str, progress: str = "") -> MessageEnvelope:
    return MessageEnvelope.create(
        source=AgentAddress("planner", "planner-1"),
        target=AgentAddress("manager", "manager"),
        message_type=MessageType.GOAL_STATUS,
        payload={"goal_id": goal_id, "status": status, "progress": progress, "timestamp": "2026-12-09T00:00:00Z"},
    )


def _token(message_id: str = "msg-1") -> TurnToken:
    return TurnToken(
        message_id=message_id,
        client_message_id=None,
        channel="web",
        chat="thread-1",
        received_at=datetime.now(timezone.utc),
    )


def test_user_turn_same_tick_cancel_during_turn_lock_releases_lock(
    tmp_path: Path, agent_db: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        session_stub = _Session(hold=False)
        manager, bus, _queue = _manager(tmp_path, session_stub)
        session = manager._sessions["main"]

        async def noop(*args: Any, **kwargs: Any) -> Any:
            return None

        monkeypatch.setattr(manager, "_persist_user", noop)
        monkeypatch.setattr(manager, "_send_status", noop)
        monkeypatch.setattr(manager, "_tools_problem", noop)

        await session.turn_lock.acquire()
        entered_lock = asyncio.Event()
        real_acquire = manager_module.acquire_session_turn_lock
        acquired = False

        async def tracked_acquire(sess: Any, owner: Any) -> None:
            nonlocal acquired
            await real_acquire(sess, owner)
            acquired = True

        monkeypatch.setattr(manager_module, "acquire_session_turn_lock", tracked_acquire)

        async def fault(name: str) -> None:
            if name == "turn_lock":
                entered_lock.set()

        monkeypatch.setattr(turn_token, "FAULTS", fault)
        envelope = _web("hello")
        token = manager._turns.receive(envelope, channel="web", chat="t-1")
        turn_task = asyncio.create_task(manager._answer_user_message_impl(envelope, token))
        try:
            await asyncio.wait_for(entered_lock.wait(), 2)
            # Let acquire_session_turn_lock suspend on turn_lock.acquire().
            for _ in range(3):
                await asyncio.sleep(0)
            assert session.turn_lock.locked()

            # Release the lock and cancel the waiting turn on the exact same event-loop tick:
            # the inner acquire_session_turn_lock task acquires the lock and records owner before
            # the outer CancelledError unwinds TurnCancel.race().
            session.turn_lock.release()
            turn_task.cancel()

            with pytest.raises(asyncio.CancelledError):
                await turn_task

            assert acquired is True, "same-tick cancel test must exercise post-acquire cancellation"
            assert not session.turn_lock.locked(), "turn_lock leaked after same-tick cancel"
            assert session.lock_owner is None

            # A subsequent turn can acquire the lock immediately.
            next_token = _token("msg-next")
            await asyncio.wait_for(acquire_session_turn_lock(session, next_token), 0.5)
            assert session.turn_lock.locked() and session.lock_owner is next_token
            session.lock_owner = None
            session.turn_lock.release()
        finally:
            if not turn_task.done():
                turn_task.cancel()
                await asyncio.gather(turn_task, return_exceptions=True)
            await bus.shutdown()

    asyncio.run(run())


def test_background_turn_same_tick_cancel_during_turn_lock_releases_lock(
    tmp_path: Path, agent_db: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        session_stub = _Session(hold=False)
        manager, bus, _queue = _manager(tmp_path, session_stub)
        session = manager._sessions["main"]

        async def no_override(*args: Any, **kwargs: Any) -> Any:
            return None

        monkeypatch.setattr(background_turn, "load_override_settings", no_override)

        await session.turn_lock.acquire()
        entered_lock = asyncio.Event()
        real_acquire = manager_module.acquire_session_turn_lock
        acquired = False

        async def tracked_acquire(sess: Any, owner: Any) -> None:
            nonlocal acquired
            await real_acquire(sess, owner)
            acquired = True

        monkeypatch.setattr(manager_module, "acquire_session_turn_lock", tracked_acquire)

        async def fault(name: str) -> None:
            if name == "turn_lock":
                entered_lock.set()

        monkeypatch.setattr(turn_token, "FAULTS", fault)
        target = _web("bg target")
        state: dict[str, Any] = {}
        bg_task = asyncio.create_task(
            background_turn.turn(
                manager,
                origin_kind=TurnOrigin.COMPLETION,
                message="background prompt",
                metadata={},
                target=target,
                state=state,
            )
        )
        try:
            await asyncio.wait_for(entered_lock.wait(), 2)
            for _ in range(3):
                await asyncio.sleep(0)
            assert session.turn_lock.locked()

            session.turn_lock.release()
            bg_task.cancel()

            with pytest.raises(asyncio.CancelledError):
                await bg_task

            assert acquired is True, "same-tick cancel test must exercise post-acquire cancellation"
            assert not session.turn_lock.locked(), "background turn leaked turn_lock after same-tick cancel"
            assert session.lock_owner is None
        finally:
            if not bg_task.done():
                bg_task.cancel()
                await asyncio.gather(bg_task, return_exceptions=True)
            await bus.shutdown()

    asyncio.run(run())


def _setup_restore_manager(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, mode: str, resident: Any,
) -> tuple[ManagerAgent, Any, Any, list[str]]:
    manager, bus, _queue = _manager(tmp_path, _Session(hold=False))
    session = manager._sessions["main"]
    session.session_loaded = True
    session.session_id = "saved-session-1"
    session.session_runtime = "api" if mode == "api" else "claude"

    async def noop(*args: Any, **kwargs: Any) -> Any:
        return None

    async def settings(**kwargs: Any) -> AgentSettings:
        return AgentSettings(profile=builtin_resolved_profile())

    async def attach(launch: Any, **kwargs: Any) -> Any:
        return launch

    switch = (
        session_switch.SessionSwitch(session_switch.SwitchReason.INSTRUCTIONS_CHANGED, "instructions changed")
        if mode == "instructions_changed"
        else None
    )
    monkeypatch.setattr(manager, "_load_db_config", noop)
    monkeypatch.setattr(manager, "_read_templates", noop)
    monkeypatch.setattr(manager, "_send_status", noop)
    monkeypatch.setattr(manager, "_load_agent_settings", settings)
    monkeypatch.setattr(manager_module.llmrec, "attach", attach)
    monkeypatch.setattr(session_switch, "profile_switch", lambda *args, **kwargs: switch)
    monkeypatch.setattr(type(CLAUDE_CODE), "resident_session", lambda self, label: resident)

    hook_calls: list[str] = []
    ops = MagicMock()
    ops.current_listing = AsyncMock(return_value=[])
    ops.library_with_server = AsyncMock(side_effect=lambda library, *args, **kwargs: library)
    ops.activate_tool_hook = MagicMock(side_effect=lambda hook, session_key: hook_calls.append(session_key))
    manager.ops = ops
    return manager, bus, session, hook_calls


@pytest.mark.parametrize("mode", ["instructions_changed", "api"])
def test_restore_resident_stop_during_start_keeps_process_and_hook_consistent(
    mode: str, tmp_path: Path, agent_db: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        start_cancelled = False
        stop_calls: list[bool] = []
        fault_steps: list[str] = []

        class _Resident:
            def __init__(self) -> None:
                self.started = False
                self.command: list[str] | None = None

            async def start(self, command: list[str], **kwargs: Any) -> None:
                nonlocal start_cancelled
                try:
                    # Stop arrives mid-start: token.keep must let start finish rather than cancelling it via token.step.
                    token.request_stop("web")
                    await asyncio.sleep(0)
                    self.started = True
                    self.command = list(command)
                except asyncio.CancelledError:
                    start_cancelled = True
                    raise

            async def stop(self, *, kill: bool = False) -> None:
                stop_calls.append(kill)
                self.started = False

        resident = _Resident()
        manager, bus, session, hook_calls = _setup_restore_manager(tmp_path, monkeypatch, mode=mode, resident=resident)

        async def record_fault(name: str) -> None:
            fault_steps.append(name)

        monkeypatch.setattr(turn_token, "FAULTS", record_fault)
        envelope = _web("restore me")
        token = manager._detached_token(envelope)
        try:
            with pytest.raises(TurnStopped):
                await manager._prepare_turn(token, envelope, ask=Ask("restore me", "", None))

            assert not start_cancelled, "restore start must not be cancelled mid-flight by an outer token.step"
            assert stop_calls == [], "completed start should not be undone when TurnStopped fires after start"
            assert manager._claude is resident and resident.started is True
            assert manager._process is not None
            assert manager._process.command == resident.command
            assert hook_calls == [session.key]
            assert not manager._router._reservations
            assert not session.lifecycle_gate.locked()
            assert fault_steps.count("claude_start") == 1
            assert fault_steps.count("resident_admission") == 1
        finally:
            await bus.shutdown()

    asyncio.run(run())


def test_restore_resident_stop_during_admission_leaves_no_process(
    tmp_path: Path, agent_db: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        start_called = False
        stop_called = False

        class _Resident:
            started = False
            command: list[str] | None = None

            async def start(self, *args: Any, **kwargs: Any) -> None:
                nonlocal start_called
                start_called = True
                self.started = True

            async def stop(self, *, kill: bool = False) -> None:
                nonlocal stop_called
                stop_called = True
                self.started = False

        resident = _Resident()
        manager, bus, session, hook_calls = _setup_restore_manager(
            tmp_path, monkeypatch, mode="instructions_changed", resident=resident,
        )
        admitting = asyncio.Event()

        async def slow_admit(sess: Any, env: Any) -> None:
            admitting.set()
            await asyncio.sleep(60)

        monkeypatch.setattr(manager._router, "admit", slow_admit)
        envelope = _web("restore admission")
        token = manager._detached_token(envelope)
        preparing = asyncio.create_task(manager._prepare_turn(token, envelope, ask=Ask("restore admission", "", None)))
        try:
            await asyncio.wait_for(admitting.wait(), 2)
            token.request_stop("web")
            with pytest.raises(TurnStopped):
                await asyncio.wait_for(preparing, 2)

            assert not start_called
            assert not stop_called, "undo must not redundantly stop a resident whose start() never ran"
            assert not resident.started
            assert manager._process is None
            assert hook_calls == []
            assert not manager._router._reservations
            assert not session.lifecycle_gate.locked()
        finally:
            if not preparing.done():
                preparing.cancel()
                await asyncio.gather(preparing, return_exceptions=True)
            await bus.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["instructions_changed", "api"])
def test_restore_resident_admit_busy_clears_failed_step_and_skips_stop(
    mode: str, tmp_path: Path, agent_db: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        start_called = False
        stop_called = False

        class _Resident:
            started = False
            command: list[str] | None = None

            async def start(self, *args: Any, **kwargs: Any) -> None:
                nonlocal start_called
                start_called = True
                self.started = True

            async def stop(self, *, kill: bool = False) -> None:
                nonlocal stop_called
                stop_called = True
                self.started = False

        resident = _Resident()
        manager, bus, session, hook_calls = _setup_restore_manager(
            tmp_path, monkeypatch, mode=mode, resident=resident,
        )

        async def busy_admit(sess: Any, env: Any) -> None:
            raise TurnFailed("busy", "resident_busy")

        monkeypatch.setattr(manager._router, "admit", busy_admit)
        envelope = _web("restore busy")
        token = manager._detached_token(envelope)
        try:
            with pytest.raises(TurnFailed) as exc_info:
                await manager._prepare_turn(token, envelope, ask=Ask("restore busy", "", None))

            assert exc_info.value.error == "resident_busy"
            assert token.failed_step is None, "resident_busy admission refusal must not trigger claude_start retry"
            assert not start_called
            assert not stop_called, "undo must not redundantly stop a resident whose start() never ran"
            assert not resident.started
            assert manager._process is None
            assert hook_calls == []
            assert not manager._router._reservations
            assert not session.lifecycle_gate.locked()
        finally:
            await bus.shutdown()

    asyncio.run(run())


def test_restore_resident_timeout_runs_undo_cleanly(
    tmp_path: Path, agent_db: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        undo_finished = False

        class _HangingResident:
            started = False
            command: list[str] | None = None

            async def start(self, *args: Any, **kwargs: Any) -> None:
                self.started = True
                await asyncio.sleep(60)

            async def stop(self, *, kill: bool = False) -> None:
                nonlocal undo_finished
                assert kill is True
                await asyncio.sleep(0)
                self.started = False
                undo_finished = True

        resident = _HangingResident()
        manager, bus, session, hook_calls = _setup_restore_manager(
            tmp_path, monkeypatch, mode="api", resident=resident,
        )
        monkeypatch.setattr(manager_module, "RUNTIME_START_SECONDS", 0.05)
        monkeypatch.setattr(manager_module, "RUNNER_START_SECONDS", 0.05)
        envelope = _web("restore timeout")
        token = manager._detached_token(envelope)
        try:
            with pytest.raises(OSError, match="did not start within"):
                await asyncio.wait_for(
                    manager._prepare_turn(token, envelope, ask=Ask("restore timeout", "", None)),
                    2,
                )

            assert undo_finished is True
            assert resident.started is False
            assert manager._process is None
            assert hook_calls == []
            assert token.failed_step == "claude_start"
            assert not manager._router._reservations
            assert not session.lifecycle_gate.locked()
        finally:
            await bus.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("terminal_status", ["completed", "failed", "cancelled", "stopped"])
def test_handle_goal_status_removes_terminal_snapshots(
    terminal_status: str, tmp_path: Path, agent_db: Any,
) -> None:
    async def run() -> None:
        manager, bus, _queue = _manager(tmp_path, _Session(hold=False))
        try:
            await manager._handle_goal_status(_goal_envelope("g-active", "in_progress", "running step 1"))
            await manager._handle_goal_status(_goal_envelope("g-done", "in_progress", "running step 2"))
            assert set(manager._goal_snapshots) == {"g-active", "g-done"}

            await manager._handle_goal_status(_goal_envelope("g-done", terminal_status, "finished"))
            await manager._handle_goal_status(_goal_envelope("g-unseen", terminal_status, "already done"))

            assert list(manager._goal_snapshots) == ["g-active"]
            assert manager._goal_snapshots["g-active"].status == "in_progress"
        finally:
            await bus.shutdown()

    asyncio.run(run())


def test_sections_and_side_run_filter_terminal_goal_snapshots(
    tmp_path: Path, agent_db: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        manager, bus, _queue = _manager(tmp_path, _Session(hold=False))
        session = manager._sessions["main"]

        async def empty_section(*args: Any, **kwargs: Any) -> list[str]:
            return []

        monkeypatch.setattr(manager, "_projects_section", empty_section)
        monkeypatch.setattr(manager, "_templates_section", empty_section)
        monkeypatch.setattr(manager, "_workflows_section", empty_section)
        monkeypatch.setattr(manager, "_ready_tasks_section", empty_section)
        monkeypatch.setattr(manager, "_open_gates_section", empty_section)
        monkeypatch.setattr(background_side_run.db_chat, "get_recent_messages", AsyncMock(return_value=[]), raising=False)

        envelope = _web("status?")
        try:
            manager._goal_snapshots = {
                "g-completed": GoalSnapshot("g-completed", title="Done task", status="completed", progress="100%"),
                "g-failed": GoalSnapshot("g-failed", title="Broken task", status="failed", progress="err"),
                "g-cancelled": GoalSnapshot("g-cancelled", title="Cancelled task", status="cancelled", progress="stop"),
                "g-stopped": GoalSnapshot("g-stopped", title="Stopped task", status="stopped", progress="halt"),
                "g-live": GoalSnapshot("g-live", title="Live task", status="in_progress", progress="step 2"),
            }

            # Default session _sections()
            sections = await manager._sections(envelope)
            joined = "\n".join(sections)
            assert "当前活跃目标:" in joined
            assert "Live task" in joined
            for dead in ("Done task", "Broken task", "Cancelled task", "Stopped task"):
                assert dead not in joined

            # Operator-scoped _sections() branch when SessionInput.GOALS is allowed
            scope = MagicMock()
            scope.resolved.audience = chat_scopes.ScopeAudience.OPERATOR
            scope.resolved.scope_id = "scope-1"
            scope.version = 1
            monkeypatch.setattr(
                session_visibility,
                "inputs_for",
                lambda _scope: InputAllowlist(version=1, inputs=frozenset({SessionInput.GOALS})),
            )
            session.scope = scope
            scoped_sections = await manager._sections(envelope)
            scoped_joined = "\n".join(scoped_sections)
            assert "当前活跃目标:" in scoped_joined
            assert "Live task" in scoped_joined
            for dead in ("Done task", "Broken task", "Cancelled task", "Stopped task"):
                assert dead not in scoped_joined
            session.scope = None

            # Background side-run context builder
            side_ctx = await background_side_run._build_context(manager, session, envelope)
            assert "Active goals:" in side_ctx
            assert "g-live: status=in_progress" in side_ctx
            for dead_id in ("g-completed", "g-failed", "g-cancelled", "g-stopped"):
                assert dead_id not in side_ctx

            # When only terminal snapshots remain, neither prompt renders the active-goals heading.
            del manager._goal_snapshots["g-live"]
            sections_only_dead = await manager._sections(envelope)
            assert "当前活跃目标:" not in "\n".join(sections_only_dead)

            session.scope = scope
            scoped_only_dead = await manager._sections(envelope)
            assert "当前活跃目标:" not in "\n".join(scoped_only_dead)
            session.scope = None

            side_ctx_only_dead = await background_side_run._build_context(manager, session, envelope)
            assert "Active goals:" not in side_ctx_only_dead
        finally:
            await bus.shutdown()

    asyncio.run(run())
