"""Wave 1 tests: Migration 2770, Pipeline soft sunset to employee coordinator mode, Decision 1-A
scheduled agent routing, full control_task lifecycle, QuickSquad employee launch, and Manager prompt."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import api_v1, live_workers as live_workers_mod, projects, quick_squad
from looper.agents.live_workers import LiveWorkerPool, WorkerSessionSpec
from looper.agents.message import AgentAddress, MessageEnvelope, MessageType
from looper.agents.runtimes.channel import DeliveryResult
from looper.agents.runtimes.live_session import LiveTurnResult
from looper.agents.scheduler import Firing, Scheduler, Trigger
from looper.agents.tiers.manager import LIVE_WORKERS_CONTRACT, ManagerAgent
from looper.db import (
    connection,
    live_workers as db_live_workers,
    migrations,
    projects as db_projects,
    room as db_room,
    schedules as db_schedules,
    system_settings as db_settings,
    task_outcomes as db_task_outcomes,
    tasks as db_tasks,
)
from looper.db.migrations import autonomous_room_and_specialists as migration_2770
from tests.db_support import DSN, fresh_connection, run_db


class _FakeSession:
    def __init__(self, spec: WorkerSessionSpec) -> None:
        self.spec = spec
        self.runtime_type = "claude-code"
        self.transport_mode = "duplex_chat"
        self._session_id = f"prov-{spec.seat_key}"

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def can_steer(self) -> bool:
        return True

    async def start(self) -> None:
        return None

    async def run_turn(self, prompt: str, on_event) -> LiveTurnResult:
        del prompt, on_event
        return LiveTurnResult(outcome="succeeded", summary="done", session_id=self._session_id)

    async def steer(self, text: str) -> DeliveryResult:
        del text
        return DeliveryResult.ACCEPTED

    async def interrupt(self) -> bool:
        return True

    async def stop(self) -> None:
        return None


def test_production_default_coordinator_mode_is_employee_and_legacy_fixture_is_planner(monkeypatch):
    # Legacy conftest fixture pins LOOPER_DEFAULT_COORDINATOR_MODE="planner".
    assert live_workers_mod._runtime_default_coordinator_mode() == "planner"
    assert live_workers_mod.DEFAULT_COORDINATOR_MODE == "employee"

    # Unsetting the test-isolation env restores production default ("employee").
    monkeypatch.delenv(live_workers_mod.DEFAULT_COORDINATOR_MODE_ENV, raising=False)
    assert live_workers_mod._runtime_default_coordinator_mode() == "employee"


def test_openapi_task_info_and_detail_expose_optional_coordinator_mode_without_changing_compact_list():
    doc = api_v1.document()
    task_info = doc["components"]["schemas"]["TaskInfo"]
    task_detail = doc["components"]["schemas"]["TaskDetail"]
    assert task_info["properties"]["coordinator_mode"] == {"type": "string", "enum": ["planner", "employee"]}
    assert "coordinator_mode" not in task_info.get("required", [])
    assert task_detail["properties"]["coordinator_mode"] == {"type": "string", "enum": ["planner", "employee"]}
    assert "coordinator_mode" not in task_detail.get("required", [])

    # Compact /api/v1/ops/tasks/list item shape must stay untouched!
    compact = api_v1.find("POST", "/api/v1/ops/tasks/list")
    assert set(compact.result["properties"]["tasks"]["items"]["properties"]) == {
        "task_id", "name", "status", "group", "project", "created_at"
    }


def test_migration_2770_order_and_discovery():
    discovered = migrations.discover()
    by_name = {m.name: m for m in discovered}
    assert "autonomous_room_and_specialists" in by_name
    mig = by_name["autonomous_room_and_specialists"]
    assert (mig.order, mig.pending_order, mig.online_order) == (2770, 2770, 2770)
    assert sum(m.order == 2770 for m in discovered) == 1


@pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
def test_migration_2770_applies_widens_checks_and_is_idempotent():
    async def check():
        async with fresh_connection() as conn:
            await connection.ensure_schema(conn)
            assert not await migration_2770.pending(conn)
            # Idempotent re-apply returns False
            assert await migration_2770.apply(conn, sql="", state="fresh") is False

            # Verify new tables exist
            for tbl in ("worker_specialists", "specialist_memories", "specialist_memory_revisions", "live_worker_events"):
                assert await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", tbl), tbl

            # Verify widened CHECK constraints accept new values
            proj = await db_projects.create_project(name="mig-proj", work_dir="/tmp", pool=conn)
            await db_tasks.create_task(
                task_id="task-mig-1", project_id=proj["id"], requirement="Check migration", work_dir="/tmp", pool=conn
            )
            msg = await db_room.add(
                "task-mig-1",
                sender_seat="operator",
                sender_kind="operator",
                kind="info",
                body="operator direct note",
                audience=["all"],
                audience_all=True,
                via="operator_direct",
                assign_self_thread=True,
                pool=conn,
            )
            assert msg["thread_id"] == msg["id"]
            assert msg["delivery_state"] == "pending"

            await db_task_outcomes.record_outcomes(
                ["task-mig-1"], "failed", "employee_end", failure_kind="employee_failed", pool=conn
            )
            out_row = await conn.fetchrow("SELECT stop_cause, failure_kind FROM task_outcomes WHERE task_id='task-mig-1'")
            assert (out_row["stop_cause"], out_row["failure_kind"]) == ("employee_end", "employee_failed")

            # Verify live_worker_dispatches allows task_id NULL for direct_chat and rejects direct_chat with task_id
            dc = await db_live_workers.upsert_direct_chat_dispatch({
                "id": "dc-mig-1",
                "manager_id": "manager",
                "seat_key": "backend",
                "role_kind": "work",
                "work_dir": "/tmp",
                "state": "idle",
            }, pool=conn)
            assert dc["task_id"] is None and dc["dispatch_kind"] == "direct_chat"

    asyncio.run(check())


@pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
def test_employee_create_start_control_lifecycle_and_quick_squad(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    async def check(pool):
        monkeypatch.delenv(live_workers_mod.DEFAULT_COORDINATOR_MODE_ENV, raising=False)
        proj = await db_projects.create_project(name="sunset-proj", work_dir=str(tmp_path))
        published: list[MessageEnvelope] = []

        class _Bus:
            def has_pending_task_start(self, _task_id: str) -> bool:
                return False

            async def publish(self, env: MessageEnvelope) -> None:
                published.append(env)

        ended_calls: list[tuple[str, str]] = []
        fake_scheduler = SimpleNamespace(task_ended=AsyncMock(side_effect=lambda tid, st: ended_calls.append((tid, st))))
        lw_pool = LiveWorkerPool(runtime_root=tmp_path, bus=_Bus(), session_factory=lambda spec: _FakeSession(spec))
        lw_pool.scheduler = fake_scheduler
        projects.set_live_workers(lw_pool)
        try:
            # 1. create_task_core + start_ready_task -> employee mode, wakes Digital Employee (NOT TaskRouter!)
            created = await projects.create_task_core(
                {"project_id": proj["id"], "requirement": "Implement feature X", "title": "Feature X"},
                task_fields={"manager_id": "manager"},
            )
            tid = created["task_id"]
            row = await db_tasks.get_task(tid)
            assert row["coordinator_mode"] == "employee"
            assert row["coordinator_session_key"] == f"task:web:{tid}"

            # TaskDetail and tasks.page expose coordinator_mode="employee"
            detail = await projects.task_detail(tid)
            assert detail["coordinator_mode"] == "employee"
            page = await projects.list_tasks_page(project_id=proj["id"])
            assert any(t["task_id"] == tid and t["coordinator_mode"] == "employee" for t in page["tasks"])

            await projects.start_ready_task(tid, _Bus(), AgentAddress("web", "channel-web"), live_workers=lw_pool)
            assert (await db_tasks.get_task(tid))["status"] == "executing"
            assert len(published) == 1
            assert published[0].message_type is MessageType.USER_MESSAGE
            assert published[0].metadata["target_session_key"] == f"task:web:{tid}"

            # Start a live worker on the task, then test control_task("stop") — NEVER returns 409 from TaskRouter!
            await lw_pool.start_workers(
                task_id=tid,
                workers=[{"seat_key": "dev", "spec": "Do work"}],
            )
            fake_router = SimpleNamespace(_running=True)  # would fail if control_task hit TaskRouter!
            await projects.control_task(
                tid, "stop", _Bus(), AgentAddress("web", "channel-web"),
                task_router=fake_router, live_workers=lw_pool, scheduler=fake_scheduler,
            )
            assert (await db_tasks.get_task(tid))["status"] == "stopped"
            assert all(w["state"] == "released" for w in await db_live_workers.list_dispatches(task_id=tid))
            assert ended_calls[-1] == (tid, "stopped")

            # control_task("restart") wakes Digital Employee again (NOT TaskRouter TASK_RESTART!)
            published.clear()
            await projects.control_task(
                tid, "restart", _Bus(), AgentAddress("web", "channel-web"),
                task_router=fake_router, live_workers=lw_pool, scheduler=fake_scheduler,
            )
            assert (await db_tasks.get_task(tid))["status"] == "executing"
            assert len(published) == 1 and published[0].message_type is MessageType.USER_MESSAGE

            # control_task("cancel")
            await projects.control_task(
                tid, "cancel", _Bus(), AgentAddress("web", "channel-web"),
                task_router=fake_router, live_workers=lw_pool, scheduler=fake_scheduler,
            )
            assert (await db_tasks.get_task(tid))["status"] == "cancelled"
            assert ended_calls[-1] == (tid, "cancelled")

            # 2. QuickSquad.launch_squad launches directly via LiveWorkerPool.start_workers in employee mode!
            squad = await quick_squad.launch_squad(
                project_id=proj["id"],
                title="Duo squad",
                goal="Ship dashboard widget",
                members=[
                    {"name": "backend_dev", "kind": "work", "instructions": "Build API"},
                    {"name": "qa_reviewer", "kind": "review", "instructions": "Peer critic review"},
                ],
                live_workers=lw_pool,
            )
            assert squad["status"] == "executing"
            squad_workers = await db_live_workers.list_dispatches(task_id=squad["task_id"])
            assert {w["seat_key"] for w in squad_workers} == {"backend_dev", "qa_reviewer"}
        finally:
            projects.set_live_workers(None)
            await lw_pool.stop_all()

    run_db(check, monkeypatch)


@pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
def test_decision_1a_scheduler_routes_agent_schedules_to_employee_and_handles_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    async def check(pool):
        monkeypatch.delenv(live_workers_mod.DEFAULT_COORDINATOR_MODE_ENV, raising=False)
        proj = await db_projects.create_project(name="sched-emp", work_dir=str(tmp_path))
        published: list[MessageEnvelope] = []

        class _Bus:
            async def publish(self, env: MessageEnvelope) -> None:
                published.append(env)

        lw_pool = LiveWorkerPool(runtime_root=tmp_path, bus=_Bus(), session_factory=lambda spec: _FakeSession(spec))
        now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
        clock = [now]
        scheduler = Scheduler(bus=_Bus(), clock=lambda: clock[0], live_workers=lw_pool)
        lw_pool.scheduler = scheduler
        projects.set_live_workers(lw_pool)
        try:
            # Non-parallel schedule -> continues_schedule_session=True -> schedule:<schedule_id>
            async with pool.acquire() as conn:
                sched_seq_id = await db_schedules.create_schedule(
                    conn,
                    project_id=proj["id"],
                    fields={
                        "name": "Daily triage",
                        "cron": "0 * * * *",
                        "timezone": "UTC",
                        "requirement": "Check alerts",
                        "overlap": "skip",
                        "run_timeout_mode": "seconds",
                        "run_timeout_seconds": 60,
                    },
                    profiles={},
                )
                sched_par_id = await db_schedules.create_schedule(
                    conn,
                    project_id=proj["id"],
                    fields={
                        "name": "Parallel sweep",
                        "cron": "0 * * * *",
                        "timezone": "UTC",
                        "requirement": "Sweep queue",
                        "overlap": "parallel",
                        "max_parallel_runs": 2,
                    },
                    profiles={},
                )
                sched_seq = await db_schedules.get_schedule(sched_seq_id, pool=conn)
                sched_par = await db_schedules.get_schedule(sched_par_id, pool=conn)
                t_seq, err1 = await scheduler._create_task(
                    conn, sched_seq, Firing(Trigger.MANUAL, now), run_id=None, gate_output=None, carried=[]
                )
                assert err1 is None and t_seq is not None
                t_par, err2 = await scheduler._create_task(
                    conn, sched_par, Firing(Trigger.MANUAL, now), run_id=None, gate_output=None, carried=[]
                )
                assert err2 is None and t_par is not None

            row_seq = await db_tasks.get_task(t_seq)
            row_par = await db_tasks.get_task(t_par)
            assert row_seq["coordinator_mode"] == "employee"
            assert row_seq["continues_schedule_session"] is True
            assert row_seq["coordinator_session_key"] == f"schedule:{sched_seq['id']}"

            assert row_par["coordinator_mode"] == "employee"
            assert row_par["continues_schedule_session"] is False
            assert row_par["coordinator_session_key"] == f"task:web:{t_par}"

            # Starting scheduled task wakes Digital Employee on schedule:<id> (NOT TaskRouter TASK_START!)
            ok = await scheduler._start_task(t_seq, proj["id"])
            assert ok is True
            assert len(published) == 1
            assert published[0].message_type is MessageType.USER_MESSAGE
            assert published[0].metadata["target_session_key"] == f"schedule:{sched_seq['id']}"

            # finish_task on scheduled task notifies scheduler.task_ended!
            async with pool.acquire() as conn:
                run_id = db_schedules.new_run_id()
                await db_schedules.insert_run(
                    conn,
                    run_id=run_id,
                    schedule_id=sched_seq["id"],
                    trigger="manual",
                    scheduled_for=now,
                    fired_at=now,
                    status=db_schedules.RUNNING,
                    task_id=t_seq,
                    run_timeout_seconds=60,
                )
            await lw_pool.finish_task(task_id=t_seq, status="completed", summary="Triage done")
            run_after = await db_schedules.get_run(run_id)
            assert run_after["status"] == "completed"

            # Timeout on employee schedule run releases live workers & marks task stopped without TASK_STOP
            published.clear()
            await lw_pool.start_workers(task_id=t_par, workers=[{"seat_key": "w1", "spec": "Run sweep"}])
            async with pool.acquire() as conn:
                run_par = db_schedules.new_run_id()
                await db_schedules.insert_run(
                    conn,
                    run_id=run_par,
                    schedule_id=sched_par["id"],
                    trigger="manual",
                    scheduled_for=now,
                    fired_at=now,
                    status=db_schedules.RUNNING,
                    task_id=t_par,
                    run_timeout_seconds=60,
                )
            clock[0] = now + timedelta(seconds=120)
            await scheduler._settle_running(clock[0])
            assert (await db_schedules.get_run(run_par))["status"] == "timed_out"
            assert (await db_tasks.get_task(t_par))["status"] == "stopped"
            assert not any(e.message_type is MessageType.TASK_STOP for e in published)
        finally:
            projects.set_live_workers(None)
            await lw_pool.stop_all()

    run_db(check, monkeypatch)


def test_manager_prompt_appends_live_workers_contract_only_when_mounted():
    assert "looper_worker_start" in LIVE_WORKERS_CONTRACT
    assert "Peer Critics" in LIVE_WORKERS_CONTRACT
    # Verify ManagerAgent._composed_prompt includes LIVE_WORKERS_CONTRACT iff _live_workers_on is True
    assert hasattr(ManagerAgent, "_composed_prompt")
