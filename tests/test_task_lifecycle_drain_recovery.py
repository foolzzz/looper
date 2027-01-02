"""Unit tests for drain wiring, run-scoped stop/restart isolation, single-coordinator recovery,
Planner stop persistence, atomic employee draft starts, startup orphan recovery, and interleaved draft edits."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import drain as drain_mod
from looper.agents import projects as projects_mod
from looper.agents import serve as serve_mod
from looper.agents import service as service_mod
from looper.agents.bus import MessageBus
from looper.agents.message import (
    STOP_RUN_NO,
    TASK_ROUTER_ADDRESS,
    AgentAddress,
    MessageEnvelope,
    MessageType,
)
from looper.agents.tiers.task import Task, TaskRouter
from looper.db import task_changes as db_task_changes
from looper.db import tasks as db_tasks


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


# ---------------------------------------------------------------------------
# 1. Drain wiring for LiveWorkerPool and TaskManagerPool
# ---------------------------------------------------------------------------


def test_drain_wiring_blocks_on_live_worker_and_task_manager_hooks() -> None:
    drain = drain_mod.DrainState()

    class _PoolWithHook:
        def __init__(self, payload: dict[str, Any]) -> None:
            self.payload = payload
            self.drain_state: Any = None

        def set_drain_state(self, state: Any) -> None:
            self.drain_state = state

        def drain_snapshot(self) -> dict[str, Any]:
            return dict(self.payload)

    live_pool = _PoolWithHook({"live_workers": ["disp-1"]})
    tm_pool = _PoolWithHook({"task_manager_turns": ["task-1"]})

    serve_mod._wire_pool_drain(drain, live_pool, serve_mod._live_workers_drain_snapshot)
    serve_mod._wire_pool_drain(drain, tm_pool, serve_mod._task_managers_drain_snapshot)

    assert live_pool.drain_state is drain
    assert tm_pool.drain_state is drain

    snap = drain.begin(drain_mod.DrainScope.RUNS, timeout_seconds=60)
    assert snap["phase"] == "draining"
    assert snap["waiting"]["live_workers"] == ["disp-1"]
    assert snap["waiting"]["task_manager_turns"] == ["task-1"]

    blockers = service_mod._drain_blockers(snap, include_keepable=True)
    assert blockers["live_workers"] == ["disp-1"]
    assert blockers["task_manager_turns"] == ["task-1"]

    # Clearing only task manager still leaves live worker blocking.
    tm_pool.payload = {}
    assert drain.snapshot()["phase"] == "draining"

    # Clearing both transitions to drained.
    live_pool.payload = {}
    assert drain.snapshot()["phase"] == "drained"


def test_drain_wiring_fallback_detects_active_live_worker_and_task_manager() -> None:
    drain = drain_mod.DrainState()

    live_handle = SimpleNamespace(
        dispatch_id="disp-9",
        task_id="task-9",
        seat_key="coder-1",
        role_key="coder",
        role_kind="worker",
        state="working",
        turn_task=None,
        pending_prompts=[],
    )
    fake_live_pool = SimpleNamespace(_handles={"disp-9": live_handle})
    fake_tm_pool = SimpleNamespace(
        _active={"task-tm": object()},
        _pending=[],
        agents={},
    )

    serve_mod._wire_pool_drain(drain, fake_live_pool, serve_mod._live_workers_drain_snapshot)
    serve_mod._wire_pool_drain(drain, fake_tm_pool, serve_mod._task_managers_drain_snapshot)

    snap = drain.begin(drain_mod.DrainScope.RUNS, timeout_seconds=60)
    assert snap["phase"] == "draining"
    assert len(snap["waiting"]["runs"]) == 1
    assert snap["waiting"]["runs"][0]["worker_id"] == "disp-9"
    assert snap["waiting"]["runs"][0]["keepable"] is False
    assert snap["waiting"]["manager_turns"] == ["task-manager-task-tm"]

    live_handle.state = "idle"
    fake_tm_pool._active.clear()
    assert drain.snapshot()["phase"] == "drained"


# ---------------------------------------------------------------------------
# 2. Employee stop/cancel run_no isolation & inflight stop barrier
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_stale_employee_stop_cannot_overwrite_restarted_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    state: dict[str, Any] = {
        "id": "task-1",
        "status": "executing",
        "run_no": 1,
        "coordinator_mode": "employee",
        "coordinator_session_key": "task:task-1",
        "manager_id": "manager",
        "work_dir": "/tmp/work",
    }
    stop_entered = asyncio.Event()
    release_stop = asyncio.Event()
    ended_calls: list[tuple[str, int | None]] = []
    scheduler_ended: list[tuple[str, str]] = []

    async def fake_get_task(task_id: str, **kwargs: Any) -> dict[str, Any] | None:
        return dict(state) if task_id == "task-1" else None

    async def fake_claim_stop(
        task_id: str, *, expected_run_no: int | None = None, allowed_statuses: Any = (), pool: Any = None,
    ) -> dict[str, Any] | None:
        if state["status"] in allowed_statuses and state["status"] != "stopping":
            if expected_run_no is None or state["run_no"] == expected_run_no:
                state["status"] = "stopping"
                return dict(state)
        return None

    async def fake_update_status(
        task_id: str, status: str, *, notify: bool = True, expected_run_no: int | None = None, **kwargs: Any,
    ) -> bool:
        if expected_run_no is not None and state["run_no"] != expected_run_no:
            return False
        state["status"] = status
        return True

    async def fake_task_ended(task_id: str, *, run_no: int | None = None) -> None:
        ended_calls.append((task_id, run_no))

    class _FakeLW:
        def cancel_pending_wakes(self, task_id: str) -> None:
            pass

        async def stop_coordinator(self, manager_id: str, coord_key: str, *, via: str = "") -> None:
            pass

        async def stop_workers(self, *, task_id: str, action: str = "release", run_no: int | None = None) -> None:
            stop_entered.set()
            await release_stop.wait()

    class _FakeSched:
        async def task_ended(self, task_id: str, status: str) -> None:
            scheduler_ended.append((task_id, status))

    monkeypatch.setattr(db_tasks, "get_task", fake_get_task)
    monkeypatch.setattr(db_tasks, "claim_task_stop", fake_claim_stop)
    monkeypatch.setattr(db_tasks, "update_task_status", fake_update_status)
    monkeypatch.setattr(db_tasks, "_task_ended", fake_task_ended)
    monkeypatch.setattr(projects_mod, "_record_employee_task_activity", AsyncMock())

    bus = MessageBus(tmp_path)
    source = AgentAddress("manager", "manager")
    lw = _FakeLW()
    sched = _FakeSched()

    stop_a = asyncio.create_task(
        projects_mod.control_task(
            "task-1", "stop", bus, source, expected_run_no=1, live_workers=lw, scheduler=sched,
        )
    )
    await stop_entered.wait()

    # Concurrent second stop on run 1 is rejected because A already claimed stopping.
    with pytest.raises(projects_mod.RequestError) as exc_b:
        await projects_mod.control_task(
            "task-1", "stop", bus, source, expected_run_no=1, live_workers=lw, scheduler=sched,
        )
    assert exc_b.value.status == projects_mod.HTTP_409

    # Simulate an external restart advancing the task to run 2 executing before A resumes.
    state["run_no"] = 2
    state["status"] = "executing"
    release_stop.set()

    with pytest.raises(projects_mod.TaskRunChanged) as exc_a:
        await stop_a
    assert exc_a.value.code == "task_run_changed"
    assert exc_a.value.details == {"current_run_no": 2}
    assert state["run_no"] == 2
    assert state["status"] == "executing"
    assert ended_calls == []
    assert scheduler_ended == []


@pytest.mark.anyio
async def test_employee_restart_waits_for_inflight_stop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    state: dict[str, Any] = {
        "id": "task-wait",
        "status": "executing",
        "run_no": 1,
        "coordinator_mode": "employee",
        "coordinator_session_key": "task:task-wait",
        "manager_id": "manager",
        "work_dir": "/tmp/work",
        "title": "Test",
        "requirement": "Do work",
    }
    order: list[str] = []
    stop_in_progress = asyncio.Event()
    allow_stop_finish = asyncio.Event()

    async def fake_get_task(task_id: str, **kwargs: Any) -> dict[str, Any] | None:
        return dict(state)

    async def fake_claim_stop(task_id: str, **kwargs: Any) -> dict[str, Any] | None:
        state["status"] = "stopping"
        return dict(state)

    async def fake_update_status(task_id: str, status: str, **kwargs: Any) -> bool:
        order.append(f"stop_persisted:{status}")
        state["status"] = status
        return True

    async def fake_reset(task_id: str, **kwargs: Any) -> bool:
        order.append(f"restart_claimed:from={kwargs.get('expected_status')}")
        if state["status"] != kwargs.get("expected_status"):
            return False
        state["status"] = kwargs["status"]
        state["run_no"] += 1
        return True

    class _FakeLW:
        def __init__(self) -> None:
            self.started_calls: list[tuple[str, int | None]] = []

        def cancel_pending_wakes(self, task_id: str) -> None:
            pass

        async def stop_coordinator(self, manager_id: str, coord_key: str, *, via: str = "") -> None:
            pass

        async def stop_workers(self, *, task_id: str, action: str = "release", run_no: int | None = None) -> None:
            if not stop_in_progress.is_set():
                stop_in_progress.set()
                await allow_stop_finish.wait()

        async def on_task_started(self, task_id: str, *, run_no: int | None = None) -> None:
            self.started_calls.append((task_id, run_no))

    monkeypatch.setattr(db_tasks, "get_task", fake_get_task)
    monkeypatch.setattr(db_tasks, "claim_task_stop", fake_claim_stop)
    monkeypatch.setattr(db_tasks, "update_task_status", fake_update_status)
    monkeypatch.setattr(db_tasks, "reset_task_for_restart", fake_reset)
    monkeypatch.setattr(db_tasks, "_task_ended", AsyncMock())
    monkeypatch.setattr(projects_mod, "_record_employee_task_activity", AsyncMock())
    monkeypatch.setattr(projects_mod, "_wake_employee_coordinator", AsyncMock())

    bus = MessageBus(tmp_path)
    source = AgentAddress("manager", "manager")
    lw = _FakeLW()

    stop_task = asyncio.create_task(
        projects_mod.control_task("task-wait", "stop", bus, source, expected_run_no=1, live_workers=lw)
    )
    await stop_in_progress.wait()

    # Pre-set status as stopped to simulate a restart entering right while stop is still finishing.
    state["status"] = "stopped"
    restart_task = asyncio.create_task(
        projects_mod.control_task("task-wait", "restart", bus, source, live_workers=lw)
    )
    await asyncio.sleep(0.02)
    assert not restart_task.done()

    allow_stop_finish.set()
    await asyncio.gather(stop_task, restart_task)

    assert order == ["stop_persisted:stopped", "restart_claimed:from=stopped"]
    assert lw.started_calls == [("task-wait", 2)]


@pytest.mark.anyio
async def test_check_task_control_cancel_validates_expected_run_no(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        db_tasks,
        "get_task",
        AsyncMock(return_value={"id": "t-cancel", "status": "executing", "run_no": 3}),
    )
    with pytest.raises(projects_mod.TaskRunChanged) as exc:
        await projects_mod.check_task_control("t-cancel", "cancel", expected_run_no=2)
    assert exc.value.code == "task_run_changed"
    assert exc.value.details == {"current_run_no": 3}


# ---------------------------------------------------------------------------
# 3. Run-scoped task_ended listener compatibility
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_task_ended_listeners_pass_run_no_when_supported(monkeypatch: pytest.MonkeyPatch) -> None:
    legacy_calls: list[str] = []
    run_scoped_calls: list[tuple[str, int | None]] = []

    async def legacy_listener(task_id: str) -> None:
        legacy_calls.append(task_id)

    async def run_scoped_listener(task_id: str, *, run_no: int | None = None) -> None:
        run_scoped_calls.append((task_id, run_no))

    monkeypatch.setattr(db_tasks, "task_ended_listeners", [legacy_listener, run_scoped_listener])
    await db_tasks._task_ended("task-42", run_no=4)

    assert legacy_calls == ["task-42"]
    assert run_scoped_calls == [("task-42", 4)]


# ---------------------------------------------------------------------------
# 4. Single-coordinator recovery & atomic employee migration
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_resume_left_running_keeps_employee_and_planner_mutually_exclusive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resumed: list[str] = []
    started: list[str] = []
    woken: list[str] = []

    class _FakeRouter:
        async def resume_tasks(self, ids: list[str]) -> None:
            resumed.extend(ids)

        async def start_tasks(self, ids: list[str]) -> None:
            started.extend(ids)

    async def fake_wake(live_workers: Any, ids: list[str]) -> None:
        woken.extend(ids)

    monkeypatch.setattr(serve_mod, "wake_left_running_employee_tasks", fake_wake)

    overlapping = serve_mod.LeftRunning(
        resumable=["task-shared", "task-planner"],
        starting=["task-shared", "task-planner", "task-pending"],
        employee=["task-shared", "task-emp"],
    )
    await serve_mod.resume_left_running(_FakeRouter(), overlapping, live_workers=object())

    assert resumed == ["task-planner"]
    assert started == ["task-pending"]
    assert woken == ["task-shared", "task-emp"]


@pytest.mark.anyio
async def test_task_router_skips_employee_mode_and_mismatched_run_on_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    router = TaskRouter(runtime_root=None)  # type: ignore[arg-type]
    router._start = AsyncMock()  # type: ignore[method-assign]

    monkeypatch.setattr(
        db_tasks,
        "get_task",
        AsyncMock(return_value={
            "id": "task-emp",
            "status": "executing",
            "run_no": 2,
            "coordinator_mode": "employee",
            "completed_at": None,
        }),
    )
    await router._resume_task("task-emp")
    await router._start_task("task-emp")
    router._start.assert_not_awaited()

    monkeypatch.setattr(
        db_tasks,
        "get_task",
        AsyncMock(return_value={
            "id": "task-stale",
            "status": "executing",
            "run_no": 3,
            "coordinator_mode": "planner",
            "completed_at": None,
        }),
    )
    await router._resume_task("task-stale", expected_run_no=2)
    router._start.assert_not_awaited()


@pytest.mark.anyio
async def test_legacy_planner_restart_to_employee_migrates_atomically(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    reset_kwargs: dict[str, Any] = {}

    async def fake_reset(
        task_id: str,
        *,
        coordinator_mode: str | None = None,
        coordinator_session_key: str | None = None,
        **kwargs: Any,
    ) -> bool:
        reset_kwargs.update(kwargs)
        reset_kwargs["coordinator_mode"] = coordinator_mode
        reset_kwargs["coordinator_session_key"] = coordinator_session_key
        return True

    from looper.agents import live_workers as lw_mod
    from looper.db import live_workers as db_lw_mod

    set_coord = AsyncMock()
    monkeypatch.setattr(lw_mod, "default_coordinator_mode", AsyncMock(return_value="employee"))
    monkeypatch.setattr(db_lw_mod, "set_task_coordinator", set_coord)
    monkeypatch.setattr(
        db_tasks,
        "get_task",
        AsyncMock(return_value={
            "id": "task-legacy",
            "status": "stopped",
            "run_no": 1,
            "coordinator_mode": "planner",
            "workflow": None,
            "work_dir": "/tmp/work",
            "manager_id": "manager",
        }),
    )
    monkeypatch.setattr(db_tasks, "reset_task_for_restart", fake_reset)
    monkeypatch.setattr(projects_mod, "_record_employee_task_activity", AsyncMock())
    monkeypatch.setattr(projects_mod, "_wake_employee_coordinator", AsyncMock())

    started_calls: list[tuple[str, int | None]] = []

    async def _on_task_started(task_id: str, *, run_no: int | None = None) -> None:
        started_calls.append((task_id, run_no))

    lw = SimpleNamespace(
        cancel_pending_wakes=lambda tid: None,
        stop_coordinator=AsyncMock(),
        stop_workers=AsyncMock(),
        on_task_started=_on_task_started,
    )
    await projects_mod.control_task(
        "task-legacy", "restart", MessageBus(tmp_path), AgentAddress("manager", "manager"), live_workers=lw,
    )

    assert reset_kwargs["coordinator_mode"] == "employee"
    assert reset_kwargs["coordinator_session_key"]
    set_coord.assert_awaited_once()
    assert started_calls == [("task-legacy", 2)]


# ---------------------------------------------------------------------------
# 5. Planner stop persistence retries and error reporting
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("in_memory", [True, False])
async def test_planner_stop_persistence_failure_reports_error_without_task_ended(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    in_memory: bool,
) -> None:
    bus = MessageBus(tmp_path)
    router = TaskRouter(runtime_root=None)  # type: ignore[arg-type]
    router._bus = bus
    router._stop_note = AsyncMock(return_value="stopped by user")  # type: ignore[method-assign]
    router._clear_network_pause = AsyncMock()  # type: ignore[method-assign]
    router._clear_failure_holds = AsyncMock()  # type: ignore[method-assign]
    router._cancel_room_consults = AsyncMock()  # type: ignore[method-assign]
    router._revoke_send_authorization = AsyncMock()  # type: ignore[method-assign]
    router._task_ended = AsyncMock()  # type: ignore[method-assign]

    planner_stopped = False
    if in_memory:
        task = Task(
            task_id="task-p1",
            requirement="req",
            goal_id="g1",
            work_dir="/tmp/work",
            project_id="proj-1",
            status="executing",
            run_no=1,
        )
        router._tasks["task-p1"] = task

        class _FakePlanner:
            agent_address = AgentAddress("planner", "planner-task-p1")

            async def stop(self) -> None:
                nonlocal planner_stopped
                planner_stopped = True

        router._planners["task-p1"] = _FakePlanner()  # type: ignore[assignment]

    from looper.agents import attempts, cost_guard

    monkeypatch.setattr(cost_guard, "release_queued", AsyncMock())
    monkeypatch.setattr(attempts, "close_attempts", AsyncMock())
    monkeypatch.setattr(attempts, "record_outcome", AsyncMock())
    monkeypatch.setattr(
        db_tasks,
        "get_task",
        AsyncMock(return_value={"id": "task-p1", "status": "executing", "run_no": 1}),
    )
    update_mock = AsyncMock(side_effect=OSError("db unreachable"))
    monkeypatch.setattr(db_tasks, "update_task_status", update_mock)

    replies: list[dict[str, Any]] = []
    monkeypatch.setattr(bus, "reply", lambda env: replies.append(env.payload))

    env = MessageEnvelope.create(
        source=AgentAddress("manager", "manager"),
        target=TASK_ROUTER_ADDRESS,
        message_type=MessageType.TASK_STOP,
        payload={"task_id": "task-p1"},
        metadata={STOP_RUN_NO: 1, "reply_requested": True},
    )
    await router._handle_stop(env)

    assert update_mock.await_count == 3
    if in_memory:
        assert planner_stopped is True
        assert "task-p1" not in router._planners
    router._task_ended.assert_not_awaited()
    assert len(replies) == 1
    assert replies[0]["stopped"] is False
    assert replies[0]["persisted"] is False
    assert replies[0]["cleaned_up"] is True
    assert replies[0]["reason"] == "persist_failed"


@pytest.mark.anyio
async def test_control_task_raises_503_on_planner_stop_persist_failed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(
        db_tasks,
        "get_task",
        AsyncMock(return_value={"id": "task-p2", "status": "executing", "run_no": 1, "coordinator_mode": "planner"}),
    )
    bus = MessageBus(tmp_path)
    reply_env = MessageEnvelope.create(
        source=TASK_ROUTER_ADDRESS,
        target=AgentAddress("manager", "manager"),
        message_type=MessageType.TASK_STOP,
        payload={"task_id": "task-p2", "stopped": False, "persisted": False, "reason": "persist_failed", "error": "disk full"},
    )
    monkeypatch.setattr(bus, "request", AsyncMock(return_value=reply_env))
    router = SimpleNamespace(_running=True)

    with pytest.raises(projects_mod.RequestError) as exc:
        await projects_mod.control_task(
            "task-p2", "stop", bus, AgentAddress("manager", "manager"), task_router=router,
        )
    assert exc.value.status == projects_mod.HTTP_503


# ---------------------------------------------------------------------------
# 6. Concurrent draft start in employee mode
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_concurrent_employee_draft_start_only_one_winner(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    task_row: dict[str, Any] = {
        "id": "draft-1",
        "project_id": "proj-1",
        "status": db_tasks.DRAFT,
        "requirement": "Ship it",
        "work_dir": "/tmp/work",
        "coordinator_mode": "employee",
        "coordinator_session_key": "task:draft-1",
        "manager_id": "manager",
        "run_no": 1,
    }
    claimed_once = False
    both_read = asyncio.Event()
    readers = 0

    async def fake_get_task(task_id: str, **kwargs: Any) -> dict[str, Any] | None:
        nonlocal readers
        readers += 1
        snap = dict(task_row)
        if readers == 2:
            both_read.set()
        if readers <= 2:
            await both_read.wait()
        return snap

    async def fake_claim(task_id: str, *, coordinator_session_key: str, pool: Any = None) -> dict[str, Any] | None:
        nonlocal claimed_once
        if claimed_once:
            return None
        claimed_once = True
        task_row["status"] = "executing"
        return dict(task_row)

    stop_workers = AsyncMock()
    wake = AsyncMock()
    lw = SimpleNamespace(
        cancel_pending_wakes=lambda tid: None,
        stop_coordinator=AsyncMock(),
        stop_workers=stop_workers,
        on_task_started=AsyncMock(),
    )

    monkeypatch.setattr(db_tasks, "get_task", fake_get_task)
    monkeypatch.setattr(db_tasks, "claim_employee_task_start", fake_claim)
    monkeypatch.setattr(projects_mod, "_record_employee_task_activity", AsyncMock())
    monkeypatch.setattr(projects_mod, "_wake_employee_coordinator", wake)
    monkeypatch.setattr(projects_mod.db_ledger, "register_task", AsyncMock())

    bus = MessageBus(tmp_path)
    source = AgentAddress("manager", "manager")

    results = await asyncio.gather(
        projects_mod.start_ready_task("draft-1", bus, source, live_workers=lw),
        projects_mod.start_ready_task("draft-1", bus, source, live_workers=lw),
        return_exceptions=True,
    )

    successes = [r for r in results if isinstance(r, dict)]
    errors = [r for r in results if isinstance(r, projects_mod.RequestError)]
    assert len(successes) == 1
    assert len(errors) == 1
    assert errors[0].status == projects_mod.HTTP_409
    assert stop_workers.await_count == 1
    assert wake.await_count == 1


# ---------------------------------------------------------------------------
# 7. Startup orphaned live-worker recovery retry & degraded status
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_startup_orphan_recovery_retries_and_reports_degraded() -> None:
    attempts = 0

    class _FlakyLW:
        async def recover_orphaned_on_startup(self) -> int:
            nonlocal attempts
            attempts += 1
            if attempts < 2:
                raise OSError("transient connection error")
            return 3

    flaky = _FlakyLW()
    ok_status = await serve_mod._recover_orphaned_live_workers_on_startup(
        flaky, max_attempts=3, retry_delays=(0.0, 0.0),
    )
    assert ok_status == {"ok": True, "released": 3, "attempts": 2, "error": None}
    assert getattr(flaky, "orphan_recovery_status") == ok_status

    recorded: list[dict[str, Any]] = []

    class _BrokenLW:
        def set_orphan_recovery_status(self, st: dict[str, Any]) -> None:
            recorded.append(st)

        async def recover_orphaned_on_startup(self) -> int:
            raise RuntimeError("db down")

    broken = _BrokenLW()
    bad_status = await serve_mod._recover_orphaned_live_workers_on_startup(
        broken, max_attempts=3, retry_delays=(0.0, 0.0),
    )
    assert bad_status["ok"] is False
    assert bad_status["attempts"] == 3
    assert "RuntimeError: db down" in str(bad_status["error"])
    assert recorded == [bad_status]
    assert getattr(broken, "orphan_recovery_status") == bad_status


# ---------------------------------------------------------------------------
# 8. Interleaved draft edit and task start
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_edit_requirement_rechecks_status_under_lock_and_keeps_undelivered() -> None:
    executed: list[tuple[str, tuple[Any, ...]]] = []

    class _FakeTx:
        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, *args: Any) -> None:
            return None

    class _FakeConn:
        def __init__(self, row: dict[str, Any]) -> None:
            self._row = row

        def transaction(self) -> _FakeTx:
            return _FakeTx()

        async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any]:
            return dict(self._row)

        async def fetchval(self, sql: str, *args: Any) -> int | None:
            return 1

        async def execute(self, sql: str, *args: Any) -> str:
            executed.append((sql, args))
            return "INSERT 0 1"

    class _FakeAcquire:
        def __init__(self, conn: _FakeConn) -> None:
            self._conn = conn

        async def __aenter__(self) -> _FakeConn:
            return self._conn

        async def __aexit__(self, *args: Any) -> None:
            return None

    class _FakePool:
        def __init__(self, row: dict[str, Any]) -> None:
            self._conn = _FakeConn(row)

        def acquire(self) -> _FakeAcquire:
            return _FakeAcquire(self._conn)

    # Caller believed the task was draft (delivered=True), but under FOR UPDATE it already started (pending).
    started_row = {
        "requirement": "old requirement",
        "created_at": datetime.now(timezone.utc),
        "status": "pending",
        "coordinator_mode": "planner",
        "coordinator_session_key": None,
        "run_no": 1,
    }
    outcome = await db_task_changes.edit_requirement(
        "task-race",
        "new requirement",
        via="web",
        delivered=True,
        editable_statuses=projects_mod.EDITABLE_STATUSES,
        unstarted_statuses=(db_tasks.READY, db_tasks.DRAFT),
        return_outcome=True,
        pool=_FakePool(started_row),  # type: ignore[arg-type]
    )
    assert isinstance(outcome, db_task_changes.RequirementEditOutcome)
    assert outcome.version == 2
    assert outcome.delivered is False
    assert outcome.status == "pending"

    insert_call = next(args for sql, args in executed if "INSERT INTO task_requirement_versions" in sql)
    assert insert_call[4] is False

    # If the task already ended before acquiring the lock, TaskNotEditable is raised.
    ended_row = {**started_row, "status": "completed"}
    with pytest.raises(db_task_changes.TaskNotEditable) as exc:
        await db_task_changes.edit_requirement(
            "task-race",
            "another requirement",
            via="web",
            delivered=True,
            editable_statuses=projects_mod.EDITABLE_STATUSES,
            return_outcome=True,
            pool=_FakePool(ended_row),  # type: ignore[arg-type]
        )
    assert exc.value.status == "completed"
