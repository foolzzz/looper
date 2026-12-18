"""Unit tests for background/project task list archived exclusion, 3-day filter, and priority sorting."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import api_v1, projects as project_service
from looper.db import managers as db_managers, task_archive as db_task_archive, tasks as db_tasks
from looper.db import llm_records as db_llm_records
from looper.db import step_check_runs as db_step_check_runs


class _MemoryTaskPool:
    """In-memory asyncpg pool stand-in implementing list_tasks / count_by_status SQL semantics."""

    def __init__(self, rows: list[dict[str, Any]], *, archived: dict[str, dict[str, Any]] | None = None,
                 now: datetime | None = None) -> None:
        self.rows = [dict(r) for r in rows]
        self.archived = dict(archived or {})
        self.now = now or datetime.now(timezone.utc)
        self.queries: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self.queries.append((sql, args))
        normalized = " ".join(sql.split())
        if "FROM system_settings WHERE key = $1" in normalized:
            return json.dumps(self.archived) if self.archived else None
        if "SELECT EXISTS (SELECT 1 FROM tasks WHERE id = $1)" in normalized:
            return any(r["id"] == args[0] for r in self.rows)
        raise AssertionError(f"unexpected fetchval SQL: {sql}")

    def _filter_rows(
        self,
        *,
        project_id: str | None,
        covered: list[str] | None,
        group_statuses: list[str] | None,
        inside: bool,
        schedule_id: str | None,
        manager_id: str | None,
        query: str,
        project_ids: list[str] | None,
        exclude_scheduled: bool,
        excluded: list[str] | None,
        since_days: int | None,
    ) -> list[dict[str, Any]]:
        cutoff = self.now - timedelta(days=since_days) if since_days is not None else None
        excluded_set = set(excluded or ())
        out: list[dict[str, Any]] = []
        for row in self.rows:
            if project_id is not None and row["project_id"] != project_id:
                continue
            if covered is not None and row["status"] not in covered:
                continue
            if group_statuses is not None and ((row["status"] in group_statuses) != inside):
                continue
            if schedule_id is not None and row.get("schedule_id") != schedule_id:
                continue
            if manager_id is not None and row.get("manager_id", "manager") != manager_id:
                continue
            if query:
                haystack = " ".join(
                    str(row.get(k) or "") for k in ("id", "title", "requirement", "project_name", "goal_id")
                ).lower()
                if query.lower() not in haystack:
                    continue
            if project_ids is not None and row["project_id"] not in project_ids:
                continue
            if exclude_scheduled and row.get("schedule_id") is not None:
                continue
            if row["id"] in excluded_set:
                continue
            ts = row.get("updated_at") or row["created_at"]
            if cutoff is not None and ts < cutoff:
                continue
            out.append(dict(row))
        return out

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.queries.append((sql, args))
        normalized = " ".join(sql.split())
        if normalized.startswith("SELECT t.status, count(*) AS n FROM tasks t"):
            (project_id, covered, group_statuses, inside, schedule_id, query,
             manager_id, project_ids, exclude_scheduled, excluded, since_days) = args
            filtered = self._filter_rows(
                project_id=project_id, covered=covered, group_statuses=group_statuses, inside=inside,
                schedule_id=schedule_id, manager_id=manager_id, query=query, project_ids=project_ids,
                exclude_scheduled=exclude_scheduled, excluded=excluded, since_days=since_days,
            )
            counts: dict[str, int] = {}
            for row in filtered:
                counts[row["status"]] = counts.get(row["status"], 0) + 1
            return [{"status": status, "n": n} for status, n in counts.items()]

        if normalized.startswith("SELECT t.*, p.name AS project_name"):
            is_priority = "ORDER BY (CASE WHEN t.status IN" in normalized
            if is_priority and len(args) == 16:
                (project_id, covered, group_statuses, inside, schedule_id, cursor_rank, limit, offset,
                 manager_id, query, project_ids, exclude_scheduled, excluded, since_days,
                 cursor_ts, cursor_id) = args
                before = None
            else:
                (project_id, covered, group_statuses, inside, schedule_id, before, limit, offset,
                 manager_id, query, project_ids, exclude_scheduled, excluded, since_days) = args
                cursor_rank = cursor_ts = cursor_id = None

            filtered = self._filter_rows(
                project_id=project_id, covered=covered, group_statuses=group_statuses, inside=inside,
                schedule_id=schedule_id, manager_id=manager_id, query=query, project_ids=project_ids,
                exclude_scheduled=exclude_scheduled, excluded=excluded, since_days=since_days,
            )

            if is_priority:
                if cursor_rank is None and before is not None:
                    anchor = next((r for r in self.rows if r["id"] == before), None)
                    if anchor is None:
                        return []
                    cursor_rank = db_tasks.priority_rank(anchor["status"])
                    cursor_ts = anchor.get("updated_at") or anchor["created_at"]
                    cursor_id = anchor["id"]
                if cursor_rank is not None:
                    kept = []
                    for row in filtered:
                        r_rank = db_tasks.priority_rank(row["status"])
                        r_ts = row.get("updated_at") or row["created_at"]
                        if r_rank > cursor_rank or (r_rank == cursor_rank and (r_ts, row["id"]) < (cursor_ts, cursor_id)):
                            kept.append(row)
                    filtered = kept
                filtered.sort(
                    key=lambda r: (
                        -db_tasks.priority_rank(r["status"]),
                        r.get("updated_at") or r["created_at"],
                        r["id"],
                    ),
                    reverse=True,
                )
            else:
                if before is not None:
                    anchor = next((r for r in self.rows if r["id"] == before), None)
                    if anchor is None:
                        return []
                    filtered = [r for r in filtered if (r["created_at"], r["id"]) < (anchor["created_at"], anchor["id"])]
                filtered.sort(key=lambda r: (r["created_at"], r["id"]), reverse=True)

            return filtered[offset:offset + limit]

        raise AssertionError(f"unexpected fetch SQL: {sql}")


def _make_row(
    task_id: str,
    *,
    status: str = "completed",
    project_id: str = "proj-alarm",
    project_name: str = "alarm",
    created_at: datetime,
    updated_at: datetime | None = None,
) -> dict[str, Any]:
    return {
        "id": task_id,
        "requirement": f"Requirement for {task_id}",
        "title": f"Task {task_id}",
        "goal_id": "",
        "project_id": project_id,
        "project_name": project_name,
        "work_dir": "/repo/alarm",
        "manager_id": "manager",
        "template": None,
        "workflow": None,
        "status": status,
        "phase": status,
        "planner_id": None,
        "correlation_id": f"corr-{task_id}",
        "created_at": created_at,
        "updated_at": updated_at or created_at,
        "completed_at": updated_at if status in ("completed", "failed", "cancelled") else None,
        "schedule_id": None,
        "schedule_name": None,
        "continues_schedule_session": False,
        "config": "{}",
    }


def _patch_page_deps(monkeypatch, pool: _MemoryTaskPool) -> None:
    monkeypatch.setattr(db_tasks, "get_pool", lambda: pool)
    monkeypatch.setattr(db_task_archive, "get_pool", lambda: pool)
    monkeypatch.setattr(db_llm_records, "task_costs", AsyncMock(return_value={}))
    monkeypatch.setattr(db_managers, "list_managers", AsyncMock(return_value=[{"id": "manager", "name": "Manager"}]))
    monkeypatch.setattr(db_step_check_runs, "failed_required_current", AsyncMock(return_value={}))


def test_priority_rank_covers_every_status_group_in_strict_order():
    for status in db_tasks.STATUS_GROUPS:
        rank = db_tasks.priority_rank(status)
        assert rank in (0, 1, 2, 3), f"{status} has invalid rank {rank}"

    # Tier 0: anomalous / failed / stopped / error / blocked / stuck
    for status in ("failed", "stopped", "error", "blocked", "stuck", "timed_out", "interrupted", "gate_failed"):
        assert db_tasks.priority_rank(status) == 0, status

    # Tier 1: in progress / actively executing
    for status in ("running", "executing", "planning", "verifying", "assigned", "stopping", "handing_back", "gating"):
        assert db_tasks.priority_rank(status) == 1, status

    # Tier 2: waiting / pending / gate / ready / draft / queued / paused
    for status in ("waiting_user", "awaiting_budget", "waiting", "pending", "init", "draft", "queued", "paused"):
        assert db_tasks.priority_rank(status) == 2, status

    # Tier 3: completed / terminal / unknown
    for status in ("completed", "done", "succeeded", "cancelled", "unknown_status", None):
        assert db_tasks.priority_rank(status) == 3, status


def test_priority_cursor_roundtrip_and_validation():
    ts = datetime(2026, 12, 18, 10, 0, 0, tzinfo=timezone.utc)
    cursor = db_tasks.encode_priority_cursor(1, ts, "task-42")
    assert cursor.startswith(db_tasks.PRIORITY_CURSOR_PREFIX)
    assert db_tasks.decode_priority_cursor(cursor) == (1, ts, "task-42")

    # Naive datetime normalizes to UTC.
    naive = datetime(2026, 12, 18, 10, 0, 0)
    assert db_tasks.decode_priority_cursor(db_tasks.encode_priority_cursor(0, naive, "t-1")) == (0, ts, "t-1")

    for bad in ("not-prio", "prio:!!!", "prio:e30=", "prio:WyJvdGhlciIsMSwiMjAyNi0xMi0xOFQxMDowMDowMCswMDowMCIsInQiXQ=="):
        with pytest.raises(ValueError):
            db_tasks.decode_priority_cursor(bad)


def test_archived_tasks_are_excluded_before_limit_50(monkeypatch):
    """If 900 newest tasks are archived and 50 older tasks are unarchived, page 1 returns all 50 unarchived tasks."""
    now = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)
    rows: list[dict[str, Any]] = []
    archived: dict[str, dict[str, Any]] = {}

    # 900 newest tasks are archived.
    for i in range(900):
        tid = f"arch-{i:04d}"
        ts = now - timedelta(minutes=i)
        rows.append(_make_row(tid, status="completed", created_at=ts))
        archived[tid] = {"archived_at": now.isoformat(), "status_at_archive": "completed"}

    # 50 unarchived tasks are older than the 900 archived ones, still within 3 days.
    for i in range(50):
        tid = f"live-{i:04d}"
        ts = now - timedelta(hours=20, minutes=i)
        rows.append(_make_row(tid, status="completed", created_at=ts))

    pool = _MemoryTaskPool(rows, archived=archived, now=now)
    _patch_page_deps(monkeypatch, pool)

    page = asyncio.run(project_service.list_tasks_page(
        project_id="proj-alarm", limit=50, sort="priority", since_days=3,
    ))

    assert len(page["tasks"]) == 50
    assert all(t["task_id"].startswith("live-") for t in page["tasks"])
    assert page["next_before"] is None
    assert page["counts"] == {"completed": 50}

    # Verify SQL excludes archived IDs before LIMIT.
    list_sql, _ = next(q for q in pool.queries if "SELECT t.*, p.name AS project_name" in q[0])
    assert "NOT (t.id = ANY($13::text[]))" in list_sql
    assert list_sql.index("NOT (t.id = ANY($13::text[]))") < list_sql.index("LIMIT $7")

    # Explicit include_archived=True returns archived rows again when requested.
    with_archived = asyncio.run(project_service.list_tasks_page(
        project_id="proj-alarm", limit=50, include_archived=True,
    ))
    assert len(with_archived["tasks"]) == 50
    assert with_archived["tasks"][0]["task_id"] == "arch-0000"
    assert with_archived["counts"] == {"completed": 950}


def test_since_days_filters_rows_and_counts_by_updated_at_or_created_at(monkeypatch):
    now = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)
    rows = [
        # Created 10 days ago, updated 1 day ago -> INCLUDED in last 3 days.
        _make_row("t-updated-recent", status="running",
                  created_at=now - timedelta(days=10), updated_at=now - timedelta(days=1)),
        # Created 2 days ago -> INCLUDED.
        _make_row("t-created-recent", status="completed",
                  created_at=now - timedelta(days=2)),
        # Created and updated 4 days ago -> EXCLUDED when since_days=3.
        _make_row("t-old-4d", status="failed",
                  created_at=now - timedelta(days=4)),
        # Created and updated 30 days ago -> EXCLUDED when since_days=3.
        _make_row("t-old-30d", status="completed",
                  created_at=now - timedelta(days=30)),
    ]
    pool = _MemoryTaskPool(rows, now=now)
    _patch_page_deps(monkeypatch, pool)

    recent = asyncio.run(project_service.list_tasks_page(
        project_id="proj-alarm", limit=50, sort="priority", since_days=3,
    ))
    assert [t["task_id"] for t in recent["tasks"]] == ["t-updated-recent", "t-created-recent"]
    assert recent["counts"] == {"running": 1, "completed": 1}

    # Unchecked (no since_days): all 4 non-archived tasks returned, sorted by priority!
    all_page = asyncio.run(project_service.list_tasks_page(
        project_id="proj-alarm", limit=50, sort="priority",
    ))
    assert [t["task_id"] for t in all_page["tasks"]] == [
        "t-old-4d",          # tier 0: failed
        "t-updated-recent",  # tier 1: running
        "t-created-recent",  # tier 3: completed (2d ago)
        "t-old-30d",         # tier 3: completed (30d ago)
    ]
    assert all_page["counts"] == {"failed": 1, "running": 1, "completed": 2}


def test_priority_sort_order_and_keyset_pagination_across_pages(monkeypatch):
    now = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)
    rows = [
        _make_row("t-comp-new", status="completed", created_at=now - timedelta(minutes=1)),
        _make_row("t-cancel-old", status="cancelled", created_at=now - timedelta(hours=2)),
        _make_row("t-wait-user", status="waiting_user", created_at=now - timedelta(minutes=5)),
        _make_row("t-pending", status="pending", created_at=now - timedelta(minutes=10)),
        _make_row("t-init", status="init", created_at=now - timedelta(minutes=20)),
        _make_row("t-draft", status="draft", created_at=now - timedelta(minutes=30)),
        _make_row("t-exec-new", status="executing", created_at=now - timedelta(minutes=2)),
        _make_row("t-run-old", status="running", created_at=now - timedelta(minutes=40)),
        _make_row("t-stopped-new", status="stopped", created_at=now - timedelta(minutes=3)),
        _make_row("t-failed-old", status="failed", created_at=now - timedelta(hours=5)),
    ]
    pool = _MemoryTaskPool(rows, now=now)
    _patch_page_deps(monkeypatch, pool)

    expected_order = [
        "t-stopped-new",  # Tier 0 (anomalous), -3m
        "t-failed-old",   # Tier 0 (anomalous), -5h
        "t-exec-new",     # Tier 1 (in progress), -2m
        "t-run-old",      # Tier 1 (in progress), -40m
        "t-wait-user",    # Tier 2 (waiting/pending), -5m
        "t-pending",      # Tier 2 (waiting/pending), -10m
        "t-init",         # Tier 2 (waiting/pending), -20m
        "t-draft",        # Tier 2 (waiting/pending), -30m
        "t-comp-new",     # Tier 3 (completed/cancelled), -1m
        "t-cancel-old",   # Tier 3 (completed/cancelled), -2h
    ]

    # 1) Paginate 3 items at a time on a steady dataset: exact order, zero duplicates, zero skips.
    collected: list[str] = []
    before: str | None = None
    pages = 0
    while True:
        page = asyncio.run(project_service.list_tasks_page(
            project_id="proj-alarm", limit=3, sort="priority", before=before,
        ))
        pages += 1
        collected.extend(t["task_id"] for t in page["tasks"])
        before = page["next_before"]
        if before is None:
            break
        assert before.startswith(db_tasks.PRIORITY_CURSOR_PREFIX)

    assert pages == 4
    assert collected == expected_order

    # 2) Mid-pagination boundary mutation: even if the page-1 anchor moves from executing (tier 1)
    #    to completed (tier 3), the composite cursor stays at tier 1 and never skips remaining tier 1/2 tasks.
    page1 = asyncio.run(project_service.list_tasks_page(project_id="proj-alarm", limit=3, sort="priority"))
    assert [t["task_id"] for t in page1["tasks"]] == expected_order[:3]
    for r in pool.rows:
        if r["id"] == "t-exec-new":
            r["status"] = "completed"
            r["updated_at"] = now
    page2 = asyncio.run(project_service.list_tasks_page(
        project_id="proj-alarm", limit=5, sort="priority", before=page1["next_before"],
    ))
    assert [t["task_id"] for t in page2["tasks"]] == [
        "t-run-old",
        "t-wait-user",
        "t-pending",
        "t-init",
        "t-draft",
    ]


def test_tasks_page_schema_backward_compatibility_and_validation():
    op = api_v1.find("POST", "/api/v1/tasks/page")
    assert op is not None

    # Existing callers with empty body or standard filters still validate.
    assert api_v1.validate_arguments(op.request, {}) == {}
    assert api_v1.validate_arguments(op.request, {"project_id": "p-1", "limit": 50}) == {
        "project_id": "p-1", "limit": 50,
    }

    # New optional fields validate cleanly.
    valid = {"project_id": "p-1", "limit": 50, "sort": "priority", "since_days": 3, "include_archived": False}
    assert api_v1.validate_arguments(op.request, valid) == valid

    # Invalid values rejected by schema.
    for bad in (
        {"sort": "oldest"},
        {"since_days": 0},
        {"since_days": -1},
        {"since_days": 3651},
        {"since_days": "3"},
        {"include_archived": "yes"},
    ):
        with pytest.raises(Exception):
            api_v1.validate_arguments(op.request, bad)
