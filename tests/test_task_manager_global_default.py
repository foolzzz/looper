"""The task Manager's global default is set on the role-settings operation, read back, and used at launch.

A profile that is not Claude Code is refused then, with ``details.reason`` ``not_claude_code``, and nothing is
stored. A task override still wins over the global default and does not rewrite it.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from looper.agents import agent_settings, api_v1
from looper.agents.agent_settings import AgentType, Launch
from looper.agents.ops import OpError
from looper.agents.runtimes import adapter
from looper.agents.task_manager_settings import load_task_manager_settings, set_task_manager_profile
from looper.agents.v1_domains import global_settings as settings_api
from looper.db import projects, tasks
from tests.db_support import run_db

_HAIKU = "agent-claude-code-haiku-5-5"
_OPUS = "agent-claude-code-opus"
_OP = {op.operation_id: op for op in settings_api.OPERATIONS}


async def _call(name: str, arguments: dict) -> dict:
    operation = _OP[name]
    api_v1.validate_arguments(operation.request, arguments)
    await settings_api.impact(None, operation, arguments, api_v1.OPERATOR, {})
    body = await settings_api.run(None, operation, arguments, api_v1.OPERATOR, {})
    return api_v1.validate_arguments(operation.result, body)


async def _codex_profile(pool) -> str:
    capabilities = [item.value for item in adapter("codex").capabilities]
    await pool.execute(
        "INSERT INTO agent_runtimes (id, name, type, launcher, capabilities) VALUES "
        "('rt-synthetic-codex', 'synthetic codex', 'codex', 'native', $1)", capabilities)
    await pool.execute(
        "INSERT INTO llm_models (id, provider_id, name, protocol) VALUES "
        "('model-synthetic-codex', 'prov-codex-login', 'synthetic-model', 'openai-responses')")
    await pool.execute(
        "INSERT INTO agent_profiles (id, name, runtime_id, model_id) VALUES "
        "('profile-synthetic-codex', 'synthetic codex profile', 'rt-synthetic-codex', 'model-synthetic-codex')")
    return "profile-synthetic-codex"


async def _role_profile(pool) -> str | None:
    return await pool.fetchval(
        "SELECT profile_id FROM agent_setting_layers WHERE scope = 'role' AND role = 'task_manager'")


async def _task(pool):
    project = await projects.create_project(name="Task Manager default", pool=pool)
    await tasks.create_task(task_id="task-manager-default", requirement="Synthetic work",
                            project_id=project["id"], pool=pool)
    return await tasks.get_task("task-manager-default", pool=pool)


def test_role_settings_save_a_claude_code_default_and_launch_uses_it(monkeypatch) -> None:
    monkeypatch.setattr(agent_settings, "_login_problem", AsyncMock(return_value=None))

    async def check(pool) -> None:
        saved = await _call("agent_settings.update_role", {"role": "task_manager", "values": {"profile_id": _HAIKU}})
        assert saved["roles"]["task_manager"]["values"]["profile_id"] == _HAIKU
        assert saved["roles"]["task_manager"]["effective"]["profile"]["source"] == "role"
        read = await _call("agent_settings.get", {})
        assert read["roles"]["task_manager"]["values"]["profile_id"] == _HAIKU
        assert await _role_profile(pool) == _HAIKU
        settings = await load_task_manager_settings(await _task(pool))
        launch = Launch(settings=settings, role=AgentType.TASK_MANAGER, use_id="task_manager")
        assert launch.profile.id == _HAIKU
        assert launch.model == "claude-haiku-5-5"
        assert launch.profile.runtime.type == "claude-code"
        assert settings.profile_source.value == "role"

    run_db(check, monkeypatch)


def test_a_task_override_still_wins_and_leaves_the_global_default(monkeypatch) -> None:
    monkeypatch.setattr(agent_settings, "_login_problem", AsyncMock(return_value=None))

    async def check(pool) -> None:
        await _call("agent_settings.update_role", {"role": "task_manager", "values": {"profile_id": _HAIKU}})
        task = await _task(pool)
        await set_task_manager_profile(task["id"], _OPUS)
        overridden = await load_task_manager_settings(await tasks.get_task(task["id"], pool=pool))
        launch = Launch(settings=overridden, role=AgentType.TASK_MANAGER, use_id="task_manager")
        assert launch.profile.id == _OPUS and launch.model == "opus"
        assert overridden.profile_source.value == "task"
        assert await _role_profile(pool) == _HAIKU
        await set_task_manager_profile(task["id"], None)
        restored = await load_task_manager_settings(await tasks.get_task(task["id"], pool=pool))
        launch = Launch(settings=restored, role=AgentType.TASK_MANAGER, use_id="task_manager")
        assert launch.profile.id == _HAIKU and launch.model == "claude-haiku-5-5"
        assert restored.profile_source.value == "role"
        assert await _role_profile(pool) == _HAIKU

    run_db(check, monkeypatch)


def test_a_non_claude_profile_is_refused_at_save_with_not_claude_code(monkeypatch) -> None:
    async def check(pool) -> None:
        codex = await _codex_profile(pool)
        api_v1.validate_arguments(_OP["agent_settings.update_role"].request,
                                  {"role": "task_manager", "values": {"profile_id": codex}})
        with pytest.raises(OpError) as caught:
            await settings_api.run(None, _OP["agent_settings.update_role"],
                                   {"role": "task_manager", "values": {"profile_id": codex}},
                                   api_v1.OPERATOR, {})
        assert caught.value.details == {"reason": "not_claude_code"}
        assert await _role_profile(pool) is None

    run_db(check, monkeypatch)
