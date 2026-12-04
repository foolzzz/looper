"""Authenticated task creation, confirmation isolation and persisted state on disposable PostgreSQL."""

import json
import subprocess
from types import SimpleNamespace

import pytest

from looper.agents import api_v1
from looper.agents.ops.client_policy import MESSAGE as CLIENT_REFUSAL, never_field, never_message
from looper.agents.ops.clients import ClientOps
from looper.db import agent_setting_layers, api_clients, manager_actions, projects, tasks
from tests.db_support import DSN, run_db
from tests.test_api_v1_auth import _bearer, _send, _serving
from tests.test_operator_auth import TOKEN
from tests.test_ops_tasks_db import _Chat

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
PATH = "/api/v1/tasks/create"


def refused(code, answer, body=None):
    """The client policy's refusal: nothing to confirm, nothing applied. A project's wait commands are never a
    client's: that refusal names them."""
    what = never_field("tasks.create", body or {})
    message = never_message(what) if what is not None else CLIENT_REFUSAL
    assert code == 403 and answer["error"] == {"code": "forbidden", "message": message}, answer
    assert "confirmation_id" not in answer and "confirmation_id" not in answer["error"]


async def post(server, body, *, token=TOKEN, session="create", path=PATH):
    code, _, answer = await _send(server, f"POST {path}", {**_bearer(token), "X-Looper-Session": session},
                                  json.dumps(body))
    return code, answer


def repository(path):
    path.mkdir()
    for args in (("init", "-q"), ("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                                 "-c", "core.hooksPath=/dev/null", "commit", "--allow-empty", "-qm", "Initial")):
        subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, timeout=10)
    return str(path)


@pytest.mark.parametrize("origin", ["dashboard", "manager", "client"])
@pytest.mark.parametrize("new_project", [False, True], ids=["existing-project", "new-project"])
def test_only_manager_and_client_creates_enter_the_action_trail(monkeypatch, tmp_path, origin, new_project):
    async def test(pool):
        client, token = await api_clients.create("Client", pool=pool)
        as_client = origin == "client"
        choice = ({"project": {"name": "Example", "work_dir": str(tmp_path)}} if new_project else
                  {"project_id": (await projects.create_project(
                      name="Example", work_dir=str(tmp_path), pool=pool))["id"]})
        async with _serving(tmp_path) as server:
            server._client_ops = ClientOps(SimpleNamespace())
            if origin == "manager":
                chat = _Chat(tmp_path)
                (answer,) = await chat.say("Create a task", ("looper_task_create", {
                    "requirement": "Build", "title": "Build", "project": "Example", "work_dir": str(tmp_path)}))
                if new_project:
                    assert answer["status"] == "needs_confirmation", answer
                    (answer,) = await chat.say("Confirm", ("looper_confirm", {
                        "confirmation_id": answer["confirmation_id"]}))
                assert answer["status"] == "ok", answer
            else:
                code, answer = await post(server, {"requirement": "Build", **choice},
                                          token=token if as_client else TOKEN)
                if as_client and new_project:  # a client creates no project: refused, one error row, nothing made
                    refused(code, answer)
                    assert await pool.fetchval("SELECT count(*) FROM tasks") == 0
                    assert await pool.fetchval("SELECT count(*) FROM projects") == 0
                    actions = await pool.fetch("SELECT tool, status, error_code, client_id FROM manager_actions")
                    assert [dict(a) for a in actions] == [{"tool": "tasks.create", "status": "error",
                                                           "error_code": "forbidden", "client_id": client["id"]}]
                    return
                assert code == 200, answer
            task_id = answer["result"]["task_id"]
            row = await tasks.get_task(task_id)
            assert row["manager_id"] == "manager"  # Task ownership is separate from who performed the action.
            assert row["client_id"] == (client["id"] if as_client else None)
            trail = await manager_actions.for_task(task_id, pool=pool)
            tool = "looper_task_create" if origin == "manager" else "tasks.create"
            client_id = client["id"] if as_client else None
            assert [(a["tool"], a["status"], a["client_id"]) for a in trail] == (
                [(tool, "ok", client_id)] if origin != "dashboard" else [])
            actions = await pool.fetch("SELECT tool, status, manager_id, client_id, channel "
                                       "FROM manager_actions ORDER BY id")
            statuses = ["needs_confirmation", "ok"] if new_project and origin == "manager" else ["ok"]
            assert [(a["tool"], a["status"], a["manager_id"], a["client_id"], a["channel"]) for a in actions] == (
                [(tool, status, "manager", client_id, "api" if as_client else "lark") for status in statuses]
                if origin != "dashboard" else [])
    run_db(test, monkeypatch, timeout=60)


@pytest.mark.parametrize("new_project", [False, True])
@pytest.mark.parametrize("mode", [None, "in_place"])
def test_full_configuration_and_workspace_choice_survive_readback(monkeypatch, tmp_path, new_project, mode):
    work = repository(tmp_path / "workspace")

    async def test(pool):
        await pool.execute("INSERT INTO agent_profiles (id, name, runtime_id, model_id) VALUES "
                           "('profile-choice', 'Choice', 'rt-claude-code', "
                           "(SELECT id FROM llm_models WHERE provider_id = 'prov-claude-subscription' "
                           "AND name = 'sonnet'))")
        project = {"name": "Example", "work_dir": work, "description": "Description", "background": "Background",
                   "task_budget_usd": 12, "task_workspaces": "worktree"}
        choice = {"project": project} if new_project else {"project_id": (await projects.create_project(
            name="Example", work_dir=work, execution={"task_workspaces": "worktree"}, pool=pool))["id"]}
        config = {"nested": {"enabled": False, "items": [1, "two"]}, "zero": 0}
        overrides = {"planner": "", "worker": "Choice", "reviewer": "profile-choice"}
        body = {"requirement": " Build a calculator ", **choice, "config": config, "goal_id": "calculator",
                "profile_overrides": overrides}
        body.update({"workspace_mode": mode} if mode else {"base": "HEAD"})
        async with _serving(tmp_path) as server:
            server._client_ops = ClientOps(SimpleNamespace())
            code, answer = await post(server, body)
            assert code == 200, answer  # operator high executes in this call
            result = answer["result"]
            api_v1.validate_arguments(api_v1.find("POST", PATH).result, result)
            row = await tasks.get_task(result["task_id"])
            assert row["config"] == config and row["goal_id"] == "calculator"
            assert row["requirement"] == "Build a calculator"
            assert (row["workspace_dir"], row["workspace_mode"], row["workspace_base"]) == (
                work, mode or "worktree", "" if mode else "HEAD")
            assert result["workspace"]["mode"] == (mode or "worktree")
            assert {role: profile["id"] for role, profile in
                    (await agent_setting_layers.profile_overrides(row["id"])).items()} == {
                        "worker": "profile-choice", "reviewer": "profile-choice"}
            assert row["client_id"] is None and row["manager_id"] == "manager"
            if new_project:
                saved = await projects.get_project(result["project_id"])
                assert [saved[key] for key in ("description", "background", "task_budget_usd", "task_workspaces")] == [
                    "Description", "Background", 12, "worktree"]
    run_db(test, monkeypatch, timeout=30)


@pytest.mark.parametrize("value, expected", [(True, "write"), (False, "off")])
def test_new_task_project_preserves_boolean_lessons_compatibility(monkeypatch, tmp_path, value, expected):
    async def test(pool):
        async with _serving(tmp_path) as server:
            code, answer = await post(server, {"requirement": "Build", "project": {
                "name": "Example", "work_dir": str(tmp_path), "distill_lessons": value}})
            assert code == 200, answer
            saved = await projects.get_project(answer["result"]["project_id"], pool=pool)
            assert saved["distill_lessons"] == expected
    run_db(test, monkeypatch, timeout=30)


@pytest.mark.parametrize("invalid", [
    {"project": None}, {"project": {"name": "Example"}, "project_id": "other"},
    {"requirement": " "}, {"requirement": 7}, {"requirement": "x" * 32_001},
    {"config": "{}"}, {"config": []}, {"config": None},
    {"profile_overrides": {"manager": "choice"}}, {"profile_overrides": {"worker": None}},
    {"profile_overrides": {"worker": "missing"}}, {"project": {"name": "Example", "task_budget_usd": -1}},
    {"project": {"name": "Example", "task_budget_usd": 0}},
    {"project": {"name": "Example", "wait_commands": True}},
    {"project": {"name": "Example", "dependency_conditions": True}},
    {"project": {"name": "Example", "dependency_conditions": "sometimes"}},
    {"project": {"name": "Example", "room_post_per_minute": 0}},
    {"project": {"name": "Example", "room_consult_budget_usd": 0}},
    {"client_id": "forged"}, {"manager_id": "forged"}, {"principal": "operator"},
], ids=["missing-project", "both-projects", "blank", "type", "cap", "config-string", "config-array", "config-null",
        "unknown-role", "null-profile", "unknown-profile", "execution", "zero-budget", "wait-type",
        "conditions-type", "conditions-value",
        "room-range", "consult-budget", "client-id", "manager-id", "principal"])
def test_invalid_requests_leave_no_project_or_task_rows(monkeypatch, tmp_path, invalid):
    async def test(pool):
        _, token = await api_clients.create("Client", pool=pool)
        body = {"requirement": "Build", "project": {"name": "Example", "work_dir": str(tmp_path)}, **invalid}
        if invalid == {"project": None}:
            body.pop("project")
        async with _serving(tmp_path) as server:
            server._client_ops = ClientOps(SimpleNamespace())
            if "project" in body:  # a client's project creation is refused before the body is validated
                refused(*await post(server, body, token=token), body)
            code, answer = await post(server, body)
            assert code == 400 and answer["error"]["code"] == "invalid", answer
            assert await pool.fetchval("SELECT count(*) FROM tasks") == 0
            assert await pool.fetchval("SELECT count(*) FROM projects") == 0
    run_db(test, monkeypatch, timeout=30)


def test_client_new_project_is_refused_and_operator_creates_it_once(monkeypatch, tmp_path):
    async def test(pool):
        _, token = await api_clients.create("Client", pool=pool)
        body = {"requirement": "Build", "project": {"name": "Example", "work_dir": str(tmp_path)}}
        async with _serving(tmp_path) as server:
            server._client_ops = ClientOps(SimpleNamespace())
            for session in ("create", "other-session"):
                refused(*await post(server, body, token=token, session=session))
            assert await pool.fetchval("SELECT count(*) FROM projects") == 0
            assert await pool.fetchval("SELECT count(*) FROM tasks") == 0
            code, done = await post(server, body)
            assert code == 200, done
            row = await tasks.get_task(done["result"]["task_id"])
            assert row["client_id"] is None and row["manager_id"] == "manager"
            assert await pool.fetchval("SELECT count(*) FROM tasks") == 1
            assert await pool.fetchval("SELECT count(*) FROM projects") == 1
    run_db(test, monkeypatch, timeout=30)


@pytest.mark.parametrize("as_client", [False, True], ids=["operator", "client"])
def test_new_project_task_uses_the_configured_root_for_the_operator_only(monkeypatch, tmp_path, as_client):
    from looper.agents import projects as project_ops

    root = tmp_path / "projects"
    monkeypatch.setattr(project_ops, "projects_root", lambda: str(root))

    async def test(pool):
        _, token = await api_clients.create("Client", pool=pool)
        async with _serving(tmp_path) as server:
            server._client_ops = ClientOps(SimpleNamespace())
            code, answer = await post(server, {"requirement": "Build", "project": {"name": "Example"}},
                                      token=token if as_client else TOKEN)
            if as_client:
                refused(code, answer)
                assert await pool.fetchval("SELECT count(*) FROM projects") == 0
                assert await pool.fetchval("SELECT count(*) FROM tasks") == 0
                assert not root.exists()
                return
            assert code == 200, answer
            row = await tasks.get_task(answer["result"]["task_id"], pool=pool)
            project = await projects.get_project(answer["result"]["project_id"], pool=pool)
            assert row["work_dir"] == row["workspace_dir"] == project["work_dir"] == str(root / "example")
            assert (root / "example").is_dir()

    run_db(test, monkeypatch, timeout=30)


@pytest.mark.parametrize("root_set, work_dir", [(False, None), (True, "relative/path")])
def test_new_project_directory_validation_still_refuses_invalid_requests(monkeypatch, tmp_path, root_set, work_dir):
    from looper.agents import projects as project_ops

    root = tmp_path / "projects"
    monkeypatch.setattr(project_ops, "projects_root", lambda: str(root) if root_set else "")

    async def test(pool):
        _, token = await api_clients.create("Client", pool=pool)
        body = {"requirement": "Build", "project": {"name": "Example"}}
        if work_dir is not None:
            body["work_dir"] = work_dir
        async with _serving(tmp_path) as server:
            server._client_ops = ClientOps(SimpleNamespace())
            refused(*await post(server, body, token=token), body)
            assert not root.exists()
            code, answer = await post(server, body)
            assert code == 400 and answer["error"]["code"] == "invalid", answer
            expected = "absolute" if root_set else "work directory is required"
            assert expected in answer["error"]["message"]
            assert await pool.fetchval("SELECT count(*) FROM projects") == 0
            assert await pool.fetchval("SELECT count(*) FROM tasks") == 0

    run_db(test, monkeypatch, timeout=30)


@pytest.mark.parametrize("settings, disclosures", [
    ({"wait_commands": "on", "vault": "on", "task_budget_usd": 1.25, "task_budget_action": "wrap_up",
      "review_policy": "all", "step_workspaces": "worktree", "task_workspaces": "worktree",
      "workspace_links": ["cache"], "distill_lessons": "write", "operator_notes": "off",
      "planner_roles": "on", "dependency_conditions": "on", "user_gates": "on", "agent_room": "on", "max_step_retries": 3,
      "supervise_interval_seconds": 60, "role_text_max_chars": 900, "gate_reminder_hours": 2,
      "room_post_per_minute": 2, "room_broadcasts_per_run": 1, "room_message_max_chars": 500,
      "room_messages_per_task": 20, "room_ping_pong_rounds": 2, "room_wait_max_seconds": 1,
      "room_consult_timeout_seconds": 30, "room_consults_per_task": 1, "room_consult_budget_usd": 0.125},
     ["dependency_conditions（Planner 组合步骤就绪条件）：on",
      "wait_commands（等待步骤以服务端用户身份执行 shell 命令）：on",
      "vault（知识库工具访问）：on", "task_budget_usd（每任务花费上限，USD）：1.25",
      "task_budget_action（到达上限后的动作）：wrap_up（Planner 总结一轮后结束）",
      "review_policy（步骤评审）：all（每步须通过评审）", "distill_lessons（经验沉淀）：write",
      "workspace_links（worktree 链接回原目录的相对路径）：cache"]),
    ({"wait_commands": "off", "dependency_conditions": "off", "vault": "off", "agent_room": "off", "planner_roles": "off",
      "user_gates": "off", "task_workspaces": "in_place", "step_workspaces": "shared",
      "distill_lessons": "off", "workspace_links": [], "max_step_retries": 0,
      "supervise_interval_seconds": 0, "gate_reminder_hours": 0, "room_broadcasts_per_run": 0,
      "room_wait_max_seconds": 0, "room_consults_per_task": 0},
     ["dependency_conditions（Planner 组合步骤就绪条件）：off",
      "wait_commands（等待步骤以服务端用户身份执行 shell 命令）：off",
      "vault（知识库工具访问）：off", "agent_room（agent 互发消息与咨询）：off",
      "max_step_retries（每步重试次数）：0", "supervise_interval_seconds（监督间隔秒，0 为关闭）：0",
      "gate_reminder_hours（用户门提醒间隔小时，0 为关闭）：0",
      "workspace_links（worktree 链接回原目录的相对路径）：无"]),
    ({"wait_commands": None, "dependency_conditions": None, "vault": "", "task_workspaces": None, "task_budget_usd": "",
      "review_policy": None, "agent_room": "", "room_consults_per_task": None},
     ["task_workspaces（项目任务工作区）：in_place（默认）"]),
    ({}, ["task_workspaces（项目任务工作区）：worktree（默认）"]),
    ({"memory_lessons": "on"}, ["memory_lessons（项目任务经验设置）：on"]),
    ({"memory_lessons": "off"}, ["memory_lessons（项目任务经验设置）：off"]),
    ({"memory_lessons": None}, ["memory_lessons（项目任务经验设置）：off（默认）"]),
], ids=["enabled", "off-and-zero", "inherit", "omitted", "lessons-on", "lessons-off", "lessons-inherit"])
def test_client_project_creation_is_refused_and_operator_preserves_settings(monkeypatch, tmp_path, settings, disclosures):
    async def test(pool):
        client, token = await api_clients.create("Client", pool=pool)
        project = {"name": "Execution", "work_dir": str(tmp_path), **settings}
        body = {"requirement": "Build", "project": project, "config": {"enabled": False, "limit": 0}}
        async with _serving(tmp_path, listen=True) as server:
            server._client_ops = ClientOps(SimpleNamespace())
            refused(*await post(server, body, token=token), body)
            assert await pool.fetchval("SELECT count(*) FROM projects") == 0
            assert await pool.fetchval("SELECT count(*) FROM tasks") == 0
            code, done = await post(server, body)
            assert code == 200 and "impact" not in done, done
            saved = await projects.get_project(done["result"]["project_id"])
            for field, raw in settings.items():
                expected = None if raw is None or raw == "" or raw == [] else raw
                assert saved[field] == expected, field
            row = await tasks.get_task(done["result"]["task_id"])
            assert row["client_id"] is None and row["config"] == body["config"]
            assert row["workspace_mode"] == (settings.get("task_workspaces") or (
                "in_place" if "task_workspaces" in settings else "worktree"))
            code, existing = await post(server, {"requirement": "Second", "project_id": saved["id"]}, token=token)
            assert code == 200 and "impact" not in existing, existing
            assert (await tasks.get_task(existing["result"]["task_id"]))["client_id"] == client["id"]
    run_db(test, monkeypatch, timeout=30)


def test_refused_client_project_create_leaves_no_rows_or_pending(monkeypatch, tmp_path):
    async def test(pool):
        _, token = await api_clients.create("Client", pool=pool)
        async with _serving(tmp_path) as server:
            server._client_ops = ClientOps(SimpleNamespace())
            body = {"requirement": "Build", "project": {"name": "Cancelled", "work_dir": str(tmp_path)}}
            refused(*await post(server, body, token=token), body)
            body["project"]["name"] = "Replacement"
            refused(*await post(server, body, token=token), body)
            assert await pool.fetchval("SELECT count(*) FROM tasks") == 0
            assert await pool.fetchval("SELECT count(*) FROM projects") == 0
    run_db(test, monkeypatch, timeout=30)


def test_authenticated_legacy_route_is_gone_with_successful_v1_control(monkeypatch, tmp_path):
    async def test(pool):
        async with _serving(tmp_path) as server:
            server._client_ops = ClientOps(SimpleNamespace())
            project = await projects.create_project(name="Example", work_dir=str(tmp_path), pool=pool)
            body = {"requirement": "Build", "project_id": project["id"]}
            assert (await post(server, body))[0] == 200
            assert (await post(server, body, path="/api/tasks/create"))[0] == 404
    run_db(test, monkeypatch, timeout=30)
