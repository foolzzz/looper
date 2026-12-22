"""Unit tests for configurable Bot dispatch routing across projects, tasks, schedules and loopercli."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from looper import loopercli
from looper.agents import api_v1, projects as project_ops, schedules as schedule_ops
from looper.agents.managers_api import ManagerTools
from looper.agents.message import AgentAddress, MessageType, manager_address
from looper.agents.ops import API_CHANNEL, Call, ErrorCode, OpError, Turn, client_policy
from looper.agents.ops import config as ops_config, schedules as ops_schedules, tasks as ops_tasks
from looper.agents.ops.service import DEFAULT_SCOPE
from looper.agents.v1_domains import task_create as v1_task_create
from looper.db import migrations, projects as db_projects, schedules as db_schedules, tasks as db_tasks


def test_project_default_manager_migration_is_discovered_with_valid_ddl() -> None:
    mods = {m.name: m for m in migrations.discover()}
    assert "project_default_manager" in mods
    mod = mods["project_default_manager"]
    assert mod.order == 2790 and mod.pending_order == 2790
    assert "ALTER TABLE projects ADD COLUMN IF NOT EXISTS default_manager_id TEXT REFERENCES managers(id) ON DELETE SET NULL" in mod.fresh_ddl


# --- 1. Project-level default_manager_id ---


def test_project_create_and_update_validate_and_expose_default_manager_id(monkeypatch: pytest.MonkeyPatch) -> None:
    managers_map: dict[str, dict[str, Any]] = {
        "manager": {"id": "manager", "name": "Secretary", "enabled": True, "deleted_at": None},
        "manager-triage": {"id": "manager-triage", "name": "Triage", "enabled": True, "deleted_at": None},
        "manager-disabled": {"id": "manager-disabled", "name": "Paused", "enabled": False, "deleted_at": None},
        "manager-deleted": {"id": "manager-deleted", "name": "Gone", "enabled": False, "deleted_at": datetime.now(timezone.utc)},
        "manager-other-proj": {
            "id": "manager-other-proj", "name": "OtherProj", "enabled": True, "deleted_at": None,
            "task_scope": "projects", "scope_project_ids": ["proj-other"],
        },
        "manager-this-proj": {
            "id": "manager-this-proj", "name": "ThisProj", "enabled": True, "deleted_at": None,
            "task_scope": "projects", "scope_project_ids": ["proj-alerts"],
        },
    }
    stored: dict[str, dict[str, Any]] = {}

    async def fake_get_manager(manager_id: str, *, include_deleted: bool = False, pool: Any = None) -> dict[str, Any] | None:
        row = managers_map.get(manager_id)
        if row is None or (not include_deleted and row["deleted_at"] is not None):
            return None
        return dict(row)

    async def fake_create_project(**kwargs: Any) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        row = {
            "id": "proj-alerts", "name": kwargs["name"], "description": kwargs.get("description", ""),
            "work_dir": kwargs.get("work_dir", ""), "background": kwargs.get("background", ""),
            "default_workflow": kwargs.get("default_workflow"),
            "default_manager_id": kwargs.get("default_manager_id"),
            "knowledge_dir": kwargs.get("knowledge_dir"),
            "created_at": now, "updated_at": now, "task_count": 0, "active_count": 0, "schedule_count": 0,
            **(kwargs.get("execution") or {}),
        }
        stored[row["id"]] = row
        return dict(row)

    async def fake_update_project(project_id: str, **kwargs: Any) -> bool:
        if project_id not in stored:
            return False
        if kwargs.get("default_manager_id") is not ...:
            stored[project_id]["default_manager_id"] = kwargs["default_manager_id"]
        return True

    async def fake_get_project(project_id: str, *, manager_id: str | None = None, pool: Any = None) -> dict[str, Any] | None:
        row = stored.get(project_id)
        if row is None:
            return None
        mid = row.get("default_manager_id")
        mname = managers_map[mid]["name"] if mid in managers_map and managers_map[mid]["deleted_at"] is None else None
        return {**row, "default_manager_name": mname}

    from looper.db import managers as db_managers

    monkeypatch.setattr(db_managers, "get_manager", fake_get_manager)
    monkeypatch.setattr(db_projects, "create_project", fake_create_project)
    monkeypatch.setattr(db_projects, "update_project", fake_update_project)
    monkeypatch.setattr(db_projects, "get_project", fake_get_project)

    async def run() -> None:
        created = await project_ops.create_project({"name": "alerts", "default_manager_id": "manager-triage"})
        assert created["default_manager_id"] == "manager-triage"
        assert created["default_manager_name"] == "Triage"

        # Invalid, disabled, deleted, and out-of-scope managers are rejected with HTTP 400
        for bad_id, match in (
            ("manager-missing", "does not exist"),
            ("manager-deleted", "does not exist or was deleted"),
            ("manager-disabled", "disabled"),
            ("manager-other-proj", "scoped to other projects"),
        ):
            with pytest.raises(project_ops.RequestError, match=match) as exc:
                await project_ops.update_project("proj-alerts", {"default_manager_id": bad_id})
            assert exc.value.status == project_ops.HTTP_400

        # New project cannot choose a project-scoped manager (no project id in scope yet)
        with pytest.raises(project_ops.RequestError, match="scoped to other projects") as exc:
            await project_ops.create_project({"name": "other-alerts", "default_manager_id": "manager-this-proj"})
        assert exc.value.status == project_ops.HTTP_400

        # Updating an existing project to a manager scoped to that exact project succeeds
        scoped_ok = await project_ops.update_project("proj-alerts", {"default_manager_id": "manager-this-proj"})
        assert scoped_ok["default_manager_id"] == "manager-this-proj"

        # Clearing with None or empty string resets back to default (omitted from view)
        cleared = await project_ops.update_project("proj-alerts", {"default_manager_id": None})
        assert "default_manager_id" not in cleared
        assert "default_manager_name" not in cleared

        restored = await project_ops.update_project("proj-alerts", {"default_manager_id": "manager-triage"})
        assert restored["default_manager_id"] == "manager-triage"
        cleared_empty = await project_ops.update_project("proj-alerts", {"default_manager_id": "  "})
        assert "default_manager_id" not in cleared_empty

    asyncio.run(run())


# --- 2. Task creation target Bot resolution & wake routing ---


def test_task_create_manager_precedence_scope_and_start_wake(monkeypatch: pytest.MonkeyPatch) -> None:
    managers_map: dict[str, dict[str, Any]] = {
        "manager": {"id": "manager", "name": "Secretary", "enabled": True, "deleted_at": None, "task_scope": "all", "scope_project_ids": []},
        "manager-triage": {"id": "manager-triage", "name": "Triage", "enabled": True, "deleted_at": None, "task_scope": "all", "scope_project_ids": []},
        "manager-specialist": {"id": "manager-specialist", "name": "Specialist", "enabled": True, "deleted_at": None, "task_scope": "own", "scope_project_ids": []},
        "manager-other-proj": {"id": "manager-other-proj", "name": "OtherProj", "enabled": True, "deleted_at": None, "task_scope": "projects", "scope_project_ids": ["proj-other"]},
        "manager-disabled": {"id": "manager-disabled", "name": "Paused", "enabled": False, "deleted_at": None, "task_scope": "own", "scope_project_ids": []},
    }
    project_row: dict[str, Any] = {
        "id": "proj-alerts", "name": "alerts", "work_dir": "/tmp/alerts",
        "default_manager_id": "manager-triage", "default_workflow": None,
    }
    created_rows: list[dict[str, Any]] = []
    started_calls: list[tuple[str, AgentAddress]] = []

    async def fake_get_manager(manager_id: str, *, include_deleted: bool = False, pool: Any = None) -> dict[str, Any] | None:
        return managers_map.get(manager_id)

    async def fake_find_project(name: str, *, pool: Any = None) -> dict[str, Any] | None:
        return dict(project_row) if name.lower() == "alerts" else None

    async def fake_create_task_core(data: dict[str, Any], *, task_fields: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        tid = f"task-{len(created_rows) + 1}"
        created_rows.append({"task_id": tid, **(task_fields or {})})
        return {
            "task_id": tid, "status": "init", "created_at": datetime.now(timezone.utc),
            "project_id": project_row["id"], "workspace": {"mode": "worktree"},
            "project": dict(project_row), "project_created": False,
            "work_dir": project_row["work_dir"], "name": data.get("title") or tid,
            "configuration": "任务已创建：\n- 项目：alerts\n\n现在开始吗？",
        }

    async def fake_start_ready_task(task_id: str, bus: Any, source: AgentAddress, *, pool: Any = None, live_workers: Any = None) -> dict[str, Any]:
        started_calls.append((task_id, source))
        return {"started": task_id, "project_id": project_row["id"]}

    async def fake_start_allowed(turn: Turn) -> bool:
        return True

    from looper.db import managers as db_managers

    monkeypatch.setattr(db_managers, "get_manager", fake_get_manager)
    monkeypatch.setattr(db_projects, "find_project_by_name", fake_find_project)
    monkeypatch.setattr(ops_tasks, "create_task_core", fake_create_task_core)
    monkeypatch.setattr(project_ops, "start_ready_task", fake_start_ready_task)
    monkeypatch.setattr(ops_tasks, "_start_allowed", fake_start_allowed)

    platform = SimpleNamespace(bus=object(), live_workers=None)

    async def run() -> None:
        # Precedence 1: Explicit manager_id wins over project.default_manager_id
        call1 = Call(
            {"project": "alerts", "title": "Explicit", "requirement": "Run triage",
             "manager_id": "manager-specialist", "start": True},
            Turn(channel=API_CHANNEL, chat="cli", message_id="m1"),
            platform,
        )
        ans1 = await ops_tasks._create(call1)
        assert ans1["manager_id"] == "manager-specialist"
        assert created_rows[-1]["manager_id"] == "manager-specialist"
        assert started_calls[-1] == (ans1["task_id"], manager_address("manager-specialist"))

        # Precedence 2: Omitting manager_id on API/operator/secretary inherits project.default_manager_id
        call2 = Call(
            {"project": "alerts", "title": "Inherit", "requirement": "Check alert", "start": True},
            Turn(channel=API_CHANNEL, chat="cli", message_id="m2", client_id="cli-1"),
            platform,
        )
        ans2 = await ops_tasks._create(call2)
        assert ans2["manager_id"] == "manager-triage"
        assert created_rows[-1]["manager_id"] == "manager-triage"
        assert started_calls[-1] == (ans2["task_id"], manager_address("manager-triage"))

        # Precedence 2b: Specialized Bot creating a task without explicit manager_id keeps its own call.manager_id
        specialized_scope = replace(DEFAULT_SCOPE, manager_id="manager-specialist",
                                    tasks=db_tasks.TaskFilter(manager_id="manager-specialist"))
        call3 = Call(
            {"project": "alerts", "title": "Own", "requirement": "Bot self task"},
            Turn(channel="lark", chat="oc_1", message_id="m3"),
            platform,
            scope=specialized_scope,
        )
        ans3 = await ops_tasks._create(call3)
        assert "manager_id" not in ans3
        assert created_rows[-1]["manager_id"] == "manager-specialist"

        # Scoped Bot cannot target a different manager_id
        call_escape = Call(
            {"project": "alerts", "title": "Escape", "requirement": "Try escape",
             "manager_id": "manager-triage"},
            Turn(channel="lark", chat="oc_1", message_id="m4"),
            platform,
            scope=specialized_scope,
        )
        with pytest.raises(OpError, match="cannot dispatch tasks to another Manager") as exc:
            await ops_tasks._create(call_escape)
        assert exc.value.code is ErrorCode.FORBIDDEN

        # Disabled explicit manager_id is refused
        call_disabled = Call(
            {"project": "alerts", "title": "Bad", "requirement": "Disabled target",
             "manager_id": "manager-disabled"},
            Turn(channel=API_CHANNEL, chat="cli", message_id="m5"),
            platform,
        )
        with pytest.raises(OpError, match="disabled") as exc:
            await ops_tasks._create(call_disabled)
        assert exc.value.code is ErrorCode.INVALID

        # Project-scoped target manager outside the project (or for a new project) is refused
        call_wrong_scope = Call(
            {"project": "alerts", "title": "WrongScope", "requirement": "Out of scope",
             "manager_id": "manager-other-proj"},
            Turn(channel=API_CHANNEL, chat="cli", message_id="m6"),
            platform,
        )
        with pytest.raises(OpError, match="scoped to other projects") as exc:
            await ops_tasks._create(call_wrong_scope)
        assert exc.value.code is ErrorCode.FORBIDDEN

        call_new_proj_scope = Call(
            {"project": "brand-new", "title": "NewProj", "requirement": "Out of scope",
             "work_dir": "/tmp/brand-new", "manager_id": "manager-other-proj"},
            Turn(channel=API_CHANNEL, chat="cli", message_id="m6b"),
            platform,
        )
        with pytest.raises(OpError, match="scoped to other projects") as exc:
            await ops_tasks._create(call_new_proj_scope)
        assert exc.value.code is ErrorCode.FORBIDDEN

        # Inherited default_manager_id that is out of project scope gracefully falls back to call.manager_id
        project_row["default_manager_id"] = "manager-other-proj"
        call_out_of_scope_default = Call(
            {"project": "alerts", "title": "OutOfScopeDefault", "requirement": "Use secretary"},
            Turn(channel=API_CHANNEL, chat="cli", message_id="m6c"),
            platform,
        )
        ans_oos = await ops_tasks._create(call_out_of_scope_default)
        assert "manager_id" not in ans_oos
        assert created_rows[-1]["manager_id"] == "manager"

        # Precedence 3: Disabled project default_manager_id gracefully falls back to call.manager_id ("manager")
        project_row["default_manager_id"] = "manager-disabled"
        call_fallback = Call(
            {"project": "alerts", "title": "Fallback", "requirement": "Use secretary"},
            Turn(channel=API_CHANNEL, chat="cli", message_id="m7"),
            platform,
        )
        ans_fb = await ops_tasks._create(call_fallback)
        assert "manager_id" not in ans_fb
        assert created_rows[-1]["manager_id"] == "manager"

    asyncio.run(run())


def test_start_ready_task_employee_mode_wakes_resolved_target_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    published: list[Any] = []
    stopped_coords: list[tuple[str, str]] = []

    class FakeBus:
        async def publish(self, envelope: Any) -> None:
            published.append(envelope)

    class FakeLiveWorkers:
        def cancel_pending_wakes(self, task_id: str) -> None:
            pass

        async def stop_coordinator(self, manager_id: str, coord_key: str, *, via: str = "") -> None:
            stopped_coords.append((manager_id, coord_key))

        async def stop_workers(self, *, task_id: str, action: str) -> None:
            pass

    async def fake_get_task(task_id: str, **kwargs: Any) -> dict[str, Any]:
        return {
            "id": task_id, "project_id": "proj-alerts", "status": db_tasks.READY,
            "manager_id": "manager-triage", "coordinator_mode": "employee",
            "coordinator_session_key": f"task:{task_id}", "title": "Alert triage",
            "requirement": "Investigate spike", "work_dir": "/tmp/alerts", "config": {},
        }

    async def fake_update_status(task_id: str, status: str, *, notify: bool = True) -> None:
        pass

    async def fake_record_activity(task_id: str, text: str, *, live_workers: Any = None) -> None:
        pass

    async def fake_revoke(scope: str) -> None:
        pass

    from looper.agents.ops import optional_capabilities

    monkeypatch.setattr(db_tasks, "get_task", fake_get_task)
    monkeypatch.setattr(db_tasks, "update_task_status", fake_update_status)
    monkeypatch.setattr(project_ops, "_record_employee_task_activity", fake_record_activity)
    monkeypatch.setattr(optional_capabilities, "desktop_revoke_on_background", fake_revoke)

    async def run() -> None:
        await project_ops.start_ready_task(
            "task-triage-1", FakeBus(), manager_address("manager-triage"), live_workers=FakeLiveWorkers(),
        )

    asyncio.run(run())
    assert stopped_coords == [("manager-triage", "task:task-triage-1")]
    assert len(published) == 1
    assert published[0].target == manager_address("manager-triage")
    assert published[0].message_type is MessageType.USER_MESSAGE


# --- 3. Editable schedule manager_id & validation ---


def test_schedule_update_changes_manager_id_and_validates_owner_and_notify_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    managers_map: dict[str, dict[str, Any]] = {
        "manager": {"enabled": True, "deleted_at": None, "task_policy": "free", "task_scope": "all", "scope_project_ids": []},
        "manager-triage": {"enabled": True, "deleted_at": None, "task_policy": "free", "task_scope": "all", "scope_project_ids": []},
        "manager-disabled": {"enabled": False, "deleted_at": None, "task_policy": "free", "task_scope": "all", "scope_project_ids": []},
        "manager-other-proj": {"enabled": True, "deleted_at": None, "task_policy": "free", "task_scope": "projects", "scope_project_ids": ["proj-other"]},
    }
    schedule_row: dict[str, Any] = {
        "id": "sched-alerts-1", "project_id": "proj-alerts", "project_name": "alerts",
        "manager_id": "manager", "manager_name": "Secretary",
        "name": "Alert poll", "kind": "agent", "cron": "*/5 * * * *", "timezone": "UTC",
        "requirement": "Check alerts", "work_dir": "/tmp/alerts", "overlap": "skip", "max_parallel_runs": 3,
        "catch_up": "once", "run_timeout_mode": "inherit", "run_timeout_seconds": None,
        "run_budget_usd": None, "daily_budget_usd": None, "gate_command": None, "gate_timeout_seconds": None,
        "notify": "failures", "notify_format": "report", "notify_channel": None, "notify_chat": None,
        "user_gates": "off", "template_key": None, "template_inputs": {}, "command": None, "env": {}, "env_file": None,
        "success_deadline": None, "alert_failures_after": None, "alert_stale_after_seconds": None,
        "alert_overlap_after": None, "active_hours": None, "idle_only": False, "enabled": True,
        "profile_overrides": {}, "task_limits": {}, "created_via": "dashboard",
        "created_at": datetime.now(timezone.utc), "updated_at": datetime.now(timezone.utc),
        "next_fire_at": None, "last_fired_at": None, "last_success_at": None, "consecutive_failures": 0,
    }
    bindings: list[dict[str, Any]] = [
        {"channel_type": "lark", "chat_id": "oc_old_only", "manager_id": "manager", "manager_name": "Secretary",
         "chat_name": "Old Group", "enabled": True},
        {"channel_type": "lark", "chat_id": "oc_triage", "manager_id": "manager-triage", "manager_name": "Triage",
         "chat_name": "Triage Group", "enabled": True},
    ]
    allowlisted = [{"channel": "lark", "chat": "ou_operator123", "label": "Lark · ou_operator123", "channel_enabled": True}]
    updated_writes: list[dict[str, Any]] = []

    class FakeConn:
        async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
            if "FROM managers" in sql:
                return managers_map.get(args[0])
            return None

    @asynccontextmanager
    async def fake_tx():
        yield FakeConn()

    async def fake_lock_schedule(conn: Any, sid: str) -> dict[str, Any]:
        return dict(schedule_row)

    async def fake_update_schedule(conn: Any, sid: str, fields: dict[str, Any], **kwargs: Any) -> None:
        updated_writes.append(dict(fields))
        schedule_row.update(fields)

    async def fake_effective_schedule(conn: Any, row: dict[str, Any], *, enabled: bool = True) -> Any:
        err = await db_schedules.owner_error(conn, row["manager_id"], enabled=enabled,
                                             template_key=row.get("template_key"), project_id=row.get("project_id"))
        if err:
            raise ValueError(err)
        return SimpleNamespace(template=None)

    async def fake_answer(sid: str, *, runtime_root: Any = None) -> dict[str, Any]:
        name_map = {"manager": "Secretary", "manager-triage": "Triage"}
        return {"schedule": {**schedule_row, "schedule_id": sid, "manager_name": name_map.get(schedule_row["manager_id"])}}

    async def fake_allowlisted() -> list[dict[str, Any]]:
        return list(allowlisted)

    async def fake_bindings(*, pool: Any = None) -> list[dict[str, Any]]:
        return list(bindings)

    from looper.db import chat_bindings as db_chat_bindings, connection as db_connection
    from looper.agents import schedule_templates

    monkeypatch.setattr(db_connection, "transaction", fake_tx)
    monkeypatch.setattr(db_schedules, "lock_schedule", fake_lock_schedule)
    monkeypatch.setattr(db_schedules, "update_schedule", fake_update_schedule)
    monkeypatch.setattr(schedule_templates, "effective_schedule", fake_effective_schedule)
    monkeypatch.setattr(schedule_ops, "_schedule_answer", fake_answer)
    monkeypatch.setattr(schedule_ops, "_allowlisted_targets", fake_allowlisted)
    monkeypatch.setattr(db_chat_bindings, "notification_targets", fake_bindings)

    async def run() -> None:
        # Disabled target rejected
        with pytest.raises(project_ops.RequestError, match="disabled") as exc:
            await schedule_ops.update_schedule("sched-alerts-1", {"manager_id": "manager-disabled"})
        assert exc.value.status == project_ops.HTTP_400

        # Out-of-scope target rejected
        with pytest.raises(project_ops.RequestError, match="scoped to other projects") as exc:
            await schedule_ops.update_schedule("sched-alerts-1", {"manager_id": "manager-other-proj"})
        assert exc.value.status == project_ops.HTTP_400

        # Incompatible exclusive group chat notify_target rejected unless cleared
        schedule_row["notify_channel"] = "lark"
        schedule_row["notify_chat"] = "oc_old_only"
        with pytest.raises(project_ops.RequestError, match="bound to manager, not 'manager-triage'") as exc:
            await schedule_ops.update_schedule("sched-alerts-1", {"manager_id": "manager-triage"})
        assert exc.value.status == project_ops.HTTP_400

        # Allowlisted operator DM is compatible with any owner
        schedule_row["notify_chat"] = "ou_operator123"
        result = await schedule_ops.update_schedule("sched-alerts-1", {"manager_id": "manager-triage"})
        assert result["schedule"]["manager_id"] == "manager-triage"
        assert result["schedule"]["manager_name"] == "Triage"
        assert updated_writes[-1]["manager_id"] == "manager-triage"

    asyncio.run(run())


def test_ops_schedules_exposes_manager_and_blocks_scoped_transfer(monkeypatch: pytest.MonkeyPatch) -> None:
    view = {
        "schedule_id": "sched-1", "name": "Alert poll", "project_name": "alerts",
        "manager_id": "manager-triage", "manager_name": "Triage",
        "cron": "*/5 * * * *", "timezone": "UTC", "description": "Every 5 minutes",
        "kind": "agent", "enabled": True, "next_fire_at": None, "user_gates": "off",
        "notify_format": "report", "last_run": None, "consecutive_failures": 0,
    }
    listed = ops_schedules._listed(view)
    assert listed["manager_id"] == "manager-triage"
    assert listed["manager_name"] == "Triage"

    async def fake_project_named(name: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"id": "proj-alerts", "name": str(name)}

    monkeypatch.setattr(ops_schedules, "project_named", fake_project_named)

    scoped = replace(DEFAULT_SCOPE, manager_id="manager-triage", tool_scope=ManagerTools.TASKS,
                     tasks=db_tasks.TaskFilter(manager_id="manager-triage"))
    call = Call(
        {"action": "create", "project": "alerts", "fields": {"name": "X", "cron": "*/5 * * * *", "requirement": "R",
                                                             "manager_id": "manager"}},
        Turn(channel="lark", chat="oc_1", message_id="m1"),
        SimpleNamespace(),
        scope=scoped,
    )
    # Scoped Manager with tool_scope=ALL (task_scope=own) is ALSO blocked from reassigning schedule owner
    scoped_all_tools = replace(DEFAULT_SCOPE, manager_id="manager-triage", tool_scope=ManagerTools.ALL,
                               tasks=db_tasks.TaskFilter(manager_id="manager-triage"))
    call_all_tools = Call(
        {"action": "create", "project": "alerts", "fields": {"name": "X", "cron": "*/5 * * * *", "requirement": "R",
                                                             "manager_id": "manager"}},
        Turn(channel="lark", chat="oc_1", message_id="m2"),
        SimpleNamespace(),
        scope=scoped_all_tools,
    )
    async def check() -> None:
        with pytest.raises(OpError, match="cannot assign or transfer") as exc:
            await ops_schedules._authorize(call)
        assert exc.value.code is ErrorCode.FORBIDDEN
        with pytest.raises(OpError, match="cannot assign or transfer") as exc2:
            await ops_schedules._authorize(call_all_tools)
        assert exc2.value.code is ErrorCode.FORBIDDEN

    asyncio.run(check())


def test_scoped_manager_cannot_modify_project_default_manager_and_null_schema_valid() -> None:
    scoped_all_tools = replace(DEFAULT_SCOPE, manager_id="manager-triage", tool_scope=ManagerTools.ALL,
                               tasks=db_tasks.TaskFilter(manager_id="manager-triage"))
    call = Call(
        {"action": "update", "project": "alerts", "default_manager_id": "manager"},
        Turn(channel="lark", chat="oc_1", message_id="m1"),
        SimpleNamespace(),
        scope=scoped_all_tools,
    )
    async def check() -> None:
        with pytest.raises(OpError, match="cannot change a project's default_manager_id") as exc:
            await ops_config._project_action(call)
        assert exc.value.code is ErrorCode.FORBIDDEN

    asyncio.run(check())

    # OpenAPI schema for projects.update accepts both string and null for default_manager_id
    op = api_v1.find("POST", "/api/v1/ops/projects/update")
    assert op is not None
    api_v1.validate_arguments(op.request, {"project": "alerts", "default_manager_id": None})
    api_v1.validate_arguments(op.request, {"project": "alerts", "default_manager_id": "manager-triage"})


def test_v1_task_create_manager_enforces_project_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    managers_map: dict[str, dict[str, Any]] = {
        "manager-other-proj": {
            "id": "manager-other-proj", "name": "Other", "enabled": True, "deleted_at": None,
            "task_scope": "projects", "scope_project_ids": ["proj-other"],
        },
    }

    async def fake_get_manager(manager_id: str, *, include_deleted: bool = False, pool: Any = None) -> dict[str, Any] | None:
        return managers_map.get(manager_id)

    async def fake_get_project(project_id: str, **_kwargs: Any) -> dict[str, Any] | None:
        return {"id": project_id, "name": "alerts", "default_manager_id": "manager-other-proj"}

    from looper.db import managers as db_managers

    monkeypatch.setattr(db_managers, "get_manager", fake_get_manager)
    monkeypatch.setattr(db_projects, "get_project", fake_get_project)

    async def run() -> None:
        with pytest.raises(OpError, match="scoped to other projects") as exc:
            await v1_task_create._resolve_v1_manager_id({"project_id": "proj-alerts", "manager_id": "manager-other-proj"})
        assert exc.value.code is ErrorCode.FORBIDDEN
        assert await v1_task_create._resolve_v1_manager_id({"project_id": "proj-alerts"}) == "manager"

    asyncio.run(run())


# --- 4. loopercli flag generation & client policy ---


@pytest.mark.parametrize("argv,expected_path,expected_body", [
    (
        ["task-create", "--project", "alerts", "--title", "Triage", "--requirement", "Check",
         "--manager-id", "manager-triage"],
        "/api/v1/ops/task_create",
        {"project": "alerts", "title": "Triage", "requirement": "Check", "manager_id": "manager-triage"},
    ),
    (
        ["schedules", "update", "--schedule", "sched-1", "--fields", '{"manager_id":"manager-triage"}'],
        "/api/v1/ops/schedules/update",
        {"schedule": "sched-1", "fields": {"manager_id": "manager-triage"}},
    ),
    (
        ["projects", "update", "--project", "alerts", "--default-manager-id", '"manager-triage"'],
        "/api/v1/ops/projects/update",
        {"project": "alerts", "default_manager_id": "manager-triage"},
    ),
    (
        ["projects", "update", "--project", "alerts", "--default-manager-id", "null"],
        "/api/v1/ops/projects/update",
        {"project": "alerts", "default_manager_id": None},
    ),
    (
        ["project-admin", "update", "--project-id", "proj-alerts",
         "--fields", '{"default_manager_id":"manager-triage"}'],
        "/api/v1/project_admin/update",
        {"project_id": "proj-alerts", "fields": {"default_manager_id": "manager-triage"}},
    ),
])
def test_loopercli_generates_manager_flags_and_posts_expected_bodies(
    argv: list[str], expected_path: str, expected_body: dict[str, Any],
) -> None:
    args = loopercli.build_parser(api_v1.document()).parse_args(argv)
    calls: list[tuple[Any, ...]] = []
    api = SimpleNamespace(call=lambda *parts: (calls.append(parts) or (200, {"status": "ok", "result": {}})))
    ctx = SimpleNamespace(api=lambda: api, as_json=True, session="dispatch-test")
    assert args._run(args, ctx) == 0
    assert calls == [("POST", expected_path, expected_body)]


def test_client_policy_allows_manager_id_on_task_create(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_find(name: str, **_kwargs: Any) -> dict[str, Any] | None:
        return {"id": "proj-alerts", "name": name} if name == "alerts" else None

    monkeypatch.setattr(db_projects, "find_project_by_name", fake_find)
    refusal = asyncio.run(client_policy.refusal(
        "task_create",
        {"requirement": "Check alert", "title": "Triage", "project": "alerts", "manager_id": "manager-triage"},
        client_id="client-a",
        write=True,
    ))
    assert refusal is None
