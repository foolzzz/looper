"""Contract regression tests for unified dashboard board and workspace detail APIs."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from typing import Any

from looper.agents import api_v1
from looper.agents.v1_domains import dashboard, operator_chat_streams


class _FakeConn:
    def __init__(
        self,
        *,
        projects: list[dict[str, Any]] | None = None,
        managers: list[dict[str, Any]] | None = None,
        tasks: list[dict[str, Any]] | None = None,
        work_items: list[dict[str, Any]] | None = None,
        links: list[dict[str, Any]] | None = None,
        gates: list[dict[str, Any]] | None = None,
        costs: list[dict[str, Any]] | None = None,
        comments: list[dict[str, Any]] | None = None,
        execution_hosts: list[dict[str, Any]] | None = None,
    ) -> None:
        self._projects = projects or []
        self._managers = managers or []
        self._tasks = tasks or []
        self._work_items = work_items or []
        self._links = links or []
        self._gates = gates or []
        self._costs = costs or []
        self._comments = comments or []
        self._execution_hosts = execution_hosts or []

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        norm = " ".join(sql.split()).lower()
        if "from projects" in norm:
            return list(self._projects)
        if "from managers" in norm:
            return list(self._managers)
        if "from tasks" in norm:
            return list(self._tasks)
        if "from work_items" in norm:
            return list(self._work_items)
        if "from work_item_links" in norm:
            if args and isinstance(args[0], list):
                wanted = set(args[0])
                return [r for r in self._links if r.get("item_id") in wanted]
            if args:
                return [r for r in self._links if r.get("item_id") == args[0]]
            return list(self._links)
        if "from task_user_gates" in norm:
            if args and isinstance(args[0], list):
                wanted = set(args[0])
                return [r for r in self._gates if r.get("task_id") in wanted]
            if args:
                return [r for r in self._gates if r.get("task_id") == args[0]]
            return list(self._gates)
        if "from llm_records" in norm:
            return list(self._costs)
        if "from worktree_diff_comments" in norm:
            return list(self._comments)
        return []

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
        norm = " ".join(sql.split()).lower()
        if "from tasks" in norm:
            tid = args[0] if args else None
            return next((r for r in self._tasks if r.get("id") == tid), None)
        if "from work_items" in norm:
            wid = args[0] if args else None
            return next((r for r in self._work_items if r.get("item_id") == wid), None)
        if "from worktree_diff_comments" in norm:
            key = args[0] if args else None
            return next((r for r in self._comments if r.get("worktree_key") == key), None)
        if "from execution_hosts" in norm:
            ref = args[0] if args else None
            return next(
                (r for r in self._execution_hosts if r.get("host_id") == ref or r.get("name") == ref),
                None,
            )
        return None

    async def fetchval(self, sql: str, *args: Any) -> Any:
        norm = " ".join(sql.split()).lower()
        if "from work_item_links" in norm:
            tid = args[0] if args else None
            row = next(
                (r for r in self._links if r.get("target_kind") == "task" and r.get("target_ref") == tid),
                None,
            )
            return row.get("item_id") if row else None
        if "from projects" in norm:
            pid = args[0] if args else None
            row = next((r for r in self._projects if r.get("id") == pid), None)
            return row.get("name") if row else None
        if "from managers" in norm:
            mid = args[0] if args else None
            row = next((r for r in self._managers if r.get("id") == mid), None)
            return row.get("name") if row else None
        if "from llm_records" in norm:
            tid = args[0] if args else None
            row = next((r for r in self._costs if r.get("task_id") == tid), None)
            return row.get("total_cost", 0.0) if row else 0.0
        return None


class _FakeAcquire:
    def __init__(self, conn: _FakeConn) -> None:
        self._conn = conn

    async def __aenter__(self) -> _FakeConn:
        return self._conn

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return False


class _FakePool:
    def __init__(self, conn: _FakeConn) -> None:
        self._conn = conn

    def acquire(self) -> _FakeAcquire:
        return _FakeAcquire(self._conn)


def test_needs_you_payload_normalizes_work_item_options_and_user_gate(monkeypatch):
    now = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)

    async def _no_dispatches(**_kwargs):
        return []

    monkeypatch.setattr(dashboard.db_live_workers, "list_dispatches", _no_dispatches)

    conn = _FakeConn(
        projects=[{"id": "proj-1", "name": "Core"}],
        managers=[{"id": "manager", "name": "LeadBot"}],
        tasks=[
            {
                "id": "task-wi",
                "requirement": "Deploy migration",
                "status": "running",
                "phase": "working",
                "result_summary": "",
                "error": None,
                "created_at": now,
                "updated_at": now,
                "completed_at": None,
                "work_dir": "/tmp/wt-1",
                "workspace_dir": "/tmp/wt-1",
                "workspace_base": "main",
                "project_id": "proj-1",
                "manager_id": "manager",
                "config": {},
            },
            {
                "id": "task-gate",
                "requirement": "Review release plan",
                "status": "waiting_user",
                "phase": "gate",
                "result_summary": "",
                "error": None,
                "created_at": now,
                "updated_at": now,
                "completed_at": None,
                "work_dir": "/tmp/wt-2",
                "workspace_dir": "/tmp/wt-2",
                "workspace_base": "main",
                "project_id": "proj-1",
                "manager_id": "manager",
                "config": {},
            },
        ],
        work_items=[
            {
                "item_id": "wi-1",
                "title": "Approve staging rollout",
                "summary": "Confirm rollout window",
                "status": "needs_you",
                "priority": "high",
                "manager_id": "manager",
                "project_id": "proj-1",
                "session_key": None,
                "worker_dispatch_id": None,
                "version": 3,
                "asks_json": json.dumps([
                    {
                        "id": "ask-rollout",
                        "question": "Proceed with staging rollout?",
                        "options": [
                            {"key": "approve", "label": "Approve", "description": "Ship now"},
                            {"key": "hold", "label": "Hold"},
                        ],
                        "recommended_index": 0,
                        "multi_select": False,
                        "allow_free_text": True,
                    }
                ]),
                "answers_json": "[]",
                "needs_you_since": now,
                "created_at": now,
                "updated_at": now,
                "closed_at": None,
            }
        ],
        links=[
            {
                "item_id": "wi-1",
                "target_kind": "task",
                "target_ref": "task-wi",
                "relation": "owns",
                "metadata_json": "{}",
            }
        ],
        gates=[
            {
                "step_id": "step-gate-1",
                "task_id": "task-gate",
                "topic": "Confirm architecture tradeoff",
                "created_at": now,
            }
        ],
    )
    pool = _FakePool(conn)

    board = asyncio.run(dashboard.build_task_board(pool=pool))
    by_task = {c["task_id"]: c for c in board["items"]}

    wi_ny = by_task["task-wi"]["needs_you"]
    assert wi_ny["source"] == "work_item"
    assert wi_ny["item_id"] == "wi-1"
    assert wi_ny["version"] == 3
    assert wi_ny["ask_id"] == "ask-rollout"
    assert wi_ny["recommended_index"] == 0
    assert wi_ny["recommended_key"] == "approve"
    assert wi_ny["title"] == "Approve staging rollout"
    assert isinstance(wi_ny["options"], list) and len(wi_ny["options"]) == 2
    assert wi_ny["options"][0] == {
        "key": "approve",
        "label": "Approve",
        "description": "Ship now",
        "recommended": True,
    }
    assert wi_ny["options"][1]["key"] == "hold"
    assert wi_ny["options"][1]["recommended"] is False

    gate_ny = by_task["task-gate"]["needs_you"]
    assert gate_ny["source"] == "user_gate"
    assert gate_ny["item_id"] is None
    assert gate_ny["step_id"] == "step-gate-1"
    assert gate_ny["title"] == "Confirm architecture tradeoff"
    assert gate_ny["options"] == []

    # Workspace detail returns the same normalized needs_you structure
    ws_gate = asyncio.run(dashboard.build_task_workspace(task_id="task-gate", pool=pool))
    assert ws_gate["needs_you"]["source"] == "user_gate"
    assert ws_gate["needs_you"]["options"] == []
    assert ws_gate["needs_you"]["title"] == "Confirm architecture tradeoff"


def test_standalone_work_item_card_and_search(monkeypatch):
    now = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)

    async def _no_dispatches(**_kwargs):
        return []

    monkeypatch.setattr(dashboard.db_live_workers, "list_dispatches", _no_dispatches)

    conn = _FakeConn(
        managers=[{"id": "manager", "name": "Secretary"}],
        work_items=[
            {
                "item_id": "wi-standalone-1",
                "title": "Plan quarterly milestones",
                "summary": "sample roadmap checklist",
                "status": "planned",
                "priority": "normal",
                "manager_id": "manager",
                "project_id": None,
                "session_key": None,
                "worker_dispatch_id": None,
                "version": 1,
                "asks_json": "[]",
                "answers_json": "[]",
                "needs_you_since": None,
                "created_at": now,
                "updated_at": now,
                "closed_at": None,
            }
        ],
    )
    pool = _FakePool(conn)

    board = asyncio.run(dashboard.build_task_board(search="sample", pool=pool))
    assert len(board["items"]) == 1
    card = board["items"][0]
    assert card["card_id"] == "work_item:wi-standalone-1"
    assert card["task_id"] is None
    assert card["work_item_id"] == "wi-standalone-1"
    assert card["summary"] == "sample roadmap checklist"


def test_task_workspace_execution_host_dto_and_absent_host(monkeypatch):
    now = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)

    async def _no_dispatches(**_kwargs):
        return []

    monkeypatch.setattr(dashboard.db_live_workers, "list_dispatches", _no_dispatches)

    conn = _FakeConn(
        managers=[{"id": "manager", "name": "Secretary"}],
        tasks=[
            {
                "id": "task-remote",
                "requirement": "Run remote build",
                "status": "running",
                "phase": "working",
                "result_summary": "",
                "error": None,
                "created_at": now,
                "updated_at": now,
                "completed_at": None,
                "work_dir": "/remote/repo",
                "workspace_dir": "/remote/repo",
                "workspace_base": "main",
                "project_id": None,
                "manager_id": "manager",
                "config": {"execution_host": "devbox-prod"},
            },
            {
                "id": "task-local",
                "requirement": "Run local build",
                "status": "running",
                "phase": "working",
                "result_summary": "",
                "error": None,
                "created_at": now,
                "updated_at": now,
                "completed_at": None,
                "work_dir": "/local/repo",
                "workspace_dir": "/local/repo",
                "workspace_base": "main",
                "project_id": None,
                "manager_id": "manager",
                "config": {},
            },
        ],
        execution_hosts=[
            {
                "host_id": "host-devbox-01",
                "name": "devbox-prod",
                "host_kind": "ssh",
                "ssh_host": "devbox.internal",
                "remote_workdir": "/remote/repo",
                "enabled": True,
                "last_doctor_status": "ok",
            }
        ],
    )
    pool = _FakePool(conn)

    ws_remote = asyncio.run(dashboard.build_task_workspace(task_id="task-remote", pool=pool))
    assert ws_remote["execution_host"] == {
        "host_id": "host-devbox-01",
        "name": "devbox-prod",
        "host_kind": "ssh",
        "ssh_host": "devbox.internal",
        "remote_workdir": "/remote/repo",
        "enabled": True,
        "last_doctor_status": "ok",
    }

    ws_local = asyncio.run(dashboard.build_task_workspace(task_id="task-local", pool=pool))
    assert ws_local["execution_host"] is None


def test_operator_chat_send_schema_requires_object_target():
    import pytest
    from looper.agents.ops import OpError

    send_op = next(op for op in operator_chat_streams.OPERATIONS if op.operation_id == "operator_chat.send")

    # String target must be rejected
    with pytest.raises(OpError):
        api_v1.validate_arguments(send_op.request, {"text": "hello", "target": "planner-task-1"})

    # Structured planner target passes schema validation
    validated_planner = api_v1.validate_arguments(
        send_op.request,
        {"text": "hello", "target": {"kind": "planner", "task_id": "task-1"}, "message_id": "msg-1"},
    )
    assert validated_planner["target"] == {"kind": "planner", "task_id": "task-1"}

    # Structured task target passes schema validation
    validated_task = api_v1.validate_arguments(
        send_op.request,
        {"text": "hello", "target": {"kind": "task", "task_id": "task-1"}, "message_id": "msg-2"},
    )
    assert validated_task["target"] == {"kind": "task", "task_id": "task-1"}
