"""Draft lifecycle, API boundaries and the explicit-off freeze on PostgreSQL.

Work mode now defaults on when no setting row exists; the tests here pin the off behavior an installation keeps
when it stores an explicit ``false``.
"""

import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import asyncpg
import pytest

from looper.agents import api_v1, projects as service, task_conversations_settings as settings
from looper.agents.action_levels import ActionLevel
from looper.agents.message import MANAGER_ADDRESS, TASK_ROUTER_ADDRESS, MessageEnvelope, MessageType
from looper.agents.ops import ErrorCode, OpError
from looper.agents.ops.service import MANAGER_TOOLS
from looper.agents.tiers.task import TaskRouter
from looper.db import cost_holds, projects, tasks
from tests.db_support import run_db, v1_api

GOLDEN = Path(__file__).parent / "fixtures" / "work_mode_off.json"


@pytest.fixture(autouse=True)
def defaults(monkeypatch):
    # Simulates an operator who explicitly turned work mode off; the read boundary is settings.enabled().
    monkeypatch.setattr(settings, "_enabled", False)
    monkeypatch.setattr(service, "_root", "")


async def project(pool, tmp_path, **fields):
    return await projects.create_project(name="Draft project", work_dir=str(tmp_path), pool=pool, **fields)


async def draft(pool, tmp_path, **data):
    owner = await project(pool, tmp_path)
    result = await service.create_task_core({"project_id": owner["id"], **data}, draft=True)
    return result["task_id"], owner


def test_create_draft_refused_when_off(monkeypatch, tmp_path):
    """An explicit off (the fixture pins it) keeps the old 409 conflict and writes nothing."""
    op = api_v1.find("POST", "/api/v1/tasks/create_draft")
    assert op.operator_only and op.risk == "write" and op.level is ActionLevel.INSIDE
    async def check(pool):
        owner = await project(pool, tmp_path)
        async with v1_api(tmp_path, pool) as call:
            status, body = await call("tasks.create_draft", {"project_id": owner["id"]})
        assert status == 409 and body["error"]["code"] == "conflict"
        assert body["error"]["message"] == "work mode is off (tasks.conversations.enabled)"
        assert await pool.fetchval("SELECT count(*) FROM tasks") == 0
    run_db(check, monkeypatch)


def test_create_draft_allowed_with_no_setting_row(monkeypatch, tmp_path):
    """With no stored row, load() applies the built-in default (on) and draft creation works."""
    async def check(pool):
        assert await pool.fetchval("SELECT count(*) FROM system_settings WHERE key=$1", settings.KEY) == 0
        await settings.load()
        assert settings.enabled() is True
        owner = await project(pool, tmp_path)
        async with v1_api(tmp_path, pool) as call:
            status, body = await call("tasks.create_draft", {"project_id": owner["id"]})
        assert status == 200, body
        assert body["result"]["status"] == "draft"
        assert await pool.fetchval("SELECT count(*) FROM tasks") == 1
    run_db(check, monkeypatch)


def test_create_draft(monkeypatch, tmp_path):
    async def check(pool):
        await pool.execute("INSERT INTO system_settings(key,value) VALUES ('ledger.enabled','true')")
        owner = await project(pool, tmp_path)
        await pool.execute("INSERT INTO workflows(key,name,definition) VALUES ('draft-default','Draft default','{}')")
        await pool.execute("UPDATE projects SET default_workflow='draft-default' WHERE id=$1", owner["id"])
        settings.set_enabled(True)
        async with v1_api(tmp_path, pool) as call:
            status, body = await call("tasks.create_draft", {"project_id": owner["id"]})
            assert status == 200, body
            made = body["result"]
            assert set(made) == {"task_id", "status", "created_at", "project_id", "workspace", "task_manager_profile"}
            assert made["status"] == "draft" and made["project_id"] == owner["id"]
            row = await tasks.get_task(made["task_id"])
            assert row["requirement"] == "" and row["title"] is None
            assert row["workflow"] is None
            assert row["work_dir"] == str(tmp_path)
            assert await pool.fetchval("SELECT count(*) FROM ledger_items WHERE task_id=$1", row["id"]) == 0
            assert (await call("tasks.create_draft", {}))[0] == 400
            assert (await call("tasks.create_draft", {"project_id": "missing-project"}))[0] in (400, 404)
            empty = await projects.create_project(name="No directory", pool=pool)
            assert (await call("tasks.create_draft", {"project_id": empty["id"]}))[0] == 400
            assert (await call("tasks.create_draft", {"project_id": owner["id"], "requirement": "hidden"}))[0] == 400
            assert (await call("tasks.create_draft", {"project_id": owner["id"]}, client=True))[0] == 403
    run_db(check, monkeypatch)


@pytest.mark.parametrize("data,kwargs", [
    ({"workflow": "none"}, {}), ({}, {"workflow": "none"}), ({}, {"template_name": "fixture"}),
    ({}, {"task_fields": {"template": {"key": "fixture"}}}),
    ({}, {"task_fields": {"schedule_id": "schedule-fixture"}}),
    ({"config": {"intent_rule_bound": True}}, {}),
])
def test_draft_rejects_workflow_template_schedule_and_rule(monkeypatch, tmp_path, data, kwargs):
    async def check(pool):
        owner = await project(pool, tmp_path)
        with pytest.raises(service.RequestError, match="a draft has no workflow, template, schedule or rule") as caught:
            await service.create_task_core({"project_id": owner["id"], **data}, draft=True, **kwargs)
        assert caught.value.status == service.HTTP_400
        assert await pool.fetchval("SELECT count(*) FROM tasks") == 0
    run_db(check, monkeypatch)


def test_draft_not_active(monkeypatch, tmp_path):
    assert tasks.DRAFT not in tasks.ACTIVE_STATUSES
    assert tasks.DRAFT not in tasks.RESTARTABLE_STATUSES
    assert tasks.STATUS_FILTERS[tasks.DRAFT] == (tasks.DRAFT,)
    async def check(pool):
        task_id, owner = await draft(pool, tmp_path)
        assert tasks.task_group("draft") is tasks.TaskGroup.DRAFT
        assert await tasks.others_active_in(str(tmp_path), "other-task") is False
        assert await tasks.started_task_ids(besides=[]) == []
        with pytest.raises(service.RequestError) as caught:
            await service.check_task_control(task_id, "restart")
        assert caught.value.status == service.HTTP_409
        router = TaskRouter(runtime_root=tmp_path)
        router._bus = SimpleNamespace(publish=AsyncMock())
        await router._handle_restart(MessageEnvelope.create(source=MANAGER_ADDRESS, target=TASK_ROUTER_ADDRESS,
            message_type=MessageType.TASK_RESTART, payload={"task_id": task_id}))
        assert task_id not in router._tasks and task_id not in router._planners
        await tasks.create_task(task_id="positive-active", requirement="Running fixture", project_id=owner["id"],
                                status="executing", work_dir=str(tmp_path), pool=pool)
        assert await tasks.others_active_in(str(tmp_path), task_id) is True
        await tasks.create_task(task_id="positive-pending", requirement="Pending fixture", project_id=owner["id"],
                                status="pending", work_dir=str(tmp_path), pool=pool)
        assert await tasks.started_task_ids(besides=[]) == ["positive-pending"]
    run_db(check, monkeypatch)


def test_draft_start(monkeypatch, tmp_path):
    async def check(pool):
        await pool.execute("INSERT INTO system_settings(key,value) VALUES ('ledger.enabled','true')")
        task_id, _ = await draft(pool, tmp_path)
        bus = SimpleNamespace(publish=AsyncMock())
        router = SimpleNamespace(has_planner=lambda _: False)
        with pytest.raises(service.RequestError, match="a draft needs a requirement before it starts") as caught:
            await service.start_ready_task(task_id, bus, MANAGER_ADDRESS)
        assert caught.value.status == service.HTTP_400
        assert (await tasks.get_task(task_id))["status"] == "draft"
        bus.publish.assert_not_awaited()
        from looper.agents.ops import tasks as manager_tasks
        with pytest.raises(OpError) as caught:
            await manager_tasks._control(SimpleNamespace(arguments={"task_id": task_id, "action": "start"}))
        assert caught.value.code is ErrorCode.CONFLICT
        assert str(caught.value) == (f"task {task_id} is draft, not ready: start only starts a task that "
                                     "was created and never started")
        edited = await service.edit_requirement(task_id, {"requirement": "Build the draft."},
            task_router=router, bus=bus, source=MANAGER_ADDRESS, via=service.VIA_TASK_PAGE)
        assert edited["version"] == 2
        versions = await pool.fetch("SELECT * FROM task_requirement_versions WHERE task_id=$1 ORDER BY version", task_id)
        assert [(v["version"], v["text"]) for v in versions] == [(1, ""), (2, "Build the draft.")]
        assert all(v["delivered_at"] is not None for v in versions)
        await service.start_ready_task(task_id, bus, MANAGER_ADDRESS)
        bus.publish.assert_awaited_once()
        envelope = bus.publish.call_args.args[0]
        assert envelope.message_type is MessageType.TASK_START and envelope.payload == {"task_id": task_id}
        # The TaskRouter consumes TASK_START through this database transition.
        started = await tasks.start_ready_task(task_id)
        assert started["status"] == "pending"
        assert await tasks.start_ready_task(task_id) is None
        assert await pool.fetchval("SELECT count(*) FROM ledger_items WHERE task_id=$1", task_id) == 1
    run_db(check, monkeypatch)


def test_draft_start_needs_directory(monkeypatch, tmp_path):
    async def check(pool):
        task_id, _ = await draft(pool, tmp_path, requirement="Build fixture")
        await pool.execute("UPDATE tasks SET work_dir='' WHERE id=$1", task_id)
        bus = SimpleNamespace(publish=AsyncMock())
        with pytest.raises(service.RequestError, match="has no directory") as caught:
            await service.start_ready_task(task_id, bus, MANAGER_ADDRESS)
        assert caught.value.status == service.HTTP_400
        assert (await tasks.get_task(task_id))["status"] == "draft"
        bus.publish.assert_not_awaited()
    run_db(check, monkeypatch)


def test_draft_console_http_lifecycle(monkeypatch, tmp_path):
    import httpx

    from looper.agents.bus import MessageBus
    from looper.agents.message import channel_address
    from looper.agents.ops.clients import ClientOps
    from looper.agents.ops.service import Platform
    from looper.db import api_clients
    from tests.test_api_v1_auth import _serving
    from tests.test_operator_auth import TOKEN

    async def check(pool):
        await pool.execute("INSERT INTO system_settings(key,value) VALUES ('ledger.enabled','true')")
        owner = await project(pool, tmp_path)
        _, client_token = await api_clients.create("Draft lifecycle client", pool=pool)
        settings.set_enabled(True)
        bus = MessageBus(runtime_root=tmp_path)
        publish = AsyncMock(wraps=bus.publish)
        bus.publish = publish
        router = TaskRouter(runtime_root=tmp_path)
        router._bus = bus
        start = AsyncMock()
        monkeypatch.setattr(router, "_start", start)
        try:
            async with _serving(tmp_path, listen=True) as server:
                server._task_router = router
                server._supervisor = SimpleNamespace(bus=bus)
                server._web_adapter = SimpleNamespace(_address=channel_address("web"))
                server._client_ops = ClientOps(Platform(bus=bus, task_router=router, runtime_root=tmp_path))
                assert server._port != 8767 and server._port > 0
                async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{server._port}",
                        headers={"Authorization": f"Bearer {TOKEN}"}, timeout=10) as client:
                    response = await client.post("/api/v1/tasks/create_draft", json={"project_id": owner["id"]})
                    assert response.status_code == 200, response.text
                    task_id = response.json()["result"]["task_id"]
                    response = await client.post("/api/v1/ops/task_control/start", json={"task_id": task_id})
                    assert response.status_code == 400, response.text
                    assert response.json()["error"]["message"] == "a draft needs a requirement before it starts"
                    assert (await tasks.get_task(task_id))["status"] == "draft"
                    response = await client.post("/api/v1/tasks/requirement_update", json={
                        "task_id": task_id, "requirement": "Build the HTTP fixture."})
                    assert response.status_code == 200, response.text
                    response = await client.post("/api/v1/ops/task_control/start", json={"task_id": task_id},
                        headers={"Authorization": f"Bearer {client_token}"})
                    # a client starts only a task it created: this draft is the operator's, so the policy refuses it
                    assert response.status_code == 403, response.text
                    assert response.json()["error"]["code"] == "forbidden"
                    assert (await tasks.get_task(task_id))["status"] == "draft"
                    response = await client.post("/api/v1/ops/task_control/start", json={"task_id": task_id})
                    assert response.status_code == 200, response.text
                    assert (await tasks.get_task(task_id))["status"] == "draft"
                    messages = [call.args[0] for call in publish.await_args_list
                                if call.args[0].message_type is MessageType.TASK_START]
                    assert len(messages) == 1
                    await router._handle_start(messages[0])
                    assert (await tasks.get_task(task_id))["status"] == "pending"
                    start.assert_awaited_once()
                    await router._handle_start(messages[0])
                    start.assert_awaited_once()
                    assert await pool.fetchval("SELECT count(*) FROM ledger_items WHERE task_id=$1", task_id) == 1
        finally:
            await bus.shutdown()
    run_db(check, monkeypatch)


def test_draft_delete(monkeypatch, tmp_path):
    async def check(pool):
        task_id, _ = await draft(pool, tmp_path)
        async with v1_api(tmp_path, pool) as call:
            status, body = await call("tasks.delete", {"task_id": task_id})
        assert status == 200, body
        assert await tasks.get_task(task_id) is None
    run_db(check, monkeypatch)


def test_draft_shape_check(monkeypatch, tmp_path):
    from looper.db import bridge_upgrade, connection
    from looper.db.migrations import task_drafts
    async def check(pool):
        owner = await project(pool, tmp_path)
        for status in ("init", "executing", "completed"):
            await tasks.create_task(task_id=f"legacy-{status}", requirement="", status=status,
                                    project_id=owner["id"], pool=pool)
        async with pool.acquire() as conn:
            assert await task_drafts.pending(conn) is False
            assert await conn.fetchval("SELECT convalidated FROM pg_constraint WHERE conrelid='tasks'::regclass "
                                      "AND conname='tasks_draft_shape'") is True
            await connection.ensure_schema(conn)
            assert {row["name"] for row in await conn.fetch("SELECT name FROM schema_migrations")} == {
                bridge_upgrade.BASELINE}
            await conn.execute("ALTER TABLE tasks DROP CONSTRAINT tasks_draft_shape")
            await conn.execute("DELETE FROM schema_migrations WHERE name=ANY($1::text[])",
                               ["task_drafts", "task_drafts_online"])
            assert await task_drafts.pending(conn) is True
            await task_drafts.apply(conn, sql="", state={})
            assert await task_drafts.pending(conn) is False
            await task_drafts.apply(conn, sql="", state={})
            assert await conn.fetchval("SELECT convalidated FROM pg_constraint WHERE conrelid='tasks'::regclass "
                                      "AND conname='tasks_draft_shape'") is False
            await connection._finish_online(conn)
            assert await conn.fetchval("SELECT convalidated FROM pg_constraint WHERE conrelid='tasks'::regclass "
                                      "AND conname='tasks_draft_shape'") is True
            assert {row["name"] for row in await conn.fetch("SELECT name FROM schema_migrations")} == {
                bridge_upgrade.BASELINE, "task_drafts", "task_drafts_online"}
        for column, value in (("schedule_id", "fixture-schedule"), ("completed_at", "2026-01-01T00:00:00Z")):
            with pytest.raises(asyncpg.CheckViolationError) as caught:
                await pool.execute(f"INSERT INTO tasks(id,project_id,status,requirement,{column}) "
                                   "VALUES ('invalid-draft',$1,'draft','',$2)", owner["id"],
                                   value if column == "schedule_id" else datetime.fromisoformat(value))
            assert caught.value.constraint_name == "tasks_draft_shape"
        assert task_drafts.order == task_drafts.pending_order == task_drafts.online_order == 2050
    run_db(check, monkeypatch)


def test_cost_hold_leaves_draft(monkeypatch, tmp_path):
    async def check(pool):
        task_id, owner = await draft(pool, tmp_path)
        for name, status in ((task_id, "draft"), ("hold-ready", "init"), ("hold-live", "executing")):
            if name != task_id:
                await tasks.create_task(task_id=name, requirement="Fixture", status=status,
                                        project_id=owner["id"], pool=pool)
            await cost_holds.create_hold("task", name, "provider_priced_usd", 1, 2, "budget", task_id=name, pool=pool)
            assert (await tasks.get_task(name))["status"] == ("awaiting_budget" if status == "executing" else status)
    run_db(check, monkeypatch)


def test_task_page_counts_draft(monkeypatch, tmp_path):
    from looper.agents.overview import group_counts

    async def check(pool):
        task_id, owner = await draft(pool, tmp_path)
        await tasks.create_task(task_id="page-ready", requirement="Ready", status="init", project_id=owner["id"], pool=pool)
        async with v1_api(tmp_path, pool) as call:
            status, body = await call("tasks.page")
            assert status == 200, body
            page = body["result"]
            assert page["counts"]["draft"] == 1
            found = next(row for row in page["tasks"] if row["task_id"] == task_id)
            assert found["group"] == "draft"
            status, body = await call("tasks.page", {"status": "draft"})
            assert status == 200 and [row["task_id"] for row in body["result"]["tasks"]] == [task_id]
        assert await pool.fetchval("SELECT count(*) FROM tasks WHERE status=ANY($1::text[])", list(tasks.ACTIVE_STATUSES)) == 0
        counts = group_counts(await tasks.status_counts())
        assert counts["draft"] == 1
        assert counts["in_progress"] == counts["needs_you"] == 0
    run_db(check, monkeypatch)


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def test_work_mode_off_freeze(monkeypatch, tmp_path):
    from looper.agents.overview import group_counts

    frozen = json.loads(GOLDEN.read_text())
    assert settings.enabled() is False
    assert group_counts([]) == {"needs_you": 0, "in_progress": 0, "ready": 0, "attention": 0,
                                "completed": 0, "cancelled": 0, "other": 0, "total": 0, "other_statuses": {}}
    op = api_v1.find("POST", "/api/v1/tasks/create")
    assert _canonical(op.request) == _canonical(frozen["request"])
    manager = [{"name": t.name, "schema": t.schema, "description": t.description} for t in MANAGER_TOOLS]
    assert _canonical(manager) == _canonical(frozen["manager_tools"])
    ids = {item["operationId"] for methods in api_v1.document()["paths"].values() for item in methods.values()}
    old = set(frozen["operation_ids"])
    assert ids - old == {
        "attention.ack", "attention.undo", "attention.intents_reject",  # operator-only, no Manager tool
        "attention.manager_ack_get", "attention.manager_ack_update",  # operator-only switch of the Manager's tools
        "model_uses.list",  # read-only registry of where a model is called
        "model_uses.set", "model_uses.clear",  # write the global profile of one use (the role layer's own write)
        # Model mode operations have no Manager tools.
        "model_modes.list", "model_modes.get", "model_modes.create", "model_modes.update",
        "model_modes.delete", "model_modes.copy", "model_modes.switch", "model_modes.save_current",
        "mid_turn_steer.get", "mid_turn_steer.update",  # operator-only, no Manager tool
        "task_manager_direct_sandbox.get", "task_manager_direct_sandbox.update",  # operator-only, no Manager tool
        "tasks.body_resend",  # operator-only re-send of missing body parts, no Manager tool
        "tasks.create_draft", "task_conversations.get", "task_conversations.update", "tasks.done",
        "tasks.task_manager_profile_get", "tasks.task_manager_profile_set",
        "tasks.task_manager_branch_set", "tasks.task_manager_ref_report_resolve",  # operator-only, no Manager tool
        "projects.task_manager_sandbox_get", "projects.task_manager_sandbox_update",  # operator-only, no Manager tool
        "network_pause.get", "network_pause.update",
        "cross_runtime_fallback.get", "cross_runtime_fallback.update",  # operator-only, no Manager tool
        "task_container_guard.get", "task_container_guard.update",  # operator-only, no Manager tool
        "task_container_memory_cap.get", "task_container_memory_cap.update",  # operator-only, no Manager tool
        "manager_shell_sandbox.get", "manager_shell_sandbox.update",  # operator-only, no Manager tool
        # worker.interrupted_hint.enabled (default off; these only read and store it)
        "worker_interrupted_hint.get", "worker_interrupted_hint.update",
        # Chat-scope members, all operator-only with no Manager tool; they read or write settings that only act
        # once scoped routing is on (operations member: capability_sets.*, chat_scope_overrides.*; resident-cap
        # member: resident_limits.*).
        "capability_sets.get", "capability_sets.list", "chat_scope_overrides.delete", "chat_scope_overrides.list",
        "chat_scope_overrides.put", "resident_limits.get", "resident_limits.update",
        # Local DSH plugin registration: operator-only, no Manager tool.
        "dsh_plugins.list", "dsh_plugins.register", "dsh_plugins.select", "dsh_plugins.unregister",
        # The experimental switch for plugins on an Agent Profile: operator-only, no Manager tool.
        "dsh_plugins.switch_get", "dsh_plugins.switch_update",
        # The escalation ladder's project settings: operator-only, no Manager tool.
        "ladder_settings.get", "ladder_settings.update",
        # Host-level heavy-work admission: operator-only, no Manager tool.
        "host_admission.get", "host_admission.update", "host_admission.release",
        # Task-level advisor/advice_check profile and operator-only project default.
        "tasks.advisor_profile", "advisor_project_default.get", "advisor_project_default.update",
        # Process confinement is stored only. These operations do not confine a launch and have no Manager tool.
        "process_confinement.get", "process_confinement.update",
        "project_sandbox.get", "project_sandbox.update",
        # Lead research is operator-only and off until it is switched on. It has no Manager tool.
        "intents.research", "intents.research_settings_get", "intents.research_settings_put",
        # Per-session inbound message coalescing is operator-only and default off. It has no Manager tool.
        "inbound_coalesce.get", "inbound_coalesce.update",
        # Operator-confirmed API client requests: operator-only list/confirm/decline and read-only client status; no Manager tool.
        "client_requests.list", "client_requests.confirm", "client_requests.decline", "client_requests.status",
        # Global message routing Phase 1 & 2: operator-only chat admissions, routing rules and read-only simulation; no Manager tool.
        "channel_chat_admissions.list", "channel_chat_admissions.put", "channel_chat_admissions.delete",
        "routing.simulate",
        "routing_rules.list", "routing_rules.create", "routing_rules.update", "routing_rules.delete",
        # Mobile Backend Foundation (Phase M1): operator-only device pairing/management and APNs push config; no Manager tool.
        "mobile_devices.pair_create", "mobile_devices.list", "mobile_devices.update", "mobile_devices.revoke",
        "mobile_devices.test_push", "mobile_devices.udid_watch_create", "mobile_devices.udid_watch_poll",
        "mobile_devices.ios_usb_detect",
        "mobile_push.status", "mobile_push.configure", "mobile_push.test",
        # Direct-first Remote Access & Optional Relay (Phase A1): operator-only direct/Relay settings; no Manager tool.
        "remote_access.status", "remote_access.configure_direct", "remote_access.configure_relay",
        "remote_access.relay_join",
        # Provider Multi-Account Login Pool (Phase E1): operator-only pool management & quota polling; no Manager tool.
        "provider_pool.list", "provider_pool.import_host", "provider_pool.import_credential",
        "provider_pool.update", "provider_pool.remove", "provider_pool.poll_usage",
        "provider_pool.clear_cooldown",
        "provider_pool.oauth_start", "provider_pool.oauth_poll", "provider_pool.oauth_submit_code",
        "provider_pool.pin_session_account", "provider_pool.get_session_account",
        "provider_pool.bind_profile_account", "provider_pool.profile_bindings",
        "provider_pool.modes", "provider_pool.set_mode",
        # Operator session forking, session rename/archive prefs, and single-message Wire-Diet detail: operator-only; no Manager tool.
        "operator_chat.fork_session", "operator_chat.update_session", "operator_chat.message_detail",
        # Built-in task diff viewer: operator-only read-only git diff; no Manager tool.
        "tasks.diff",
        # Declarative worktree lifecycle hooks & pluggable remote env provider (Phase E5): operator-only, no Manager tool.
        "workspace_env.get_project", "workspace_env.update_project",
        "workspace_env.list_instances", "workspace_env.provision_test", "workspace_env.reap_instance",
        # Event-driven Webhook Gateway (Phase E2): operator-only webhook management & deliveries; no Manager tool.
        "webhooks.list", "webhooks.create", "webhooks.update", "webhooks.delete",
        "webhooks.rotate_secret", "webhooks.deliveries_list", "webhooks.test_fire",
        # Workbench file explorer & live preview port discovery: operator-only machine ops; no Manager tool.
        "tasks.files_list", "tasks.file_read", "tasks.file_write", "tasks.ports_list",
        # Workbench Git & PR / CI closed-loop panel: operator-only local git and gh operations; no Manager tool.
        "tasks.git_status", "tasks.git_commit_push", "tasks.pr_status", "tasks.pr_create",
        # Digital Employee Core Engine (DE-2): operator-only Playbooks, EntityWatch, Trust, Templates & Scratchpad; no Manager tool.
        "digital_employees.playbooks_list", "digital_employees.playbooks_upsert",
        "digital_employees.playbooks_delete", "digital_employees.playbooks_match",
        "digital_employees.triggers_list", "digital_employees.triggers_bind",
        "digital_employees.triggers_unbind", "digital_employees.watches_list",
        "digital_employees.watches_upsert", "digital_employees.watches_transition",
        "digital_employees.watches_poll",
        "digital_employees.watches_verify_fingerprint", "digital_employees.trust_list",
        "digital_employees.trust_set", "digital_employees.trust_record_outcome",
        "digital_employees.role_templates_list", "digital_employees.apply_role_template",
        "digital_employees.scratchpad_tidy", "digital_employees.scratchpad_undo",
        "digital_employees.consolidate_managers", "digital_employees.split_to_backoffice",
        "digital_employees.generate_warroom", "digital_employees.generate_meeting_brief",
        "digital_employees.blueprint_export", "digital_employees.blueprint_import",
        "digital_employees.blueprint_rollback", "digital_employees.soul_assembly",
        # Unified InboundEvent Bus & Diff-Gated Self-Learning Flywheel (DE-3): operator-only, no Manager tool.
        "inbound_bus.ingest", "inbound_bus.events_list", "inbound_bus.github_ingest",
        "learning_proposals.list", "learning_proposals.create", "learning_proposals.decide",
        # Digital Employee proactive governance presets, stale attention bulk-ack, and scoped ledger summary: operator-only.
        "proactive_delivery.apply_preset", "attention.acknowledge_stale", "ledger.summary",
        # Multi-profile cross-review & arbiter orchestrator: operator-only settings & synthesis; no Manager tool.
        "cross_review.presets_list", "cross_review.presets_save",
        "cross_review.presets_delete", "cross_review.evaluate_findings",
        # Inter-Employee Collab, Host Connector Vault, Heartbeat & Rule of Three (DE-4): operator-only, no Manager tool.
        "employee_collab.send", "employee_collab.list", "employee_collab.respond",
        "connector_vault.list", "connector_vault.upsert", "connector_vault.delete", "connector_vault.authorize",
        "ledger_heartbeat.run", "ledger_heartbeat.history",
        "learning_proposals.rule_of_three",
        # Task multimodal workspace attachments & non-active task archival: operator-only; no Manager tool.
        "tasks.attachments_list", "tasks.attachment_upload", "tasks.attachment_delete",
        "tasks.archive", "tasks.unarchive", "tasks.archived_list",
        # Quick Squad launch/presets, dynamic profile listing and operator AgentRoom directive post: no Manager tool.
        "profiles.list", "quick_squad.launch", "quick_squad.presets_list", "quick_squad.presets_save",
        "quick_squad.presets_delete", "tasks.room_post",
        # Multi-Model Brainstorm Room: operator-only blind proposals, critique, synthesis & exports; no Manager tool.
        "brainstorm.list", "brainstorm.get", "brainstorm.create",
        "brainstorm.run_round1", "brainstorm.run_critique", "brainstorm.ask",
        "brainstorm.synthesize", "brainstorm.export_erd", "brainstorm.convert_task",
        # Prompt Diet & Playbook Decomposer: operator-only deterministic preview, apply, snapshots & rollback; no Manager tool.
        "prompt_diet.preview", "prompt_diet.apply", "prompt_diet.snapshots", "prompt_diet.rollback",
        # Built-in System Incidents Ledger: list, summary, acknowledge & resolve; no Manager tool.
        "incidents.list", "incidents.summary", "incidents.acknowledge", "incidents.resolve",
        # Local CLI Session Importer: discover and import local Claude Code / Codex / Agy / Pi / Grok sessions; no Manager tool.
        "session_import.list", "session_import.import_session",
        # Project file browser/editor and bidirectional CLI session relay: operator-only, no Manager tool.
        "projects.files_list", "projects.file_read", "projects.file_write",
        "session_import.get_session_link", "session_import.sync_session", "session_import.prepare_cli_handoff",
        # Smart tiered routing, no-progress advisor and failure-to-eval flywheel: operator-only, no Manager tool.
        "eval_flywheel.capture", "eval_flywheel.list", "eval_flywheel.run_smoke",
        "no_progress.evaluate",
        "smart_routing.get", "smart_routing.preview", "smart_routing.update",
        "smart_routing.circuits_list", "smart_routing.circuit_reset", "smart_routing.evaluate_circuits",
        # Live Digital Employee coordinator & duplex LiveWorkerPool: operator-only; coordinator tools are dynamically mounted.
        "live_workers.list", "live_workers.read", "live_workers.start",
        "live_workers.send", "live_workers.stop", "live_workers.set_review",
        # Multi-Repo Workspace Groups (W14-B): operator-only companion repo config, atomic worktrees, status & cleanup; no Manager tool.
        "workspace_groups.get", "workspace_groups.set", "workspace_groups.provision_task_worktrees",
        "workspace_groups.aggregate_status", "workspace_groups.cleanup_task_worktrees",
        # Read-only token & budget spend analytics by time range, project, and task; no Manager tool.
        "cost_analytics",
        # 4-dimension collaboration efficiency metrics & global/project resident specialists + direct workbench chat.
        "metrics.collaboration_overview", "metrics.task_collaboration",
        "specialists.archive", "specialists.create", "specialists.direct_chat.close",
        "specialists.get", "specialists.list",
        "specialists.memory.approve_draft", "specialists.memory.rollback", "specialists.memory.update",
        "specialists.promote_from_dispatch", "specialists.update",
        # Operator-only cross-task search and workspace hygiene; no Manager tool.
        "tasks.search", "workspaces.cleanup_preview", "workspaces.cleanup_run",
        # Session-first Bot sessions, recursive Worker session trees & Project cross-Bot work summary; no Manager tool.
        "sessions.list", "sessions.get", "sessions.create", "sessions.update",
        "sessions.tree", "sessions.send", "sessions.archive", "sessions.restore",
        "sessions.spawn_workers", "sessions.prompt_inspect", "projects.work_summary",
        # Session-level routing events, Route Capsule reroute/recall, proposal confirmation & Bot ownership transfer.
        "session_routing.events_list", "session_routing.reroute", "session_routing.recall",
        "session_routing.reassign_bot", "session_routing.confirm_proposal",
        # Real-time Multi-Agent Fleet Pulse snapshot for Web IDE & Mac App; operator-only, no Manager tool.
        "fleet.pulse",
        # Per-Bot 4-tier operational memory, bidirectional mirror, RFC 0001 Tidy-up, 1-click Undo & convergence; operator-only.
        "bot_memories.list", "bot_memories.get", "bot_memories.update",
        "bot_memories.undo", "bot_memories.tidy", "bot_memories.converge",
        # Host Credential Broker (M4 Track B, #2294): operator-only status, lease listing, revocation & default-off toggle.
        "credential_broker.status", "credential_broker.list_leases",
        "credential_broker.revoke_lease", "credential_broker.update_config",
        # Remote execution hosts, env doctor, and orphan reaper (M4 Track C): operator-only, no Manager tool.
        "execution_hosts.list", "execution_hosts.upsert", "execution_hosts.delete",
        "execution_hosts.doctor", "execution_hosts.reap_orphans",
        # Code-level merge contract gates and decision ledger (default off); operator-only, no Manager tool.
        "contract_gates.policy_get", "contract_gates.policy_set",
        "contract_gates.preapproval_create", "contract_gates.preapproval_revoke",
        "contract_gates.preapproval_list", "contract_gates.package_submit",
        "contract_gates.evaluate_merge", "contract_gates.decisions_list",
        # Unified Work Items ledger, Needs You decision cards, and Waiting wakeups (M1 Track A); no Manager tool while default-off.
        "work_items.create", "work_items.list", "work_items.get", "work_items.update",
        "work_items.comment", "work_items.link", "work_items.set_status",
        "work_items.answer", "work_items.done", "work_items.cancel",
        # Event-driven Automations, --precheck zero-token gating, and watch-pr loop (default-off); no Manager tool.
        "automations.create", "automations.list", "automations.get", "automations.update",
        "automations.delete", "automations.trigger", "automations.runs_list", "automations.watch_pr",
        # M3 Track A intelligence-loop observability, unpriced_runs diagnosis, and eval flywheel export; operator-only.
        "metrics.intelligence_loop", "metrics.unpriced_runs_diagnose",
        "eval_flywheel.export_task_case", "eval_flywheel.list_exports",
        # Inline Visuals & Chat-as-Config first-turn Onboarding (default-off); operator-only, no Manager tool.
        "onboarding.settings_get", "onboarding.settings_update", "onboarding.state_get",
        "onboarding.quick_create_bot", "onboarding.generate_soul_draft", "onboarding.apply_soul_draft",
        "onboarding.dismiss_soul_draft", "onboarding.dismiss_setup_card",
        # Async Bot Mail & Peer Bot Directory (v2.19.0 Track A, default-off); no static Manager tool.
        "bot_mail.settings_get", "bot_mail.settings_set", "bot_mail.directory",
        "bot_mail.threads_list", "bot_mail.thread_get", "bot_mail.send",
        "bot_mail.reply", "bot_mail.thread_close",
        # Multi-Bot Group Rooms (v2.19.0 Track B, default-off); no static Manager tool.
        "bot_rooms.settings_get", "bot_rooms.settings_set", "bot_rooms.list",
        "bot_rooms.create", "bot_rooms.get", "bot_rooms.members_update",
        "bot_rooms.post", "bot_rooms.archive",
        # Worktree Live Diff & Inline Comments (v2.20.0 Track A, default-off); operator-only, no Manager tool.
        "worktree_diff.files", "worktree_diff.file_patch",
        "worktree_diff.comment_create", "worktree_diff.comment_list",
        "worktree_diff.comment_update", "worktree_diff.comments_inject",
        # Unified Linear-style Task Board, Magpie Trace Inspector, and Remote Devbox Diff/Port-Forward (v2.20.1 Track A).
        "dashboard.task_board", "dashboard.task_workspace",
        "llm_traces.search", "llm_traces.waterfall", "llm_traces.request_detail", "llm_traces.diff_turns",
        "remote_worktree.diff_files", "remote_worktree.file_patch",
        "remote_worktree.port_forward_start", "remote_worktree.port_forward_stop",
        "remote_worktree.port_forward_list"}
    assert old - ids == set()
    async def check(pool):
        owner = await projects.create_project(name="Frozen project", work_dir=str(tmp_path), pool=pool)
        result = await api_v1.domain_for(op).run(None, op, {"project_id": owner["id"],
            "requirement": "  Build the frozen fixture.  ", "config": {"fixture": "fixed"},
            "goal_id": "frozen-goal", "workspace_mode": "in_place"}, api_v1.OPERATOR, {})
        row = dict(await pool.fetchrow("SELECT * FROM tasks WHERE id=$1", result["task_id"]))
        replacements = {str(tmp_path): "<workspace>", owner["id"]: "<project>", result["task_id"]: "<task>",
                        str(row["created_at"]): "<timestamp>", str(row["updated_at"]): "<timestamp>",
                        result["created_at"]: "<timestamp>"}
        def normalize(value):
            if isinstance(value, dict):
                return {key: normalize(item) for key, item in value.items()}
            if isinstance(value, list):
                return [normalize(item) for item in value]
            if value is None or isinstance(value, (bool, int, float)):
                return value
            return replacements.get(str(value), str(value))
        assert _canonical(normalize(result)) == _canonical(frozen["create_result"])
        assert row.pop("delivery") is None
        assert row.pop("coordinator_mode") == "planner"
        assert row.pop("coordinator_session_key") is None
        assert row.pop("review_enabled") is None
        assert row.pop("human_interventions") == 0
        assert row.pop("first_worker_started_at") is None
        assert _canonical(normalize(row)) == _canonical(frozen["create_row"])
    run_db(check, monkeypatch)
