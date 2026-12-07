"""The task Manager's role-layer selection cannot be moved onto a runtime without a shell sandbox by a non-operator.

The role layer is the global default of every task without its own task-level choice. It is written by two operations
that end in the same ``agent_settings.update_role`` (``agent_settings.update_role`` and ``model_uses.set``); both pass
the caller's identity down to the decision that the profile edit, the task-level and the draft selections already
make. The runtime is the real ``DshRunnerRuntime`` (no shell sandbox, declares the task Manager launch). The other
entry points that select a task Manager profile are listed in ENTRY_POINTS with the test that refuses each.
"""
from __future__ import annotations

import pytest

from looper.agents import agent_settings, chat_settings, task_manager_runtime
from looper.agents.ops.client_policy import Never, never_message
from looper.agents.ops.settings import _TOOL_ROLES
from tests.db_support import run_db, v1_api
from tests.test_task_manager_dsh_entries_db import REASON, _dsh_profile, isolated  # noqa: F401  (autouse fixture)
from tests.test_task_manager_sandbox_notice_db import _refusal

ROLE_LAYER = "SELECT profile_id FROM agent_setting_layers WHERE scope = 'role' AND role = 'task_manager'"

# Every write to the task Manager's selection, and where it is pinned.
ENTRY_POINTS = {
    "agent_settings.update_role (role layer)": "test_the_role_layer_selection_is_the_operators",
    "model_uses.set task_manager (role layer)": "test_the_role_layer_selection_is_the_operators",
    "model_uses.clear task_manager (role layer, clearing)": "test_clearing_the_role_layer_stays_open",
    "agent_settings.update_system": "test_other_layers_never_carry_the_task_manager_selection",
    "agent_settings.update_project (project, role)": "test_other_layers_never_carry_the_task_manager_selection",
    "Manager tool looper_settings": "test_other_layers_never_carry_the_task_manager_selection",
    "config import settings.layers": "test_other_layers_never_carry_the_task_manager_selection",
    "profiles.update / Manager tool looper_agent_profiles / config import profiles":
        "tests/test_task_manager_dsh_entries_db.py::test_only_the_operator_moves_the_task_manager_onto_the_runner",
    "tasks.task_manager_profile_set / tasks.create_draft":
        "tests/test_task_manager_dsh_entries_db.py::test_the_task_level_and_draft_selections_of_the_runner_profile",
}

MOVES = [
    # an API client's role-layer choice is refused by the client policy (model routing), before the sandbox guard
    ("client", "not_required", ("forbidden", None)),
    ("client", "required", ("forbidden", None)),
    ("operator", "required", ("invalid", task_manager_runtime.SANDBOX_REQUIRED_REASON)),
    ("operator", "not_required", None),
]


async def _write(call, op: str, caller: str, profile_id: str):
    client = caller == "client"
    if op == "update_role":
        return await call("agent_settings.update_role",
                          {"role": "task_manager", "values": {"profile_id": profile_id}}, client=client)
    return await call("model_uses.set", {"use_id": "task_manager", "profile_id": profile_id}, client=client)


@pytest.mark.parametrize("op", ["update_role", "model_uses_set"])
@pytest.mark.parametrize(("caller", "value", "refused"), MOVES)
def test_the_role_layer_selection_is_the_operators(monkeypatch, tmp_path, op, caller, value, refused) -> None:
    async def check(db):
        _, profile = await _dsh_profile(db)
        await db.execute("INSERT INTO llm_provider_secrets VALUES ('prov-dsh-tm', 'sk-synthetic-role-layer-test-only')")
        monkeypatch.setattr(chat_settings, "_task_manager_direct_sandbox", value)
        async with v1_api(tmp_path, db) as call:
            status, body = await _write(call, op, caller, profile)
        if refused is None:
            assert status == 200, body
            assert await db.fetchval(ROLE_LAYER) == profile
            assert REASON in str(body), body  # the save carries the notice
        else:
            assert status != 200, body
            if caller == "client":
                # the client policy refuses before the sandbox guard, with no nested guard reason
                assert _refusal(body) == refused, (status, body)
                assert body["error"]["message"] == never_message(Never.MODEL_ROUTING), body
            else:
                # model_uses.set nests the sandbox reason under its own incompatibility reason
                assert _refusal(body)[0] == refused[0] and refused[1] in str(body), (status, body)
            assert await db.fetchval(ROLE_LAYER) is None
    run_db(check, monkeypatch)


def test_clearing_the_role_layer_stays_open(monkeypatch, tmp_path) -> None:
    async def check(db):
        _, profile = await _dsh_profile(db)
        monkeypatch.setattr(chat_settings, "_task_manager_direct_sandbox", "required")
        await db.execute("INSERT INTO agent_setting_layers (scope, role, profile_id) VALUES ('role', 'task_manager', $1)",
                         profile)
        # Clearing is the same operator-only edit as setting it: the client policy refuses a client's call (covered
        # by the matrix above), so the open path is exercised as the operator.
        async with v1_api(tmp_path, db) as call:
            status, body = await call("agent_settings.update_role",
                                      {"role": "task_manager", "values": {"profile_id": None}})
            assert status == 200, body
            assert await db.fetchval(ROLE_LAYER) is None
            await db.execute(
                "INSERT INTO agent_setting_layers (scope, role, profile_id) VALUES ('role', 'task_manager', $1) "
                "ON CONFLICT DO NOTHING", profile)
            status, body = await call("model_uses.clear", {"use_id": "task_manager"})
            assert status == 200, body
            assert await db.fetchval(ROLE_LAYER) is None
    run_db(check, monkeypatch)


def test_other_layers_never_carry_the_task_manager_selection(monkeypatch, tmp_path) -> None:
    from looper.agents import config_transfer as transfer

    async def check(db):
        _, profile = await _dsh_profile(db)
        # the Manager's settings tool does not list the role; the system layer and a project's role layers do not
        # take it as a role either
        assert "task_manager" not in _TOOL_ROLES
        assert agent_settings.AgentType.TASK_MANAGER not in agent_settings.TOOL_ROLES
        assert agent_settings.AgentType.TASK_MANAGER not in agent_settings.PROJECT_ROLES
        with pytest.raises(agent_settings.SettingsError):
            await agent_settings.update_project("p", {"profile_id": profile}, role="task_manager")
        # a configuration import cannot write the role's layer
        data = {"format": transfer.FORMAT, "runtimes": [{"name": "Test DSH", "type": "dsh"}],
                "settings": {"layers": [{"scope": "role", "role": "task_manager", "profile": "Test DSH"}]}}
        for client in (True, False):
            async with db.acquire() as conn:
                plan = await transfer.run_import(conn, data, apply=True, client=client)
            change = next(c for c in plan.changes if c.section == "settings.layers")
            assert change.action == transfer.Action.SKIPPED and "task_manager" in change.reason, change
        assert await db.fetchval(ROLE_LAYER) is None
    run_db(check, monkeypatch)


@pytest.mark.parametrize("value", ["not_required", "required"])
def test_the_shared_write_path_decides_by_itself(monkeypatch, value) -> None:
    """The operations refuse earlier; the write both of them end in must not depend on that."""
    from looper.agents import model_use_settings
    from looper.agents.model_uses import REGISTRY
    from looper.agents.ops import ErrorCode, OpError

    async def check(db):
        _, profile = await _dsh_profile(db)
        monkeypatch.setattr(chat_settings, "_task_manager_direct_sandbox", value)
        # a caller that does not say it is the operator is not
        with pytest.raises(OpError) as refused:
            await agent_settings.update_role("task_manager", {"profile_id": profile})
        assert refused.value.code is ErrorCode.FORBIDDEN and refused.value.details["reason"] == "operator_only"
        use = next(use for use in REGISTRY if use.id == "task_manager")
        with pytest.raises(OpError) as refused:
            await model_use_settings._write(use, await _profile_object(profile), acknowledge=True,
                                            principal="client", operator=False)
        assert refused.value.code is ErrorCode.FORBIDDEN and refused.value.details["reason"] == "operator_only"
        assert await db.fetchval(ROLE_LAYER) is None
    run_db(check, monkeypatch)


async def _profile_object(profile_id: str):
    from looper.agents.model_uses import _parse_profile
    from looper.db import profile_registry as db

    return _parse_profile(await db.get_profile(profile_id))
