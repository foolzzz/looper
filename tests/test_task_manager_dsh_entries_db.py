"""Every entry that can move the task Manager onto the DSH runner reaches the sandbox decision.

The DSH runner has no OS shell sandbox and declares the task Manager launch, so a profile the task Manager uses can
now be moved to it. Here the runtime is the real ``DshRunnerRuntime`` (not a stand-in): the Manager's profile tool, an
API client, a configuration import and the operator's own save each get the typed refusal or the factual notice, and
the task-level and draft selections reach the same decision. The generic matrix on a stand-in runtime is in
tests/test_task_manager_sandbox_notice_db.py.
"""
from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import agent_settings, chat_settings, task_conversations_settings, task_manager_runtime
from looper.agents import task_manager_settings as settings
from looper.agents.ops import ErrorCode, OpError
from looper.agents.ops.client_policy import Never, never_message
from looper.agents.profile_registry import create_model
from looper.agents.runtimes import ADAPTERS
from looper.agents.runtimes.dsh_runner import DshRunnerRuntime
from looper.agents.tiers import task_manager
from tests.db_support import run_db, v1_api
from tests.test_task_manager_profile_db import create
from tests.test_task_manager_sandbox_notice_db import TM_PROFILE, UPDATE, _refusal, _runtime, _task_manager_profile

REASON = task_manager_runtime.NO_SANDBOX_NOTICE_REASON
DSH_RUNTIME = "rt-test-dsh"
CAPABILITIES = ["run", "mcp", "resident_session", "resume", "no_tools"]


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    binary = tmp_path / "bin" / "dsh"
    binary.parent.mkdir()
    binary.touch(mode=0o700)
    monkeypatch.setitem(ADAPTERS, "dsh", DshRunnerRuntime(SimpleNamespace(), dsh=binary.resolve()))
    monkeypatch.setattr(task_conversations_settings, "_enabled", True)
    monkeypatch.setattr(task_conversations_settings, "_manager_answers", True)
    monkeypatch.setattr(agent_settings, "_login_problem", AsyncMock(return_value=None))
    monkeypatch.setattr(task_manager, "current_pool", lambda: None)
    monkeypatch.setattr(chat_settings, "_task_manager_direct_sandbox", "not_required")
    monkeypatch.setattr(chat_settings, "_task_manager_direct_sandbox_stored", None)


def test_the_real_runner_declares_the_launch_and_no_sandbox() -> None:
    # The inputs of every guard below: a runtime that can start the task Manager and has no shell sandbox.
    adapter = ADAPTERS["dsh"]
    assert adapter.task_manager_launch is True and adapter.shell_sandbox is False


@pytest.mark.parametrize(("value", "operator", "expected"), [
    ("not_required", False, ("operator_only", None)),
    ("required", False, ("operator_only", None)),
    ("not_required", True, None),
    ("required", True, (task_manager_runtime.SANDBOX_REQUIRED_REASON, None)),
])
def test_the_edit_decision_on_the_real_runner(value, operator, expected, monkeypatch) -> None:
    monkeypatch.setattr(chat_settings, "_task_manager_direct_sandbox", value)
    found = task_manager_runtime.edit_refusal("p", "dsh", operator=operator)
    assert (found[0], None) == expected if expected else found is None
    assert (task_manager_runtime.problem("dsh") is task_manager_runtime.Problem.SANDBOX_REQUIRED) == (value == "required")


async def _dsh_profile(db) -> tuple[str, str]:
    """A DSH runtime row, a model it can run, and the profile on them; ``(model_id, profile_id)``."""
    await db.execute(
        "INSERT INTO llm_providers (id, name, vendor_type, auth) VALUES ('prov-dsh-tm', 'DSH account', 'custom', "
        "'api_key');"
        "INSERT INTO llm_provider_endpoints (provider_id, protocol, base_url) VALUES "
        "('prov-dsh-tm', 'anthropic-messages', 'https://messages.example.invalid');")
    await db.execute("INSERT INTO agent_runtimes(id,name,type,capabilities) VALUES ($1,'Test DSH','dsh',$2)",
                     DSH_RUNTIME, CAPABILITIES)
    model = (await create_model({"provider_id": "prov-dsh-tm", "name": "deepseek-flash",
                                 "protocol": "anthropic-messages"}))["model"]["model_id"]
    await db.execute("INSERT INTO agent_profiles(id,name,runtime_id,model_id) VALUES ('agent-dsh','Test DSH',$1,$2)",
                     DSH_RUNTIME, model)
    return model, "agent-dsh"


async def _move(call, caller: str, model_id: str):
    if caller == "manager_tool":
        return await call("agent_profiles.update", {"profile": TM_PROFILE, "runtime": DSH_RUNTIME, "model": model_id})
    return await call(UPDATE, {"profile_id": TM_PROFILE, "fields": {"runtime_id": DSH_RUNTIME, "model_id": model_id}},
                      client=caller == "api_client")


MOVES = [
    ("manager_tool", "not_required", ("forbidden", "operator_only")),
    ("manager_tool", "required", ("forbidden", "operator_only")),
    # an API client's move of a profile's model is refused by the client policy (model routing), before the guard
    ("api_client", "not_required", ("forbidden", None)),
    ("api_client", "required", ("forbidden", None)),
    ("operator", "required", ("invalid", task_manager_runtime.SANDBOX_REQUIRED_REASON)),
    ("operator", "not_required", None),
]


@pytest.mark.parametrize("task_level", [False, True])
@pytest.mark.parametrize(("caller", "value", "refused"), MOVES)
def test_only_the_operator_moves_the_task_manager_onto_the_runner(monkeypatch, tmp_path, caller, value, refused,
                                                                  task_level) -> None:
    from tests.test_api_v1_profiles_db import _api

    async def check(db):
        await create(db, tmp_path)
        await _task_manager_profile(db, task_level=task_level)
        model_id, _ = await _dsh_profile(db)
        monkeypatch.setattr(chat_settings, "_task_manager_direct_sandbox", value)
        async with _api(tmp_path, db) as call:
            status, body = await _move(call, caller, model_id)
        if refused is None:
            assert status == 200, body
            assert [item["reason"] for item in body["result"]["task_manager_warnings"]] == [REASON]
            assert await _runtime(db) == DSH_RUNTIME
        else:
            assert status != 200 and _refusal(body) == refused, (status, body)
            if caller == "api_client":
                assert body["error"]["message"] == never_message(Never.MODEL_ROUTING), body
            assert await _runtime(db) == "rt-claude-code"
    run_db(check, monkeypatch)


@pytest.mark.parametrize(("client", "value", "skipped"), [
    (True, "not_required", "operator_only"),
    (True, "required", "operator_only"),
    (False, "required", task_manager_runtime.SANDBOX_REQUIRED_REASON),
    (False, "not_required", None),
])
def test_a_configuration_import_onto_the_runner_is_guarded_like_an_edit(monkeypatch, tmp_path, client, value,
                                                                        skipped) -> None:
    from looper.agents import config_transfer as transfer

    async def check(db):
        await create(db, tmp_path)
        await _task_manager_profile(db)
        await _dsh_profile(db)
        monkeypatch.setattr(chat_settings, "_task_manager_direct_sandbox", value)
        data = {"format": transfer.FORMAT, "profiles": [{
            "name": "Task Manager Claude", "runtime": "Test DSH",
            "model": {"provider": "DSH account", "name": "deepseek-flash", "protocol": "anthropic-messages"}}]}
        async with db.acquire() as conn:
            plan = await transfer.run_import(conn, data, apply=True, client=client)
        change = next(c for c in plan.changes if c.section == "profiles")
        if skipped is None:
            assert change.action == transfer.Action.CHANGED, change
            assert await _runtime(db) == DSH_RUNTIME
        else:
            assert change.action == transfer.Action.SKIPPED and f"({skipped})" in change.reason, change
            assert await _runtime(db) == "rt-claude-code"
    run_db(check, monkeypatch)


def test_the_task_level_and_draft_selections_of_the_runner_profile(monkeypatch, tmp_path) -> None:
    async def check(db):
        owner = await create(db, tmp_path)
        _, profile = await _dsh_profile(db)
        async with v1_api(tmp_path, db) as call:
            # not_required: the operator-only ops accept it with the notice (set, get and a draft's view)
            status, body = await call("tasks.task_manager_profile_set", {"task_id": "task-profile", "profile_id": profile})
            assert status == 200 and [i["reason"] for i in body["result"]["warnings"]] == [REASON], body
            status, body = await call("tasks.create_draft", {"project_id": owner["id"], "task_manager_profile_id": profile})
            assert status == 200, body
            assert [i["reason"] for i in body["result"]["task_manager_profile"]["warnings"]] == [REASON]
            # required: the same entries refuse with the typed reason and store nothing
            monkeypatch.setattr(chat_settings, "_task_manager_direct_sandbox", "required")
            await db.execute("DELETE FROM task_profile_overrides WHERE task_id = 'task-profile'")
            status, body = await call("tasks.task_manager_profile_set", {"task_id": "task-profile", "profile_id": profile})
            assert status != 200 and _refusal(body)[1] == task_manager_runtime.SANDBOX_REQUIRED_REASON, body
            status, body = await call("tasks.create_draft", {"project_id": owner["id"], "task_manager_profile_id": profile})
            assert status != 200 and _refusal(body)[1] == task_manager_runtime.SANDBOX_REQUIRED_REASON, body
            with pytest.raises(OpError) as refused:
                await settings.validate_task_manager_profile(profile)
            assert refused.value.code is ErrorCode.TASK_MANAGER_RUNTIME_UNSUPPORTED
        assert await db.fetchval("SELECT count(*) FROM task_profile_overrides WHERE task_id = 'task-profile'") == 0
    run_db(check, monkeypatch)
