"""Regression tests for TaskRouter, plan resume selection, Worker KeptRun fallback,
Planner replan/consulting cleanup, and ConsultService task-scoped cancellation."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from looper.agents import projects as projects_api
from looper.agents.agent_settings import AgentType
from looper.agents.bus import MessageBus
from looper.agents.consult import ConsultService
from looper.agents.drain import DrainScope, DrainState
from looper.agents.kept_run import DetachKind, KeeperSettings, KeptRun, KeptRunState
from looper.agents.message import (
    MANAGER_ADDRESS,
    STOP_RUN_NO,
    TASK_ROUTER_ADDRESS,
    CancelBy,
    MessageEnvelope,
    MessageType,
    planner_address,
    worker_address,
)
from looper.agents.runtimes import CLAUDE_CODE
from looper.agents.runtimes.channel import RunStartError
from looper.agents.tiers import worker as worker_module
from looper.agents.tiers.planner import (
    PlanStep,
    PlannerAgent,
    TaskPlan,
    _Consult,
    _reported_status,
)
from looper.agents.tiers.planner_protocol import ChatAction, ChatReply, StepSpec
from looper.agents.tiers.task import Task, TaskRouter
from looper.agents.tiers.worker import WorkerConfig, WorkerPool, WorkerProcess
from looper.db import plans as db_plans, tasks as db_tasks
from tests.runtime_model_helpers import builtin_launch


# --- 1. TaskRouter _handle_cancel & STOP_RUN_NO ---


def test_control_task_cancel_includes_stop_run_no(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def run() -> MessageEnvelope:
        monkeypatch.setattr(
            db_tasks,
            "get_task",
            AsyncMock(return_value={"id": "t-cancel", "status": "executing", "run_no": 4}),
        )
        bus = MessageBus(runtime_root=tmp_path)
        try:
            await projects_api.control_task(
                "t-cancel", "cancel", bus, MANAGER_ADDRESS, by=CancelBy.MANAGER,
            )
            return bus.get_queue("task-router").get_nowait()
        finally:
            await bus.shutdown()

    envelope = asyncio.run(run())
    assert envelope.message_type is MessageType.TASK_CANCEL
    assert envelope.payload == {"task_id": "t-cancel"}
    assert envelope.metadata["cancel_by"] == CancelBy.MANAGER.value
    assert envelope.metadata[STOP_RUN_NO] == 4


@pytest.mark.parametrize(
    ("db_row", "cancel_run_no"),
    [
        ({"id": "t-1", "status": "completed", "run_no": 1}, 1),
        ({"id": "t-1", "status": "executing", "run_no": 2}, 1),
        ({"id": "t-1", "status": "stopped", "run_no": 1}, 1),
        ({"id": "t-1", "status": "completed", "run_no": 1}, None),
    ],
)
def test_handle_cancel_ignores_stale_run_no_or_terminal_task(
    agent_db: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    db_row: dict[str, Any],
    cancel_run_no: int | None,
) -> None:
    async def run() -> None:
        monkeypatch.setattr(db_tasks, "get_task", AsyncMock(return_value=db_row))
        bus = MessageBus(runtime_root=tmp_path)
        on_end = AsyncMock()
        router = TaskRouter(runtime_root=tmp_path, on_task_end=on_end)
        router._bus = bus
        planner = SimpleNamespace(agent_id="planner-t-1", agent_address=planner_address("t-1"), stop=AsyncMock())
        router._tasks["t-1"] = Task(
            task_id="t-1", requirement="r", goal_id="", work_dir="/tmp",
            project_id="p1", status="running",
        )
        router._planners["t-1"] = planner  # type: ignore[assignment]
        revoke = Mock()
        router.planner_ops = SimpleNamespace(revoke_task=revoke)

        try:
            metadata = {STOP_RUN_NO: cancel_run_no} if cancel_run_no is not None else {}
            await router._handle_cancel(MessageEnvelope.create(
                source=MANAGER_ADDRESS,
                target=TASK_ROUTER_ADDRESS,
                message_type=MessageType.TASK_CANCEL,
                payload={"task_id": "t-1"},
                metadata=metadata,
            ))
            planner.stop.assert_not_awaited()
            assert "t-1" in router._planners
            revoke.assert_not_called()
            agent_db.update_task_status.assert_not_awaited()
            on_end.assert_not_awaited()
        finally:
            await bus.shutdown()

    asyncio.run(run())


def test_handle_cancel_updates_db_for_orphan_task_not_in_router(
    agent_db: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    async def run() -> None:
        monkeypatch.setattr(
            db_tasks,
            "get_task",
            AsyncMock(return_value={"id": "t-orphan", "status": "executing", "run_no": 3}),
        )
        bus = MessageBus(runtime_root=tmp_path)
        on_end = AsyncMock()
        router = TaskRouter(runtime_root=tmp_path, on_task_end=on_end)
        router._bus = bus
        revoke = Mock()
        cancel_consult = AsyncMock()
        router.planner_ops = SimpleNamespace(
            revoke_task=revoke,
            room=SimpleNamespace(consults=SimpleNamespace(cancel_task=cancel_consult)),
        )
        try:
            await router._handle_cancel(MessageEnvelope.create(
                source=MANAGER_ADDRESS,
                target=TASK_ROUTER_ADDRESS,
                message_type=MessageType.TASK_CANCEL,
                payload={"task_id": "t-orphan"},
                metadata={STOP_RUN_NO: 3, "cancel_by": CancelBy.USER.value},
            ))
            revoke.assert_called_once_with("t-orphan")
            cancel_consult.assert_awaited_once_with("t-orphan")
            agent_db.update_task_status.assert_awaited_once_with("t-orphan", "cancelled")
            on_end.assert_awaited_once_with("t-orphan", "cancelled")
        finally:
            await bus.shutdown()

    asyncio.run(run())


def test_handle_cancel_with_task_but_no_planner_still_persists_cancelled(
    agent_db: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    async def run() -> None:
        monkeypatch.setattr(
            db_tasks,
            "get_task",
            AsyncMock(return_value={"id": "t-no-planner", "status": "running", "run_no": 1}),
        )
        bus = MessageBus(runtime_root=tmp_path)
        on_end = AsyncMock()
        router = TaskRouter(runtime_root=tmp_path, on_task_end=on_end)
        router._bus = bus
        router._tasks["t-no-planner"] = Task(
            task_id="t-no-planner", requirement="r", goal_id="", work_dir="/tmp",
            project_id="p1", status="running",
        )
        try:
            await router._handle_cancel(MessageEnvelope.create(
                source=MANAGER_ADDRESS,
                target=TASK_ROUTER_ADDRESS,
                message_type=MessageType.TASK_CANCEL,
                payload={"task_id": "t-no-planner"},
                metadata={STOP_RUN_NO: 1},
            ))
            assert router._tasks["t-no-planner"].status == "cancelled"
            agent_db.update_task_status.assert_awaited_once_with("t-no-planner", "cancelled")
            on_end.assert_awaited_once_with("t-no-planner", "cancelled")
        finally:
            await bus.shutdown()

    asyncio.run(run())


# --- 2. TaskRouter resume_tasks / start_tasks DB re-verification & serialization ---


@pytest.mark.parametrize("ended_status", ["stopped", "cancelled", "completed", "failed"])
def test_resume_tasks_does_not_resurrect_ended_tasks(
    agent_db: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ended_status: str,
) -> None:
    async def run() -> None:
        row = {
            "id": "t-ended", "requirement": "r", "goal_id": "g", "work_dir": "/tmp",
            "project_id": "p1", "status": ended_status, "correlation_id": "c1",
            "origin_channel_id": "",
        }
        monkeypatch.setattr(db_tasks, "get_task", AsyncMock(return_value=row))
        bus = MessageBus(runtime_root=tmp_path)
        router = TaskRouter(runtime_root=tmp_path)
        assign = AsyncMock()
        router._assign_task = assign  # type: ignore[method-assign]
        await router.start(bus)
        try:
            await router.resume_tasks(["t-ended"])
            assign.assert_not_awaited()
            assert "t-ended" not in router._planners
            assert "t-ended" not in router._tasks
        finally:
            await router.stop()
            await bus.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("non_pending_status", ["stopped", "cancelled", "completed", "failed", "running"])
def test_start_tasks_skips_tasks_no_longer_pending(
    agent_db: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, non_pending_status: str,
) -> None:
    async def run() -> None:
        row = {
            "id": "t-start", "requirement": "r", "goal_id": "g", "work_dir": "/tmp",
            "project_id": "p1", "status": non_pending_status, "correlation_id": "c1",
            "origin_channel_id": "",
        }
        monkeypatch.setattr(db_tasks, "get_task", AsyncMock(return_value=row))
        bus = MessageBus(runtime_root=tmp_path)
        router = TaskRouter(runtime_root=tmp_path)
        assign = AsyncMock()
        router._assign_task = assign  # type: ignore[method-assign]
        await router.start(bus)
        try:
            await router.start_tasks(["t-start"])
            assign.assert_not_awaited()
            assert "t-start" not in router._planners
        finally:
            await router.stop()
            await bus.shutdown()

    asyncio.run(run())


def test_assign_task_aborts_if_keep_ended_refuses_status_update(
    agent_db: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    async def run() -> None:
        monkeypatch.setattr(db_tasks, "update_task_status", AsyncMock(return_value=False))
        monkeypatch.setattr(
            db_tasks, "get_task", AsyncMock(return_value={"id": "t-race", "status": "stopped"}),
        )
        bus = MessageBus(runtime_root=tmp_path)
        router = TaskRouter(runtime_root=tmp_path)
        router._bus = bus
        task = Task(
            task_id="t-race", requirement="r", goal_id="g", work_dir="/tmp",
            project_id="p1", status="executing",
        )
        router._tasks["t-race"] = task
        stop_spy = AsyncMock()
        monkeypatch.setattr(PlannerAgent, "start", AsyncMock())
        monkeypatch.setattr(PlannerAgent, "stop", stop_spy)
        try:
            await router._assign_task(task, MessageEnvelope.create(
                source=TASK_ROUTER_ADDRESS, target=TASK_ROUTER_ADDRESS,
                message_type=MessageType.TASK_RESUME, payload={"task_id": "t-race"},
            ))
            assert db_tasks.update_task_status.await_args.kwargs["keep_ended"] is True
            stop_spy.assert_awaited_once()
            assert "t-race" not in router._planners
            assert task.status == "stopped"
            assert bus.get_queue("planner-t-race").empty()
        finally:
            await bus.shutdown()

    asyncio.run(run())


def test_resume_tasks_serializes_behind_queued_stop_in_message_loop(
    agent_db: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """A queued TASK_STOP runs before a deferred resume_tasks call through the message loop."""

    async def run() -> None:
        state = {
            "id": "t-ser", "requirement": "r", "goal_id": "g", "work_dir": "/tmp",
            "project_id": "p1", "status": "executing", "run_no": 1,
            "correlation_id": "c1", "origin_channel_id": "",
        }
        order: list[str] = []

        async def get_task(task_id: str, **kwargs: Any) -> dict[str, Any] | None:
            return dict(state) if task_id == "t-ser" else None

        async def update_status(task_id: str, status: str, **kwargs: Any) -> bool:
            order.append(f"db:{status}")
            state["status"] = status
            return True

        monkeypatch.setattr(db_tasks, "get_task", get_task)
        monkeypatch.setattr(db_tasks, "update_task_status", update_status)

        bus = MessageBus(runtime_root=tmp_path)
        router = TaskRouter(runtime_root=tmp_path)
        assign = AsyncMock(side_effect=lambda *a, **k: order.append("assign"))
        router._assign_task = assign  # type: ignore[method-assign]
        # Queue TASK_STOP before starting loop so stop is ahead of resume_tasks in FIFO order.
        await bus.publish(MessageEnvelope.create(
            source=MANAGER_ADDRESS,
            target=TASK_ROUTER_ADDRESS,
            message_type=MessageType.TASK_STOP,
            payload={"task_id": "t-ser"},
            metadata={STOP_RUN_NO: 1},
        ))
        await router.start(bus)
        try:
            await router.resume_tasks(["t-ser"])
            assert order == ["db:stopped"]
            assign.assert_not_awaited()
            assert "t-ser" not in router._planners
        finally:
            await router.stop()
            await bus.shutdown()

    asyncio.run(run())


# --- 3. resumable_task_ids DB selection ---


def test_resumable_task_ids_query_includes_budget_cost_holds_and_pre_plan_spawns() -> None:
    captured: dict[str, Any] = {}

    class FakePool:
        async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
            captured["sql"] = sql
            captured["args"] = args
            return [{"id": "t-budget"}, {"id": "t-hold"}, {"id": "t-spawn"}]

    ids = asyncio.run(db_plans.resumable_task_ids(db_tasks.ACTIVE_STATUSES, pool=FakePool()))
    assert ids == ["t-budget", "t-hold", "t-spawn"]
    sql = " ".join(captured["sql"].split())
    assert "p.status = 'planning'" in sql
    assert "t.status = 'awaiting_budget'" in sql
    assert "FROM task_network_pauses n WHERE n.task_id = t.id AND n.ended_at IS NULL" in sql
    assert "FROM cost_holds h WHERE h.state = 'pending' AND t.id = ANY(h.task_ids)" in sql
    assert "FROM agent_spawns s WHERE s.task_id = t.id AND s.step_id IS NULL AND s.finished_at IS NULL" in sql


# --- 4. Worker KeptRun fallback state leak & detach_kept timeout ---


def test_kept_run_launch_failure_fallback_resets_state_and_drain_blocks(
    agent_db: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """When KeptRun launch fails and falls back to a non-keepable run:
    - _launching_kept is cleared so detach_kept does not hang
    - wp.keepable is reset to False so DrainScope.TURNS does not treat fallback as keepable
    - _input_ready is cleared before the fallback run opens its channel
    """

    async def run() -> None:
        drain = DrainState()
        pool = WorkerPool(
            config=WorkerConfig(),
            runtime_root=tmp_path,
            drain=drain,
            keeper=KeeperSettings(1),
        )
        worker_id = "worker-fb"
        wp = WorkerProcess(
            worker_id=worker_id, task_id="step-1", plan_id="plan-1",
            parent_task_id="task-1", step="s1", status="running",
        )
        pool._active[worker_id] = wp
        pool._slots[worker_id] = (AgentType.WORKER, "task-1")
        pool._input_ready[worker_id] = asyncio.Event()
        pool._input_ready[worker_id].set()  # simulate stale readiness from an earlier attempt

        kept_handle = KeptRun(
            CLAUDE_CODE, ["claude"], launch=builtin_launch(), cwd=tmp_path,
            session_dir=None, label=f"worker {worker_id}", run_dir=tmp_path / "kept-run",
            runtime_root=tmp_path, epoch=1, on_stale=lambda reason: None,
        )
        kept_handle.launch = AsyncMock(side_effect=RunStartError("keeper failed"))
        kept_handle.release = Mock()
        wp.keepable = True
        wp.handle = kept_handle

        fallback_running = asyncio.Event()
        release_fallback = asyncio.Event()
        observed_before_fallback_ready: dict[str, Any] = {}

        class FallbackHandle:
            command = ["fallback-cli"]
            pid = 99999
            launch_record: dict[str, Any] = {}

            async def launch(self) -> None:
                observed_before_fallback_ready["input_ready_set"] = pool._input_ready[worker_id].is_set()
                observed_before_fallback_ready["keepable"] = wp.keepable
                observed_before_fallback_ready["launching_kept"] = worker_id in pool._launching_kept

            async def end(self) -> None:
                pass

            def dropped_input(self) -> list[str]:
                return []

        fallback_handle = FallbackHandle()

        def make_ctx(handle: Any) -> worker_module.RunContext:
            launch = builtin_launch()
            return worker_module.RunContext(
                worker_id=worker_id, parent_task_id="task-1", step_id="step-1",
                work_dir=str(tmp_path), prompt="do work", is_verify=False,
                launch=launch, runtime=launch.runtime, seat=None, run_timeout=30,
                started_at=wp.since, hosted=False, command=handle.command, handle=handle,
            )

        prep_calls = 0

        async def fake_prepare(*args: Any, **kwargs: Any) -> worker_module.RunContext:
            nonlocal prep_calls
            prep_calls += 1
            if prep_calls == 1:
                wp.keepable = True
                wp.handle = kept_handle
                return make_ctx(kept_handle)
            wp.keepable = False
            wp.handle = fallback_handle  # type: ignore[assignment]
            return make_ctx(fallback_handle)

        async def fake_consume(ctx: Any, handle: Any, recorder: Any, *, start: Any) -> dict[str, Any]:
            pool._input_ready[worker_id].set()
            fallback_running.set()
            await release_fallback.wait()
            return {"status": "completed", "summary": "ok", "changed_files": {}}

        monkeypatch.setattr(pool, "_prepare", fake_prepare)
        monkeypatch.setattr(pool, "_consume", fake_consume)
        monkeypatch.setattr(
            pool,
            "_fallback_profile",
            AsyncMock(side_effect=[builtin_launch().settings, None]),
        )

        envelope = MessageEnvelope.create(
            source=planner_address("task-1"),
            target=worker_address(worker_id),
            message_type=MessageType.WORK_ITEM,
            payload={"task_id": "step-1", "parent_task_id": "task-1", "instruction": "go"},
        )
        exec_task = asyncio.create_task(pool._execute(envelope))
        pool._tasks[worker_id] = exec_task
        try:
            await asyncio.wait_for(fallback_running.wait(), timeout=3)
            assert observed_before_fallback_ready == {
                "input_ready_set": False,
                "keepable": False,
                "launching_kept": False,
            }
            assert wp.keepable is False
            assert worker_id not in pool._launching_kept

            # DrainScope.TURNS must see the fallback worker as NOT keepable (must stay draining).
            status = drain.begin(DrainScope.TURNS)
            assert status["phase"] == "draining"
            assert status["waiting"]["runs"][0]["keepable"] is False

            # detach_kept must return promptly instead of hanging on the failed KeptRun.
            assert await asyncio.wait_for(pool.detach_kept(epoch=1, timeout=1), timeout=2) == {}
            release_fallback.set()
            result = await asyncio.wait_for(exec_task, timeout=3)
            assert result["status"] == "completed"
        finally:
            release_fallback.set()
            await asyncio.gather(exec_task, return_exceptions=True)

    asyncio.run(run())


def test_detach_kept_bounds_stuck_launch_wait_and_still_detaches_ready_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(worker_module, "KEPT_DETACH_BUDGET_SEC", 0.05)
    caplog.set_level(logging.WARNING, logger=worker_module.__name__)

    async def run() -> None:
        pool = WorkerPool(config=WorkerConfig(), runtime_root=tmp_path)
        stuck_handle = KeptRun(
            CLAUDE_CODE, ["claude"], launch=builtin_launch(), cwd=tmp_path,
            session_dir=None, label="stuck-run", run_dir=tmp_path / "stuck",
            runtime_root=tmp_path, epoch=1, on_stale=lambda reason: None,
        )
        ready_handle = KeptRun(
            CLAUDE_CODE, ["claude"], launch=builtin_launch(), cwd=tmp_path,
            session_dir=None, label="ready-run", run_dir=tmp_path / "ready",
            runtime_root=tmp_path, epoch=1, on_stale=lambda reason: None,
        )
        ready_handle.state = KeptRunState.ATTACHED
        ready_handle.detach = AsyncMock(
            return_value=worker_module.DetachOutcome(DetachKind.DETACHED, consumed=10),
        )

        release = asyncio.Event()
        stuck_task = asyncio.create_task(release.wait())
        ready_task = asyncio.create_task(release.wait())
        pool._tasks["stuck-run"] = stuck_task
        pool._tasks["ready-run"] = ready_task
        pool._active["stuck-run"] = SimpleNamespace(handle=stuck_handle)  # type: ignore[assignment]
        pool._active["ready-run"] = SimpleNamespace(handle=ready_handle)  # type: ignore[assignment]
        pool._launching_kept["stuck-run"] = (stuck_handle, asyncio.Event())  # never set!
        recorder = Mock()
        pool._recorders["ready-run"] = recorder  # type: ignore[assignment]

        try:
            result = await asyncio.wait_for(pool.detach_kept(epoch=1, timeout=0.5), timeout=1.0)
            assert result == {DetachKind.DETACHED: ["ready-run"]}
            assert not stuck_task.cancelled()  # only the wait task is cancelled, never the launch itself
            recorder.detach.assert_called_once()
            assert "stuck-run" in caplog.text
        finally:
            release.set()
            await asyncio.gather(stuck_task, ready_task, return_exceptions=True)

    asyncio.run(run())


# --- 5. Planner _chat_replan failure_hold, _reported_status, and consulting cleanup ---


def test_reported_status_ignores_failure_hold_on_skipped_steps() -> None:
    plan = TaskPlan(plan_id="p1", goal_id="g", requirement="r", work_dir="/tmp", status="executing")
    plan.steps = [
        PlanStep(
            step_id="s1", index=0, instruction="old", key="s1", status="skipped",
            failure_hold={"kind": "environment", "failure_id": "f-1"},
        ),
        PlanStep(step_id="s2", index=1, instruction="new", key="s2", status="pending"),
    ]
    assert _reported_status(plan) == "executing"


def test_chat_replan_clears_failure_holds_and_unblocks_waiting_user(
    agent_db: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from looper.agents import failure_handling

    cancel_task = AsyncMock()
    monkeypatch.setattr(failure_handling, "get_service", lambda: SimpleNamespace(cancel_task=cancel_task))

    async def run() -> None:
        bus = MessageBus(runtime_root=tmp_path)
        published: list[MessageEnvelope] = []

        async def record(envelope: MessageEnvelope) -> None:
            published.append(envelope)

        bus.publish = record  # type: ignore[method-assign]
        planner = PlannerAgent(task_id="t-replan", runtime_root=tmp_path)
        planner._bus = bus
        held_drop = PlanStep(
            step_id="step-drop", index=0, instruction="broken", key="s1", status="failed",
            failure_hold={"kind": "environment", "failure_id": "f-drop"},
            failure_retry={"count": 1},
        )
        held_keep = PlanStep(
            step_id="step-keep", index=1, instruction="old s2", key="s2", status="failed",
            worker_id="w-old", result={"status": "failed"},
            failure_hold={"kind": "breaker", "failure_id": "f-keep"},
            failure_retry={"count": 2},
        )
        plan = TaskPlan(plan_id="p1", goal_id="g", requirement="r", work_dir="/tmp", status="executing")
        plan.steps = [held_drop, held_keep]
        planner._plan = plan
        assert _reported_status(plan) == "waiting_user"

        dispatch = AsyncMock()
        planner._dispatch_ready = dispatch  # type: ignore[method-assign]
        reply = ChatReply(
            reply="Replanned around the failure",
            action=ChatAction.REPLAN,
            step="",
            text="",
            steps=(
                StepSpec(id="s2", instruction="fixed s2", acceptance_criteria=(), depends_on=(), review=False),
                StepSpec(id="s3", instruction="new s3", acceptance_criteria=(), depends_on=(), review=False),
            ),
        )
        await planner._chat_replan(plan, reply, "chat")

        cancel_task.assert_awaited_once_with(
            "t-replan", step_ids=["step-drop", "step-keep"], reason="replan replaced execution",
        )
        assert held_drop.status == "skipped"
        assert held_drop.failure_hold is None and held_drop.failure_retry is None
        assert held_keep.status == "pending"
        assert held_keep.failure_hold is None and held_keep.failure_retry is None
        assert held_keep.worker_id is None and held_keep.result is None
        assert _reported_status(plan) == "executing"
        status_reports = [e for e in published if e.message_type is MessageType.GOAL_STATUS]
        assert status_reports and status_reports[-1].payload["status"] == "executing"
        dispatch.assert_awaited_once_with(plan)
        await bus.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("via_chat", [True, False])
def test_replan_cancels_active_consulting_checkpoints_for_dropped_and_replaced_steps(
    agent_db: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, via_chat: bool,
) -> None:
    from looper.agents import advisor

    expired: list[tuple[int, str]] = []

    async def fake_expire(spawn_id: int, *, failure: str = "timeout", detail: str = "") -> None:
        expired.append((spawn_id, failure))

    monkeypatch.setattr(advisor, "expire", fake_expire)

    async def run() -> None:
        bus = MessageBus(runtime_root=tmp_path)
        planner = PlannerAgent(task_id="t-consult", runtime_root=tmp_path)
        planner._bus = bus
        decided = PlanStep(step_id="step-0", index=0, instruction="done", key="s0", status="verified", worker_id="w0")
        dropped_step = PlanStep(step_id="step-drop", index=1, instruction="old drop", key="s1", status="consulting")
        replaced_step = PlanStep(step_id="step-keep", index=2, instruction="old keep", key="s2", status="consulting")
        plan = TaskPlan(plan_id="p1", goal_id="g", requirement="r", work_dir="/tmp", status="executing")
        plan.steps = [decided, dropped_step, replaced_step]
        planner._plan = plan
        planner._checkpointed = {"step-drop", "step-keep"}

        gate = asyncio.Event()
        task_drop = asyncio.create_task(gate.wait())
        task_keep = asyncio.create_task(gate.wait())
        c_drop = _Consult(step_id="step-drop", context=None, report=[], checkpoint=True, spawn_id=101, task=task_drop)
        c_keep = _Consult(step_id="step-keep", context=None, report=[], checkpoint=True, spawn_id=102, task=task_keep)
        planner._consults = {101: c_drop, 102: c_keep}

        dispatch = AsyncMock()
        planner._dispatch_ready = dispatch  # type: ignore[method-assign]
        specs = (StepSpec(id="s2", instruction="new keep", acceptance_criteria=(), depends_on=(), review=False),)
        try:
            if via_chat:
                await planner._chat_replan(
                    plan,
                    ChatReply(reply="replan", action=ChatAction.REPLAN, step="", text="", steps=specs),
                    "chat",
                )
            else:
                await planner._replan(plan, specs, decided, "change course")

            assert task_drop.cancelled()
            assert task_keep.cancelled()
            assert planner._consults == {}
            assert planner._checkpointed == set()
            assert dropped_step.status == "skipped"
            assert replaced_step.status == "pending"
            assert replaced_step.instruction == "new keep"
            assert sorted(expired) == [(101, "withdrawn"), (102, "withdrawn")]

            # A late advice event for either cancelled consult must be a no-op (no zombie dispatch).
            c_drop.outcome = object()
            c_keep.outcome = object()
            await planner._consult_event(101)
            await planner._consult_event(102)
            assert dropped_step.status == "skipped"
            assert replaced_step.status == "pending"
        finally:
            gate.set()
            await asyncio.gather(task_drop, task_keep, return_exceptions=True)
            await bus.shutdown()

    asyncio.run(run())


# --- 6. ConsultService task-scoped cancellation & teardown ordering ---


def test_consult_service_cancel_task_cancels_queued_and_in_flight_without_affecting_other_tasks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Cancelling a task's consults before freeing its WorkerPool slot prevents a queued consult
    from waking up and spawning when the running worker exits, while leaving other tasks intact."""
    from looper.db import room as db_room, steps as db_steps

    async def run() -> None:
        pool = WorkerPool(config=WorkerConfig(), runtime_root=tmp_path)
        monkeypatch.setattr(worker_module, "load_task_limit", AsyncMock(return_value=1))
        monkeypatch.setattr(pool, "_project_id", AsyncMock(return_value="proj-1"))

        rows: dict[int, dict[str, Any]] = {
            1: {"id": 1, "task_id": "task-a", "seat": "worker@s1", "state": "queued", "questions": [1]},
            2: {"id": 2, "task_id": "task-a", "seat": "worker@s1", "state": "queued", "questions": [2]},
            3: {"id": 3, "task_id": "task-b", "seat": "worker@s1", "state": "queued", "questions": [3]},
        }
        started_consults: list[int] = []
        moved: list[tuple[int, str, dict[str, Any]]] = []
        task_b_running = asyncio.Event()
        release_task_b = asyncio.Event()

        async def get_consult(cid: int) -> dict[str, Any] | None:
            return rows.get(cid)

        async def consults_for(tid: str) -> list[dict[str, Any]]:
            return [r for r in rows.values() if r["task_id"] == tid]

        async def start_consult(cid: int, *, consult_run: str) -> tuple[dict[str, Any], Any]:
            started_consults.append(cid)
            rows[cid]["state"] = "running"
            return rows[cid], db_room.ConsultStart.STARTED

        async def move_consult(cid: int, state: str, *, expect: Any, **columns: Any) -> dict[str, Any] | None:
            row = rows.get(cid)
            if row is None or row["state"] not in expect:
                return None
            row["state"] = state
            moved.append((cid, state, columns))
            return row

        monkeypatch.setattr(db_room, "get_consult", get_consult)
        monkeypatch.setattr(db_room, "consults", consults_for)
        monkeypatch.setattr(db_room, "start_consult", start_consult)
        monkeypatch.setattr(db_room, "move_consult", move_consult)
        monkeypatch.setattr(
            db_tasks,
            "get_task",
            AsyncMock(side_effect=lambda tid, **k: {"id": tid, "status": "executing", "project_id": "proj-1"}),
        )
        monkeypatch.setattr(
            db_steps,
            "list_steps",
            AsyncMock(return_value=[{"id": "step-1", "step_key": "s1", "role_key": None}]),
        )

        service = ConsultService(room=SimpleNamespace(), worker_pool=pool, runtime_root=tmp_path)
        service._recovered = True

        async def fake_consult(consult_id: int, task_id: str, *args: Any) -> None:
            if task_id == "task-b":
                task_b_running.set()
                await release_task_b.wait()

        service._consult = fake_consult  # type: ignore[method-assign]

        # Occupy task-a's only worker slot so consult #1 queues waiting on slot_for().
        worker_a = WorkerProcess(
            worker_id="w-a", task_id="step-1", plan_id="p1",
            role=AgentType.WORKER, parent_task_id="task-a", step="s1",
        )
        slot_ready = asyncio.Event()
        release_worker_a = asyncio.Event()

        async def hold_slot() -> None:
            async with pool.slot_for(worker_a):
                slot_ready.set()
                await release_worker_a.wait()

        holder = asyncio.create_task(hold_slot())
        try:
            await asyncio.wait_for(slot_ready.wait(), timeout=2)
            service._start(1)
            service._start(3)
            await asyncio.wait_for(task_b_running.wait(), timeout=2)
            # Let consult #1 reach slot_for() waiter queue.
            await asyncio.sleep(0.05)
            assert "task-a" in service._by_task and len(service._by_task["task-a"]) == 1
            assert started_consults == [3]

            # Cancel task-a consults BEFORE freeing task-a's worker slot.
            await service.cancel_task("task-a")
            release_worker_a.set()
            await asyncio.wait_for(holder, timeout=2)
            await asyncio.sleep(0.05)

            # Neither consult #1 (queued waiter) nor consult #2 (next in DB) ever spawned!
            assert started_consults == [3]
            assert rows[1]["state"] == "failed"
            assert rows[2]["state"] == "failed"
            assert "task-a" not in service._by_task
            # task-b's in-flight consult was untouched.
            assert "task-b" in service._by_task and rows[3]["state"] == "running"
        finally:
            release_worker_a.set()
            release_task_b.set()
            await asyncio.gather(holder, return_exceptions=True)
            await service.stop()

    asyncio.run(run())


def test_consult_service_start_keeps_one_arg_signature_for_monkeypatched_callers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Monkeypatching service._start = held.append and later calling start(held[0]) tracks _by_task."""
    from looper.agents.room import Member, MemberKind, Presence
    from looper.db import projects as db_projects, room as db_room, steps as db_steps

    async def run() -> None:
        pool = WorkerPool(config=WorkerConfig(), runtime_root=tmp_path)
        monkeypatch.setattr(worker_module, "load_task_limit", AsyncMock(return_value=1))
        monkeypatch.setattr(pool, "_project_id", AsyncMock(return_value="proj-1"))

        row = {"id": 42, "task_id": "task-patch", "seat": "worker@s1", "state": "queued", "questions": [7]}
        monkeypatch.setattr(
            db_tasks, "get_task",
            AsyncMock(return_value={"id": "task-patch", "status": "executing", "project_id": "proj-1"}),
        )
        monkeypatch.setattr(db_projects, "get_project", AsyncMock(return_value=None))
        monkeypatch.setattr(
            db_steps, "list_steps",
            AsyncMock(return_value=[{"id": "step-1", "step_key": "s1", "worker_id": "w-1", "role_key": None}]),
        )
        monkeypatch.setattr(
            db_room, "latest_run",
            AsyncMock(return_value={
                "id": 9, "status": "completed", "session_id": "sess-1",
                "metadata": {"profile": {"runtime": {"type": "claude-code"}}},
            }),
        )
        monkeypatch.setattr(db_room, "admit_consult", AsyncMock(return_value=(row, True)))
        monkeypatch.setattr(db_room, "get_consult", AsyncMock(return_value=row))
        monkeypatch.setattr(db_room, "consults", AsyncMock(return_value=[row]))
        monkeypatch.setattr(
            db_room, "start_consult",
            AsyncMock(return_value=(row, db_room.ConsultStart.STARTED)),
        )
        monkeypatch.setattr(db_room, "move_consult", AsyncMock(return_value=row))

        service = ConsultService(room=SimpleNamespace(), worker_pool=pool, runtime_root=tmp_path)
        service._recovered = True
        started = asyncio.Event()
        release = asyncio.Event()

        async def fake_consult(*args: Any) -> None:
            started.set()
            await release.wait()

        service._consult = fake_consult  # type: ignore[method-assign]
        orig_start = service._start
        held: list[int] = []
        service._start = held.append  # type: ignore[method-assign]

        member = Member(
            seat="worker@s1", role="worker", step_key="s1", step_status="verified",
            kind=MemberKind.WORK, presence=Presence.OFFLINE,
        )
        reason = await service.ask("task-patch", member, {"id": 7})
        assert reason is None
        assert held == [42]

        service._start = orig_start  # type: ignore[method-assign]
        orig_start(held[0])
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            assert "task-patch" in service._by_task and len(service._by_task["task-patch"]) == 1
            await service.cancel_task("task-patch")
            assert "task-patch" not in service._by_task
        finally:
            release.set()
            await service.stop()

    asyncio.run(run())


def test_planner_teardown_cancels_room_consults_before_killing_workers(
    agent_db: Any, tmp_path: Path,
) -> None:
    """PlannerAgent.stop and _stop_at_budget must cancel task consults BEFORE freeing worker slots."""

    async def run() -> None:
        for mode in ("stop", "budget"):
            events: list[str] = []
            bus = MessageBus(runtime_root=tmp_path)
            consults = SimpleNamespace(cancel_task=AsyncMock(side_effect=lambda tid: events.append(f"cancel:{tid}")))
            ops = SimpleNamespace(room=SimpleNamespace(consults=consults), revoke_task=Mock())
            planner = PlannerAgent(task_id=f"t-{mode}", runtime_root=tmp_path, ops=ops)
            planner._bus = bus
            planner._plan = TaskPlan(
                plan_id="p1", goal_id="g", requirement="r", work_dir="/tmp", status="executing",
            )
            planner._kill_running_workers = AsyncMock(  # type: ignore[method-assign]
                side_effect=lambda: events.append("kill_workers"),
            )
            planner._fail_plan = AsyncMock()  # type: ignore[method-assign]
            try:
                if mode == "stop":
                    await planner.stop()
                else:
                    await planner._stop_at_budget(planner._plan, 10.0, 5.0)
                assert events == [f"cancel:t-{mode}", "kill_workers"]
            finally:
                await bus.shutdown()

    asyncio.run(run())


def test_assign_task_unregisters_planner_and_fails_task_when_planner_start_raises(
    agent_db: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """When PlannerAgent.start() raises, TaskRouter removes the Planner, stops it, and fails the task (#2337)."""

    async def run() -> None:
        bus = MessageBus(runtime_root=tmp_path)
        router = TaskRouter(runtime_root=tmp_path)
        router._bus = bus
        task = Task(
            task_id="task-bad-start",
            goal_id="goal-bad",
            requirement="Start task",
            work_dir=str(tmp_path),
            project_id="proj-1",
            status="pending",
            run_no=1,
        )
        router._tasks[task.task_id] = task
        stop_mock = AsyncMock()
        monkeypatch.setattr(PlannerAgent, "start", AsyncMock(side_effect=ValueError("run_no must be positive")))
        monkeypatch.setattr(PlannerAgent, "stop", stop_mock)

        envelope = MessageEnvelope.create(
            source=TASK_ROUTER_ADDRESS,
            target=TASK_ROUTER_ADDRESS,
            message_type=MessageType.TASK_REQUEST,
            payload={"requirement": task.requirement, "goal_id": task.goal_id, "work_dir": task.work_dir},
        )
        try:
            await router._assign_task(task, envelope)
            assert not router.has_planner(task.task_id)
            assert task.planner_id is None
            assert task.status == "failed"
            stop_mock.assert_awaited_once()
            agent_db.update_task_status.assert_awaited()
            assert any(
                call.args[:2] == (task.task_id, "failed")
                for call in agent_db.update_task_status.await_args_list
            )
            manager_msg = bus.get_queue("manager").get_nowait()
            assert manager_msg.payload["status"] == "failed"
            assert "run_no must be positive" in manager_msg.payload["summary"]
        finally:
            await bus.shutdown()

    asyncio.run(run())
