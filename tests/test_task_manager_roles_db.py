"""The task Manager has a global settings layer, but no role configuration row.

Role configuration (Enabled, prompt, turns, timeout) is read by no task Manager launch, so ``roles.*`` stays on
the shared role list and its output does not change when the task Manager's row is seeded. The global default
(``agent_settings.get`` / ``update_role``) does carry it.
"""
import json

import pytest

from looper.agents import agent_settings, task_conversations_settings, task_manager_settings
from looper.agents.v1_domains import global_settings
from tests.db_support import run_db, v1_api


SHARED_ROLES = ["manager", "planner", "worker", "reviewer", "processor", "advisor", "advice_check",
                "leads_check", "outbound_check", "memory_draft", "memory_retro", "chat_router", "explorer"]
GLOBAL_ROLE_NAMES = [*SHARED_ROLES, "task_manager"]


def test_shared_role_schemas_remain_frozen_and_the_global_layer_adds_the_task_manager():
    assert global_settings.ROLE["enum"] == SHARED_ROLES
    assert global_settings.GLOBAL_ROLE["enum"] == GLOBAL_ROLE_NAMES
    assert list(global_settings.AGENT_SETTINGS["properties"]["roles"]["properties"]) == GLOBAL_ROLE_NAMES


@pytest.mark.parametrize("operation", ["roles.get", "roles.update", "roles.reset_prompt"])
def test_role_configuration_operations_refuse_the_task_manager(monkeypatch, tmp_path, operation):
    arguments = {"role": "task_manager", **({"fields": {"enabled": False}} if operation == "roles.update" else {})}
    async def check(db):
        await task_manager_settings.seed_defaults(db)
        before = await db.fetchrow("SELECT * FROM role_configs WHERE role='task_manager'")
        async with v1_api(tmp_path, db) as call:
            status, body = await call(operation, arguments)
            assert status >= 400, body
        assert dict(before) == dict(await db.fetchrow("SELECT * FROM role_configs WHERE role='task_manager'"))
    run_db(check, monkeypatch, timeout=30)


@pytest.mark.parametrize("operation", ["roles.list", "agent_settings.get"])
def test_seeding_the_task_manager_row_changes_no_role_configuration_output(monkeypatch, tmp_path, operation):
    monkeypatch.setattr(task_conversations_settings, "_enabled", False)
    async def check(db):
        await db.execute("DELETE FROM role_configs WHERE role='task_manager'")
        async with v1_api(tmp_path, db) as call:
            status, before = await call(operation)
            assert status == 200
            await task_manager_settings.seed_defaults(db)
            status, after = await call(operation)
            assert status == 200
            if operation == "roles.list":
                assert json.dumps(after, sort_keys=True) == json.dumps(before, sort_keys=True)
                assert "task_manager" not in {row["role"] for row in after["result"]["configs"]}
            else:
                assert list(after["result"]["roles"]) == GLOBAL_ROLE_NAMES
                assert list((await agent_settings.settings_view())["roles"]) == GLOBAL_ROLE_NAMES
    run_db(check, monkeypatch, timeout=30)
