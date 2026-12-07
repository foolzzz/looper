"""The Manager's create-and-start is off by default. Off, its prompt, contracts and tool definitions are what they
were before it, byte for byte (the other default-off baselines cover them too), and the create and start calls answer
as before, with one exception that is on whatever the switch says: a start of a marked task in the turn that created it
is refused.

The digests were measured on the code before the switch with ``surfaces``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import chat_settings, projects
from looper.agents.agent_settings import resolve
from looper.agents.managers_api import TaskPolicy
from looper.agents.ops.service import ManagerOps, Platform, scope_for
from looper.agents.tiers.manager import ManagerAgent, ManagerConfig, default_definition
from tests.db_support import DSN, run_db

needs_db = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

BASELINE = {
    "default_prompt": "b4f2964634104ca37222754e2dc99c4bc85f2c496f4b91cfa9dd2821062530ea",
    "scenario_prompt": "10d977013a62c70d98c8e6b512aabff6c83296cbbe10494af0662460690089ee",
    # Tool digests remeasured after merging main. The switch is off: ``start`` is not an argument.
    # The prompts are the same bytes as the previous pin.
    "default_tools": "9d71be9af3bcf3b1af930f356a55e3254ff420a6223f7df304a59ff96205a081",
    "template_tools": "006900d0c47102fdbab7dc4778af94c36ee1d6ddd94f443e5ae60cb2ad1af9dd",
}


def _sha(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=False).encode()).hexdigest()


def surfaces(root: Path) -> dict[str, str]:
    """The Manager's composed prompt (the default one with leads, a scenario one with templates) and its tools."""
    default = ManagerAgent(config=ManagerConfig(work_dir=root), runtime_root=root)
    default._leads_on = True
    definition = replace(default_definition(), id="code-review", task_policy=TaskPolicy.TEMPLATES_ONLY,
                         system_prompt="Review pull requests.")
    scenario = ManagerAgent(config=ManagerConfig(work_dir=root), runtime_root=root, definition=definition)
    scenario._has_templates = True
    settings = resolve("manager", {})

    def tools(scope: Any) -> Any:
        return ManagerOps(Platform(bus=None, task_router=None), url="http://127.0.0.1:9", token="t",
                          scope=scope).listing()

    return {
        "default_prompt": _sha(default._composed_prompt(settings).text),
        "scenario_prompt": _sha(scenario._composed_prompt(settings).text),
        "default_tools": _sha(tools(scope_for(default_definition()))),
        "template_tools": _sha(tools(scope_for(definition, ("pr_review",), ("review",)))),
    }


def test_the_switch_is_off_until_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    assert chat_settings.DEFAULT_CREATE_AND_START_ENABLED is False
    assert chat_settings.create_and_start_enabled() is False


def test_off_the_managers_prompt_and_tools_are_unchanged(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(projects, "projects_root", lambda: "")
    assert surfaces(tmp_path) == BASELINE


def test_on_the_prompt_and_tools_say_the_task_may_start(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from looper.agents.ops import leads
    from looper.agents.ops.tasks import task_create_tool

    monkeypatch.setattr(projects, "projects_root", lambda: "")
    monkeypatch.setattr(chat_settings, "_create_and_start_enabled", True)
    on = surfaces(tmp_path)
    assert all(on[name] != BASELINE[name] for name in BASELINE), on
    assert "is not started at once, even with start: true" in leads.contract()
    for scope in (scope_for(default_definition()), scope_for(default_definition(), ("pr_review",), ("review",))):
        ops = ManagerOps(Platform(bus=None, task_router=None), url="http://127.0.0.1:9", token="t", scope=scope)
        listed = next(tool for tool in ops.listing() if tool["name"] == "looper_task_create")
        assert listed["description"].startswith("Create a task; with start, also start it.")
        assert listed["inputSchema"]["properties"]["start"]["type"] == "boolean"
    # The tool the API's task_create shares stays ready-only.
    assert "start" not in task_create_tool([]).schema["properties"]


def test_an_edited_role_prompt_is_the_operators_either_way(monkeypatch: pytest.MonkeyPatch) -> None:
    from looper.agents.tiers import manager

    for on in (False, True):
        monkeypatch.setattr(chat_settings, "_create_and_start_enabled", on)
        assert manager.role_prompt_now("The operator's own words") == "The operator's own words"
        assert manager.role_prompt_now(manager.DEFAULT_SYSTEM_PROMPT) == (
            manager.DIRECT_CREATE_SYSTEM_PROMPT if on else manager.DEFAULT_SYSTEM_PROMPT)


@needs_db
@pytest.mark.parametrize("stored", [None, "true"])
def test_the_operators_operations_store_the_switch(monkeypatch: pytest.MonkeyPatch, stored: str | None) -> None:
    async def test(pool: Any) -> None:
        monkeypatch.setattr(chat_settings, "_create_and_start_enabled", False)
        if stored:
            assert await chat_settings.update_create_and_start(True) == {"enabled": True}
            chat_settings.set_create_and_start_enabled(False)
        await chat_settings.load()
        assert chat_settings.create_and_start_enabled() is bool(stored)
        assert "create_and_start_enabled" not in await chat_settings.settings_view()
        assert await chat_settings.update_create_and_start(None) == {"enabled": False}

    run_db(test, monkeypatch)


@needs_db
@pytest.mark.parametrize("read", [False, True], ids=["nothing-read", "read-started-next-turn"])
def test_off_the_create_and_start_calls_answer_as_before(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, read: bool,
) -> None:
    """``start`` is no argument of the create, and a task that took nothing from elsewhere starts in the turn that
    created it, as does a marked one in a later turn. The one other answer, a marked task's same-turn start, is the
    next test's."""
    from looper.db import tasks
    from tests.test_ops_tasks_db import _CREATE_AND_START, _manager_ops, _project, _starts

    monkeypatch.setattr(chat_settings, "_create_and_start_enabled", False)

    async def test(pool: Any) -> None:
        from looper.agents.ops import Turn
        from looper.agents.turn_context import SpeakerKind

        await _project(pool)
        manager, ops, bus = _manager_ops(tmp_path)
        manager._session_now().session_id = "sess"
        turn = Turn(channel="web", chat="chat-now", message_id="m-1", speaker=SpeakerKind.OPERATOR)
        ops.begin_turn(turn, binding="b")
        if read:
            ops.note_input(turn, "chat_content")
        binding = "b"
        try:
            refused = await ops.call("looper_task_create", _CREATE_AND_START, binding="b")
            assert refused["status"] == "error" and refused["error"]["code"] == "invalid", refused
            assert "start" in refused["error"]["message"]
            assert await pool.fetchval("SELECT count(*) FROM tasks") == 0
            created = await ops.call("looper_task_create", {
                key: value for key, value in _CREATE_AND_START.items() if key != "start"}, binding="b")
            result = created["result"]
            assert set(result) == {"task_id", "name", "status", "project", "project_created", "work_dir",
                                   "workspace_mode", "shown_to_user"}, result
            assert result["status"] == "ready" and result["shown_to_user"] == (
                "Looper adds the task's configuration and the question whether to start it now after your reply; "
                "do not repeat them.")
            if read:
                ops.end_turn(turn)
                turn, binding = Turn(channel="web", chat="chat-now", message_id="m-2",
                                     speaker=SpeakerKind.OPERATOR), "b-2"
                ops.begin_turn(turn, binding=binding)
            started = await ops.call("looper_task_control", {"task_id": result["task_id"], "action": "start"},
                                     binding=binding)
            assert started == {"status": "ok", "result": {"task_id": result["task_id"], "started": True}}, started
        finally:
            ops.end_turn(turn)
        assert _starts(bus) == [result["task_id"]]
        assert await tasks.untrusted_inputs(result["task_id"], pool=pool) == (("chat_content",) if read else ())

    run_db(test, monkeypatch)


@needs_db
def test_off_a_marked_task_is_not_started_in_the_turn_that_created_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from looper.db import tasks
    from tests.test_ops_tasks_db import _CREATE_AND_START, _manager_ops, _project, _starts

    monkeypatch.setattr(chat_settings, "_create_and_start_enabled", False)
    arguments = {key: value for key, value in _CREATE_AND_START.items() if key != "start"}

    async def test(pool: Any) -> None:
        from looper.agents.ops import Turn
        from looper.agents.ops.tasks import START_QUESTION
        from looper.agents.turn_context import SpeakerKind

        await _project(pool)
        manager, ops, bus = _manager_ops(tmp_path)
        manager._session_now().session_id = "sess"
        turn = Turn(channel="web", chat="chat-now", message_id="m-1", speaker=SpeakerKind.OPERATOR)
        ops.begin_turn(turn, binding="b")
        ops.note_input(turn, "chat_content")
        created = await ops.call("looper_task_create", arguments, binding="b")
        task_id = created["result"]["task_id"]
        start = {"task_id": task_id, "action": "start"}
        refused = await ops.call("looper_task_control", start, binding="b")
        ops.end_turn(turn)
        assert refused["status"] == "error" and refused["error"]["code"] == "conflict", refused
        assert refused["not_started"]["reason"] == "untrusted_inputs", refused
        assert _starts(bus) == []
        assert await pool.fetchval("SELECT status FROM tasks WHERE id = $1", task_id) == tasks.READY
        assert turn.blocks[-1].endswith(f"\n\n{START_QUESTION}"), turn.blocks

        turn = Turn(channel="web", chat="chat-now", message_id="m-2", speaker=SpeakerKind.OPERATOR)
        ops.begin_turn(turn, binding="b-2")
        started = await ops.call("looper_task_control", start, binding="b-2")
        ops.end_turn(turn)
        assert started["status"] == "ok", started
        assert _starts(bus) == [task_id]

    run_db(test, monkeypatch)


@needs_db
def test_a_confirmed_create_does_not_start_once_the_switch_went_off(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from tests.test_ops_tasks_db import _manager_ops, _starts
    from tests.test_task_provenance_db import _asked_new_project, _press

    monkeypatch.setattr(chat_settings, "_create_and_start_enabled", True)

    async def test(pool: Any) -> None:
        manager, ops, bus = _manager_ops(tmp_path)
        manager._session_now().session_id = "sess"
        pending = await _asked_new_project(ops, tmp_path)
        chat_settings.set_create_and_start_enabled(False)
        result = await ops._run_confirmed(pending, _press(pending))
        assert result["status"] == "ready" and "not_started" not in result, result
        assert _starts(bus) == []

    run_db(test, monkeypatch)
