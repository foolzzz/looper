"""Regression tests for employee-mode task restart state reset and startup repair."""
from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from looper.agents import projects, serve as serve_mod
from looper.agents.message import MessageEnvelope, MessageType, channel_address
from looper.agents.projects import HTTP_409, RequestError
from looper.agents.session_routing import task_key
from looper.db import live_workers as db_live_workers, tasks as db_tasks

DSN = os.environ.get("LOOPER_TEST_DATABASE_URL", "")


class _FakeRestartConn:
    def __init__(self, *, status: str | None = "failed", run_no: int = 2) -> None:
        self.status = status
        self.run_no = run_no
        self._in_tx = False
        self.executed: list[tuple[str, tuple[Any, ...]]] = []

    def is_in_transaction(self) -> bool:
        return self._in_tx

    @asynccontextmanager
    async def transaction(self):
        self._in_tx = True
        try:
            yield
        finally:
            self._in_tx = False

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
        if "FROM tasks WHERE id = $1 FOR UPDATE" in sql:
            return {"status": self.status, "run_no": self.run_no} if self.status is not None else None
        if "SELECT template, workflow FROM tasks" in sql:
            return {"template": None, "workflow": None}
        return None

    async def execute(self, sql: str, *args: Any) -> str:
        self.executed.append((sql, args))
        if "UPDATE tasks" in sql:
            return "UPDATE 1"
        return "DELETE 0"


def test_reset_task_for_restart_accepts_target_status_and_phase(monkeypatch: pytest.MonkeyPatch) -> None:
    """reset_task_for_restart supports employee target status/phase in one atomic UPDATE."""
    conn = _FakeRestartConn(status="failed", run_no=3)
    cancelled: list[tuple[str, int]] = []
    cleared: list[tuple[str, int | None]] = []

    async def _fake_cancel_outbox(task_id: str, run_no: int, *, pool: Any = None) -> None:
        cancelled.append((task_id, run_no))

    monkeypatch.setattr("looper.db.channel_outbox.cancel_task_run", _fake_cancel_outbox)
    monkeypatch.setattr(
        "looper.agents.channels.outbound.clear_task_stop_revocation",
        lambda tid, previous_run_no=None: cleared.append((tid, previous_run_no)),
    )

    ok = asyncio.run(
        db_tasks.reset_task_for_restart(
            "task-emp-reset",
            keep_steps=True,
            expected_status="failed",
            status="executing",
            phase="pending",
            notify=False,
            pool=conn,
        )
    )
    assert ok is True
    update_calls = [(sql, args) for sql, args in conn.executed if "UPDATE tasks" in sql]
    assert len(update_calls) == 1
    sql, args = update_calls[0]
    assert "completed_at = NULL" in sql
    assert "attempt_ended_at = NULL" in sql
    assert "run_no = run_no + 1" in sql
    assert "AND status = $4" in sql
    assert args == ("task-emp-reset", "executing", "pending", "failed")
    assert cancelled == [("task-emp-reset", 3)]
    assert cleared == [("task-emp-reset", 3)]


@pytest.mark.parametrize("action,keep_steps,stop_action", [
    ("restart", True, "release"),
    ("start_over", False, "kill"),
])
def test_control_task_employee_restart_resets_terminal_fields_before_stopping_handles(
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    keep_steps: bool,
    stop_action: str,
) -> None:
    """Employee restart/start_over claims via reset_task_for_restart before stopping handles and waking."""
    from looper.agents.ops import optional_capabilities

    tid = f"task-emp-{action}"
    order: list[str] = []
    published: list[MessageEnvelope] = []

    task_row = {
        "id": tid,
        "status": "failed",
        "phase": "failed",
        "work_dir": "/tmp/example-workspace",
        "coordinator_mode": "employee",
        "coordinator_session_key": task_key(tid).text,
        "workflow": None,
        "manager_id": "manager",
        "title": "Failed employee task",
        "requirement": "Finish cleanly",
        "run_no": 4,
    }

    async def _fake_reset(task_id: str, **kwargs: Any) -> bool:
        order.append("reset")
        assert task_id == tid
        assert kwargs == {
            "keep_steps": keep_steps,
            "expected_status": "failed",
            "status": "executing",
            "phase": "pending",
            "notify": False,
        }
        return True

    async def _fake_stop_coord(manager_id: str, coord_key: str, *, via: str = "") -> bool:
        order.append("stop_coordinator")
        assert manager_id == "manager"
        assert coord_key == task_key(tid).text
        assert via == f"task_{action}"
        return True

    async def _fake_stop_workers(*, task_id: str, action: str = "release") -> dict[str, Any]:
        order.append("stop_workers")
        assert task_id == tid
        assert action == stop_action
        return {"task_id": task_id, "stopped": []}

    class _Bus:
        def has_pending_task_start(self, _task_id: str) -> bool:
            return False

        async def publish(self, env: MessageEnvelope) -> None:
            order.append("wake")
            published.append(env)

    monkeypatch.setattr(db_tasks, "get_task", AsyncMock(return_value=dict(task_row)))
    monkeypatch.setattr(db_tasks, "reset_task_for_restart", _fake_reset)
    monkeypatch.setattr(
        db_tasks,
        "update_task_status",
        AsyncMock(side_effect=AssertionError("employee restart must use reset_task_for_restart")),
    )
    monkeypatch.setattr(optional_capabilities, "desktop_revoke_on_background", AsyncMock())
    monkeypatch.setattr(projects, "_record_employee_task_activity", AsyncMock())

    lw = SimpleNamespace(
        cancel_pending_wakes=lambda _tid: order.append("cancel_pending_wakes"),
        stop_coordinator=_fake_stop_coord,
        stop_workers=_fake_stop_workers,
        scheduler=None,
    )

    asyncio.run(
        projects.control_task(
            tid,
            action,
            _Bus(),
            channel_address("web", "channel-web"),
            live_workers=lw,
        )
    )

    assert order == ["reset", "cancel_pending_wakes", "stop_coordinator", "stop_workers", "wake"]
    assert len(published) == 1
    assert published[0].message_type is MessageType.USER_MESSAGE
    assert published[0].metadata["live_worker_wake"] == {"task_id": tid, "reason": action}


def test_control_task_employee_restart_conflict_does_not_kill_handles_or_wake(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A losing concurrent employee restart raises 409 without disrupting the winning run."""
    from looper.agents.ops import optional_capabilities

    tid = "task-emp-race"
    task_row = {
        "id": tid,
        "status": "failed",
        "work_dir": "/tmp/example-workspace",
        "coordinator_mode": "employee",
        "coordinator_session_key": task_key(tid).text,
        "workflow": None,
        "manager_id": "manager",
        "title": "Race task",
        "requirement": "Run once",
        "run_no": 1,
    }
    get_task = AsyncMock(side_effect=[dict(task_row), {**task_row, "status": "executing"}])
    stop_coord = AsyncMock()
    stop_workers = AsyncMock()
    cancel_wakes = MagicMock()
    published: list[MessageEnvelope] = []

    class _Bus:
        def has_pending_task_start(self, _task_id: str) -> bool:
            return False

        async def publish(self, env: MessageEnvelope) -> None:
            published.append(env)

    monkeypatch.setattr(db_tasks, "get_task", get_task)
    monkeypatch.setattr(db_tasks, "reset_task_for_restart", AsyncMock(return_value=False))
    monkeypatch.setattr(optional_capabilities, "desktop_revoke_on_background", AsyncMock())

    lw = SimpleNamespace(
        cancel_pending_wakes=cancel_wakes,
        stop_coordinator=stop_coord,
        stop_workers=stop_workers,
        scheduler=None,
    )

    with pytest.raises(RequestError) as exc_info:
        asyncio.run(
            projects.control_task(
                tid,
                "restart",
                _Bus(),
                channel_address("web", "channel-web"),
                live_workers=lw,
            )
        )

    assert exc_info.value.status == HTTP_409
    assert "executing" in str(exc_info.value)
    cancel_wakes.assert_not_called()
    stop_coord.assert_not_awaited()
    stop_workers.assert_not_awaited()
    assert published == []


def test_control_task_legacy_auto_switch_conflict_does_not_mutate_coordinator_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a legacy planner restart loses the DB claim (409), coordinator_mode must stay untouched."""
    from looper.agents import live_workers as live_workers_mod
    from looper.agents.ops import optional_capabilities

    tid = "task-legacy-race"
    task_row = {
        "id": tid,
        "status": "stopped",
        "work_dir": "/tmp/example-workspace",
        "coordinator_mode": "planner",
        "coordinator_session_key": None,
        "workflow": None,
        "manager_id": "manager",
        "title": "Legacy race",
        "requirement": "Do not corrupt mode on 409",
        "run_no": 1,
    }
    set_coord = AsyncMock()
    stop_workers = AsyncMock()
    published: list[MessageEnvelope] = []

    class _Bus:
        def has_pending_task_start(self, _task_id: str) -> bool:
            return False

        async def publish(self, env: MessageEnvelope) -> None:
            published.append(env)

    monkeypatch.setattr(db_tasks, "get_task", AsyncMock(side_effect=[dict(task_row), {**task_row, "status": "pending"}]))
    monkeypatch.setattr(db_tasks, "reset_task_for_restart", AsyncMock(return_value=False))
    monkeypatch.setattr(db_live_workers, "set_task_coordinator", set_coord)
    monkeypatch.setattr(live_workers_mod, "default_coordinator_mode", AsyncMock(return_value="employee"))
    monkeypatch.setattr(optional_capabilities, "desktop_revoke_on_background", AsyncMock())

    lw = SimpleNamespace(stop_workers=stop_workers, scheduler=None)

    with pytest.raises(RequestError) as exc_info:
        asyncio.run(
            projects.control_task(
                tid,
                "restart",
                _Bus(),
                channel_address("web", "channel-web"),
                live_workers=lw,
            )
        )

    assert exc_info.value.status == HTTP_409
    set_coord.assert_not_awaited()
    stop_workers.assert_not_awaited()
    assert published == []


def test_repair_restarted_active_tasks_sql_and_rowcount() -> None:
    """repair_restarted_active_tasks clears stale terminal columns and parses UPDATE rowcount."""
    calls: list[tuple[str, tuple[Any, ...]]] = []

    class _FakePool:
        async def execute(self, sql: str, *args: Any) -> str:
            calls.append((sql, args))
            return "UPDATE 6"

    repaired = asyncio.run(db_tasks.repair_restarted_active_tasks(pool=_FakePool()))
    assert repaired == 6
    assert len(calls) == 1
    sql, args = calls[0]
    assert "completed_at = NULL" in sql
    assert "attempt_ended_at = NULL" in sql
    assert "process_record = NULL" in sql
    assert "delivery = NULL" in sql
    assert "completed_at IS NOT NULL OR attempt_ended_at IS NOT NULL" in sql
    assert args == (list(db_tasks.ACTIVE_STATUSES),)


def test_tasks_left_running_repairs_stale_completed_at_before_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Startup discovery repairs active tasks with stale completed_at before querying active lists."""
    from looper.db import plans as db_plans

    order: list[str] = []

    async def _fake_repair(*, pool: Any = None) -> int:
        order.append("repair")
        return 3

    async def _fake_resumable(*args: Any, **kwargs: Any) -> list[str]:
        order.append("resumable")
        return []

    async def _fake_started(*args: Any, **kwargs: Any) -> list[str]:
        order.append("started")
        return []

    async def _fake_employee(*args: Any, **kwargs: Any) -> list[str]:
        order.append("employee")
        return ["task-repaired-1"]

    async def _fake_mark_stopped(*, keep: list[str] | None = None, pool: Any = None) -> int:
        order.append("mark_stopped")
        assert keep == ["task-repaired-1"]
        return 0

    monkeypatch.setattr(db_tasks, "repair_restarted_active_tasks", _fake_repair)
    monkeypatch.setattr(db_plans, "resumable_task_ids", _fake_resumable)
    monkeypatch.setattr(db_tasks, "started_task_ids", _fake_started)
    monkeypatch.setattr(db_live_workers, "active_employee_task_ids", _fake_employee)
    monkeypatch.setattr(db_tasks, "mark_orphaned_tasks_stopped", _fake_mark_stopped)

    left = asyncio.run(serve_mod.tasks_left_running(pool=object()))
    assert left.employee == ["task-repaired-1"]
    assert order == ["repair", "resumable", "started", "employee", "mark_stopped"]


@pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
def test_employee_restart_and_startup_repair_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end DB check: employee restart clears completed_at/phase and startup self-heals legacy dirty rows."""
    from looper.agents.live_workers import LiveWorkerPool
    from looper.db import projects as db_projects
    from tests.db_support import run_db

    async def check(pool: Any) -> None:
        proj = await db_projects.create_project(name="emp-restart-proj", work_dir=str(tmp_path))
        published: list[MessageEnvelope] = []

        class _Bus:
            def has_pending_task_start(self, _task_id: str) -> bool:
                return False

            async def publish(self, env: MessageEnvelope) -> None:
                published.append(env)

        lw_pool = LiveWorkerPool(runtime_root=tmp_path, bus=_Bus())
        projects.set_live_workers(lw_pool)
        try:
            created = await projects.create_task_core(
                {"project_id": proj["id"], "requirement": "Recover cleanly", "title": "Restart Recovery"},
                task_fields={"manager_id": "manager"},
            )
            tid = created["task_id"]
            await db_live_workers.set_task_coordinator(
                tid,
                coordinator_mode="employee",
                coordinator_session_key=task_key(tid).text,
            )
            await db_tasks.update_task_status(
                tid,
                "failed",
                error="upstream 503",
                result_summary="old failed summary",
                fail_kind=db_tasks.FailKind.ENVIRONMENT,
                notify=False,
            )
            await db_tasks.update_task_phase(tid, "failed")
            failed_row = await db_tasks.get_task(tid)
            assert failed_row is not None
            assert failed_row["completed_at"] is not None
            old_run_no = failed_row["run_no"]

            await projects.control_task(
                tid,
                "restart",
                _Bus(),
                channel_address("web", "channel-web"),
                live_workers=lw_pool,
            )
            restarted = await db_tasks.get_task(tid)
            assert restarted is not None
            assert restarted["status"] == "executing"
            assert restarted["phase"] == "pending"
            assert restarted["completed_at"] is None
            assert restarted["attempt_ended_at"] is None
            assert restarted["error"] is None
            assert restarted["fail_kind"] is None
            assert restarted["result_summary"] is None
            assert restarted["run_no"] == old_run_no + 1
            assert tid in await db_live_workers.active_employee_task_ids(db_tasks.ACTIVE_STATUSES, pool=pool)

            # Simulate a pre-fix corrupted row (status='executing', phase='failed', completed_at IS NOT NULL).
            dirty = await projects.create_task_core(
                {"project_id": proj["id"], "requirement": "Legacy dirty row", "title": "Legacy Dirty"},
                task_fields={"manager_id": "manager"},
            )
            dirty_id = dirty["task_id"]
            await db_live_workers.set_task_coordinator(
                dirty_id,
                coordinator_mode="employee",
                coordinator_session_key=task_key(dirty_id).text,
            )
            await db_tasks.update_task_status(
                dirty_id,
                "failed",
                error="stale error",
                result_summary="stale summary",
                notify=False,
            )
            await db_tasks.update_task_phase(dirty_id, "failed")
            await pool.execute(
                "UPDATE tasks SET delivery = $2::jsonb WHERE id = $1",
                dirty_id,
                '{"run_no": 1, "state": "delivered_full"}',
            )
            # Reproduce the exact old bug: update_task_status("executing") kept completed_at non-null.
            await db_tasks.update_task_status(dirty_id, "executing", notify=False)
            assert dirty_id not in await db_live_workers.active_employee_task_ids(db_tasks.ACTIVE_STATUSES, pool=pool)

            left = await serve_mod.tasks_left_running(pool=pool)
            assert dirty_id in left.employee
            healed = await db_tasks.get_task(dirty_id)
            assert healed is not None
            assert healed["status"] == "executing"
            assert healed["phase"] == "pending"
            assert healed["completed_at"] is None
            assert healed["attempt_ended_at"] is None
            assert healed["error"] is None
            assert healed["result_summary"] is None
            assert healed["process_record"] is None
            assert await pool.fetchval("SELECT delivery FROM tasks WHERE id = $1", dirty_id) is None

            # Also verify a pre-fix restarted 'stopped' task (attempt_ended_at set, completed_at NULL).
            dirty_stopped = await projects.create_task_core(
                {"project_id": proj["id"], "requirement": "Legacy stopped row", "title": "Legacy Stopped"},
                task_fields={"manager_id": "manager"},
            )
            dirty_stopped_id = dirty_stopped["task_id"]
            await db_live_workers.set_task_coordinator(
                dirty_stopped_id,
                coordinator_mode="employee",
                coordinator_session_key=task_key(dirty_stopped_id).text,
            )
            await db_tasks.update_task_status(
                dirty_stopped_id,
                "stopped",
                result_summary="old stopped summary",
                process_record={"summary": "old"},
                notify=False,
            )
            await db_tasks.update_task_phase(dirty_stopped_id, "stopped")
            await pool.execute(
                "UPDATE tasks SET delivery = $2::jsonb WHERE id = $1",
                dirty_stopped_id,
                '{"run_no": 1, "state": "delivered_full"}',
            )
            await db_tasks.update_task_status(dirty_stopped_id, "executing", notify=False)
            assert (await db_tasks.get_task(dirty_stopped_id))["attempt_ended_at"] is not None

            repaired_count = await db_tasks.repair_restarted_active_tasks(pool=pool)
            assert repaired_count >= 1
            healed_stopped = await db_tasks.get_task(dirty_stopped_id)
            assert healed_stopped is not None
            assert healed_stopped["phase"] == "pending"
            assert healed_stopped["attempt_ended_at"] is None
            assert healed_stopped["result_summary"] is None
            assert healed_stopped["process_record"] is None
            assert await pool.fetchval("SELECT delivery FROM tasks WHERE id = $1", dirty_stopped_id) is None
        finally:
            projects.set_live_workers(None)
            await lw_pool.stop_all()

    run_db(check, monkeypatch)
