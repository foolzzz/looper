"""The task Manager is a global role setting. Shared profile discovery stays without it.

The conversations switch does not hide the role layer: Settings → Roles and ``agent_settings.get`` list it
whether or not a task Manager is allowed to answer.
"""
import json

import pytest

from looper.agents import agent_settings, task_conversations_settings, task_manager_settings
from looper.agents.v1_domains import global_settings
from tests.db_support import run_db, v1_api


SHARED_ROLES = ["manager", "planner", "worker", "reviewer", "processor", "advisor", "advice_check",
                "leads_check", "outbound_check", "memory_draft", "memory_retro", "explorer"]
GLOBAL_ROLE_NAMES = [*SHARED_ROLES, "task_manager"]


def test_the_task_manager_is_a_global_role_and_shared_discovery_is_unchanged():
    assert global_settings.ROLE["enum"] == GLOBAL_ROLE_NAMES
    assert list(global_settings.AGENT_SETTINGS["properties"]["roles"]["properties"]) == GLOBAL_ROLE_NAMES


@pytest.mark.parametrize("operation", ["roles.list", "agent_settings.get"])
def test_the_task_manager_role_stays_listed_while_conversations_are_off(monkeypatch, tmp_path, operation):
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
                assert "task_manager" not in {row["role"] for row in before["result"]["configs"]}
                assert "task_manager" in {row["role"] for row in after["result"]["configs"]}
                assert json.dumps(before, sort_keys=True) != json.dumps(after, sort_keys=True)
            else:
                assert list(before["result"]["roles"]) == GLOBAL_ROLE_NAMES
                assert list(after["result"]["roles"]) == GLOBAL_ROLE_NAMES
                assert list((await agent_settings.settings_view())["roles"]) == GLOBAL_ROLE_NAMES
    run_db(check, monkeypatch, timeout=30)
