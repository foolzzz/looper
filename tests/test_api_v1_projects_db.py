"""Authenticated project CRUD, execution inheritance and cascade deletion confirmation on PostgreSQL."""

import pytest

from looper.agents import api_v1, schedules
from looper.agents.ops.client_policy import MESSAGE as CLIENT_REFUSAL
from looper.db import projects
from tests.db_support import DSN, run_db, v1_api
from tests.test_api_v1_project_role_templates_db import _api
from tests.test_ops_tasks_db import _task
from looper.agents.task_provenance import DIRECT

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
EXECUTION = {
    "task_budget_usd": 2.5, "task_budget_action": "wrap_up", "supervise_interval_seconds": 60,
    "review_policy": "all", "distill_lessons": "draft", "step_workspaces": "worktree",
    "workspace_links": [".venv", ".env"], "verification_paths": ["staging/config"], "task_workspaces": "in_place", "operator_notes": "off",
    "vault": "on", "max_step_retries": 3, "planner_roles": "on", "wait_commands": "on",
    "role_text_max_chars": 500, "user_gates": "off", "gate_reminder_hours": 12, "agent_room": "off",
    "room_post_per_minute": 4, "room_broadcasts_per_run": 2, "room_message_max_chars": 500,
    "room_messages_per_task": 20, "room_ping_pong_rounds": 2, "room_wait_max_seconds": 10,
    "room_consult_budget_usd": 0.25, "room_consult_timeout_seconds": 30, "room_consults_per_task": 2,
}
INTEGERS = [field for field, value in EXECUTION.items() if type(value) is int]


@pytest.mark.parametrize("root", ["", "/srv/projects"])
def test_project_list_reports_configured_root(tmp_path, monkeypatch, root):
    from looper.agents import projects as core

    async def run(pool):
        monkeypatch.setattr(core, "_root", root)
        project = await projects.create_project(name="Example", pool=pool)
        async with _api(tmp_path, pool) as call:
            for client in (False, True):
                status, answer = await call("project_admin.list", client=client)
                assert status == 200, answer
                assert answer["result"]["projects_root"] == root
                assert [p["project_id"] for p in answer["result"]["projects"]] == [project["id"]]
                status, compact = await call("/api/v1/ops/projects/list", client=client)
                assert status == 200, compact
                api_v1.validate_arguments(api_v1.find("POST", "/api/v1/ops/projects/list").result, compact["result"])
                assert [p["project"] for p in compact["result"]["projects"]] == ["Example"]
                if root:
                    assert compact["result"]["projects_root"] == root
                else:
                    assert "projects_root" not in compact["result"]

    run_db(run, monkeypatch, timeout=30)


def test_projects_root_applies_to_operator_creation_and_client_creation_is_refused(tmp_path, monkeypatch):
    from looper.agents import projects as core

    async def run(pool):
        monkeypatch.setattr(core, "_root", str(tmp_path / "projects"))
        async with _api(tmp_path, pool) as call:
            for client in (False, True):
                status, answer = await call("project_admin.create", {"name": f"Project {client}"}, client=client)
                directory = tmp_path / "projects" / f"project-{str(client).lower()}"
                if client:
                    assert status == 403 and answer["error"] == {"code": "forbidden", "message": CLIENT_REFUSAL}, answer
                    assert not directory.exists()
                    assert await pool.fetchval("SELECT count(*) FROM projects WHERE name = 'Project True'") == 0
                    continue
                assert status == 200, answer
                made = answer["result"]["project"]
                assert made["work_dir"] == str(directory) and directory.is_dir()
                assert (await projects.get_project(made["project_id"], pool=pool))["work_dir"] == str(directory)

    run_db(run, monkeypatch, timeout=30)


@pytest.mark.parametrize("client", [False, True], ids=["operator", "client"])
def test_real_crud_reads_back_changes_and_deletes_for_operator_and_is_refused_for_clients(tmp_path, monkeypatch, client):
    async def run(pool):
        keep = await projects.create_project(name="Keep", pool=pool)
        async with _api(tmp_path, pool) as call:
            status, answer = await call("project_admin.create", {"name": "Example", "description": "Description",
                "work_dir": "/srv/example", "background": "Background"}, client=client)
            if client:
                assert status == 403 and answer["error"] == {"code": "forbidden", "message": CLIENT_REFUSAL}, answer
                assert "confirmation_id" not in answer
                assert await pool.fetchval("SELECT count(*) FROM projects WHERE name = 'Example'") == 0
                return
            assert status == 200, answer
            made = answer["result"]["project"]
            pid = made["project_id"]
            assert made["task_workspaces"] == "worktree" and made["distill_lessons"] == "off"
            assert made["created_at"] and made["updated_at"]
            status, changed = await call("project_admin.update", {"project_id": pid, "fields": {
                "name": "Renamed", "description": "Changed", "work_dir": "", "background": ""}}, client=client)
            assert status == 200, changed
            view = changed["result"]["project"]
            assert [view[field] for field in ("name", "description", "work_dir", "background")] == [
                "Renamed", "Changed", "", ""]
            status, listed = await call("project_admin.list", client=client)
            assert status == 200 and view in listed["result"]["projects"]
            status, deleted = await call("project_admin.delete", {"project_id": pid}, client=client)
            assert status == 200 and deleted["result"] == {"deleted": pid}, deleted
            assert await projects.get_project(pid, pool=pool) is None
            assert (await projects.get_project(keep["id"], pool=pool))["name"] == "Keep"
    run_db(run, monkeypatch, timeout=30)


@pytest.mark.parametrize("path", ["project_admin.update", "/api/v1/ops/projects/update"])
@pytest.mark.parametrize("client", [True, False], ids=["client", "operator"])
def test_directory_change_with_command_schedules_runs_for_operator_and_is_refused_for_clients(tmp_path, monkeypatch, path, client):
    async def run(pool):
        project = await projects.create_project(name="Example", work_dir="/srv/a", pool=pool)
        made = await schedules.create_schedule(project["id"], {
            "name": "pull", "cron": "0 * * * *", "timezone": "UTC", "kind": "command", "command": "git pull",
            "requirement": ""}, provenance=DIRECT)
        await schedules.update_schedule(made["schedule"]["schedule_id"], {"enabled": True}, provenance=DIRECT)
        body = {"project_id": project["id"], "fields": {"work_dir": "/srv/b"}} if path == "project_admin.update" else {
            "project": "Example", "work_dir": "/srv/b"}
        async with _api(tmp_path, pool) as call:
            status, answer = await call(path, body, client=client)
            if client:
                assert status == 403 and answer["error"] == {"code": "forbidden", "message": CLIENT_REFUSAL}, answer
                assert "confirmation_id" not in answer and "impact" not in answer
                assert (await projects.get_project(project["id"], pool=pool))["work_dir"] == "/srv/a"
                return
            assert status == 200 and answer["status"] == "ok", answer
            assert (await projects.get_project(project["id"], pool=pool))["work_dir"] == "/srv/b"
    run_db(run, monkeypatch, timeout=30)


@pytest.mark.parametrize("path", ["project_admin.update", "/api/v1/ops/projects/update"])
def test_a_client_directory_change_is_refused_and_leaves_no_pending_confirmation(tmp_path, monkeypatch, path):
    async def run(pool):
        project = await projects.create_project(name="Example", work_dir="/srv/a", pool=pool)
        made = await schedules.create_schedule(project["id"], {
            "name": "pull", "cron": "0 * * * *", "timezone": "UTC", "kind": "command", "command": "git pull",
            "requirement": ""}, provenance=DIRECT)
        sid = made["schedule"]["schedule_id"]
        await schedules.update_schedule(sid, {"enabled": True}, provenance=DIRECT)
        body = {"project_id": project["id"], "fields": {"work_dir": "/srv/b"}} if path == "project_admin.update" else {
            "project": "Example", "work_dir": "/srv/b"}
        async with _api(tmp_path, pool) as call:
            status, answer = await call(path, body, client=True)
            assert status == 403 and answer["error"] == {"code": "forbidden", "message": CLIENT_REFUSAL}, answer
            assert "confirmation_id" not in answer and "impact" not in answer
            assert (await projects.get_project(project["id"], pool=pool))["work_dir"] == "/srv/a"
            assert (await schedules.get_schedule(sid))["schedule"]["command"] == "git pull"
    run_db(run, monkeypatch, timeout=30)


@pytest.mark.parametrize("field,value,expected", [
    *[(field, value, value) for field, value in EXECUTION.items()],
    *[(field, None, "off" if field == "distill_lessons" else None) for field in EXECUTION],
    ("task_budget_usd", "2.5", 2.5), ("room_consult_budget_usd", "0.25", 0.25),
    ("distill_lessons", True, "write"), ("distill_lessons", False, "off"), ("distill_lessons", "", "off"),
])
def test_execution_fields_have_canonical_create_update_and_db_readback(tmp_path, monkeypatch, field, value, expected):
    async def run(pool):
        async with _api(tmp_path, pool) as call:
            status, answer = await call("project_admin.create", {"name": "Example", field: value})
            assert status == 200 and answer["result"]["project"][field] == expected, answer
            pid = answer["result"]["project"]["project_id"]
            alternate = EXECUTION[field] if expected is None else None
            if field == "distill_lessons":
                alternate = "draft" if expected == "off" else "off"
            await projects.update_project(pid, execution={field: alternate}, pool=pool)
            status, answer = await call("project_admin.update", {"project_id": pid, "fields": {field: value}})
            assert status == 200 and answer["result"]["project"][field] == expected, answer
            row = await projects.get_project(pid, pool=pool)
            assert row[field] == expected
            status, answer = await call("project_admin.list", client=True)
            assert status == 200 and answer["result"]["projects"][0][field] == expected, answer
    run_db(run, monkeypatch, timeout=30)


@pytest.mark.parametrize("field", INTEGERS)
@pytest.mark.parametrize("invalid", [True, "1", 1.5])
def test_integer_execution_fields_reject_nonintegers_without_persisting(tmp_path, monkeypatch, field, invalid):
    async def run(pool):
        row = await projects.create_project(name="Example", execution={field: EXECUTION[field]}, pool=pool)
        async with _api(tmp_path, pool) as call:
            status, answer = await call("project_admin.update", {"project_id": row["id"],
                "fields": {"description": "Must not persist", field: invalid}})
            assert status == 400 and answer["error"]["code"] == "invalid", answer
            saved = await projects.get_project(row["id"], pool=pool)
            assert saved[field] == EXECUTION[field] and saved["description"] == ""
    run_db(run, monkeypatch, timeout=30)


@pytest.mark.parametrize("action", ["create", "update"])
def test_name_collision_is_conflict_and_preserves_original_project(tmp_path, monkeypatch, action):
    async def run(pool):
        original = await projects.create_project(name="Original", background="Keep", pool=pool)
        before = await projects.get_project(original["id"], pool=pool)
        other = await projects.create_project(name="Other", pool=pool)
        body = {"name": "Original", "background": "Must not persist"}
        if action == "update":
            body = {"project_id": other["id"], "fields": body}
        async with _api(tmp_path, pool) as call:
            status, answer = await call("project_admin." + action, body)
            assert status == 409 and answer["error"]["code"] == "conflict", answer
            assert await projects.get_project(original["id"], pool=pool) == before
            assert (await projects.get_project(other["id"], pool=pool))["name"] == "Other"
    run_db(run, monkeypatch, timeout=30)


@pytest.mark.parametrize("client", [False, True], ids=["operator", "client"])
def test_project_delete_preview_names_scoped_managers_without_changing_project_or_scope(tmp_path, monkeypatch, client):
    async def run(pool):
        project = await projects.create_project(name="Example", pool=pool)
        await pool.execute("INSERT INTO managers (id, name, system_prompt, task_scope, scope_project_ids) VALUES "
                           "('manager-release', 'Release', 'Manage release tasks.', 'projects', $1)", [project["id"]])
        before = await projects.get_project(project["id"], pool=pool)
        scope = await pool.fetchrow("SELECT * FROM managers WHERE id = 'manager-release'")
        async with v1_api(tmp_path, pool) as call:
            status, answer = await call("project_admin.preview_delete", {"project_id": project["id"]}, client=client)
            assert status == 200 and answer["status"] == "ok", answer
            assert "Release" in answer["result"]["impact"]
            assert await projects.get_project(project["id"], pool=pool) == before
            assert await pool.fetchrow("SELECT * FROM managers WHERE id = 'manager-release'") == scope
    run_db(run, monkeypatch, timeout=30)


@pytest.mark.parametrize("occupancy", ["task", "schedule", "manager_template"])
def test_project_delete_names_tasks_and_schedules_but_refuses_template_use_and_clients(tmp_path, monkeypatch, occupancy):
    async def run(pool):
        row = await projects.create_project(name="Occupied", pool=pool)
        if occupancy == "task":
            await _task(pool, "task-example", "running", row)
        elif occupancy == "schedule":
            await schedules.create_schedule(row["id"], {"name": "Hourly", "cron": "0 * * * *",
                "timezone": "UTC", "requirement": "Read reports", "work_dir": "/srv/example"}, provenance=DIRECT)
        else:
            await pool.execute("INSERT INTO manager_task_templates (manager_id, key, name, project_id) "
                "VALUES ('manager', 'example', 'Example', $1)", row["id"])
        async with _api(tmp_path, pool) as call:
            # A client is refused by the policy before any occupancy is looked at.
            status, answer = await call("project_admin.delete", {"project_id": row["id"]}, client=True)
            assert status == 403 and answer["error"] == {"code": "forbidden", "message": CLIENT_REFUSAL}, answer
            assert "confirmation_id" not in answer and "impact" not in answer
            assert await projects.get_project(row["id"], pool=pool)
            # The operator's preview still names what a delete would remove, or refuses template use.
            status, answer = await call("project_admin.preview_delete", {"project_id": row["id"]})
            if occupancy == "manager_template":
                assert status == 409 and answer["error"]["code"] == "conflict", answer
            else:
                assert status == 200 and answer["status"] == "ok", answer
                assert ("停止它正在运行的 1 个任务" if occupancy == "task" else
                        "1 个定时任务（含运行记录）") in answer["result"]["impact"]
            assert await projects.get_project(row["id"], pool=pool)
    run_db(run, monkeypatch, timeout=30)


@pytest.mark.parametrize("fields", [{}, {"unknown": True}, {"name": " Example "}])
def test_empty_or_unknown_patch_is_invalid_without_changes(tmp_path, monkeypatch, fields):
    async def run(pool):
        row = await projects.create_project(name="Example", pool=pool)
        before = await projects.get_project(row["id"], pool=pool)
        async with _api(tmp_path, pool) as call:
            status, answer = await call("project_admin.update", {"project_id": row["id"], "fields": fields})
            assert status == 400 and answer["error"]["code"] == "invalid", answer
            assert await projects.get_project(row["id"], pool=pool) == before
            status, answer = await call("project_admin.create", {"name": "Unknown", "unknown": True})
            assert status == 400 and answer["error"]["code"] == "invalid", answer
    run_db(run, monkeypatch, timeout=30)


@pytest.mark.parametrize("method,action", [("GET", "list"), ("POST", "create"), ("PUT", "update"), ("DELETE", "delete")])
def test_retired_project_routes_have_authenticated_same_server_v1_positive_controls(tmp_path, monkeypatch, method, action):
    async def run(pool):
        row = await projects.create_project(name="Example", pool=pool)
        body = {"name": "Created"} if action == "create" else {"project_id": row["id"]}
        if action == "update":
            body["fields"] = {"description": "Changed"}
        async with _api(tmp_path, pool) as call:
            status, answer = await call("project_admin." + action, {} if action == "list" else body)
            assert status == 200, answer
            path = "/api/projects" + ("/" + row["id"] if method in {"PUT", "DELETE"} else "")
            assert (await call(path, body, method=method))[0] == 404
    run_db(run, monkeypatch, timeout=30)


def test_existing_tool_operations_keep_compact_list_full_project_and_name_deletion(tmp_path, monkeypatch):
    async def run(pool):
        async with _api(tmp_path, pool) as call:
            for action, body in (("create", {"name": "Example", "background": "Background"}), ("list", {}),
                ("get", {"project": "Example"}), ("update", {"project": "Example", "background": "Changed"}),
                ("delete", {"project": "Example"})):
                path = "/api/v1/ops/projects/" + action
                status, answer = await call(path, body)
                assert status == 200, answer
                result = answer["result"]
                api_v1.validate_arguments(api_v1.find("POST", path).result, result)
                if action == "list":
                    assert result == {"projects": [{"project": "Example", "work_dir": None, "tasks": 0,
                        "active_tasks": 0, "schedules": 0, "background": "Background", "dependency_conditions": None}]}
                elif action == "delete":
                    assert result == {"deleted": "Example"}
                else:
                    assert result["project"]["name"] == "Example" and result["project"]["project_id"]
                    assert result["project"]["background"] == ("Changed" if action == "update" else "Background")
    run_db(run, monkeypatch, timeout=30)


def test_verification_paths_upgrade_preserves_projects_and_runs_once(monkeypatch):
    from looper.db import connection

    async def run(pool):
        made = await projects.create_project(name="Keep", pool=pool)
        async with pool.acquire() as conn:
            await conn.execute("ALTER TABLE projects DROP COLUMN verification_paths")
            assert await connection.schema_change_pending(conn)
            await connection.ensure_schema(conn)
            assert not await connection.schema_change_pending(conn)
            await conn.execute("UPDATE projects SET verification_paths = ARRAY['.env'] WHERE id = $1", made["id"])
            await connection.ensure_schema(conn)
            row = dict(await conn.fetchrow("SELECT * FROM projects WHERE id = $1", made["id"]))
            assert row["name"] == "Keep" and row["verification_paths"] == [".env"]
            assert await conn.fetchval("SELECT count(*) FROM schema_migrations WHERE name = 'verification_paths'") == 1

    run_db(run, monkeypatch, timeout=30)
