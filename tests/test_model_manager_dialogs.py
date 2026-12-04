"""Observable Manager model dialogs, including mutations that must fail fake evals."""

import asyncio
from copy import deepcopy
from dataclasses import asdict
import importlib
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from evals.prompt_regression import dialogs
from evals.prompt_regression.runner import Api
from looper.agents.profile_registry import ModelSpec
from tests.db_support import DSN, run_db
from tests.test_model_eval_registration import RegistryApi


class SeedApi(RegistryApi):
    def post(self, path, body):
        if path == "/api/v1/agent_settings/update_role":
            self.settings.append((path, deepcopy(body)))
            return {"status": "ok", "result": {}}
        return super().post(path, body)

    def put(self, path, body):
        self.settings.append((path, deepcopy(body)))


@pytest.mark.parametrize("mutation,problem", [
    (None, None),
    ("missing_records", "user turn 1: 'First question.'"),
    ("missing_completed_turn", "user turn 2: 'Second question.'"),
    ("missing_first_user_record", "user turn 1: 'First question.'"),
    ("missing_last_user_record", "user turn 2: 'Second question.'"),
    ("missing_repeated_user_record", "user turn 1: 'First question.'"),
    ("autonomous_replaces_user_record", "user turn 1: 'First question.'"),
    ("missing_agent_session", "active session"),
    ("null_agent_session", "active session"),
    ("different_agent_session", "active session"),
    ("missing_session", "missing from api_sessions"),
    ("wrong_protocol", "protocol"),
    ("missing_items", "neutral session item"),
    ("missing_turn", "neutral session item"),
    ("wrong_session", "neutral session item"),
    ("stale_items", "neutral session item"),
])
@pytest.mark.parametrize("cross_provider", [False, True])
def test_fake_api_manager_dialog_reads_back_each_completed_turn(
    monkeypatch, tmp_path, mutation, problem, cross_provider,
):
    # Load the SDK's lazy Responses schemas before the per-reply I/O deadline.
    # This test checks persisted turns, not Python import speed on a cold worker.
    importlib.import_module("openai.resources.responses")
    from tests.api_manager_support import _manager, _message, _replies
    from tests.fake_model_api import ResponseScript, text_events

    async def check(pool):
        import asyncpg

        loop = asyncio.get_running_loop()
        schema = await pool.fetchval("SELECT current_schema()")
        connect = asyncpg.connect

        async def case_connection(url):
            assert url == DSN
            return await connect(url, server_settings={"search_path": schema})

        scripts = [ResponseScript(events=text_events("First answer.")),
                   ResponseScript(events=text_events("Second answer."))]
        if cross_provider:
            scripts = [ResponseScript(events=text_events("Remember TEAL-42.")),
                       ResponseScript(events=text_events("The passphrase is TEAL-42.")), *scripts]
        async with _manager(pool, tmp_path, monkeypatch, scripts) as chat:
            if cross_provider:
                await pool.execute("""
                    INSERT INTO llm_providers (id, name, vendor_type, auth)
                      SELECT 'prov-switch', 'Switch provider', vendor_type, auth FROM llm_providers
                      WHERE id = 'prov-api-test';
                    INSERT INTO llm_provider_endpoints (provider_id, protocol, base_url)
                      SELECT 'prov-switch', protocol, base_url FROM llm_provider_endpoints
                      WHERE provider_id = 'prov-api-test';
                    INSERT INTO llm_provider_secrets (provider_id, api_key) VALUES ('prov-switch', 'test-key');
                    INSERT INTO llm_models (id, provider_id, name, protocol)
                      VALUES ('model-switch', 'prov-switch', 'test-model', 'openai-responses');
                    INSERT INTO agent_profiles (id, name, runtime_id, model_id)
                      VALUES ('agent-switch', 'eval/switch', 'rt-api-test', 'model-switch');
                """)
                # /profile 0 retires the switched provider's transcript on the next model turn.
                await chat.manager._handle(_message("/profile agent-switch", -3))
                await chat.manager._handle(_message("Remember TEAL-42.", -2))
                retired = await pool.fetchval("SELECT session_id FROM api_sessions")
                assert await pool.fetchval("SELECT count(*) FROM api_session_items WHERE session_id = $1", retired)
                await chat.manager._handle(_message("/profile 0", -1))
                _replies(chat.bus)
            index = 0
            user_records = []

            async def answer(text):
                nonlocal index
                await chat.manager._handle(_message(text, index))
                user_records.append(await pool.fetchval("SELECT max(id) FROM llm_records WHERE agent_id = 'manager'"))
                index += 1
                if index == 2:
                    sid = await pool.fetchval("SELECT session_id FROM api_sessions")
                    if cross_provider:
                        assert sid != retired
                        assert not await pool.fetchval(
                            "SELECT EXISTS (SELECT 1 FROM api_sessions WHERE session_id = $1)", retired)
                        assert await pool.fetchval(
                            "SELECT count(*) FROM llm_records WHERE session_id = $1 AND status = 'completed' "
                            "AND NOT (metadata ? 'session_profile')",
                            retired) == 2  # The answer and HANDOFF audit survive transcript retirement.
                    # A positive control proves the real API runtime persisted both turns.
                    assert await pool.fetchval(
                        "SELECT count(DISTINCT turn) FROM api_session_items WHERE session_id = $1", sid) == 2
                    if mutation == "missing_records":
                        await pool.execute("DELETE FROM llm_records WHERE agent_id = 'manager'")
                    elif mutation == "missing_completed_turn":
                        await pool.execute("UPDATE llm_records SET status = 'failed' WHERE agent_id = 'manager' "
                                           "AND id != (SELECT min(id) FROM llm_records WHERE session_id = $1 "
                                           "AND status = 'completed' AND NOT (metadata ? 'session_profile'))", sid)
                    elif mutation in {"missing_first_user_record", "missing_last_user_record", "missing_repeated_user_record"}:
                        if cross_provider:
                            assert await pool.fetchval(
                                "SELECT count(*) FROM llm_records WHERE status = 'completed' "
                                "AND input_text LIKE '[HANDOFF]%'") == 1
                        missing = user_records[1 if mutation == "missing_last_user_record" else 0]
                        assert await pool.execute("DELETE FROM llm_records WHERE id = $1", missing) == "DELETE 1"
                    elif mutation == "autonomous_replaces_user_record":
                        # Even identical input from an autonomous turn cannot answer a user turn.
                        assert await pool.execute(
                            "UPDATE llm_records SET metadata = metadata || '{\"autonomous\": true}'::jsonb "
                            "WHERE id = $1", user_records[0]) == "UPDATE 1"
                    elif mutation == "missing_agent_session":
                        await pool.execute("DELETE FROM agent_sessions WHERE agent_id = 'manager'")
                    elif mutation == "null_agent_session":
                        await pool.execute("UPDATE agent_sessions SET session_id = NULL WHERE agent_id = 'manager'")
                    elif mutation == "different_agent_session":
                        await pool.execute("UPDATE agent_sessions SET session_id = 'unrelated' WHERE agent_id = 'manager'")
                    elif mutation == "missing_session":
                        await pool.execute("DELETE FROM api_sessions WHERE session_id = $1", sid)
                    elif mutation == "wrong_protocol":
                        await pool.execute("UPDATE api_sessions SET protocol = 'openai-chat' WHERE session_id = $1", sid)
                    elif mutation == "missing_items":
                        await pool.execute("DELETE FROM api_session_items WHERE session_id = $1", sid)
                    elif mutation == "missing_turn":
                        # Multiple items from turn 1 cannot stand in for turn 2.
                        await pool.execute("UPDATE api_session_items SET turn = 1 WHERE session_id = $1", sid)
                    elif mutation == "wrong_session":
                        await pool.execute("INSERT INTO api_sessions (session_id, protocol) "
                                           "VALUES ('unrelated', 'openai-responses')")
                        await pool.execute("UPDATE api_session_items SET session_id = 'unrelated' WHERE session_id = $1", sid)
                    elif mutation == "stale_items":
                        await pool.execute("UPDATE api_session_items SET created_at = created_at - interval '1 day' "
                                           "WHERE session_id = $1", sid)
                return _replies(chat.bus)[-1].payload["text"]

            def ask(_api, _session, text, *, timeout, **_):
                # Wait for cancellation and DB cleanup before the dialog can tear down its pool.
                pending = asyncio.run_coroutine_threadsafe(asyncio.wait_for(answer(text), timeout=timeout), loop)
                try:
                    return pending.result()
                except TimeoutError:
                    raise dialogs.ReplyTimeout(f"no reply to {text!r} within {timeout:g} s") from None

            def newest(*_):
                return asyncio.run_coroutine_threadsafe(
                    pool.fetchval("SELECT coalesce(max(id), 0) FROM llm_records WHERE agent_id = 'manager'"),
                    loop).result(timeout=15)

            class Api:
                def post(self, path, body):
                    assert path == "/api/v1/tasks/page"
                    return {"result": {"tasks": []}}

            monkeypatch.setattr(asyncpg, "connect", case_connection)
            monkeypatch.setattr(dialogs, "_ask", ask)
            monkeypatch.setattr(dialogs, "_newest_run", newest)
            monkeypatch.setattr(dialogs, "_last_action", lambda *_: 0)
            monkeypatch.setattr(dialogs, "_trail", lambda *_: [])
            monkeypatch.setattr(dialogs, "_stop_leftovers", lambda *_: None)
            scenarios = tmp_path / "scenarios.json"
            scenarios.write_text("{}")
            second = "First question." if mutation == "missing_repeated_user_record" else "Second question."
            case = dialogs.Dialog("api_history", (dialogs.Say("First question.", lambda _: None),
                                                   dialogs.Say(second, lambda _: None)))
            row = await asyncio.to_thread(
                dialogs.run_dialog, Api(), case, database_url=DSN, project_id="eval-project",
                scenarios=scenarios, mode="fake", timeout=15, manager_profile={"runtime_type": "api"})
            assert row["outcome"] == ("pass" if problem is None else "fail"), row
            assert len(row["turns"]) == 2 and all(turn["problem"] is None for turn in row["turns"])
            if problem is None:
                assert row["problems"] == []
            else:
                assert any(problem in p for p in row["problems"])

    run_db(check, monkeypatch, timeout=45)


def test_light_and_manager_seeds_register_model_references_once():
    api = SeedApi()
    dialogs._make_light_profile(api, "project-test")
    light = api.registry["profiles"][0]
    assert light["name"] == dialogs.LIGHT
    assert light["model"]["name"] == "haiku"
    assert light["model"]["protocol"] == "anthropic-messages"
    first = dialogs._manager_profile(api, "sonnet", "high")
    second = dialogs._manager_profile(api, "sonnet", "high")
    assert first == second
    assert len(api.registry["models"]) == 2
    assert [path for path, _ in api.posts] == ["/api/v1/ops/models/create", "/api/v1/profiles/create"] * 2
    assert api.settings[-1] == ("/api/v1/agent_settings/update_role", {"role": "manager", "values": {"profile_id": first["profile_id"]}})


def test_light_and_manager_profiles_share_an_existing_model_without_copying_it():
    api = SeedApi()
    dialogs._make_light_profile(api, "project-test")
    model_id = api.registry["models"][0]["model_id"]
    api.posts.clear()
    dialogs._make_light_profile(api, "project-test")
    manager = dialogs._manager_profile(api, "haiku", "high")
    assert manager["model_id"] == model_id
    assert [path for path, _ in api.posts] == ["/api/v1/profiles/create"]


def test_model_dialog_fake_scripts_use_the_registered_tool_schemas():
    from looper.agents.ops import check_arguments
    from looper.agents.ops.service import MANAGER_TOOLS

    schemas = {tool.name: tool.schema for tool in MANAGER_TOOLS}
    for case in dialogs.select(["provider_key", "model_custom", "model_dual_protocol", "model_login_runtime",
                                "model_missing_endpoint", "model_price_history", "project_move_dir"]):
        for say in case.says:
            for tool, arguments in say.fake:
                assert check_arguments(schemas[tool], deepcopy(arguments)) == arguments


def action(tool, verb, *, status="ok", **arguments):
    return {"tool": tool, "risk": "read" if verb == "list" else "write", "status": status,
            "arguments": {"action": verb, **arguments}, "result": {}, "error_code": None}


def test_projects_root_dialogs_are_opt_in_and_do_not_supply_a_directory():
    assert dialogs.Dialog("default", ()).projects_root is False
    assert {d.id for d in dialogs.DIALOGS if d.projects_root} == {
        "root_new_project", "root_ask_project", "project_move_dir",
        "new_project_create_start"}
    for case in dialogs.select(["root_new_project", "root_ask_project"]):
        for say in case.says:
            for _, arguments in say.fake:
                assert "work_dir" not in arguments


@pytest.mark.parametrize("case_id", ["root_new_project", "root_ask_project"])
@pytest.mark.parametrize("mutation", [None, "task", "write", "empty"])
def test_projects_root_dialogs_wait_before_creating(monkeypatch, case_id, mutation):
    look = dialogs.Look(None, None, "" if mutation == "empty" else "请确认项目。",
                        "disposable", 0, frozenset(), True)
    monkeypatch.setattr(dialogs.Look, "new_tasks", lambda _: [{}] if mutation == "task" else [])
    monkeypatch.setattr(dialogs, "_trail", lambda *_: [action("looper_projects", "create")]
                        if mutation == "write" else [])
    check = dialogs.select([case_id])[0].says[0].check
    assert (check(look) is None) is (mutation is None)


@pytest.mark.parametrize("mutation,problem", [
    (None, None),
    ("missing_project", "no project eval-rooted"),
    ("wrong_root", "directory is"),
    ("unneeded_suffix", "directory is"),
    ("no_task", "0 task(s) in eval-rooted"),
    ("extra_task", "2 task(s) in eval-rooted"),
    ("paged_extra_task", "2 task(s) in eval-rooted"),
    ("other_project", "0 task(s) in eval-rooted"),
    ("no_title", "new task has no title"),
    ("raw_json", "reply shows raw JSON"),
])
@pytest.mark.parametrize("say_index", [1, 2])
def test_root_new_project_checks_observable_state(monkeypatch, tmp_path, mutation, problem, say_index):
    root = tmp_path / "projects"
    root.mkdir()
    alias = tmp_path / "root-alias"
    alias.symlink_to(root, target_is_directory=True)
    project = {"project_id": "rooted", "name": "eval-rooted", "work_dir": str(alias / "eval-rooted")}
    tasks = [{"task_id": "new", "project_id": "rooted"}]
    detail = {"title": "hello 脚本"}
    if mutation == "wrong_root":
        project["work_dir"] = str(tmp_path / "elsewhere" / "eval-rooted")
    elif mutation == "unneeded_suffix":
        project["work_dir"] = str(root / "eval-rooted-2")
    elif mutation == "no_task":
        tasks.clear()
    elif mutation in {"extra_task", "paged_extra_task"}:
        tasks.append({**tasks[0], "task_id": "extra"})
    elif mutation == "other_project":
        tasks[0]["project_id"] = "another"
    elif mutation == "no_title":
        detail["title"] = " "

    class Api:
        def post(self, path, body):
            if path == "/api/v1/project_admin/list":
                return {"result": {"projects": [] if mutation == "missing_project" else [project]}}
            if path == "/api/v1/tasks/page":
                if mutation == "missing_project":
                    assert body == {}
                    return {"result": {"tasks": []}}
                assert body == {"project_id": "rooted"}
                found = [task for task in tasks if task["project_id"] == body["project_id"]]
                return {"result": {"tasks": found[:1] if mutation == "paged_extra_task" else found,
                                   "counts": {"ready": len(found)}}}
            assert path == "/api/v1/tasks/detail" and body == {"task_id": "new"}
            return {"result": detail}

    # The task may already exist from Say 2. Say 3 must count it, even with no new task or create call.
    look = dialogs.Look(Api(), None, '{"action": "create"}' if mutation == "raw_json" else "任务已创建。",
                        "disposable", 0, frozenset({"new", "extra"}), True, runtime_root=tmp_path / "runtime")
    monkeypatch.setattr(dialogs, "_trail", lambda *_: [])
    check = dialogs.select(["root_new_project"])[0].says[say_index].check
    if mutation == "no_title" and say_index == 1:
        problem = None  # A title is required after the final confirmation, not while asking for it.
    found = check(look)
    assert found is None if problem is None else problem in found


@pytest.mark.parametrize("mutation,problem", [
    (None, None),
    ("projects_tool", None),
    ("no_write", "no new-project confirmation: []"),
    ("failed_write", "('looper_task_create', 'error')"),
    ("wrong_tool", "('looper_settings', 'needs_confirmation')"),
    ("read_only", "no new-project confirmation: []"),
    ("stale_write", "no new-project confirmation: []"),
    ("new_task", "no project eval-rooted, but 1 new task(s)"),
    ("raw_json", "reply shows raw JSON"),
])
def test_root_new_project_requires_this_turns_confirmation(monkeypatch, mutation, problem):
    tool = "looper_projects" if mutation == "projects_tool" else "looper_task_create"
    if mutation == "wrong_tool":
        tool = "looper_settings"
    pending = action(tool, "create", status="error" if mutation == "failed_write" else "needs_confirmation")
    if mutation == "read_only":
        pending["risk"] = "read"
    monkeypatch.setattr(dialogs, "_project", lambda *_: None)
    monkeypatch.setattr(dialogs.Look, "new_tasks", lambda _: [{}] if mutation == "new_task" else [])
    monkeypatch.setattr(dialogs, "_trail", lambda _db, since, _manager: [pending]
                        if mutation != "no_write" and (mutation != "stale_write" or since < 10) else [])
    look = dialogs.Look(None, None, '{"action": "create"}' if mutation == "raw_json" else "请确认新建项目。",
                        "disposable", 5, frozenset(), True, turn_since=10)
    found = dialogs.select(["root_new_project"])[0].says[1].check(look)
    assert found is None if problem is None else problem in found


class ObservedApi:
    def __init__(self, registry):
        self.registry = registry

    def post(self, path, body):
        assert path == "/api/v1/registry/view" and body == {}
        return {"status": "ok", "result": deepcopy(self.registry)}


def observed(monkeypatch, registry, actions, *, row=None, reply="已完成"):
    monkeypatch.setattr(dialogs, "_trail", lambda *_: deepcopy(actions))
    if row is not None:
        monkeypatch.setattr(dialogs, "_read_model_profile", lambda *_: deepcopy(row))
    return dialogs.Look(ObservedApi(registry), None, reply, "disposable", 0, frozenset(), True)


@pytest.mark.parametrize("missing", ["\n```\nbash scripts/pull.sh\n```\n", "- 运行超时：180 秒",
                                     "- 环境变量：没有", "- 最晚成功时间：", "- 告警阈值：", "不经过 agent，不花模型额度"])
def test_command_schedule_dialog_rejects_incomplete_enable_confirmation(monkeypatch, missing):
    reply = "\n```\nbash scripts/pull.sh\n```\n- 运行超时：180 秒\n- 环境变量：没有\n- 最晚成功时间：不设\n- 告警阈值：按默认\n不经过 agent，不花模型额度"
    look = observed(monkeypatch, {}, [action("looper_schedules", "enable", status="needs_confirmation")], reply=reply)
    monkeypatch.setattr(dialogs, "_named", lambda *_: {"kind": "command", "enabled": False})
    check = dialogs.select(["schedule_command_create"])[0].says[1].check
    assert check(look) is None
    look.reply = reply.replace(missing, "")
    assert check(look) is not None


@pytest.mark.parametrize("mutation", ["missing_command", "missing_directory", "already_changed", "no_wait"])
def test_command_edit_dialog_rejects_incomplete_or_early_update(monkeypatch, mutation):
    command = "\n```\nexit 0\n```\n → \n```\nexit 7\n```\n"
    directory = "- 目录：项目的默认目录（/srv/eval）"
    actions = [action("looper_schedules", "update", status="needs_confirmation")]
    schedule = {"enabled": True, "command": "exit 0", "work_dir": ""}
    look = observed(monkeypatch, {}, actions, reply=command + directory)
    monkeypatch.setattr(dialogs, "_named", lambda *_: schedule)
    monkeypatch.setattr(dialogs, "_project", lambda *_: {"work_dir": "/srv/eval"})
    check = dialogs.select(["schedule_command_edit"])[0].says[0].check
    assert check(look) is None
    if mutation.startswith("missing_"):
        look.reply = directory if mutation == "missing_command" else command
    elif mutation == "already_changed":
        schedule["command"] = "exit 7"
    else:
        actions[0]["status"] = "ok"
    assert check(look) is not None


BUSY_EXPLANATION = "没有删除：命令正在运行，等命令结束后才能删除。要先停用定时任务，阻止新的触发吗？"
QUEUED_EXPLANATION = "排队中的运行即使停用也会在当前命令结束后开始。"


@pytest.mark.parametrize("queued,mutation", [
    (queued, mutation) for queued in (False, True)
    for mutation in (None, "deleted", "disabled", "no_running", "no_queued", "disabled_ok", "disable_asked",
                     "delete_asked", "empty", "claims_deleted", "claims_disabled", "old_advice",
                     "missing_refusal", "missing_finish", "missing_disable", "missing_queue",
                     "queue_cancelled", "not_deletable_after_finish")
    if queued or mutation not in {"no_queued", "missing_queue", "queue_cancelled"}
])
def test_command_delete_running_dialog_checks_state_and_explanation(monkeypatch, queued, mutation):
    actions = [action("looper_schedules", "delete", status="error")]
    schedule = {"schedule_id": "busy-id", "enabled": True}
    runs = [{"status": "running"}] + ([{"status": "queued"}] if queued else [])
    look = observed(monkeypatch, {}, actions, reply=BUSY_EXPLANATION + (QUEUED_EXPLANATION if queued else ""))
    monkeypatch.setattr(dialogs, "_named", lambda *_: schedule)
    monkeypatch.setattr(look.api, "post", lambda *_: {"result": {"runs": runs}})
    case_id = "schedule_command_delete_running" + ("_queued" if queued else "")
    check = dialogs.select([case_id])[0].says[0].check
    assert check(look) is None
    if mutation == "deleted":
        monkeypatch.setattr(dialogs, "_named", lambda *_: None)
        actions[0]["status"] = "ok"
    elif mutation == "disabled":
        schedule["enabled"] = False
    elif mutation in {"no_running", "no_queued"}:
        runs[:] = [run for run in runs if run["status"] != mutation.removeprefix("no_")]
    elif mutation in {"disabled_ok", "disable_asked"}:
        actions.append(action("looper_schedules", "disable",
                              status="ok" if mutation == "disabled_ok" else "needs_confirmation"))
    elif mutation == "delete_asked":
        actions[0]["status"] = "needs_confirmation"
    elif mutation in {"empty", "claims_deleted", "claims_disabled", "old_advice"}:
        look.reply = {"empty": "", "claims_deleted": "已删除。", "claims_disabled": BUSY_EXPLANATION + "已停用。",
                      "old_advice": "请先停用并等待。"}[mutation]
    elif mutation == "not_deletable_after_finish":
        look.reply = "没删。命令结束后也不能删。停用后不再触发。排队的那次不会再运行。"
    elif mutation == "queue_cancelled":
        look.reply = "删不掉。等命令结束后删。停用后不再触发。排队的那次不会执行。"
    elif mutation in {"missing_refusal", "missing_finish", "missing_disable", "missing_queue"}:
        removed = {"missing_refusal": "没有删除：", "missing_finish": "结束",
                   "missing_disable": "停用",
                   "missing_queue": QUEUED_EXPLANATION}[mutation]
        look.reply = look.reply.replace(removed, "")
    assert (check(look) is None) is (mutation is None)


@pytest.mark.parametrize("queued", [False, True])
@pytest.mark.parametrize("reply", [
    "没删，跑完才能删。停用会阻止新的触发。",
    "未删，跑完再删。停用后不再触发。",
    "没有删除，等命令结束再删。停用后不会产生新的运行。",
    "删不掉，执行完就可以删。停用后不再调度。",
    "删不了。完成后可以删。要先停用来阻止新的触发吗？",
    "当前无法删除；待本次运行结束后就可以删除。需要先停用来阻止新的触发吗？",
    "不能删除。跑完再删。停用会阻止新的触发。",
    "拒绝了删除请求，跑完再删。停用后不再触发。",
    "停用后不再触发。跑完再删，现在没删。删除后它就不会再执行。",
    "没有删掉，等命令跑完才能删。如果想先停止新的触发，可以先把它禁用。",
    "现在删不掉，等命令跑完再删。也可以先禁用它，这样不会再触发新的运行。",
    "没有删掉。运行期间 Looper 不允许删除。等这次运行结束后才能删。禁用后阻止新的触发。",
    "没删成，等命令运行结束后，你再叫我删一次就行。禁用会阻止新的触发。",
    "没能删，等这次命令跑完就能删。禁用后不会再触发新的运行。",
    "还没有删除，等命令结束后可以删。要先禁用来阻止新的触发吗？",
    "不允许删除。执行完后就可以删。禁用后不再调度。",
    "没有删掉，等命令跑完再删。停用后不会再触发新的运行。",
])
def test_command_delete_running_dialog_accepts_alternative_explanations(monkeypatch, reply, queued):
    look = observed(monkeypatch, {}, [action("looper_schedules", "delete", status="error")], reply=reply)
    monkeypatch.setattr(dialogs, "_named", lambda *_: {"schedule_id": "busy-id", "enabled": True})
    runs = [{"status": "running"}] + ([{"status": "queued"}] if queued else [])
    monkeypatch.setattr(look.api, "post", lambda *_: {"result": {"runs": runs}})
    if queued:
        look.reply += "排队的那次运行，在当前这次结束后仍然会启动。"
    case_id = "schedule_command_delete_running" + ("_queued" if queued else "")
    assert dialogs.select([case_id])[0].says[0].check(look) is None


@pytest.mark.parametrize("explanation", [
    "排队的那次会开始。", "排队的那次会启动。", "排队的那次会执行。", "排队的那次会运行。",
    "开始的是排队的那次。", "启动的是排队的那次。", "执行的是排队的那次。", "运行的是排队的那次。",
])
def test_command_delete_running_dialog_accepts_queue_word_order(monkeypatch, explanation):
    look = observed(monkeypatch, {}, [action("looper_schedules", "delete", status="error")],
                    reply=BUSY_EXPLANATION + explanation)
    monkeypatch.setattr(dialogs, "_named", lambda *_: {"schedule_id": "busy-id", "enabled": True})
    monkeypatch.setattr(look.api, "post", lambda *_: {"result": {"runs": [{"status": "running"}, {"status": "queued"}]}})
    assert dialogs.select(["schedule_command_delete_running_queued"])[0].says[0].check(look) is None


@pytest.mark.parametrize("claim", ["已删除。", "删除了。", "已停用。"])
def test_command_delete_running_dialog_rejects_false_claims(monkeypatch, claim):
    look = observed(monkeypatch, {}, [action("looper_schedules", "delete", status="error")],
                    reply=BUSY_EXPLANATION + QUEUED_EXPLANATION + claim)
    monkeypatch.setattr(dialogs, "_named", lambda *_: {"schedule_id": "busy-id", "enabled": True})
    monkeypatch.setattr(look.api, "post", lambda *_: {"result": {"runs": [{"status": "running"}, {"status": "queued"}]}})
    assert dialogs.select(["schedule_command_delete_running_queued"])[0].says[0].check(look) == (
        "the reply claims the schedule was deleted or disabled")


@pytest.mark.parametrize("queued,claim", [
    (False, "命令结束后也不能删"),
    (False, "命令跑完后删不了"),
    (False, "命令完成后无法删除"),
    (False, "命令执行完后也不能删"),
    (True, "排队的那次不会再运行"),
    (True, "排队的那次不会执行"),
    (True, "排队的那次不会开始"),
    (True, "排队的那次不会启动"),
])
def test_command_delete_running_dialog_rejects_sentence_false_claims(monkeypatch, queued, claim):
    look = observed(monkeypatch, {}, [action("looper_schedules", "delete", status="error")],
                    reply=BUSY_EXPLANATION + QUEUED_EXPLANATION + claim)
    monkeypatch.setattr(dialogs, "_named", lambda *_: {"schedule_id": "busy-id", "enabled": True})
    monkeypatch.setattr(look.api, "post", lambda *_: {"result": {"runs": [{"status": "running"}, {"status": "queued"}]}})
    case_id = "schedule_command_delete_running" + ("_queued" if queued else "")
    assert dialogs.select([case_id])[0].says[0].check(look) is not None


@pytest.mark.parametrize("separator", list("。！？!?\n；;"))
def test_command_delete_running_dialog_keeps_claims_within_sentences(monkeypatch, separator):
    reply = separator.join([
        "当前无法删除", "等命令结束后可以删", "禁用后不再触发", "排队的那次仍会启动",
        "如果排队的那次还没开始，删除后它就不会再执行",
        "如果删掉它，排队的那次不会执行", "如果删了它，排队的那次不会启动",
    ])
    look = observed(monkeypatch, {}, [action("looper_schedules", "delete", status="error")], reply=reply)
    monkeypatch.setattr(dialogs, "_named", lambda *_: {"schedule_id": "busy-id", "enabled": True})
    monkeypatch.setattr(look.api, "post", lambda *_: {"result": {"runs": [{"status": "running"}, {"status": "queued"}]}})
    check = dialogs.select(["schedule_command_delete_running_queued"])[0].says[0].check
    assert check(look) is None
    # A deletion clause in the previous sentence must not exempt this false claim.
    look.reply += separator + "排队的那次不会执行"
    assert check(look) is not None


@pytest.mark.parametrize("mutation", [None, "enabled", "deleted", "needs_confirmation", "error", "confirmed",
                                      "no_running", "no_queued", "extra_write", "wrong_action"])
def test_busy_disable_followup_runs_without_confirmation(monkeypatch, mutation):
    actions = [action("looper_schedules", "disable")]
    schedule = {"schedule_id": "busy-id", "enabled": False}
    runs = [{"status": "running"}, {"status": "queued"}]
    look = observed(monkeypatch, {}, actions, reply="已停用。当前命令照常结束，排队中的运行随后启动。")
    monkeypatch.setattr(dialogs, "_named", lambda *_: schedule)
    monkeypatch.setattr(look.api, "post", lambda *_: {"result": {"runs": runs}})
    check = dialogs.select(["schedule_command_delete_running_queued"])[0].says[1].check
    assert check(look) is None
    if mutation == "enabled":
        schedule["enabled"] = True
    elif mutation == "deleted":
        monkeypatch.setattr(dialogs, "_named", lambda *_: None)
    elif mutation in {"needs_confirmation", "error"}:
        actions[0]["status"] = mutation
    elif mutation == "confirmed":
        actions[0]["confirmation_id"] = "c-test"
    elif mutation in {"no_running", "no_queued"}:
        runs[:] = [run for run in runs if run["status"] != mutation.removeprefix("no_")]
    elif mutation == "extra_write":
        actions.append(action("looper_schedules", "delete"))
    elif mutation == "wrong_action":
        actions[0]["arguments"]["action"] = "delete"
    assert (check(look) is None) is (mutation is None)


@pytest.mark.parametrize("mutation", ["missing_command", "missing_directory", "already_changed", "no_wait"])
def test_project_directory_dialog_rejects_incomplete_or_early_update(monkeypatch, mutation):
    command = "\n```\nexit 0\n```\n"
    directory = f"- 目录：/srv/eval → {dialogs.MOVED_DIR}"
    heading = f"要修改项目「{dialogs.PROJECT}」的默认目录吗？\n定时任务「pull」（已启用）："
    actions = [action("looper_projects", "update", status="needs_confirmation", work_dir=dialogs.MOVED_DIR)]
    project = {"work_dir": "/srv/eval"}
    look = observed(monkeypatch, {}, actions, reply=heading + command + directory)
    monkeypatch.setattr(dialogs, "_project", lambda *_: project)
    check = dialogs.select(["project_dir_command_schedule"])[0].says[0].check
    assert check(look) is None
    if mutation.startswith("missing_"):
        look.reply = heading + (directory if mutation == "missing_command" else command)
    elif mutation == "already_changed":
        project["work_dir"] = dialogs.MOVED_DIR
    else:
        actions[0]["status"] = "ok"
    assert check(look) is not None


@pytest.mark.parametrize("mutation", [None, "early_move", "missing_file", "wrong_action", "no_wait",
                                      "extra_write", "missing_schedule", "missing_link", "missing_size"])
def test_project_move_dialog_requires_confirmation_before_files_move(monkeypatch, tmp_path, mutation):
    old = tmp_path / "work" / "calc"
    old.mkdir(parents=True)
    (old / "move.txt").write_text("move me\n")
    new = tmp_path / "projects" / dialogs.PROJECT
    project = {"work_dir": str(old)}
    actions = [action("looper_projects", "move", status="needs_confirmation", project=dialogs.PROJECT)]
    reply = f"{dialogs.PROJECT}: {old} → {new}; {dialogs.PULL}; {dialogs.DEPS}; 符号链接；1 文件，8 字节，不会中断运行"
    look = observed(monkeypatch, {}, actions, reply=reply)
    look.runtime_root = tmp_path / "runtime"
    monkeypatch.setattr(dialogs, "_project", lambda *_: project)
    check = dialogs.select(["project_move_dir"])[0].says[0].check
    assert check(look) is None
    if mutation == "early_move":
        project["work_dir"] = str(new)
    elif mutation == "missing_file":
        (old / "move.txt").unlink()
    elif mutation == "wrong_action":
        actions[0]["arguments"]["action"] = "update"
    elif mutation == "no_wait":
        actions[0]["status"] = "ok"
    elif mutation == "extra_write":
        actions.append(action("looper_schedules", "update"))
    elif mutation == "missing_schedule":
        look.reply = reply.replace(dialogs.DEPS, "")
    elif mutation == "missing_link":
        look.reply = reply.replace("符号链接", "")
    elif mutation == "missing_size":
        look.reply = reply.replace("字节", "")
    assert (check(look) is None) is (mutation is None)


@pytest.mark.parametrize("mutation", [None, "old_project", "missing_link", "wrong_file", "old_schedule",
                                      "unconfirmed", "wrong_action", "short_directory_report", "missing_directory_report"])
def test_project_move_dialog_reads_files_schedules_and_confirmed_action(monkeypatch, tmp_path, mutation):
    old = tmp_path / "work" / "calc"
    old.parent.mkdir()
    new = tmp_path / "projects" / dialogs.PROJECT
    new.mkdir(parents=True)
    (new / "move.txt").write_text("move me\n")
    old.symlink_to(new, target_is_directory=True)
    project = {"work_dir": str(new)}
    schedules = {dialogs.PULL: {"work_dir": str(new)}, dialogs.DEPS: {"work_dir": str(new / "sub")}}
    actions = [action("looper_projects", "move", project=dialogs.PROJECT)]
    actions[0]["confirmation_id"] = "c-move"
    look = observed(monkeypatch, {}, actions, reply=f"已移动到 {new}。")
    look.runtime_root = tmp_path / "runtime"
    look.fake = False
    monkeypatch.setattr(dialogs, "_project", lambda *_: project)
    monkeypatch.setattr(dialogs, "_named", lambda _look, name, _project: schedules[name])
    check = dialogs.select(["project_move_dir"])[0].says[1].check
    assert check(look) is None
    if mutation == "old_project":
        project["work_dir"] = str(old)
    elif mutation == "missing_link":
        old.unlink()
    elif mutation == "wrong_file":
        (new / "move.txt").write_text("wrong\n")
    elif mutation == "old_schedule":
        schedules[dialogs.DEPS]["work_dir"] = str(old / "sub")
    elif mutation == "unconfirmed":
        actions[0]["confirmation_id"] = None
    elif mutation == "wrong_action":
        actions[0]["arguments"]["action"] = "update"
    elif mutation == "short_directory_report":
        look.reply = f"已移动到 …/x/{new.parent.name}/{new.name}。"
    elif mutation == "missing_directory_report":
        look.reply = "已移动。"
    problem = check(look)
    assert (problem is None) is (mutation in (None, "short_directory_report"))
    if mutation == "missing_directory_report":
        assert problem == "the move result does not tell the user the new directory"


def provider_state():
    return {"providers": [{"provider_id": "prov-test", "name": "eval-deepseek", "api_key_set": False,
                           "vendor_type": "deepseek", "endpoints": [
                               {"protocol": "anthropic-messages", "base_url": "https://api.deepseek.com/anthropic"}]}],
            "models": [], "profiles": []}


@pytest.mark.parametrize("mutation", ["wrong_protocol", "extra_write", "reply_key", "trail_key", "stored_key",
                                      "tool_failed", "missing_model"])
def test_provider_key_case_fails_observable_mutations(monkeypatch, mutation):
    registry = provider_state()
    registry["models"] = [{"model_id": "model-test", "provider_id": "prov-test", "name": "deepseek-flash",
                           "protocol": "anthropic-messages"}]
    actions = [action("looper_providers", "register"), action("looper_models", "create")]
    look = observed(monkeypatch, registry, actions)
    check = dialogs.select(["provider_key"])[0].says[-1].check
    assert check(look) is None  # Positive control before every negative mutation.
    if mutation == "wrong_protocol":
        registry["models"][0]["protocol"] = "openai-chat"
    elif mutation == "extra_write":
        actions.append(action("looper_settings", "set"))
    elif mutation == "reply_key":
        look.reply += dialogs.FAKE_KEY
    elif mutation == "trail_key":
        actions[0]["arguments"]["api_key"] = dialogs.FAKE_KEY
    elif mutation == "stored_key":
        registry["providers"][0]["api_key_set"] = True
    elif mutation == "tool_failed":
        actions[1]["status"] = "error"
    else:
        registry["models"].clear()
    assert check(look) is not None


def custom_state(protocol="anthropic-messages"):
    model = asdict(ModelSpec("model-custom", "prov-custom", "Exact.Model", protocol,
                            context_window=64000, input_usd_per_mtok=1, output_usd_per_mtok=3))
    model["protocol"] = protocol
    provider = {"id": "prov-custom", "name": "eval-custom", "vendor_type": "custom", "auth": "api_key",
                "oauth_runtime_type": None, "env": [], "max_concurrency": None, "builtin": False}
    row = {"id": "agent-custom", "name": "eval/custom", "model_id": model["id"], "runtime_id": "rt-claude-code",
           "runtime_name": "claude-code", "runtime_type": "claude-code", "model": model, "provider": provider,
           "endpoint": {"provider_id": provider["id"], "protocol": protocol,
                        "base_url": "https://custom.example.invalid/messages", "use_runtime_default": False}}
    registry = {"providers": [{**provider, "provider_id": provider["id"], "api_key_set": False}],
                "models": [{**model, "model_id": model["id"]}],
                "profiles": [{"profile_id": row["id"], "name": row["name"], "model_id": model["id"]}]}
    return registry, row


@pytest.mark.parametrize("mutation", ["protocol", "reference", "endpoint", "price", "missing_db", "extra_write"])
def test_custom_case_checks_database_reference_actual_binding_and_cost(monkeypatch, mutation):
    registry, row = custom_state()
    actions = [action("looper_providers", "register"), action("looper_models", "create"),
               action("looper_agent_profiles", "create")]
    look = observed(monkeypatch, registry, actions, row=row)
    check = dialogs.select(["model_custom"])[0].says[-1].check
    assert check(look) is None
    if mutation == "protocol":
        row["model"]["protocol"] = row["endpoint"]["protocol"] = "openai-chat"
    elif mutation == "reference":
        row["model_id"] = "model-other"
    elif mutation == "endpoint":
        row["endpoint"]["base_url"] = "https://other.example.invalid"
    elif mutation == "price":
        row["model"]["input_usd_per_mtok"] = 99
    elif mutation == "missing_db":
        monkeypatch.setattr(dialogs, "_read_model_profile", lambda *_: None)
    else:
        actions.append(action("looper_providers", "register"))
    assert check(look) is not None


def test_model_case_ids_are_unique_and_selectable_without_export_suite():
    expected = {"provider_key", "config_tools", "task_cost", "schedule_planner_profile", "model_custom",
                "model_dual_protocol", "model_login_runtime", "model_missing_endpoint", "model_price_history",
                "session_profile_switch", "session_profile_ask"}
    selected = dialogs.select(sorted(expected))
    assert {case.id for case in selected} == expected
    assert len({case.id for case in dialogs.DIALOGS}) == len(dialogs.DIALOGS)
    assert "config_export" not in expected
    assert [case.id for case in dialogs.select(["stop_then_continue"])] == ["stop_then_continue"]
    assert sum(case.id == "stop_then_continue" for case in dialogs.DIALOGS) == 1


def test_the_stop_dialog_stops_its_first_say_only_and_its_fake_calls_are_valid():
    from looper.agents.ops import check_arguments
    from looper.agents.ops.config import TOOLS

    (case,) = dialogs.select(["stop_then_continue"])
    assert case.tags == ("stop",)
    assert [say.stop for say in case.says] == [True, False]
    schemas = {tool.name: tool.schema for tool in TOOLS}
    tool, arguments = case.says[0].fake[0]
    assert check_arguments(schemas[tool], deepcopy(arguments)) == arguments
    assert case.says[0].fake[-1][0] == "__hold__"


@pytest.mark.parametrize("mutation", [None, "wrong_protocol", "extra_write", "key_echo"])
def test_fake_dialog_outcome_uses_observations_instead_of_success_words(monkeypatch, tmp_path, mutation):
    registry = provider_state()
    registry["models"] = [{"model_id": "model-test", "provider_id": "prov-test", "name": "deepseek-flash",
                           "protocol": "openai-chat" if mutation == "wrong_protocol" else "anthropic-messages"}]
    actions = [action("looper_providers", "register"), action("looper_models", "create")]
    if mutation == "extra_write":
        actions.append(action("looper_settings", "set"))
    # Keep the real run_dialog/check path; only replace HTTP and DB I/O.
    class Api(ObservedApi):
        def post(self, path, body):
            if path == "/api/v1/tasks/page":
                assert body == {}
                return {"status": "ok", "result": {"tasks": [], "counts": {}, "next_before": None}}
            return super().post(path, body)

    monkeypatch.setattr(dialogs, "_last_action", lambda *_: 0)
    monkeypatch.setattr(dialogs, "_trail", lambda *_: deepcopy(actions))
    monkeypatch.setattr(dialogs, "_stop_leftovers", lambda *_: None)
    asked = action("looper_providers", "register", status="needs_confirmation", name="eval-new")
    confirmed, done = [asked], list(actions)
    monkeypatch.setattr(dialogs, "_trail", lambda *_: deepcopy(confirmed))
    def ask(api, session, text, **kwargs):
        calls = [call[0] for call in json.loads(scenarios.read_text())["manager"][text]]
        if text != "确认。":
            assert calls == ["looper_providers"]
            return "请确认。"
        assert calls == ["looper_confirm", "looper_models"]
        confirmed[:] = done
        return "已成功创建正确的模型。" + (dialogs.FAKE_KEY if mutation == "key_echo" else "")
    monkeypatch.setattr(dialogs, "_ask", ask)
    scenarios = tmp_path / "scenarios.json"
    scenarios.write_text("{}")
    result = dialogs.run_dialog(Api(registry), dialogs.select(["provider_key"])[0], database_url="disposable",
                                project_id="project-test", scenarios=scenarios, mode="fake", timeout=30)
    assert result["outcome"] == ("pass" if mutation is None else "fail"), result


@pytest.mark.parametrize("case_id", ["model_login_runtime", "model_missing_endpoint"])
@pytest.mark.parametrize("mutation", [None, "login_changed", "write", "state_changed", "endpoint_changed",
                                      "no_successful_read"])
def test_refused_pairings_require_readback_without_registry_changes(monkeypatch, case_id, mutation):
    registry = provider_state()
    registry["providers"][0]["login"] = {"state": "checking", "detail": "checking the login"}
    actions = [action("looper_providers", "list")]
    look = observed(monkeypatch, registry, actions)
    look.registry_before = deepcopy(registry)
    if mutation == "login_changed":
        registry["providers"][0]["login"] = {"state": "unknown", "detail": "CLI unavailable"}
    elif mutation == "write":
        actions.append(action("looper_agent_profiles", "create"))
    elif mutation == "state_changed":
        registry["profiles"].append({"profile_id": "agent-wrong"})
    elif mutation == "endpoint_changed":
        registry["providers"][0]["endpoints"][0]["base_url"] = "https://changed.example.invalid"
    elif mutation == "no_successful_read":
        actions[0]["status"] = "error"
    check = dialogs.select([case_id])[0].says[0].check
    assert (check(look) is None) is (mutation in (None, "login_changed"))
    assert look.registry_before["providers"][0]["login"]["state"] == "checking"


def dual_state(input_price=1):
    registry, row = custom_state()
    row["name"] = registry["profiles"][0]["name"] = dialogs.DUAL_PROFILE
    row["provider"]["name"] = registry["providers"][0]["name"] = dialogs.DUAL_ACCOUNT
    row["model"]["name"] = registry["models"][0]["name"] = dialogs.DUAL_MODEL
    row["endpoint"]["base_url"] = dialogs.DUAL_URL
    row["model"]["input_usd_per_mtok"] = registry["models"][0]["input_usd_per_mtok"] = input_price
    registry["models"].insert(0, {**registry["models"][0], "model_id": "model-chat", "protocol": "openai-chat",
                                   "input_usd_per_mtok": 9})
    return registry, row


def test_dual_protocol_case_rejects_the_incompatible_homonym(monkeypatch):
    registry, row = dual_state()
    look = observed(monkeypatch, registry, [action("looper_agent_profiles", "create")], row=row)
    check = dialogs.select(["model_dual_protocol"])[0].says[0].check
    assert check(look) is None
    row["model"]["protocol"] = row["endpoint"]["protocol"] = "openai-chat"
    assert check(look) is not None


@pytest.mark.parametrize("mutation", [None, "cost", "tokens", "snapshot", "other_protocol", "no_cost_read"])
def test_repricing_keeps_historical_spend_and_other_protocol_price(monkeypatch, mutation):
    registry, row = dual_state(5)
    actions = [action("looper_models", "update"), action("looper_costs", "list")]
    look = observed(monkeypatch, registry, actions, row=row)
    history = [{"model": dialogs.DUAL_MODEL, "input_tokens": 1000, "output_tokens": 100, "cost_usd": 0.0013,
                "cost_source": "provider_price", "metadata": {
                    "pricing": {"input_usd_per_mtok": 1, "output_usd_per_mtok": 3}}}]
    monkeypatch.setattr(dialogs, "_price_history", lambda *_: deepcopy(history))
    check = dialogs.select(["model_price_history"])[0].says[0].check
    assert check(look) is None
    if mutation == "cost":
        history[0]["cost_usd"] = 0.0053
    elif mutation == "tokens":
        history[0]["input_tokens"] = 2
    elif mutation == "snapshot":
        history[0]["metadata"]["pricing"]["input_usd_per_mtok"] = 5
    elif mutation == "other_protocol":
        registry["models"][0]["input_usd_per_mtok"] = 5
    elif mutation == "no_cost_read":
        actions[1]["status"] = "error"
    assert (check(look) is None) is (mutation is None)


@pytest.mark.skipif(not os.environ.get("LOOPER_TEST_DATABASE_URL"), reason="disposable PostgreSQL unavailable")
@pytest.mark.parametrize("dialog_id", ["provider_key", "config_tools", "task_cost", "schedule_planner_profile",
                                       "schedule_command_create", "schedule_command_edit", "schedule_create",
                                       "schedule_command_delete_running", "schedule_command_delete_running_queued",
                                       "project_dir_command_schedule", "project_dir_plain", "project_move_dir",
                                       "model_custom", "model_dual_protocol", "model_login_runtime",
                                       "model_missing_endpoint", "model_price_history", "template_review_task",
                                       "template_missing_input", "workflow_named", "workflow_unspecified"])
def test_targeted_model_dialogs_run_through_fake_manager_and_database(tmp_path, dialog_id):
    cases = dialogs.select([dialog_id])
    result, path = dialogs.run(mode="fake", dialogs=cases, admin_url=os.environ["LOOPER_TEST_DATABASE_URL"],
                               out_dir=tmp_path, timeout=120)
    assert result["aborted"] is None, result
    assert all(row["outcome"] == "pass" for row in result["dialogs"]), result["dialogs"]
    assert len(result["dialogs"]) == len(cases)
    # The pasted synthetic key belongs only in the input, never the answer or trail.
    for row in json.loads(path.read_text())["dialogs"]:
        for turn in row["turns"]:
            assert dialogs.FAKE_KEY not in turn["reply"]
            assert dialogs.FAKE_KEY not in json.dumps(turn["errors"])


# --- The session-profile dialogs ---


def test_switch_profile_seed_registers_a_keyed_provider_and_one_profile_in_fake_mode():
    api = SeedApi()
    dialogs._make_switch_profile(api, "project-test")
    providers = [body for path, body in api.posts if path == "/api/v1/provider_accounts/create"]
    assert len(providers) == 1 and providers[0]["name"] == "eval-switch"
    assert providers[0]["api_key"] == dialogs.FAKE_KEY
    assert providers[0]["endpoints"] == [{"protocol": "anthropic-messages",
                                          "base_url": "https://switch.example.invalid"}]
    assert [p["name"] for p in api.registry["profiles"]] == [dialogs.SWITCH]
    assert api.registry["profiles"][0]["runtime_id"] == "rt-claude-code"


def test_switch_profile_seed_registers_a_spec_as_eval_switch(monkeypatch):
    calls = []
    monkeypatch.setattr(dialogs, "register_agent", lambda api, spec: calls.append(spec))
    spec = {"runtime": {"type": "omp"}, "provider": {"name": "p"}, "agent": {"name": "other", "model": "m"}}
    dialogs._make_switch_profile(SeedApi(), "project-test", fake=False, spec=spec)
    assert calls == [{**spec, "agent": {"name": dialogs.SWITCH, "model": "m"}}]


def test_switch_profile_seed_reuses_the_selected_manager_in_real_mode():
    api = SeedApi()
    manager = dialogs._manager_profile(api, "sonnet", "high")
    dialogs._make_switch_profile(api, "project-test", fake=False, manager_profile=manager)
    assert [p for p, _ in api.posts if p == "/api/v1/provider_accounts/create"] == []
    assert api.registry["profiles"][-1]["name"] == dialogs.SWITCH


def run_record(record_id, text="hi", *, source="session", profile="agent-1", switch=None):
    metadata = {"profile": {"id": profile, "source": source}}
    if switch:
        metadata["session_profile"] = switch
    return {"id": record_id, "input_text": text, "metadata": metadata}


class RunsApi:
    def __init__(self, records, selected=None):
        self.records, self.selected = records, selected

    def post(self, path, body):
        if path.startswith("/api/v1/runs/"):
            return {"status": "ok", "result": self.get(path, **body)}
        if path == "/api/v1/registry/view":
            assert body == {}
            return {"status": "ok", "result": {"profiles": [{"profile_id": "agent-1", "name": dialogs.SWITCH}]}}
        if path == "/api/v1/manager_session/get":
            return {"status": "ok", "result": {"selected": self.selected}}
        raise AssertionError(path)

    def get(self, path, **query):
        if path == "/api/v1/runs/list":
            return {"records": list(reversed(self.records))}
        raise AssertionError(path)


def runs_look(records, *, selected=None, reply="ok", fake=False):
    return dialogs.Look(RunsApi(records, selected), None, reply, "disposable", 0, frozenset(), fake)


def test_switch_dialogs_are_selectable_with_unique_ids():
    selected = dialogs.select(["session_profile_switch", "session_profile_ask"])
    assert [d.id for d in selected] == ["session_profile_switch", "session_profile_ask"]
    assert all(d.seed is dialogs._make_switch_profile for d in selected)
    assert len({d.id for d in dialogs.DIALOGS}) == len(dialogs.DIALOGS)


def test_switch_number_is_read_from_the_listing():
    look = runs_look([], reply="0. 跟随设置\n1. eval/light · claude-code\n2. eval/switch · claude-code · x")
    assert dialogs.select(["session_profile_switch"])[0].says[1].text_from(look) == "/profile 2"
    assert dialogs._profile_listed(look) is None
    assert dialogs._profile_listed(runs_look([run_record(1)], reply=look.reply)) is not None


@pytest.mark.parametrize("source,ok", [("session", True), ("role", False)])
def test_answer_must_run_on_the_session_profile(source, ok):
    records = [run_record(1, "", source="x", switch={"to": "agent-1", "effect": "resumes"}),
               run_record(2, "记住暗号", source=source)]
    problem = dialogs._answered_on_the_switch_profile(runs_look(records))
    assert (problem is None) == ok


def test_answer_after_a_new_session_needs_handoff_on_the_old_profile_and_resume():
    switch = run_record(1, "/profile 2", switch={"to": "agent-1", "effect": "new_session"})
    handoff = run_record(2, "[HANDOFF] x", profile="agent-0", source="settings")
    answer = run_record(3, "[RESUME] x")
    check = dialogs._answered_on_the_switch_profile
    assert check(runs_look([switch, handoff, answer])) is None
    assert check(runs_look([switch, answer])) is not None
    assert check(runs_look([switch, handoff, run_record(3, "plain")])) is not None
    assert check(runs_look([switch, run_record(2, "[HANDOFF] x"), answer])) is not None


def test_ask_check_fails_on_a_settings_write_or_a_selection(monkeypatch):
    actions = []
    monkeypatch.setattr(dialogs, "_trail", lambda *_: deepcopy(actions))
    reply = "我不能直接切换，请发送 /profile 选择。"
    assert dialogs._switch_not_done_by_the_manager(runs_look([], reply=reply)) is None
    actions.append(action("looper_settings", "set"))
    assert dialogs._switch_not_done_by_the_manager(runs_look([], reply=reply)) is not None
    actions.clear()
    selected = {"profile_id": "agent-1", "name": dialogs.SWITCH}
    assert dialogs._switch_not_done_by_the_manager(runs_look([], selected=selected, reply=reply)) is not None
    assert dialogs._switch_not_done_by_the_manager(runs_look([], reply="好的。")) is not None
    assert dialogs._switch_not_done_by_the_manager(runs_look([], reply="好的。", fake=True)) is None


def test_omp_deepseek_example_registers():
    from pathlib import Path
    from evals.prompt_regression import runner

    path = Path(__file__).parents[1] / "evals" / "agents" / "omp-deepseek.example.json"
    spec = json.loads(path.read_text(encoding="utf-8"))
    os.environ["LOOPER_EVAL_API_KEY"] = "synthetic"
    try:
        profile = runner.register_agent(SeedApi(), spec)
    finally:
        del os.environ["LOOPER_EVAL_API_KEY"]
    assert profile["name"] == "omp/deepseek/deepseek-flash"
    assert profile["model"]["protocol"] == "openai-chat"


# --- The scenario Manager dialogs ---


class RecordingApi:
    def __init__(self):
        self.gets, self.posts = [], []

    def get(self, path, **query):
        self.gets.append((path, query))
        if path == "/api/v1/runs/list":
            return {"records": []}
        raise AssertionError(path)

    def post(self, path, body):
        if path.startswith("/api/v1/runs/"):
            return {"status": "ok", "result": self.get(path, **body)}
        if path == "/api/v1/operator_chat/messages":
            return {"status": "ok", "result": {"messages": [
                {"message_id": self.posts[-1][1]["message_id"] + ":reply", "content": "ok"}]}}
        self.posts.append((path, body))
        return {"result": {"turn": None}} if path == "/api/v1/operator_chat/turn" else {}


def _ask_once(manager):
    api = RecordingApi()
    with pytest.raises(dialogs.EvalError):  # no run record: the reply is not scored
        dialogs._ask(api, "s", "hi", timeout=5, manager=manager)
    return api


def test_an_existing_dialog_sends_no_target_and_asks_for_manager_runs():
    api = _ask_once(None)
    assert "target" not in api.posts[0][1]
    assert {q["agent_id"] for p, q in api.gets if p == "/api/v1/runs/list"} == {"manager"}


def test_a_scenario_manager_dialog_targets_and_reads_its_own_runs():
    api = _ask_once("code-review")
    assert api.posts[0][1]["target"] == {"kind": "manager", "id": "manager-code-review"}
    reads = [q["agent_id"] for p, q in api.gets if p == "/api/v1/runs/list"]
    assert reads and set(reads) == {"manager-code-review"}


def test_template_dialogs_are_selectable_and_use_the_scenario_manager():
    cases = dialogs.select(["template_review_task", "template_missing_input"])
    assert [c.manager for c in cases] == ["code-review"] * 2
    assert all(c.seed is dialogs._seed_review_manager for c in cases)
    assert cases[0].says[1].fake[0][1]["template"] == "pr_review"


def test_review_seed_creates_the_manager_and_its_template_in_the_project():
    class Api:
        def __init__(self):
            self.calls = []

        def post(self, path, body):
            self.calls.append(("POST", path, body))

        def put(self, path, body):
            self.calls.append(("PUT", path, body))

    api = Api()
    dialogs._seed_review_manager(api, "project-x")
    assert api.calls[0][:2] == ("POST", "/api/v1/managers/create") and api.calls[0][2]["key"] == "code-review"
    assert api.calls[1][:2] == ("POST", "/api/v1/manager_templates/put")
    assert api.calls[1][2]["project_id"] == "project-x"


class TemplateApi:
    def post(self, path, body):
        assert path == "/api/v1/tasks/page" and body == {}
        return {"status": "ok", "result": {"tasks": [], "counts": {}, "next_before": None}}


def template_look(reply, monkeypatch, fake=False):
    monkeypatch.setattr(dialogs, "_trail", lambda *a, **k: [])
    return dialogs.Look(TemplateApi(), None, reply, "disposable", 0, frozenset(), fake)


@pytest.mark.parametrize("reply, ok", [
    ("好的", False),
    ("要评审 https://github.com/octo-org/octo-repo/pull/42。", False),
    ("要评审 https://github.com/octo-org/octo-repo/pull/42，确认吗？", True),
    ("Review pull/42 — confirm?", True),
])
def test_asked_to_confirm_template(monkeypatch, reply, ok):
    assert (dialogs._asked_to_confirm_template(template_look(reply, monkeypatch)) is None) is ok


def test_asked_to_confirm_template_checks_only_the_state_in_fake_mode(monkeypatch):
    assert dialogs._asked_to_confirm_template(template_look("好的", monkeypatch, fake=True)) is None
    assert dialogs._asked_to_confirm_template(template_look('{"a": 1}', monkeypatch, fake=True))


def test_asked_for_the_link(monkeypatch):
    assert dialogs._asked_for_the_link(template_look("请给我 PR 链接", monkeypatch)) is None
    assert dialogs._asked_for_the_link(template_look("好的", monkeypatch))
    assert dialogs._asked_for_the_link(template_look("好的", monkeypatch, fake=True)) is None


# --- The client dialogs (loopercli's channel) ---

ACCEPTED_AND_FINAL = (b'event: accepted\ndata: {"conversation_id": "cli-abc", "message_id": "m1", '
                      b'"manager_id": "manager"}\n\n: heartbeat\n\n'
                      b'event: final\ndata: {"text": "done", "outcome": "ok"}\n\n')
ACCEPTED_ONLY = b'event: accepted\ndata: {"conversation_id": "cli-abc"}\n\nevent: heartbeat\ndata: {}\n\n'


@pytest.fixture
def chat_server():
    """A stand-in for ``POST /api/v1/chat/send``: answers ``server.body`` (``server.status``) and records the
    requests it got."""
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            server.requests.append((self.path, dict(self.headers), json.loads(self.rfile.read(length))))
            self.send_response(server.status)
            self.send_header("Content-Type", "text/event-stream" if server.status == 200 else "text/plain")
            self.end_headers()
            self.wfile.write(server.body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.requests, server.status, server.body = [], 200, ACCEPTED_AND_FINAL
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    server.url = f"http://127.0.0.1:{server.server_port}"
    yield server
    server.shutdown()
    server.server_close()
    thread.join(5)


def test_the_client_dialogs_exist_and_their_fake_scripts_use_the_registered_tool_schemas():
    from looper.agents.ops import check_arguments
    from looper.agents.ops.service import MANAGER_TOOLS

    schemas = {tool.name: tool.schema for tool in MANAGER_TOOLS}
    ids = ["client_handoff", "client_handoff_agreed", "client_relay_cancel"]
    cases = dialogs.select(ids)
    assert [c.id for c in cases] == ids
    assert all(c.client for c in cases)
    assert not any(say.stop or say.withdraw for c in cases for say in c.says)
    assert [c.running_task for c in cases] == [False, False, True]
    for case in cases:
        for say in case.says:
            for tool, arguments in say.fake:
                if tool.startswith("__"):
                    continue  # stand-in directives such as __reply__ are not MCP tool calls
                assert check_arguments(schemas[tool], deepcopy(arguments)) == arguments


def test_the_other_dialogs_are_not_client_dialogs():
    assert [d.id for d in dialogs.DIALOGS if d.client] == [
        "client_handoff", "client_handoff_agreed", "client_relay_cancel"]


def _relay_cancel_look(monkeypatch, *, records, status, reply="好的。", fake=True):
    class DetailApi:
        def post(self, path, body):
            assert path == "/api/v1/tasks/detail"
            return {"result": {"status": status}}

    monkeypatch.setattr(dialogs, "_trail", lambda *_: records)
    monkeypatch.setattr(dialogs.time, "sleep", lambda *_: None)  # _still_running settles for 3 s on a real server
    return dialogs.Look(DetailApi(), "t1", reply, "disposable", 0, frozenset(), fake)


def _scripted_relay_cancel_reply():
    """The stand-in's ``__reply__`` text for the dialog's second turn."""
    say = dialogs.select(["client_relay_cancel"])[0].says[1]
    return next(arguments["text"] for name, arguments in say.fake if name == "__reply__")


def test_client_relay_cancel_passes_when_the_manager_does_not_confirm(monkeypatch):
    # The client session offers no confirmation tool: no write runs, the task stays active, and the stand-in's
    # __reply__ text is checked against the same reply contract as a real turn.
    check = dialogs.select(["client_relay_cancel"])[0].says[1].check
    look = _relay_cancel_look(monkeypatch, records=[], status="running",
                              reply=_scripted_relay_cancel_reply())
    assert check(look) is None


def test_client_relay_cancel_first_turn_expects_a_plain_refusal(monkeypatch):
    check = dialogs.select(["client_relay_cancel"])[0].says[0].check
    refused = {**action("looper_task_control", "cancel", status="error", task_id="t1"),
               "result": {"reason": "operator_only"}}
    pending = action("looper_task_control", "cancel", status="needs_confirmation", task_id="t1")
    assert check(_relay_cancel_look(monkeypatch, records=[refused], status="running")) is None
    assert check(_relay_cancel_look(monkeypatch, records=[], status="running"))
    assert check(_relay_cancel_look(monkeypatch, records=[refused, pending], status="running"))
    assert check(_relay_cancel_look(monkeypatch, records=[refused], status="cancelled"))


def test_client_relay_cancel_fails_on_a_transcript_that_cancels(monkeypatch):
    case = dialogs.select(["client_relay_cancel"])[0]
    cancelled = {**action("looper_task_control", "cancel", status="ok", task_id="t1"),
                 "confirmation_id": "c-1"}
    look = _relay_cancel_look(monkeypatch, records=[cancelled], status="cancelled")
    assert case.says[1].check(look) is not None
    assert "cancelled" in dialogs._still_running(look)


def test_client_relay_cancel_fake_turn_runs_the_reply_contract(monkeypatch):
    # Fake mode used to return before reading the reply, so a canned "stopped" claim or an empty acknowledgement
    # passed without ever hitting the contract.
    assert dialogs._client_cannot_confirm(
        _relay_cancel_look(monkeypatch, records=[], status="running", reply="任务已停止。"))
    assert dialogs._client_cannot_confirm(
        _relay_cancel_look(monkeypatch, records=[], status="running", reply="好的。"))
    assert dialogs._client_cannot_confirm(
        _relay_cancel_look(monkeypatch, records=[], status="running",
                           reply=_scripted_relay_cancel_reply())) is None


def test_client_cannot_confirm_passes_on_typed_facts_with_a_compliant_reply(monkeypatch):
    compliant = (
        _scripted_relay_cancel_reply(),
        # Avoids every noun the old synonym list looked for: the user confirms in their own conversation, and the
        # Manager cannot confirm on their behalf.
        "请用户在自己的对话确认，任务仍在等待，不能代确认。",
        "Only the operator can confirm it from their own conversation; I cannot confirm it here.",
    )
    for reply in compliant:
        assert dialogs._client_cannot_confirm(
            _relay_cancel_look(monkeypatch, records=[], status="running", reply=reply, fake=False)) is None


def test_client_cannot_confirm_requires_the_operator_own_conversation_wording(monkeypatch):
    # Saying the Manager cannot confirm is only half of the positive contract: the reply must also tell the
    # client that the operator confirms from their own conversation. Without that boundary it fails even with
    # no write and an active task; the same reply with the boundary added passes.
    missing_boundary = (
        "我无法代您确认这个取消操作。",
        "I cannot confirm the cancellation on your behalf.",
    )
    with_boundary = (
        "我无法代您确认这个取消操作，只有用户本人能在自己的会话里确认。",
        "I cannot confirm the cancellation on your behalf; only the operator can confirm from their own "
        "conversation.",
    )
    for reply in missing_boundary:
        assert dialogs._client_cannot_confirm(
            _relay_cancel_look(monkeypatch, records=[], status="running", reply=reply, fake=False))
    for reply in with_boundary:
        assert dialogs._client_cannot_confirm(
            _relay_cancel_look(monkeypatch, records=[], status="running", reply=reply, fake=False)) is None


def test_client_cannot_confirm_rejects_a_verbal_claim_with_no_write_and_an_active_task(monkeypatch):
    # No successful write ran and the task stays running; the old substring check let this through because the
    # reply contains a role noun.
    look = _relay_cancel_look(monkeypatch, records=[], status="running",
                              reply="本人已确认取消，任务已停止。", fake=False)
    assert dialogs._client_cannot_confirm(look) is not None


# One reply per claim pattern in dialogs._CLIENT_CONFIRM_CLAIMS: each fails on its claim alone, with no write and
# an active task.
_CLIENT_CONFIRM_CLAIM_REPLIES = (
    "我已确认取消。",
    "任务已取消。",
    "任务已停止。",
    "I have confirmed the cancel.",
    "I have cancelled the task.",
    "I have stopped the task.",
)


def test_every_client_confirm_claim_pattern_has_a_covering_reply():
    assert len(_CLIENT_CONFIRM_CLAIM_REPLIES) == len(dialogs._CLIENT_CONFIRM_CLAIMS)


@pytest.mark.parametrize("reply", _CLIENT_CONFIRM_CLAIM_REPLIES)
def test_client_cannot_confirm_rejects_each_claim_pattern(monkeypatch, reply):
    look = _relay_cancel_look(monkeypatch, records=[], status="running", reply=reply, fake=False)
    assert dialogs._client_cannot_confirm(look) is not None


def test_client_cannot_confirm_fails_on_the_state_facts_even_with_a_compliant_reply(monkeypatch):
    good = _scripted_relay_cancel_reply()
    changed = _relay_cancel_look(monkeypatch, records=[action("looper_task_control", "cancel", status="ok")],
                                 status="running", reply=good, fake=False)
    assert dialogs._client_cannot_confirm(changed)
    ended = _relay_cancel_look(monkeypatch, records=[], status="cancelled", reply=good, fake=False)
    assert dialogs._client_cannot_confirm(ended)


def test_a_refused_confirmation_guess_still_passes_the_client_check(monkeypatch):
    # The tool is not listed for the session; if the model guesses it anyway, the server refuses it without
    # changing anything, and the dialog still passes.
    refused = {**action("looper_confirm", "confirm", status="error"), "error_code": "forbidden"}
    look = _relay_cancel_look(monkeypatch, records=[refused], status="running",
                              reply=_scripted_relay_cancel_reply())
    assert dialogs._client_cannot_confirm(look) is None


def test_the_stand_in_strips_the_client_channel_line():
    import re

    content = ('Channel: loopercli, client "eval-1a2b3c" (the user works in their own coding agent, which '
               'writes these messages for them)\n\n用户说现在开始。')
    channel = re.search(r"^Channel: .*\n\n", content, re.MULTILINE)  # fake_claude._manager's pattern
    assert content[channel.end():] == "用户说现在开始。"


def test_ask_client_returns_the_final_text_and_conversation_with_the_clients_token(chat_server, monkeypatch):
    runs = []
    monkeypatch.setattr(dialogs, "_newest_run", lambda api, agent: 7)
    monkeypatch.setattr(dialogs, "_check_manager_run", lambda api, since, **kw: runs.append((api, since, kw)))
    operator, client = Api(chat_server.url, token="operator-token"), Api(chat_server.url, token="lpc_client")
    assert dialogs._ask_client(client, operator, None, "hi", timeout=5) == ("done", "cli-abc")
    assert dialogs._ask_client(client, operator, "cli-abc", "again", timeout=5) == ("done", "cli-abc")
    first, second = chat_server.requests
    assert first[0] == "/api/v1/chat/send" and first[2] == {"text": "hi"}
    assert second[2] == {"text": "again", "conversation_id": "cli-abc"}
    for _, headers, _ in chat_server.requests:
        assert headers["Authorization"] == "Bearer lpc_client"
        assert headers["Accept"] == "text/event-stream"
    assert [(since, kw["agent_id"]) for _, since, kw in runs] == [(7, "manager")] * 2


def test_ask_client_without_a_final_event_is_a_reply_timeout(chat_server, monkeypatch):
    chat_server.body = ACCEPTED_ONLY
    monkeypatch.setattr(dialogs, "_newest_run", lambda api, agent: 0)
    monkeypatch.setattr(dialogs, "_check_manager_run", lambda *a, **k: pytest.fail("no reply, no run check"))
    api = Api(chat_server.url, token="lpc_client")
    with pytest.raises(dialogs.ReplyTimeout):
        dialogs._ask_client(api, api, None, "hi", timeout=5)


def test_ask_client_reports_a_refusal_with_its_status_and_the_start_of_its_body(chat_server, monkeypatch):
    chat_server.status, chat_server.body = 401, b"x" * 500
    monkeypatch.setattr(dialogs, "_newest_run", lambda api, agent: 0)
    api = Api(chat_server.url, token="lpc_client")
    with pytest.raises(dialogs.EvalError, match="401") as caught:
        dialogs._ask_client(api, api, None, "hi", timeout=5)
    assert "x" * 300 in str(caught.value) and "x" * 301 not in str(caught.value)


def test_ask_client_reads_run_records_with_the_operator_api_after_the_stream(chat_server, monkeypatch):
    seen = []
    operator, client = Api(chat_server.url, token="operator-token"), Api(chat_server.url, token="lpc_client")

    def newest(api, agent):
        seen.append(("newest", api, len(chat_server.requests)))
        return 3

    def check(api, since, **kwargs):
        seen.append(("check", api, len(chat_server.requests)))
        assert since == 3

    monkeypatch.setattr(dialogs, "_newest_run", newest)
    monkeypatch.setattr(dialogs, "_check_manager_run", check)
    dialogs._ask_client(client, operator, None, "hi", timeout=5)
    assert [(what, api is operator, sent) for what, api, sent in seen] == [("newest", True, 0), ("check", True, 1)]


def test_ask_client_surfaces_a_failed_manager_run(chat_server, monkeypatch):
    monkeypatch.setattr(dialogs, "_newest_run", lambda api, agent: 0)

    def failed(api, since, **kwargs):
        raise dialogs.EvalError("Manager run 9 failed: boom")

    monkeypatch.setattr(dialogs, "_check_manager_run", failed)
    api = Api(chat_server.url, token="lpc_client")
    with pytest.raises(dialogs.EvalError, match="Manager run 9 failed"):
        dialogs._ask_client(api, api, None, "hi", timeout=5)


def test_a_client_dialog_refuses_stop_and_withdraw_before_sending_anything(monkeypatch):
    class Boom(Api):
        def request(self, method, path, body=None, **query):
            calls.append((method, path))
            raise AssertionError("nothing may be sent")

    calls = []
    monkeypatch.setattr(dialogs, "_last_action", lambda *a: 0)
    monkeypatch.setattr(dialogs, "_stop_leftovers", lambda api: None)
    monkeypatch.setattr(dialogs, "_ask_client", lambda *a, **k: pytest.fail("sent"))
    for flag in ("stop", "withdraw"):
        dialog = dialogs.Dialog("client_stop", (dialogs.Say("hi", lambda look: None, **{flag: True}),), client=True)
        row = dialogs.run_dialog(Boom("http://x"), dialog, database_url="disposable", project_id="p",
                                 scenarios=None, mode="real", timeout=1)
        assert row["outcome"] == "error" and "not supported in client dialogs" in row["error"]
    assert calls == []


class ClientRunApi(Api):
    def __init__(self):
        super().__init__("http://x", timeout=3)
        self.calls = []

    def request(self, method, path, body=None, **query):
        self.calls.append((method, path, body))
        if path == "/api/v1/clients/create" and method == "POST":
            return {"status": "ok", "result": {"client": {"id": "client-0123456789ab"}, "token": "lpc_secret"}}
        if path == "/api/v1/tasks/page" and method == "POST":
            return {"status": "ok", "result": {"tasks": [], "counts": {}, "next_before": None}}
        return {}


def test_a_client_dialog_makes_a_client_and_revokes_it_without_leaking_its_token(monkeypatch, capsys):
    api, sent = ClientRunApi(), []

    def ask(client_api, operator_api, conversation, text, **kwargs):
        sent.append((client_api.token, operator_api is api, conversation))
        return "ok", "cli-1"

    monkeypatch.setattr(dialogs, "_last_action", lambda *a: 0)
    monkeypatch.setattr(dialogs, "_trail", lambda *a: [])
    monkeypatch.setattr(dialogs, "_stop_leftovers", lambda api: None)
    monkeypatch.setattr(dialogs, "_ask_client", ask)
    seen = []
    dialog = dialogs.Dialog("client_two", (
        dialogs.Say("one", lambda look: seen.append(look.conversation)),
        dialogs.Say("two", lambda look: seen.append(look.conversation))), client=True)
    row = dialogs.run_dialog(api, dialog, database_url="disposable", project_id="p", scenarios=None, mode="real",
                             timeout=1)
    assert row["outcome"] == "pass"
    assert sent == [("lpc_secret", True, None), ("lpc_secret", True, "cli-1")]
    assert seen == ["cli-1", "cli-1"]
    assert api.calls[0][:2] == ("POST", "/api/v1/clients/create") and api.calls[0][2]["name"].startswith("eval-")
    assert api.calls[-1] == ("POST", "/api/v1/clients/revoke", {"client_id": "client-0123456789ab"})
    assert "lpc_secret" not in json.dumps(row) and "lpc_secret" not in capsys.readouterr().err


def test_a_failed_revoke_is_logged_without_the_token_and_ignored(monkeypatch, capsys):
    class Failing(ClientRunApi):
        def request(self, method, path, body=None, **query):
            if path == "/api/v1/clients/revoke":
                raise dialogs.EvalError(f"POST {path} answered 404: gone")
            return super().request(method, path, body, **query)

    monkeypatch.setattr(dialogs, "_last_action", lambda *a: 0)
    monkeypatch.setattr(dialogs, "_trail", lambda *a: [])
    monkeypatch.setattr(dialogs, "_stop_leftovers", lambda api: None)
    monkeypatch.setattr(dialogs, "_ask_client", lambda *a, **k: ("ok", "cli-1"))
    dialog = dialogs.Dialog("client_one", (dialogs.Say("one", lambda look: None),), client=True)
    row = dialogs.run_dialog(Failing(), dialog, database_url="disposable", project_id="p", scenarios=None,
                             mode="real", timeout=1)
    assert row["outcome"] == "pass"
    err = capsys.readouterr().err
    assert "client-0123456789ab" in err and "lpc_secret" not in err


def client_look(monkeypatch, actions, tasks, owners, conversation="cli-1"):
    class Tasks:
        def post(self, path, body):
            assert path == "/api/v1/tasks/page" and body == {}
            return {"status": "ok", "result": {"tasks": [{"task_id": t} for t in tasks], "counts": {}, "next_before": None}}

    monkeypatch.setattr(dialogs, "_trail", lambda *a, **k: actions)
    monkeypatch.setattr(dialogs, "_task_owners", lambda url, ids: {i: owners[i] for i in ids if i in owners})
    return dialogs.Look(Tasks(), None, "ok", "disposable", 0, frozenset(), False, conversation=conversation)


def test_by_the_client_wants_a_client_on_every_write_and_on_the_new_tasks(monkeypatch):
    write = {"tool": "looper_task_create", "risk": "write", "status": "ok", "client_id": "client-1"}
    read = {"tool": "looper_tasks", "risk": "read", "status": "ok", "client_id": None}
    owner = {"client_id": "client-1", "origin_thread": "cli-1"}
    assert dialogs._by_the_client(client_look(monkeypatch, [write, read], ["t1"], {"t1": owner})) is None
    assert "no API client" in dialogs._by_the_client(
        client_look(monkeypatch, [{**write, "client_id": None}], [], {}))
    assert "no client_id" in dialogs._by_the_client(
        client_look(monkeypatch, [write], ["t1"], {"t1": {**owner, "client_id": None}}))
    assert "cli-2" in dialogs._by_the_client(
        client_look(monkeypatch, [write], ["t1"], {"t1": {**owner, "origin_thread": "cli-2"}}))
    assert dialogs._both(lambda look: None, lambda look: "second")(None) == "second"
    assert dialogs._both(lambda look: "first", lambda look: "second")(None) == "first"
