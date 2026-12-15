"""Unit tests for ``HttpServer._mobile_bootstrap`` payload completeness and filtering."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock

from looper.agents import attention
from looper.agents.broadcast import Broadcaster
from looper.agents.http_server import AgentHTTPServer
from looper.db import client_requests as db_client_requests
from looper.db import managers as db_managers
from looper.db import tasks as db_tasks
from looper.db import user_gates as db_user_gates


def _make_server() -> AgentHTTPServer:
    server = AgentHTTPServer.__new__(AgentHTTPServer)
    server._public_host = "looper.example.com"
    server._broadcaster = Broadcaster()
    server._managers = None
    return server


def test_mobile_bootstrap_populates_scope_tasks_gates_and_client_requests(monkeypatch):
    now = datetime(2026, 12, 14, 9, 0, tzinfo=timezone.utc)
    expires = datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(
        db_tasks,
        "list_tasks",
        AsyncMock(return_value=[
            {
                "id": "task-budget",
                "title": "Long refactor",
                "goal_id": None,
                "requirement": "Refactor billing",
                "status": "awaiting_budget",
                "phase": "awaiting_budget",
                "project_id": "proj-1",
                "project_name": "Billing Core",
                "created_at": now,
            },
            {
                "id": "task-run",
                "title": "Run tests",
                "goal_id": None,
                "requirement": "Run suite",
                "status": "running",
                "phase": "implementing",
                "project_id": "proj-2",
                "project_name": "Mobile App",
                "process_record": {"pr_number": 2484, "changed_files": ["a.swift", "b.swift"]},
                "created_at": now,
            },
            {
                "id": "task-done",
                "title": "Already finished",
                "goal_id": None,
                "requirement": "Old work",
                "status": "completed",
                "phase": "completed",
                "project_id": "proj-2",
                "project_name": "Mobile App",
                "created_at": now,
            },
        ]),
    )

    monkeypatch.setattr(
        db_user_gates,
        "list_gates",
        AsyncMock(return_value=[
            {
                "task_id": "task-run",
                "title": "Run tests",
                "goal_id": None,
                "requirement": "Run suite",
                "step_id": "step-1",
                "step_key": "deploy-gate",
                "gate_id": 42,
                "topic": "Approve release",
                "findings": "All 120 checks passed.",
                "agenda": [{"id": "a1", "question": "Proceed?", "status": "open", "options": ["Yes", "No"]}],
                "state": "open",
                "waiting_for_planner": False,
                "opened_at": now,
            },
            {
                "task_id": "task-run",
                "title": "Run tests",
                "goal_id": None,
                "requirement": "Run suite",
                "step_id": "step-2",
                "step_key": "already-replied-gate",
                "gate_id": 43,
                "topic": "Waiting for planner",
                "findings": "User already answered.",
                "agenda": [],
                "state": "discussing",
                "waiting_for_planner": True,
                "opened_at": now,
            },
        ]),
    )

    monkeypatch.setattr(
        db_client_requests,
        "pending_summary",
        AsyncMock(return_value=(
            [
                {
                    "id": "cr-00112233445566778899aabb",
                    "client_id": "cli-1",
                    "client_name": "CI Bot",
                    "operation_id": "tasks.configure",
                    "arguments": {"task_id": "task-run", "budget_usd": 5},
                    "impact": "Raises budget cap to $5.",
                    "state": "pending",
                    "created_at": now,
                    "expires_at": expires,
                },
            ],
            1,
        )),
    )

    monkeypatch.setattr(attention, "enabled", AsyncMock(return_value=True))
    monkeypatch.setattr(
        attention,
        "collect",
        AsyncMock(return_value={
            "total": 3,
            "sections": [{"kind": "gates", "state": "ok", "count": 1}, {"kind": "cost", "state": "ok", "count": 2}],
        }),
    )

    monkeypatch.setattr(
        db_managers,
        "list_managers",
        AsyncMock(return_value=[
            {"id": "manager", "name": "Main Manager", "enabled": True, "routing_mode": "global"},
            {"id": "specialist", "name": "iOS Specialist", "enabled": False, "routing_mode": "explicit_only"},
        ]),
    )

    from looper.agents.ops import optional_capabilities

    monkeypatch.setattr(
        optional_capabilities,
        "list_pending_desktop",
        AsyncMock(return_value={"grants": [{"id": "g-1"}], "confirmations": [{"id": "c-1"}, {"id": "c-2"}]}),
    )

    server = _make_server()
    snapshot = asyncio.run(server._mobile_bootstrap({"device_id": "dev-abc123", "scope": "read_only"}))

    assert snapshot["device_id"] == "dev-abc123"
    assert snapshot["device_scope"] == "read_only"
    assert snapshot["unread_attention"] == {"enabled": True, "total": 3, "counts": {"gates": 1, "cost": 2}}
    assert snapshot["pending_desktop_approvals_count"] == 3
    assert snapshot["managers_count"] == 1
    assert snapshot["managers"] == [
        {"id": "manager", "name": "Main Manager", "state": "enabled"},
        {"id": "specialist", "name": "iOS Specialist", "state": "disabled"},
    ]
    assert snapshot["routing_mode"] == "global"

    assert len(snapshot["active_tasks"]) == 2
    budget_task, run_task = snapshot["active_tasks"]
    assert budget_task["task_id"] == "task-budget"
    assert budget_task["project_name"] == "Billing Core"
    assert budget_task["phase"] == "awaiting_budget"
    assert budget_task["has_cost_hold"] is True
    assert budget_task["has_pr"] is False
    assert budget_task["changed_files_count"] is None

    assert run_task["task_id"] == "task-run"
    assert run_task["project_name"] == "Mobile App"
    assert run_task["phase"] == "implementing"
    assert run_task["has_cost_hold"] is False
    assert run_task["has_pr"] is True
    assert run_task["changed_files_count"] == 2

    # Gate waiting for planner is filtered out; user-waiting gate includes full metadata.
    assert len(snapshot["pending_gates"]) == 1
    gate = snapshot["pending_gates"][0]
    assert gate["gate_id"] == 42
    assert gate["task_name"] == "Run tests"
    assert gate["step"] == "deploy-gate"
    assert gate["step_key"] == "deploy-gate"
    assert gate["findings"] == "All 120 checks passed."
    assert gate["agenda"] == [{"id": "a1", "question": "Proceed?", "status": "open", "options": ["Yes", "No"]}]
    assert gate["waiting_on"] == "user"

    # Client request includes rendered `shown` lines.
    assert len(snapshot["pending_client_requests"]) == 1
    req = snapshot["pending_client_requests"][0]
    assert req["request_id"] == "cr-00112233445566778899aabb"
    assert req["client_name"] == "CI Bot"
    assert isinstance(req["shown"], list) and len(req["shown"]) > 0
    assert any("CI Bot" in line for line in req["shown"])
    assert any("Raises budget cap to $5." in line for line in req["shown"])


def test_mobile_bootstrap_operator_session_has_none_device_scope(monkeypatch):
    monkeypatch.setattr(db_tasks, "list_tasks", AsyncMock(return_value=[]))
    monkeypatch.setattr(db_user_gates, "list_gates", AsyncMock(return_value=[]))
    monkeypatch.setattr(db_client_requests, "pending_summary", AsyncMock(return_value=([], 0)))
    monkeypatch.setattr(attention, "enabled", AsyncMock(return_value=False))
    monkeypatch.setattr(attention, "collect", AsyncMock(return_value={"total": 0, "sections": []}))
    monkeypatch.setattr(db_managers, "list_managers", AsyncMock(return_value=[]))

    server = _make_server()
    snapshot = asyncio.run(server._mobile_bootstrap(None))
    assert snapshot["device_id"] is None
    assert snapshot["device_scope"] is None
    assert snapshot["pending_desktop_approvals_count"] == 0
    assert snapshot["managers"] == []
