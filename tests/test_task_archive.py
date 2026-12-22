"""First-class archival for non-active tasks: DB store, v1 domain, overview & work-list filtering."""

from __future__ import annotations

import asyncio
import hashlib
import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import api_v1, mobile_auth, overview, task_conversations_settings
from looper.agents.action_levels import ActionLevel
from looper.agents.ops import ErrorCode, OpError
from looper.agents.ops.clients import ClientOps
from looper.agents.v1_domains import task_archive as archive_domain
from looper.db import task_archive as db_task_archive
from looper.db import tasks as db_tasks
from looper.db import work_list as db_work_list
from tests.test_api_v1_auth import CLIENT_TOKEN, _bearer, _send, _serving
from tests.test_api_v1_auth import clients as clients  # noqa: F401
from tests.test_operator_auth import TOKEN


class _FakeConn:
    """In-memory transactional stand-in for asyncpg.Pool / Connection on system_settings + tasks."""

    def __init__(self, *, projects: dict[str, str], tasks: dict[str, dict]) -> None:
        self.projects = dict(projects)
        self.tasks = {k: dict(v) for k, v in tasks.items()}
        self.settings: dict[str, str] = {}
        self._in_tx = False

    def is_in_transaction(self) -> bool:
        return self._in_tx

    @asynccontextmanager
    async def acquire(self):
        yield self

    @asynccontextmanager
    async def transaction(self):
        prev = self._in_tx
        self._in_tx = True
        try:
            yield self
        finally:
            self._in_tx = prev

    async def fetchval(self, sql: str, *args):
        normalized = " ".join(sql.split())
        if "FROM system_settings WHERE key = $1" in normalized:
            return self.settings.get(args[0])
        raise AssertionError(f"unexpected fetchval SQL: {sql}")

    async def execute(self, sql: str, *args):
        normalized = " ".join(sql.split())
        if normalized.startswith("INSERT INTO system_settings"):
            self.settings[args[0]] = args[1]
            return "INSERT 0 1"
        if normalized.startswith("UPDATE manager_sessions SET lifecycle_state"):
            return "UPDATE 0"
        raise AssertionError(f"unexpected execute SQL: {sql}")

    async def fetch(self, sql: str, *args):
        normalized = " ".join(sql.split())
        if "FROM tasks t JOIN projects p ON p.id = t.project_id WHERE t.id = ANY($1::text[])" in normalized:
            wanted = set(args[0])
            rows = []
            for tid, task in self.tasks.items():
                if tid in wanted and task["project_id"] in self.projects:
                    rows.append({
                        "id": tid,
                        "title": task.get("title"),
                        "goal_id": task.get("goal_id", ""),
                        "requirement": task.get("requirement", ""),
                        "project_id": task["project_id"],
                        "project_name": self.projects[task["project_id"]],
                        "status": task["status"],
                    })
            return rows
        if "FROM projects p FULL JOIN" in normalized:
            manager_id, project_ids, excluded_ids, excluded_statuses = args
            excluded_set = set(excluded_ids or ())
            excluded_status_set = set(excluded_statuses) if excluded_statuses else None
            counts: dict[tuple[str, str, str | None], int] = {}
            for pid, pname in self.projects.items():
                if project_ids is not None and pid not in project_ids:
                    continue
                matched = False
                for tid, task in self.tasks.items():
                    if task["project_id"] != pid:
                        continue
                    if manager_id is not None and task.get("manager_id", "manager") != manager_id:
                        continue
                    if tid in excluded_set and (excluded_status_set is None or task["status"] in excluded_status_set):
                        continue
                    matched = True
                    key = (pid, pname, task["status"])
                    counts[key] = counts.get(key, 0) + 1
                if not matched:
                    counts[(pid, pname, None)] = 0
            return [
                {"project_id": pid, "project_name": pname, "status": status, "count": count}
                for (pid, pname, status), count in counts.items()
            ]
        raise AssertionError(f"unexpected fetch SQL: {sql}")


def _seed_store():
    projects = {"proj-1": "Alpha"}
    tasks = {
        "task-stopped": {"id": "task-stopped", "title": "Stopped task", "project_id": "proj-1", "status": "stopped"},
        "task-draft": {"id": "task-draft", "title": None, "requirement": "Draft work", "project_id": "proj-1", "status": "draft"},
        "task-init": {"id": "task-init", "title": "Ready task", "project_id": "proj-1", "status": "init"},
        "task-failed": {"id": "task-failed", "title": "Failed task", "project_id": "proj-1", "status": "failed"},
        "task-cancelled": {"id": "task-cancelled", "title": "Cancelled task", "project_id": "proj-1", "status": "cancelled"},
        "task-completed": {"id": "task-completed", "title": "Completed task", "project_id": "proj-1", "status": "completed"},
        "task-running": {"id": "task-running", "title": "Running task", "project_id": "proj-1", "status": "running"},
    }
    return _FakeConn(projects=projects, tasks=tasks)


def test_operation_metadata_and_read_only_mobile_policy():
    for op_id, path, risk in (
        ("tasks.archive", "/api/v1/tasks/archive", "write"),
        ("tasks.unarchive", "/api/v1/tasks/unarchive", "write"),
        ("tasks.archived_list", "/api/v1/tasks/archived_list", "read"),
    ):
        op = api_v1.find("POST", path)
        assert op is not None and op.operation_id == op_id
        assert op.operator_only is True
        assert op.risk == risk
        assert op.level is ActionLevel.INSIDE
        if risk == "write":
            assert mobile_auth.is_read_only_allowed(op) is False
        else:
            assert mobile_auth.is_read_only_allowed(op) is True


@pytest.mark.parametrize("task_id,expected_status", [
    ("task-stopped", "stopped"),
    ("task-draft", "draft"),
    ("task-init", "init"),
    ("task-failed", "failed"),
    ("task-cancelled", "cancelled"),
    ("task-completed", "completed"),
])
def test_archive_all_non_active_statuses_preserves_status_even_with_work_mode_off(
    monkeypatch, tmp_path, task_id, expected_status
):
    store = _seed_store()
    monkeypatch.setattr(task_conversations_settings, "_enabled", False)
    monkeypatch.setattr(db_task_archive, "get_pool", lambda: store)
    monkeypatch.setattr(db_tasks, "get_task", AsyncMock(side_effect=lambda tid, **_: store.tasks.get(tid)))

    async def check():
        async with _serving(tmp_path) as server:
            server._task_router = SimpleNamespace(has_planner=lambda _: False)
            server._client_ops = ClientOps(SimpleNamespace())
            status, _, body = await _send(
                server, "POST /api/v1/tasks/archive", _bearer(TOKEN), json.dumps({"task_id": task_id})
            )
            assert status == 200, body
            result = body["result"]
            assert result["task_id"] == task_id
            assert result["status"] == expected_status
            assert result["archived"] is True
            assert result["archived_at"]
            # Real task status is untouched.
            assert store.tasks[task_id]["status"] == expected_status

            # Idempotent re-archive keeps the same archived_at timestamp.
            status2, _, body2 = await _send(
                server, "POST /api/v1/tasks/archive", _bearer(TOKEN), json.dumps({"task_id": task_id})
            )
            assert status2 == 200
            assert body2["result"]["archived_at"] == result["archived_at"]

            # Unarchive restores the task.
            status3, _, body3 = await _send(
                server, "POST /api/v1/tasks/unarchive", _bearer(TOKEN), json.dumps({"task_id": task_id})
            )
            assert status3 == 200, body3
            assert body3["result"] == {"task_id": task_id, "status": expected_status, "archived": False}
            assert task_id not in await db_task_archive.archived_ids(pool=store)

    asyncio.run(check())


@pytest.mark.usefixtures("clients")
def test_archive_rejects_active_tasks_missing_tasks_invalid_ids_and_clients(monkeypatch, tmp_path):
    store = _seed_store()
    monkeypatch.setattr(db_task_archive, "get_pool", lambda: store)
    monkeypatch.setattr(db_tasks, "get_task", AsyncMock(side_effect=lambda tid, **_: store.tasks.get(tid)))

    async def check():
        async with _serving(tmp_path) as server:
            # Also simulate a stopped task that somehow still has a live planner attached.
            server._task_router = SimpleNamespace(has_planner=lambda tid: tid == "task-init")
            server._client_ops = ClientOps(SimpleNamespace())

            # Running task rejected with 409 conflict + typed details.
            status, _, body = await _send(
                server, "POST /api/v1/tasks/archive", _bearer(TOKEN), json.dumps({"task_id": "task-running"})
            )
            assert status == 409, body
            assert body["error"]["code"] == "conflict"
            assert body["error"]["details"] == {"status": "running", "reason": "task_active"}

            # Task with live planner rejected with 409 conflict.
            status, _, body = await _send(
                server, "POST /api/v1/tasks/archive", _bearer(TOKEN), json.dumps({"task_id": "task-init"})
            )
            assert status == 409, body
            assert body["error"]["code"] == "conflict"
            assert body["error"]["details"] == {"status": "init", "reason": "task_active"}

            # Unknown task -> 404.
            status, _, body = await _send(
                server, "POST /api/v1/tasks/archive", _bearer(TOKEN), json.dumps({"task_id": "task-missing"})
            )
            assert status == 404 and body["error"]["code"] == "not_found"
            status, _, body = await _send(
                server, "POST /api/v1/tasks/unarchive", _bearer(TOKEN), json.dumps({"task_id": "task-missing"})
            )
            assert status == 404 and body["error"]["code"] == "not_found"

            # Whitespace-only task_id -> 400 invalid.
            status, _, body = await _send(
                server, "POST /api/v1/tasks/archive", _bearer(TOKEN), json.dumps({"task_id": "   "})
            )
            assert status == 400 and body["error"]["code"] == "invalid"

            # Non-operator API client -> 403 forbidden.
            for path, payload in (
                ("/api/v1/tasks/archive", {"task_id": "task-stopped"}),
                ("/api/v1/tasks/unarchive", {"task_id": "task-stopped"}),
                ("/api/v1/tasks/archived_list", {}),
            ):
                status, _, body = await _send(server, f"POST {path}", _bearer(CLIENT_TOKEN), json.dumps(payload))
                assert status == 403 and body["error"]["code"] == "forbidden"

    asyncio.run(check())


def test_archived_list_orders_descending_and_skips_hard_deleted_rows(monkeypatch, tmp_path):
    store = _seed_store()
    store.settings[db_task_archive.KEY] = json.dumps({
        "task-stopped": {"archived_at": "2026-12-15T10:00:00+00:00", "status_at_archive": "stopped"},
        "task-draft": {"archived_at": "2026-12-15T12:00:00+00:00", "status_at_archive": "draft"},
        "task-deleted": {"archived_at": "2026-12-15T15:00:00+00:00", "status_at_archive": "failed"},
    })
    monkeypatch.setattr(db_task_archive, "get_pool", lambda: store)

    async def check():
        async with _serving(tmp_path) as server:
            server._client_ops = ClientOps(SimpleNamespace())
            status, _, body = await _send(server, "POST /api/v1/tasks/archived_list", _bearer(TOKEN), "{}")
            assert status == 200, body
            result = body["result"]
            assert result["count"] == 2
            assert [row["task_id"] for row in result["items"]] == ["task-draft", "task-stopped"]
            assert result["items"][0]["title"] == "Draft work"
            assert result["items"][0]["project_name"] == "Alpha"
            assert result["items"][1]["status"] == "stopped"
            api_v1.validate_arguments(api_v1.find("POST", "/api/v1/tasks/archived_list").result, result)

    asyncio.run(check())


def test_overview_excludes_archived_attention_ready_and_draft_while_keeping_completed(monkeypatch):
    store = _seed_store()
    monkeypatch.setattr(db_task_archive, "get_pool", lambda: store)
    monkeypatch.setattr(db_tasks, "get_pool", lambda: store)
    monkeypatch.setattr(overview.db_tasks, "names_and_projects_of", AsyncMock(return_value={}))
    monkeypatch.setattr(overview.db_llm_records, "spend_since", AsyncMock(return_value={}))
    monkeypatch.setattr(overview, "schedule_overview", AsyncMock(return_value={}))

    async def read_overview():
        return await overview.build_overview(
            task_router=SimpleNamespace(running_planners=lambda: []),
            worker_pool=SimpleNamespace(runs=lambda: []),
            manager=None,
            supervisor=SimpleNamespace(agent_status=lambda: {}),
        )

    async def check():
        before = await read_overview()
        assert before["tasks"]["attention"] == 2  # stopped + failed
        assert before["tasks"]["ready"] == 1
        assert before["tasks"]["draft"] == 1
        assert before["tasks"]["completed"] == 1

        # Archive stopped, failed, init, draft, and completed tasks.
        for tid in ("task-stopped", "task-failed", "task-init", "task-draft", "task-completed"):
            await db_task_archive.archive_task(tid, status=store.tasks[tid]["status"], pool=store)

        after = await read_overview()
        assert after["tasks"]["attention"] == 0
        assert after["tasks"]["ready"] == 0
        assert "draft" not in after["tasks"]  # zero drafts omitted per existing overview contract
        assert after["tasks"]["completed"] == 1  # historical completed count stays intact

        # Unarchive stopped task -> returns to attention count.
        assert await db_task_archive.unarchive_task("task-stopped", pool=store) is True
        restored = await read_overview()
        assert restored["tasks"]["attention"] == 1

    asyncio.run(check())


def test_work_list_open_and_ended_sections_exclude_archived_ids(monkeypatch):
    captured: list[tuple[str, tuple]] = []

    class _WorkListPool:
        async def fetch(self, sql: str, *args):
            captured.append((sql, args))
            return [{"id": None, "counts": "{}", "needs_you_total": 0}]

    monkeypatch.setattr(db_work_list, "get_pool", lambda: _WorkListPool())
    monkeypatch.setattr(db_task_archive, "archived_ids", AsyncMock(return_value={"task-stopped", "task-draft"}))

    async def check():
        await db_work_list.open_section(api_v1.OPERATOR)
        await db_work_list.ended_section(api_v1.OPERATOR)

    asyncio.run(check())

    assert len(captured) == 2
    open_sql, open_args = captured[0]
    ended_sql, ended_args = captured[1]
    assert "NOT (t.id=ANY($6))" in open_sql
    assert "NOT (t.id=ANY($6))" in ended_sql
    assert open_args[5] == ["task-draft", "task-stopped"]
    assert ended_args[5] == ["task-draft", "task-stopped"]
    assert open_args[6] == db_work_list._NEEDS_YOU_STATUSES


def test_pre_card_document_hash_stays_green():
    from tests.test_task_conversation_db import PRE_CARD_DOCUMENT, _manager_surface, _stripped_document

    surface = json.dumps(
        _manager_surface(_stripped_document()),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    assert hashlib.sha256(surface.encode()).hexdigest() == PRE_CARD_DOCUMENT
