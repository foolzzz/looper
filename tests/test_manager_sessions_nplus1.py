"""Regression tests proving ``manager_sessions.list`` batch-loads task coordinator rows in O(1) queries."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from looper.agents import api_v1
from looper.agents.session_routing import SessionKind, task_key
from looper.agents.v1_domains import manager_sessions as domain_manager_sessions
from looper.db import live_workers as db_live_workers


def _make_agent(manager_id: str = "manager", resident_keys: set[str] | None = None) -> Any:
    sessions = {
        key: SimpleNamespace(claude=SimpleNamespace(started=True))
        for key in (resident_keys or set())
    }
    return SimpleNamespace(agent_id=manager_id, _sessions=sessions)


def _stored_task_row(
    task_id: str,
    *,
    session_key: str | None = None,
    last_active_at: datetime | None = None,
    cost_usd: float | None = 0.12,
    retired: bool = False,
) -> dict[str, Any]:
    return {
        "manager_id": "manager",
        "session_key": session_key or task_key(task_id).text,
        "kind": SessionKind.TASK.value,
        "channel_id": "web",
        "chat": task_id,
        "session_id": f"sess-{task_id or 'empty'}",
        "session_totals": {"cost_usd": cost_usd} if cost_usd is not None else {},
        "scope_id": None,
        "scope_version": None,
        "audience": None,
        "retired_at": datetime(2026, 11, 20, tzinfo=timezone.utc) if retired else None,
        "last_active_at": last_active_at or datetime(2026, 11, 22, 10, tzinfo=timezone.utc),
    }


def _task_record(
    task_id: str,
    *,
    title: str | None = None,
    status: str = "completed",
    coordinator_mode: str = "employee",
    updated_at: datetime | None = None,
) -> dict[str, Any]:
    ts = updated_at or datetime(2026, 11, 22, 9, tzinfo=timezone.utc)
    return {
        "id": task_id,
        "manager_id": "manager",
        "status": status,
        "title": title if title is not None else f"Task {task_id}",
        "requirement": f"Req for {task_id}",
        "project_id": "proj-1",
        "work_dir": "/tmp/work",
        "coordinator_mode": coordinator_mode,
        "coordinator_session_key": task_key(task_id).text,
        "review_enabled": None,
        "created_at": ts,
        "updated_at": ts,
    }


class _CountingPool:
    def __init__(self, *, task_records: dict[str, dict[str, Any]]) -> None:
        self.task_records = task_records
        self.queries: list[tuple[str, str, tuple[Any, ...]]] = []

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.queries.append(("fetch", sql, args))
        if "FROM channel_seen_chats" in sql:
            return []
        if "FROM tasks WHERE id = ANY($1::text[])" in sql:
            wanted = list(args[0])
            return [self.task_records[tid] for tid in wanted if tid in self.task_records]
        raise AssertionError(f"Unexpected fetch SQL: {sql}")

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
        self.queries.append(("fetchrow", sql, args))
        if "FROM agent_sessions" in sql:
            return {"session_totals": {"cost_usd": 1.0}, "updated_at": datetime(2026, 11, 22, 12, tzinfo=timezone.utc)}
        if "FROM tasks WHERE id = $1" in sql:
            return self.task_records.get(str(args[0]))
        raise AssertionError(f"Unexpected fetchrow SQL: {sql}")


def test_get_task_coordinators_empty_does_zero_queries(monkeypatch):
    def _boom():
        raise AssertionError("get_pool() must not be called when task_ids is empty")

    monkeypatch.setattr(db_live_workers, "get_pool", _boom)

    async def check() -> None:
        assert await db_live_workers.get_task_coordinators([]) == {}
        assert await db_live_workers.get_task_coordinators(set()) == {}
        assert await db_live_workers.get_task_coordinators(["", ""]) == {}

    asyncio.run(check())


def test_get_task_coordinators_batches_and_deduplicates():
    rec_a = _task_record("task-a", title="Alpha", status="completed")
    rec_b = _task_record("task-b", title="Beta", status="running")
    pool = _CountingPool(task_records={"task-a": rec_a, "task-b": rec_b})

    async def check() -> None:
        result = await db_live_workers.get_task_coordinators(
            ["task-a", "", "task-b", "task-a", "task-missing"],
            pool=pool,
        )
        assert set(result) == {"task-a", "task-b"}
        assert result["task-a"] == rec_a
        assert result["task-b"] == rec_b
        assert len(pool.queries) == 1
        op, sql, args = pool.queries[0]
        assert op == "fetch"
        assert "WHERE id = ANY($1::text[])" in sql
        assert args == (["task-a", "task-b", "task-missing"],)

        # Single-row helper remains intact for backward compatibility.
        assert await db_live_workers.get_task_coordinator("task-a", pool=pool) == rec_a
        assert await db_live_workers.get_task_coordinator("task-missing", pool=pool) is None

    asyncio.run(check())


def test_manager_sessions_list_batches_task_coordinators_o1(monkeypatch):
    """Listing N=20 fallback task sessions uses 1 batch query instead of N per-row queries."""
    active_task = _task_record("task-active", title="Active employee task", status="running")
    fallback_ids = [f"task-{i:02d}" for i in range(20)]
    long_title = "X" * 80
    task_records: dict[str, dict[str, Any]] = {
        "task-active": active_task,
        **{
            tid: _task_record(
                tid,
                title=long_title if tid == "task-00" else ("" if tid == "task-01" else f"Archived {tid}"),
                status="stopped" if idx % 2 else "completed",
                coordinator_mode="legacy" if idx == 2 else "employee",
            )
            for idx, tid in enumerate(fallback_ids)
            if tid != "task-19"  # intentionally missing/deleted from tasks table
        },
    }

    stored = [
        _stored_task_row("task-active", cost_usd=0.5),
        *[
            _stored_task_row(
                tid,
                cost_usd=round(0.01 * (idx + 1), 2),
                retired=(idx == 3),
                last_active_at=datetime(2026, 11, 22, 10, 0, idx, tzinfo=timezone.utc),
            )
            for idx, tid in enumerate(fallback_ids)
        ],
        # Empty chat edge case: should emit fallback name without querying DB for "".
        _stored_task_row("", session_key="task:web:orphan", cost_usd=0.0),
    ]

    pool = _CountingPool(task_records=task_records)
    worker_counts = {
        "task-active": (2, 3),
        "task-00": (0, 4),
        "task-05": (1, 2),
    }

    single_spy = AsyncMock(side_effect=AssertionError("per-row get_task_coordinator must not be called in _rows"))
    batch_calls: list[set[str]] = []
    real_batch = db_live_workers.get_task_coordinators

    async def spy_batch(task_ids, *, pool=None):
        batch_calls.append(set(task_ids))
        return await real_batch(task_ids, pool=pool)

    monkeypatch.setattr(domain_manager_sessions, "get_pool", lambda: pool)
    monkeypatch.setattr(db_live_workers, "get_pool", lambda: pool)
    monkeypatch.setattr(
        domain_manager_sessions.db_manager_sessions,
        "list",
        AsyncMock(return_value=stored),
    )
    monkeypatch.setattr(
        domain_manager_sessions.db_operator_sessions,
        "list_rows",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        db_live_workers,
        "list_employee_tasks_for_manager",
        AsyncMock(return_value=[active_task]),
    )
    monkeypatch.setattr(
        db_live_workers,
        "count_by_tasks",
        AsyncMock(return_value=worker_counts),
    )
    monkeypatch.setattr(db_live_workers, "get_task_coordinator", single_spy)
    monkeypatch.setattr(db_live_workers, "get_task_coordinators", spy_batch)

    agent = _make_agent(resident_keys={task_key("task-00").text})

    async def check() -> None:
        rows = await domain_manager_sessions._rows(agent)

        single_spy.assert_not_awaited()
        assert len(batch_calls) == 1
        assert batch_calls[0] == set(fallback_ids)

        task_queries = [q for q in pool.queries if "FROM tasks" in q[1]]
        assert len(task_queries) == 1

        # Exact ordering: main, employee_tasks first, then remaining stored task rows in stored order.
        expected_keys = [
            "main",
            task_key("task-active").text,
            *[task_key(tid).text for tid in fallback_ids],
            "task:web:orphan",
        ]
        assert [row["key"] for row in rows] == expected_keys

        by_key = {row["key"]: row for row in rows}
        assert by_key[task_key("task-active").text]["name"] == "Active employee task"
        assert by_key[task_key("task-active").text]["active_worker_count"] == 2
        assert by_key[task_key("task-active").text]["total_worker_count"] == 3

        row0 = by_key[task_key("task-00").text]
        assert row0 == {
            "key": task_key("task-00").text,
            "kind": "task",
            "name": "X" * 60,
            "resident": True,
            "last_active_at": datetime(2026, 11, 22, 10, 0, 0, tzinfo=timezone.utc),
            "context_tokens": None,
            "cost_usd": 0.01,
            "scope": None,
            "retired": False,
            "task_id": "task-00",
            "task_status": "completed",
            "coordinator_mode": "employee",
            "active_worker_count": 0,
            "total_worker_count": 4,
        }

        # Empty title falls back to task_id.
        assert by_key[task_key("task-01").text]["name"] == "task-01"
        assert by_key[task_key("task-01").text]["task_status"] == "stopped"
        # Explicit coordinator_mode preserved.
        assert by_key[task_key("task-02").text]["coordinator_mode"] == "legacy"
        # Retired flag preserved.
        assert by_key[task_key("task-03").text]["retired"] is True
        # Worker counts preserved.
        assert by_key[task_key("task-05").text]["active_worker_count"] == 1
        assert by_key[task_key("task-05").text]["total_worker_count"] == 2
        # Deleted task row (missing from tasks table) falls back gracefully.
        missing_row = by_key[task_key("task-19").text]
        assert missing_row["name"] == "task-19"
        assert missing_row["task_id"] == "task-19"
        assert missing_row["task_status"] is None
        assert missing_row["coordinator_mode"] == "employee"
        # Empty chat falls back to "任务会话" and task_id=None.
        orphan_row = by_key["task:web:orphan"]
        assert orphan_row["name"] == "任务会话"
        assert orphan_row["task_id"] is None
        assert orphan_row["task_status"] is None
        assert orphan_row["coordinator_mode"] == "employee"

    asyncio.run(check())


def test_manager_sessions_list_skips_batch_query_when_no_missing_tasks(monkeypatch):
    active_task = _task_record("task-only", title="Only task", status="running")
    stored = [_stored_task_row("task-only", cost_usd=0.2)]
    pool = _CountingPool(task_records={"task-only": active_task})
    batch_spy = AsyncMock(side_effect=AssertionError("get_task_coordinators must not be called when none missing"))
    single_spy = AsyncMock(side_effect=AssertionError("get_task_coordinator must not be called"))

    monkeypatch.setattr(domain_manager_sessions, "get_pool", lambda: pool)
    monkeypatch.setattr(domain_manager_sessions.db_manager_sessions, "list", AsyncMock(return_value=stored))
    monkeypatch.setattr(domain_manager_sessions.db_operator_sessions, "list_rows", AsyncMock(return_value=[]))
    monkeypatch.setattr(db_live_workers, "list_employee_tasks_for_manager", AsyncMock(return_value=[active_task]))
    monkeypatch.setattr(db_live_workers, "count_by_tasks", AsyncMock(return_value={}))
    monkeypatch.setattr(db_live_workers, "get_task_coordinator", single_spy)
    monkeypatch.setattr(db_live_workers, "get_task_coordinators", batch_spy)

    agent = _make_agent()
    operation = api_v1.find("POST", "/api/v1/manager_sessions/list")
    assert operation is not None
    monkeypatch.setattr(domain_manager_sessions, "_default", lambda _server: agent)

    async def check() -> None:
        result = await domain_manager_sessions.run(SimpleNamespace(), operation, {}, None, {})
        assert [row["key"] for row in result["sessions"]] == ["main", task_key("task-only").text]
        batch_spy.assert_not_awaited()
        single_spy.assert_not_awaited()

    asyncio.run(check())
