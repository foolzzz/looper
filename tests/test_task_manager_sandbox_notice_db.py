"""The factual notice for a task Manager profile whose runtime has no shell sandbox, at every entry that selects one.

``codex`` stands in for a runtime that can host the task Manager and has none. Each entry answers with the same
typed notice while the sandbox is not required, and with nothing for a sandboxed runtime or an unused profile.
"""

import pytest

from looper.agents import agent_settings, api_v1, task_manager_runtime, task_manager_settings as settings
from looper.agents import chat_settings, task_conversations_settings
from looper.agents.runtimes import adapter
from looper.agents.tiers import task_manager
from looper.agents.ops.client_policy import Never, never_message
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


TM_PROFILE = "tm-claude"  # a registered (not built-in) Claude Code profile the task Manager uses
# profiles.update by its path: the helper's result check would trip over the used_by role of a task Manager layer,
# which the declared role list leaves out (as on main), not over anything this file checks.
UPDATE = "/api/v1/profiles/update"


async def _task_manager_profile(db, *, task_level: bool = False) -> str:
    """Select ``TM_PROFILE`` for the task Manager (role default or one task's own choice); the codex model's id."""
    await db.execute("INSERT INTO agent_profiles(id,name,runtime_id,model_id) SELECT $1,'Task Manager Claude',"
                     "runtime_id,model_id FROM agent_profiles WHERE id='agent-claude-code-opus'", TM_PROFILE)
    if task_level:
        await agent_setting_layers.set_task_layer("task-profile", profiles={"task_manager": TM_PROFILE})
    else:
        await agent_setting_layers.put_layer("role", "task_manager", None, {"profile_id": TM_PROFILE})
    return await db.fetchval("SELECT model_id FROM agent_profiles WHERE id='agent-codex'")


async def _runtime(db, profile_id: str = TM_PROFILE) -> str:
    return await db.fetchval("SELECT runtime_id FROM agent_profiles WHERE id=$1", profile_id)


async def _move(call, caller: str, model_id: str, profile_id: str = TM_PROFILE):
    """Move ``profile_id`` to the codex runtime as ``caller``: the Manager's tool, an API client or the operator."""
    if caller == "manager_tool":
        return await call("agent_profiles.update", {"profile": profile_id, "runtime": "rt-test-codex",
                                                    "model": model_id})
    return await call(UPDATE, {"profile_id": profile_id, "fields": {
        "runtime_id": "rt-test-codex", "model_id": model_id}}, client=caller == "api_client")


def _refusal(body) -> tuple[str, str]:
    error = body.get("error") or {}
    return error.get("code"), (error.get("details") or {}).get("reason")


# (caller, setting) -> the answer: refused with (code, reason), or None for a save that carries the notice
MOVES = [
    ("manager_tool", "not_required", ("forbidden", "operator_only")),
    ("manager_tool", "required", ("forbidden", "operator_only")),
    # an API client's move of a profile's model is refused by the client policy (model routing), before the guard
    ("api_client", "not_required", ("forbidden", None)),
    ("api_client", "required", ("forbidden", None)),
    ("operator", "required", ("invalid", task_manager_runtime.SANDBOX_REQUIRED_REASON)),
    ("operator", "not_required", None),
]


@pytest.mark.parametrize(("caller", "value", "refused"), MOVES)
def test_only_the_operator_moves_the_task_managers_profile_off_the_sandbox(monkeypatch, tmp_path, caller, value,
                                                                           refused):
    from tests.test_api_v1_profiles_db import _api

    async def check(db):
        await create(db, tmp_path)
        model_id = await _task_manager_profile(db)
        monkeypatch.setattr(chat_settings, "_task_manager_direct_sandbox", value)
        async with _api(tmp_path, db) as call:
            status, body = await _move(call, caller, model_id)
        if refused is None:
            assert status == 200, body
            assert [item["reason"] for item in body["result"]["task_manager_warnings"]] == [REASON]
            assert await _runtime(db) == "rt-test-codex"
        else:
            assert status != 200 and _refusal(body) == refused, (status, body)
            if caller == "api_client":
                assert body["error"]["message"] == never_message(Never.MODEL_ROUTING), body
            assert await _runtime(db) == "rt-claude-code"
    run_db(check, monkeypatch)


@pytest.mark.parametrize("caller", ["manager_tool", "api_client"])
def test_a_tasks_own_choice_is_guarded_like_the_role_default(monkeypatch, tmp_path, caller):
    from tests.test_api_v1_profiles_db import _api

    async def check(db):
        await create(db, tmp_path)
        model_id = await _task_manager_profile(db, task_level=True)
        async with _api(tmp_path, db) as call:
            status, body = await _move(call, caller, model_id)
        # the Manager's tool: the operator-only guard; an API client: the client policy (model routing) first
        expected = ("forbidden", None) if caller == "api_client" else ("forbidden", "operator_only")
        assert status != 200 and _refusal(body) == expected, (status, body)
        if caller == "api_client":
            assert body["error"]["message"] == never_message(Never.MODEL_ROUTING), body
        assert await _runtime(db) == "rt-claude-code"
    run_db(check, monkeypatch)


def test_other_edits_and_unused_profiles_stay_open_to_the_operator(monkeypatch, tmp_path):
    from tests.test_api_v1_profiles_db import _api

    async def check(db):
        await create(db, tmp_path)
        model_id = await _task_manager_profile(db)
        async with _api(tmp_path, db) as call:
            # a rename keeps the runtime: nothing to guard
            status, body = await call(UPDATE, {"profile_id": TM_PROFILE, "fields": {"name": "Renamed"}}, client=False)
            assert status == 200, body
            status, body = await call("agent_profiles.update", {"profile": TM_PROFILE, "name": "Renamed again"})
            assert status == 200 and body["result"]["warnings"] == [], body
            # a profile the task Manager does not use moves freely
            await agent_setting_layers.put_layer("role", "task_manager", None, {"profile_id": None})
            status, body = await _move(call, "operator", model_id)
            assert status == 200 and "task_manager_warnings" not in body["result"], body
        assert await _runtime(db) == "rt-test-codex"
    run_db(check, monkeypatch)


@pytest.mark.parametrize(("client", "value", "skipped"), [
    (True, "not_required", "operator_only"),
    (True, "required", "operator_only"),
    (False, "required", task_manager_runtime.SANDBOX_REQUIRED_REASON),
    (False, "not_required", None),
])
def test_a_configuration_import_is_guarded_like_an_edit(monkeypatch, tmp_path, client, value, skipped):
    from looper.agents import config_transfer as transfer

    async def check(db):
        await create(db, tmp_path)
        await _task_manager_profile(db)
        provider, model, protocol = await db.fetchrow(
            "SELECT p.name, m.name, m.protocol FROM llm_models m JOIN llm_providers p ON p.id = m.provider_id "
            "WHERE m.provider_id='prov-codex-login' AND m.name='gpt-6.1-sol'")
        monkeypatch.setattr(chat_settings, "_task_manager_direct_sandbox", value)
        data = {"format": transfer.FORMAT, "profiles": [{"name": "Task Manager Claude", "runtime": "Test Codex",
                "model": {"provider": provider, "name": model, "protocol": protocol}}]}
        async with db.acquire() as conn:
            plan = await transfer.run_import(conn, data, apply=True, client=client)
        change = next(c for c in plan.changes if c.section == "profiles")
        if skipped is None:
            assert change.action == transfer.Action.CHANGED, change
            assert await _runtime(db) == "rt-test-codex"
        else:
            assert change.action == transfer.Action.SKIPPED and f"({skipped})" in change.reason, change
            assert await _runtime(db) == "rt-claude-code"
    run_db(check, monkeypatch)
