"""A research task's platform tools only read. Configuration changes and messages are refused; an ordinary task is not.

The repository-write half of the same promise is the launch: ``test_research_access.py`` denies Bash, Edit and Write,
and a Worker of a research task starts with the local reading tools only. Removing the research check in
``PlannerOps.call`` or ``TaskManagerOps.call`` turns the tests here red: the call then reaches the tool and the
answer is no longer the research refusal.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from looper.agents import research
from looper.agents.ops.planner import PlannerOps
from looper.agents.ops.task_manager import TaskManagerOps
from looper.db import tasks as db_tasks

MARKER = research.marker(source_kind="intent", source_id="I-0001", budget_usd=3, created_via="test")


def _row(marker):
    return {"id": "r1", "status": db_tasks.READY, "research": marker}


def _planner(monkeypatch, marker):
    async def get_task(_task_id):
        return _row(marker)

    monkeypatch.setattr("looper.agents.ops.planner.db_tasks.get_task", get_task)

    async def off(_task_id):
        return False

    monkeypatch.setattr("looper.agents.ops.planner._roles_on", off)
    monkeypatch.setattr("looper.agents.ops.planner._subagents_on", off)

    async def no_vault(_task_id):
        return None, "off"

    monkeypatch.setattr("looper.agents.ops.planner.vault.for_task", no_vault)
    ops = PlannerOps(SimpleNamespace(), url="http://127.0.0.1:9")

    class _Room:
        async def enabled(self, _task_id):
            return True

    ops.room = _Room()
    return ops


def test_a_research_planner_cannot_change_configuration_or_post(monkeypatch):
    ops = _planner(monkeypatch, MARKER)
    token = ops.issue("r1")
    header = f"Bearer {token}"
    ops.begin_turn(token)

    async def check():
        listed = {item["name"] for item in await ops.listing(header)}
        assert "looper_task_profiles" in listed
        assert "looper_task_profile_set" not in listed and "looper_task_concurrency" not in listed
        assert "looper_room_post" not in listed and "looper_room_roster" in listed
        for name, arguments in (
                ("looper_task_profile_set", {"role": "worker", "profile_id": "p"}),
                ("looper_task_concurrency", {"limits": {"worker": 1}}),
                ("looper_task_role_set", {"id": "worker"}),
                ("looper_room_post", {"kind": "info", "body": "hello"})):
            answer = await ops.call(header, name, arguments)
            assert answer["status"] == "error", answer
            assert answer["error"]["message"] == research.WRITE_REFUSAL

    asyncio.run(check())


def test_an_ordinary_planner_is_not_refused_as_a_research_task(monkeypatch):
    """Positive control: the same call is not the research refusal, and the write tool stays listed."""
    ops = _planner(monkeypatch, None)
    token = ops.issue("r1")
    header = f"Bearer {token}"
    ops.begin_turn(token)

    async def check():
        listed = {item["name"] for item in await ops.listing(header)}
        assert "looper_task_profile_set" in listed
        answer = await ops.call(header, "looper_task_profile_set", {"role": "worker", "profile_id": "p"})
        assert answer["error"]["message"] != research.WRITE_REFUSAL

    asyncio.run(check())


def test_a_research_task_manager_cannot_rewrite_the_requirement(monkeypatch):
    monkeypatch.setattr("looper.agents.task_conversations_settings.manager_active", lambda: True)

    async def get_task(task_id):
        return {"id": task_id, "status": "draft", "research": MARKER}

    monkeypatch.setattr("looper.agents.ops.task_manager.tasks.get_task", get_task)
    ops = TaskManagerOps(SimpleNamespace(), url="http://127.0.0.1:9")
    token = ops.issue("r1")
    header = f"Bearer {token}"
    ops.begin_turn(token)

    async def check():
        listed = {item["name"] for item in await ops.listing(header)}
        assert listed == {"task_status"}
        answer = await ops.call(header, "task_requirement_set", {"requirement": "rewrite the task"})
        assert answer["status"] == "error", answer
        assert answer["error"]["message"] == research.WRITE_REFUSAL

    asyncio.run(check())
