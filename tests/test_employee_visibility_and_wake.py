"""Tests for employee task visibility, activity/chat persistence, worker completion wake, stop, and overview."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from looper.agents.broadcast import Broadcaster
from looper.agents.live_workers import LiveWorkerPool, _LiveHandle
from looper.agents.message import MessageEnvelope, MessageType, channel_address, manager_address
from looper.agents.runtimes.live_session import LiveTurnResult
from looper.agents.tiers.manager import (
    LIVE_WORKERS_CONTRACT,
    ManagerAgent,
    _coordinator_task_id,
    _reply_route,
)
from looper.db import activity as db_activity


def test_coordinator_task_id_resolves_all_employee_sources():
    env_top = MessageEnvelope.create(
        source=channel_address("web", "channel-web"),
        target=manager_address("manager"),
        message_type=MessageType.USER_MESSAGE,
        payload={"text": "hi"},
        metadata={"task_id": "task-top"},
    )
    assert _coordinator_task_id(env_top) == "task-top"

    env_wake = MessageEnvelope.create(
        source=channel_address("web", "channel-web"),
        target=manager_address("manager"),
        message_type=MessageType.USER_MESSAGE,
        payload={"text": "hi"},
        metadata={"live_worker_wake": {"task_id": "task-wake", "reason": "worker_completed"}},
    )
    assert _coordinator_task_id(env_wake) == "task-wake"

    env_handoff = MessageEnvelope.create(
        source=channel_address("web", "channel-web"),
        target=manager_address("manager"),
        message_type=MessageType.USER_MESSAGE,
        payload={"text": "hi"},
        metadata={"delegated_handoff": {"task_id": "task-handoff"}},
    )
    assert _coordinator_task_id(env_handoff) == "task-handoff"

    env_skey = MessageEnvelope.create(
        source=channel_address("web", "channel-web"),
        target=manager_address("manager"),
        message_type=MessageType.USER_MESSAGE,
        payload={"text": "hi"},
        metadata={"target_session_key": "task:web:task-skey"},
    )
    assert _coordinator_task_id(env_skey) == "task-skey"

    env_session = MessageEnvelope.create(
        source=channel_address("web", "channel-web"),
        target=manager_address("manager"),
        message_type=MessageType.USER_MESSAGE,
        payload={"text": "hi"},
        metadata={},
    )
    assert _coordinator_task_id(env_session, SimpleNamespace(key="task:web:task-sess")) == "task-sess"


def test_reply_route_preserves_explicit_web_route_without_client_message_id():
    env = MessageEnvelope.create(
        source=channel_address("web", "channel-web"),
        target=manager_address("manager"),
        message_type=MessageType.USER_MESSAGE,
        payload={"text": "wake", "channel_context": {"session_id": "task:web:task-1", "task_id": "task-1"}},
        metadata={
            "origin_channel_id": "channel-web",
            "reply_route": {"session_id": "task-chat:task-1", "message_id": "emp-abc:reply"},
        },
    )
    route = _reply_route(env)
    assert route["reply_route"] == {"session_id": "task-chat:task-1", "message_id": "emp-abc:reply"}

    # Regular web chat with client_message_id still uses its client_message_id route.
    user_env = MessageEnvelope.create(
        source=channel_address("web", "channel-web"),
        target=manager_address("manager"),
        message_type=MessageType.USER_MESSAGE,
        payload={
            "text": "hello",
            "channel_context": {"session_id": "web-1", "client_message_id": "msg-42"},
        },
        metadata={"origin_channel_id": "channel-web"},
    )
    assert _reply_route(user_env)["reply_route"] == {"session_id": "web-1", "message_id": "msg-42:reply"}


def test_live_workers_contract_forbids_internal_schedule_and_requires_yield():
    assert "end your turn immediately" in LIVE_WORKERS_CONTRACT
    assert "schedule" in LIVE_WORKERS_CONTRACT


def test_wake_employee_coordinator_sets_task_id_and_task_chat_reply_route():
    from looper.agents.projects import _wake_employee_coordinator

    async def _run():
        published: list[MessageEnvelope] = []
        bus = SimpleNamespace(publish=AsyncMock(side_effect=lambda env: published.append(env)))
        task = {"id": "task-emp1", "manager_id": "manager", "title": "Check PR", "requirement": "Review PR", "work_dir": "/tmp/ws"}

        await _wake_employee_coordinator(bus, task, coord_key="task:web:task-emp1", reason="task_start")
        assert len(published) == 1
        env = published[0]
        assert env.metadata["task_id"] == "task-emp1"
        assert env.metadata["target_session_key"] == "task:web:task-emp1"
        assert env.metadata["reply_route"]["session_id"] == "task-chat:task-emp1"
        assert env.metadata["reply_route"]["message_id"].endswith(":reply")
        assert "Never call runtime built-in schedule" in env.payload["text"]

    asyncio.run(_run())


def test_live_worker_wake_coordinator_sets_task_id_and_reply_route():
    async def _run():
        published: list[MessageEnvelope] = []
        bus = SimpleNamespace(publish=AsyncMock(side_effect=lambda env: published.append(env)))
        pool = LiveWorkerPool(bus=bus)

        with patch(
            "looper.agents.live_workers.db_live_workers.get_task_coordinator",
            new=AsyncMock(return_value={
                "id": "task-emp2",
                "manager_id": "manager",
                "coordinator_mode": "employee",
                "coordinator_session_key": "task:web:task-emp2",
            }),
        ):
            ok = await pool.wake_coordinator("task-emp2", reason="worker_completed", summary="seat @rev_3 finished")
        assert ok is True
        assert len(published) == 1
        env = published[0]
        assert env.metadata["task_id"] == "task-emp2"
        assert env.metadata["reply_route"]["session_id"] == "task-chat:task-emp2"
        assert env.metadata["live_worker_wake"] == {"task_id": "task-emp2", "reason": "worker_completed"}

    asyncio.run(_run())


def test_live_worker_turn_success_records_activity_and_wakes_coordinator():
    async def _run():
        broadcaster = Broadcaster()
        q = broadcaster.subscribe_activity("task-wake1")
        pool = LiveWorkerPool(broadcaster=broadcaster, idle_ttl_seconds=60)
        wakes: list[tuple[str, str, str]] = []

        async def fake_wake(task_id: str, *, reason: str = "room", summary: str = "") -> bool:
            wakes.append((task_id, reason, summary))
            return True

        pool.wake_coordinator = fake_wake  # type: ignore[method-assign]

        session = MagicMock()
        session.can_steer = False
        session.run_turn = AsyncMock(return_value=LiveTurnResult(
            outcome="succeeded",
            summary="Review completed cleanly with zero blocking issues.",
        ))
        handle = _LiveHandle(
            dispatch_id="lw-1",
            task_id="task-wake1",
            project_id="proj-1",
            manager_id="manager",
            seat_key="rev_3",
            role_kind="work",
            role_key="rev_3",
            session=session,
            prompt_signature="sig-1",
            run_id="run-1",
            work_dir="/tmp/ws",
            worktree_mode="shared",
            state="working",
            dispatch_kind="task",
        )
        pool._handles["lw-1"] = handle

        recorded: list[dict] = []

        async def fake_insert_activity(**kwargs):
            recorded.append(kwargs)
            return len(recorded)

        with (
            patch("looper.agents.live_workers.db_llm_records.start_record", new=AsyncMock(return_value=1)),
            patch("looper.agents.live_workers.db_llm_records.finish_record", new=AsyncMock()),
            patch("looper.agents.live_workers.db_live_workers.get_dispatch", new=AsyncMock(return_value={
                "id": "lw-1", "task_id": "task-wake1", "turn_count": 0, "state": "working",
                "seat_key": "rev_3", "role_kind": "work",
            })),
            patch("looper.agents.live_workers.db_live_workers.update_dispatch", new=AsyncMock(return_value={
                "id": "lw-1", "task_id": "task-wake1", "manager_id": "manager", "work_dir": "/tmp/ws",
                "state": "idle", "seat_key": "rev_3", "role_kind": "work",
            })),
            patch("looper.agents.live_workers.db_live_workers.list_dispatches", new=AsyncMock(return_value=[])),
            patch("looper.db.activity.insert_activity", new=AsyncMock(side_effect=fake_insert_activity)),
        ):
            await pool._run_turn_loop(handle, "Review MR", 1)
            await asyncio.sleep(0.05)

        assert len(recorded) == 1
        assert recorded[0]["task_id"] == "task-wake1"
        assert recorded[0]["kind"] == "phase"
        assert "Worker @rev_3 finished:" in recorded[0]["summary"]
        assert len(wakes) == 1
        assert wakes[0][0] == "task-wake1"
        assert wakes[0][1] == "worker_completed"
        assert "seat @rev_3 finished" in wakes[0][2]

        # Verify structured SSE activity event was broadcast.
        events = []
        while not q.empty():
            events.append(q.get_nowait())
        assert any(ev.get("kind") == "phase" and ev.get("seq") == 1 for ev in events)

    asyncio.run(_run())


def test_live_worker_turn_success_skips_coordinator_wake_while_unapproved_shadow_reviewer_is_active():
    async def _run():
        pool = LiveWorkerPool(idle_ttl_seconds=60)
        wakes: list[tuple[str, str, str]] = []

        async def fake_wake(task_id: str, *, reason: str = "room", summary: str = "") -> bool:
            wakes.append((task_id, reason, summary))
            return True

        pool.wake_coordinator = fake_wake  # type: ignore[method-assign]
        session = MagicMock()
        session.can_steer = False
        session.run_turn = AsyncMock(return_value=LiveTurnResult(outcome="succeeded", summary="Fast-fix applied."))
        handle = _LiveHandle(
            dispatch_id="lw-ff",
            task_id="task-ff1",
            project_id="proj-1",
            manager_id="manager",
            seat_key="dev@w1",
            role_kind="work",
            role_key="dev",
            session=session,
            prompt_signature="sig-ff",
            run_id="run-ff",
            work_dir="/tmp/ws",
            state="working",
            dispatch_kind="task",
        )
        pool._handles["lw-ff"] = handle

        with (
            patch("looper.agents.live_workers.db_llm_records.start_record", new=AsyncMock(return_value=9)),
            patch("looper.agents.live_workers.db_llm_records.finish_record", new=AsyncMock()),
            patch("looper.agents.live_workers.db_live_workers.get_dispatch", new=AsyncMock(return_value={
                "id": "lw-ff", "task_id": "task-ff1", "turn_count": 0, "state": "working",
                "seat_key": "dev@w1", "role_kind": "work",
            })),
            patch("looper.agents.live_workers.db_live_workers.update_dispatch", new=AsyncMock(return_value={
                "id": "lw-ff", "task_id": "task-ff1", "manager_id": "manager", "work_dir": "/tmp/ws",
                "state": "idle", "seat_key": "dev@w1", "role_kind": "work",
            })),
            patch("looper.agents.live_workers.db_live_workers.list_dispatches", new=AsyncMock(return_value=[
                {"id": "lw-ff", "role_kind": "work", "state": "idle", "review_verdict": None},
                {"id": "lw-rev", "role_kind": "review", "state": "idle", "review_verdict": "changes_requested"},
            ])),
            patch("looper.db.activity.insert_activity", new=AsyncMock(return_value=1)),
        ):
            await pool._run_turn_loop(handle, "Fix line 42", 1)
            await asyncio.sleep(0.05)

        assert wakes == []

    asyncio.run(_run())


def test_live_worker_failure_with_empty_error_still_fails_records_error_and_wakes():
    async def _run():
        pool = LiveWorkerPool(idle_ttl_seconds=60)
        wakes: list[tuple[str, str, str]] = []

        async def fake_wake(task_id: str, *, reason: str = "room", summary: str = "") -> bool:
            wakes.append((task_id, reason, summary))
            return True

        pool.wake_coordinator = fake_wake  # type: ignore[method-assign]
        pool._release_handle = AsyncMock()  # type: ignore[method-assign]

        session = MagicMock()
        session.can_steer = False
        session.run_turn = AsyncMock(return_value=LiveTurnResult(
            outcome="failed",
            summary="",
            error=None,
        ))
        handle = _LiveHandle(
            dispatch_id="lw-fail",
            task_id="task-fail1",
            project_id="proj-1",
            manager_id="manager",
            seat_key="rev_2",
            role_kind="work",
            role_key="rev_2",
            session=session,
            prompt_signature="sig-2",
            run_id="run-2",
            work_dir="/tmp/ws",
            worktree_mode="shared",
            state="working",
            dispatch_kind="task",
        )
        pool._handles["lw-fail"] = handle

        recorded: list[dict] = []

        async def fake_insert_activity(**kwargs):
            recorded.append(kwargs)
            return len(recorded)

        with (
            patch("looper.agents.live_workers.db_llm_records.start_record", new=AsyncMock(return_value=2)),
            patch("looper.agents.live_workers.db_llm_records.finish_record", new=AsyncMock()),
            patch("looper.agents.live_workers.db_live_workers.get_dispatch", new=AsyncMock(return_value={
                "id": "lw-fail", "task_id": "task-fail1", "turn_count": 0, "state": "working",
                "seat_key": "rev_2", "role_kind": "work",
            })),
            patch("looper.agents.live_workers.db_live_workers.update_dispatch", new=AsyncMock(return_value={
                "id": "lw-fail", "task_id": "task-fail1", "state": "failed", "seat_key": "rev_2", "role_kind": "work",
            })),
            patch("looper.db.activity.insert_activity", new=AsyncMock(side_effect=fake_insert_activity)),
        ):
            await pool._run_turn_loop(handle, "Review MR", 1)
            await asyncio.sleep(0.05)

        assert handle.state == "failed"
        assert len(recorded) == 1
        assert recorded[0]["kind"] == "error"
        assert recorded[0]["category"] == db_activity.ActivityCategory.STEP_FAILED
        assert "Worker @rev_2 failed:" in recorded[0]["summary"]
        assert len(wakes) == 1
        assert wakes[0][1] == "worker_failed"

    asyncio.run(_run())


def test_control_task_stop_employee_stops_coordinator_and_records_activity():
    from looper.agents import projects

    async def _run():
        stopper = AsyncMock(return_value=True)
        lw = LiveWorkerPool()
        lw.coordinator_stopper = stopper
        lw.stop_workers = AsyncMock(return_value={"task_id": "task-stop1", "stopped": []})  # type: ignore[method-assign]
        lw._operator_wake_notes["task-stop1"] = ["pending"]

        task_row = {
            "id": "task-stop1",
            "status": "executing",
            "coordinator_mode": "employee",
            "coordinator_session_key": "task:web:task-stop1",
            "manager_id": "manager",
            "work_dir": "/tmp/ws",
            "run_no": 1,
        }
        recorded: list[dict] = []

        async def fake_insert_activity(**kwargs):
            recorded.append(kwargs)
            return len(recorded)

        bus = SimpleNamespace(has_pending_task_start=MagicMock(return_value=False))
        with (
            patch("looper.agents.projects.db_tasks.get_task", new=AsyncMock(return_value=task_row)),
            patch("looper.agents.projects.db_tasks.update_task_status", new=AsyncMock()),
            patch("looper.agents.projects.db_tasks._task_ended", new=AsyncMock()),
            patch("looper.db.task_outcomes.record_outcomes", new=AsyncMock()),
            patch("looper.db.activity.insert_activity", new=AsyncMock(side_effect=fake_insert_activity)),
        ):
            await projects.control_task(
                "task-stop1",
                "stop",
                bus,
                channel_address("web", "channel-web"),
                live_workers=lw,
            )

        stopper.assert_awaited_once_with("manager", "task:web:task-stop1", via="task_stop")
        assert "task-stop1" not in lw._operator_wake_notes
        lw.stop_workers.assert_awaited_once_with(task_id="task-stop1", action="release")
        assert any(r["task_id"] == "task-stop1" and "stopped" in (r["summary"] or "").lower() for r in recorded)

    asyncio.run(_run())


def test_manager_stop_coordinator_session_stops_matching_turn_and_process():
    async def _run():
        mgr = ManagerAgent.__new__(ManagerAgent)
        mgr._log = "manager"
        mgr.ops = None

        env = MessageEnvelope.create(
            source=channel_address("web", "channel-web"),
            target=manager_address("manager"),
            message_type=MessageType.USER_MESSAGE,
            payload={"text": "run", "channel_context": {"session_id": "task:web:task-z1", "task_id": "task-z1"}},
            metadata={"target_session_key": "task:web:task-z1", "task_id": "task-z1"},
        )
        tok = SimpleNamespace(message_id=env.message_id, envelope=env, ops_turn=None, request_stop=MagicMock(return_value=True))
        mgr._turns = SimpleNamespace(live=MagicMock(return_value=[tok]))
        mgr.stop_turn = AsyncMock(return_value=SimpleNamespace(value="stopping"))
        claude = SimpleNamespace(started=True, stop=AsyncMock())
        sess = SimpleNamespace(claude=claude, process="proc")
        mgr._sessions = {"task:web:task-z1": sess}

        stopped = await mgr.stop_coordinator_session("task:web:task-z1", via="task_stop")
        assert stopped is True
        mgr.stop_turn.assert_awaited_once_with(env.message_id, via="task_stop")
        claude.stop.assert_awaited_once_with(kill=True)
        assert sess.process is None

    asyncio.run(_run())


def test_build_overview_includes_active_employee_tasks_and_live_workers():
    from looper.agents.overview import build_overview

    async def _run():
        task_router = SimpleNamespace(running_planners=MagicMock(return_value=[]))
        worker_pool = SimpleNamespace(runs=MagicMock(return_value=[]))
        supervisor = SimpleNamespace(agent_status=MagicMock(return_value={}))
        live_workers = LiveWorkerPool()
        live_workers._handles["lw-active"] = _LiveHandle(
            dispatch_id="lw-active",
            task_id="task-emp-ov",
            project_id="proj-ov",
            manager_id="manager",
            seat_key="rev_1",
            role_kind="work",
            role_key="rev_1",
            session=MagicMock(),
            prompt_signature="sig-ov",
            run_id="run-ov",
            work_dir="/tmp/ws",
            worktree_mode="shared",
            state="working",
            dispatch_kind="task",
        )

        status_rows = [
            {"project_id": "proj-ov", "project_name": "review-proj", "status": "executing", "count": 1},
        ]
        emp_rows = [
            {
                "id": "task-emp-ov",
                "manager_id": "manager",
                "status": "executing",
                "title": "Employee Review Task",
                "goal_id": "",
                "requirement": "Review PR",
                "project_id": "proj-ov",
                "coordinator_session_key": "task:web:task-emp-ov",
            },
        ]

        with (
            patch("looper.agents.overview.db_task_archive.archived_ids", new=AsyncMock(return_value=set())),
            patch("looper.agents.overview.db_tasks.status_counts", new=AsyncMock(return_value=status_rows)),
            patch("looper.agents.overview.db_llm_records.spend_since", new=AsyncMock(return_value={
                "provider_priced_usd": 0.0, "equivalent_usd": 0.0, "runs": 0, "running": 0,
                "unpriced_runs": 0, "cost_status": "known",
            })),
            patch("looper.agents.overview.db_tasks.names_and_projects_of", new=AsyncMock(return_value={
                "task-emp-ov": {"name": "Employee Review Task", "project_id": "proj-ov"},
            })),
            patch("looper.agents.overview.schedule_overview", new=AsyncMock(return_value={
                "total": 0, "enabled": 0, "next": [], "failing": [],
                "skipped_today": {"skipped_gate": 0, "skipped_overlap": 0, "skipped_missed": 0, "skipped_budget": 0, "skipped_busy": 0},
            })),
            patch("looper.db.live_workers.list_active_employee_tasks", new=AsyncMock(return_value=emp_rows)),
        ):
            ov = await build_overview(
                task_router=task_router,
                worker_pool=worker_pool,
                manager=None,
                supervisor=supervisor,
                live_workers=live_workers,
            )

        assert ov["tasks"]["in_progress"] == 1
        assert len(ov["agents"]["planners"]) == 1
        assert ov["agents"]["planners"][0]["task_id"] == "task-emp-ov"
        assert ov["agents"]["planners"][0]["agent_id"] == "employee-task-emp-ov"
        assert len(ov["agents"]["workers"]) == 1
        assert ov["agents"]["workers"][0]["step"] == "rev_1"
        assert ov["projects"][0]["tasks"]["running"] == 1
        assert ov["projects"][0]["workers"]["running"] == 1

    asyncio.run(_run())


def test_record_employee_task_activity_with_broadcaster_and_error_isolation() -> None:
    """_record_employee_task_activity publishes structured activity_row and never aborts startup if broadcast fails."""
    async def _run() -> None:
        from looper.agents import projects

        published: list[tuple[str, dict[str, Any], dict[str, Any] | None]] = []

        class _OkBroadcaster:
            def publish(self, task_id: str, event: dict[str, Any], *, activity_row: dict[str, Any] | None = None) -> None:
                published.append((task_id, event, activity_row))

        lw_ok = SimpleNamespace(broadcaster=_OkBroadcaster())
        with patch("looper.db.activity.insert_activity", new=AsyncMock(return_value=42)):
            await projects._record_employee_task_activity("task-bcast-ok", "Task started (employee mode)", live_workers=lw_ok)

        assert len(published) == 1
        tid, ev, row = published[0]
        assert tid == "task-bcast-ok"
        assert ev["summary"] == "Task started (employee mode)"
        assert row is not None and row["seq"] == 42 and isinstance(row["created_at"], str)

        # Even if broadcaster.publish raises, start_ready_task must still wake the employee coordinator.
        class _BoomBroadcaster:
            def publish(self, *args: Any, **kwargs: Any) -> None:
                raise RuntimeError("broadcaster boom")

        published_envelopes: list[MessageEnvelope] = []
        bus = SimpleNamespace(publish=AsyncMock(side_effect=lambda env: published_envelopes.append(env)))
        lw_boom = SimpleNamespace(
            broadcaster=_BoomBroadcaster(),
            cancel_pending_wakes=MagicMock(),
            stop_coordinator=AsyncMock(),
            stop_workers=AsyncMock(),
        )
        task_row = {
            "id": "task-bcast-boom",
            "project_id": "proj-1",
            "status": "init",
            "requirement": "Run triage",
            "title": "Alarm task",
            "work_dir": "/tmp/ws",
            "manager_id": "manager",
            "coordinator_mode": "employee",
            "coordinator_session_key": "task:web:task-bcast-boom",
        }
        with (
            patch("looper.agents.projects.db_tasks.get_task", new=AsyncMock(return_value=task_row)),
            patch("looper.agents.projects.db_tasks.update_task_status", new=AsyncMock()),
            patch("looper.db.activity.insert_activity", new=AsyncMock(return_value=43)),
            patch("looper.agents.tiers.task_manager.current_pool", return_value=None),
        ):
            await projects.start_ready_task("task-bcast-boom", bus, channel_address("web", "channel-web"), live_workers=lw_boom)

        assert len(published_envelopes) == 1
        assert published_envelopes[0].metadata["live_worker_wake"]["task_id"] == "task-bcast-boom"

    asyncio.run(_run())


def test_manager_skips_stale_live_worker_wake_for_non_active_task() -> None:
    """Replayed or late live_worker_wake envelopes for stopped/completed tasks must be skipped without running a turn."""
    async def _run() -> None:
        from pathlib import Path
        from looper.agents.tiers.manager import ManagerAgent, ManagerConfig

        mgr = ManagerAgent(config=ManagerConfig(work_dir=Path("/tmp")), runtime_root=Path("/tmp"))
        mgr._bus = SimpleNamespace()  # type: ignore[assignment]
        mgr._answer_user_message = AsyncMock()  # type: ignore[method-assign]

        wake_env = MessageEnvelope.create(
            source=channel_address("web", "channel-web"),
            target=manager_address("manager"),
            message_type=MessageType.USER_MESSAGE,
            payload={"text": "[EMPLOYEE TASK TASK_START — task-stopped-1]"},
            metadata={
                "task_id": "task-stopped-1",
                "target_session_key": "task:web:task-stopped-1",
                "live_worker_wake": {"task_id": "task-stopped-1", "reason": "task_start"},
            },
        )
        for terminal in ("stopped", "cancelled", "completed", "failed"):
            with patch("looper.agents.tiers.manager.db_tasks.get_task", new=AsyncMock(return_value={"id": "task-stopped-1", "status": terminal})):
                assert await mgr._should_skip_stale_employee_wake(wake_env) is True
                await mgr._handle_user_message(wake_env)
        assert mgr._answer_user_message.await_count == 0

        # Active task wakes must NOT be skipped.
        with patch("looper.agents.tiers.manager.db_tasks.get_task", new=AsyncMock(return_value={"id": "task-stopped-1", "status": "executing"})):
            assert await mgr._should_skip_stale_employee_wake(wake_env) is False

        # Direct operator chat messages (no live_worker_wake) must NEVER be skipped even for stopped tasks.
        user_env = MessageEnvelope.create(
            source=channel_address("web", "channel-web"),
            target=manager_address("manager"),
            message_type=MessageType.USER_MESSAGE,
            payload={"text": "why did this stop?", "channel_context": {"session_id": "task-chat:task-stopped-1"}},
            metadata={"task_id": "task-stopped-1", "target_session_key": "task:web:task-stopped-1"},
        )
        with patch("looper.agents.tiers.manager.db_tasks.get_task", new=AsyncMock(return_value={"id": "task-stopped-1", "status": "stopped"})):
            assert await mgr._should_skip_stale_employee_wake(user_env) is False

    asyncio.run(_run())
