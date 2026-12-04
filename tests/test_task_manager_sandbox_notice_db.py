"""The factual notice for a task Manager profile whose runtime has no shell sandbox, at every entry that selects one.

``codex`` stands in for a runtime that can host the task Manager and has none. Each entry answers with the same
typed notice while the sandbox is not required, and with nothing for a sandboxed runtime or an unused profile.
"""

import pytest

from looper.agents import agent_settings, api_v1, task_manager_runtime, task_manager_settings as settings
from looper.agents import chat_settings, task_conversations_settings
from looper.agents.runtimes import adapter
from looper.agents.tiers import task_manager
from looper.db import agent_setting_layers
from tests.db_support import run_db, v1_api
from tests.test_task_manager_profile_db import create
from unittest.mock import AsyncMock

REASON = task_manager_runtime.NO_SANDBOX_NOTICE_REASON


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(task_conversations_settings, "_enabled", True)
    monkeypatch.setattr(task_conversations_settings, "_manager_answers", True)
    monkeypatch.setattr(agent_settings, "_login_problem", AsyncMock(return_value=None))
    monkeypatch.setattr(task_manager, "current_pool", lambda: None)
    monkeypatch.setattr(chat_settings, "_task_manager_direct_sandbox", "not_required")
    monkeypatch.setattr(chat_settings, "_task_manager_direct_sandbox_stored", None)
    monkeypatch.setattr(type(adapter("codex")), "task_manager_launch", True)


def reasons(view) -> list[str]:
    return [item["reason"] for item in view.get("warnings", [])]


def test_the_task_level_profile_set_and_get_carry_the_notice(monkeypatch, tmp_path):
    async def check(db):
        await create(db, tmp_path)
        async with v1_api(tmp_path, db) as call:
            status, body = await call("tasks.task_manager_profile_set", {"task_id": "task-profile", "profile_id": "agent-codex"})
            assert status == 200, body
            assert reasons(body["result"]) == [REASON]
            assert body["result"]["warnings"][0]["fixes"]
            status, body = await call("tasks.task_manager_profile_get", {"task_id": "task-profile"})
            assert reasons(body["result"]) == [REASON]
            # a sandboxed runtime carries no key at all
            status, body = await call("tasks.task_manager_profile_set", {
                "task_id": "task-profile", "profile_id": "agent-claude-code-opus"})
            assert status == 200 and "warnings" not in body["result"], body
            # clearing the choice falls back to a role default with no sandbox
            await agent_setting_layers.put_layer("role", "task_manager", None, {"profile_id": "agent-codex"})
            status, body = await call("tasks.task_manager_profile_set", {"task_id": "task-profile", "profile_id": None})
            assert status == 200 and reasons(body["result"]) == [REASON], body
    run_db(check, monkeypatch)


def test_creating_a_draft_with_such_a_profile_carries_the_notice(monkeypatch, tmp_path):
    async def check(db):
        owner = await create(db, tmp_path)
        async with v1_api(tmp_path, db) as call:
            status, body = await call("tasks.create_draft", {"project_id": owner["id"], "task_manager_profile_id": "agent-codex"})
            assert status == 200, body
            assert reasons(body["result"]["task_manager_profile"]) == [REASON]
            status, body = await call("tasks.create_draft", {"project_id": owner["id"]})
            assert status == 200 and "warnings" not in body["result"]["task_manager_profile"], body
    run_db(check, monkeypatch)


def test_required_has_no_notice_because_the_runtime_is_refused_instead(monkeypatch, tmp_path):
    async def check(db):
        await create(db, tmp_path)
        await agent_setting_layers.put_layer("role", "task_manager", None, {"profile_id": "agent-codex"})
        monkeypatch.setattr(chat_settings, "_task_manager_direct_sandbox", "required")
        view = await settings.task_manager_profile_get({"id": "task-profile", "project_id": None})
        assert "warnings" not in view
    run_db(check, monkeypatch)


def test_editing_a_profile_the_task_manager_uses_carries_the_notice(monkeypatch, tmp_path):
    async def check(db):
        await create(db, tmp_path)
        async with v1_api(tmp_path, db) as call:
            edit = {"profile_id": "agent-codex", "fields": {"name": "Renamed codex"}}
            # not selected for the task Manager: nothing to say
            status, body = await call("profiles.update", edit)
            assert status == 200 and "task_manager_warnings" not in body["result"], body
            await agent_setting_layers.put_layer("role", "task_manager", None, {"profile_id": "agent-codex"})
            status, body = await call("profiles.update", {**edit, "fields": {"name": "Renamed again"}})
            assert status == 200, body
            assert [item["reason"] for item in body["result"]["task_manager_warnings"]] == [REASON]
            # a task's own override counts as well
            await agent_setting_layers.put_layer("role", "task_manager", None, {"profile_id": None})
            await agent_setting_layers.set_task_layer("task-profile", profiles={"task_manager": "agent-codex"})
            status, body = await call("profiles.update", {**edit, "fields": {"name": "Renamed third"}})
            assert [item["reason"] for item in body["result"]["task_manager_warnings"]] == [REASON]
            # a sandboxed profile in use by the task Manager never carries it
            await agent_setting_layers.put_layer("role", "task_manager", None, {"profile_id": "agent-claude-code-opus"})
            assert await task_manager_runtime.in_use_notice("agent-claude-code-opus") is None
    run_db(check, monkeypatch)


def test_the_manager_tool_edit_carries_the_notice_as_a_warning(monkeypatch, tmp_path):
    from tests.test_api_v1_profiles_db import _api

    async def check(db):
        await create(db, tmp_path)
        async with _api(tmp_path, db) as call:
            status, body = await call("agent_profiles.update", {"profile": "agent-codex", "name": "Renamed codex"})
            assert status == 200 and body["result"]["warnings"] == [], body
            await agent_setting_layers.put_layer("role", "task_manager", None, {"profile_id": "agent-codex"})
            status, body = await call("agent_profiles.update", {"profile": "agent-codex", "name": "Renamed again"})
            assert status == 200, body
            assert body["result"]["warnings"] == [task_manager_runtime.notice("codex")["message"]]
    run_db(check, monkeypatch)
