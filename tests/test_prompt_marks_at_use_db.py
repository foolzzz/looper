"""Stored marks of prompt texts are taken where the text is used: the Manager's own session, each Planner turn, each
Worker run, every fallback hop, a task taken up again, and a project background shown to a turn.

Runs only when LOOPER_TEST_DATABASE_URL points at a disposable database.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from fake_claude import fake_claude
from looper import child_env
from looper.agents import chat_settings
from looper.agents.ops.service import ManagerOps, Platform
from tests.db_support import DSN, run_db, until
from tests.manager_budget_support import manager as resident_manager
from tests.test_ops_tasks_db import _CREATE_AND_START, _in_turn, _manager_ops, _project, _starts
from tests.test_outbound_lead_taint_db import _setup
from tests.test_task_provenance_db import (TEXT, _clean_create, _marks, _own_profile, _prepare, _written_by_model)

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")


@pytest.fixture(autouse=True)
def _create_and_start_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(chat_settings, "_create_and_start_enabled", True)


# --- The Manager's own session ---


@pytest.mark.parametrize("place", ["manager-harness", "manager-profile"])
@pytest.mark.parametrize("read", [True, False], ids=["written-after-a-read", "written-clean"])
def test_a_manager_session_takes_what_went_into_its_own_prompt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, place: str, read: bool,
) -> None:
    from looper.agents import agent_settings

    async def test(pool: Any) -> None:
        await _project(pool)
        if place == "manager-profile":
            await agent_settings.update_role("manager", {"profile_id": await _own_profile("synthetic-manager")})
        writer, ops, _ = _manager_ops(tmp_path)
        writer._session_now().session_id = "sess-writer"
        if read:
            ops.note_input(None, "chat_content")
            await ops.keep_untrusted()
        call = (("looper_settings", {"action": "set", "role": "manager", "values": {"harness_prompt": TEXT}})
                if place == "manager-harness" else
                ("looper_agent_profiles", {"action": "update", "profile": "synthetic-manager",
                                           "custom_prompt": TEXT}))
        _, (written,) = await _in_turn(ops, call, message_id="m-write")
        if written["status"] == "needs_confirmation":
            from tests.test_task_provenance_db import _press

            pending = next(iter(ops._pending.values()))
            await ops._run_confirmed(pending, _press(pending))
        else:
            assert written["status"] == "ok", written
        # A later, clean session: its one turn reads nothing but the prompt it is started with.
        async with resident_manager(pool, tmp_path, monkeypatch, context=100) as chat:
            bus = chat.bus
            chat.manager.ops = ManagerOps(Platform(
                bus=bus, task_router=SimpleNamespace(has_planner=lambda task_id: False), manager=chat.manager),
                url="http://127.0.0.1:9", token="tok")
            monkeypatch.setattr(chat.manager.ops, "tools_problem", AsyncMock(return_value=None))
            assert await chat.ask() == ["answer"]
            expected = ("chat_content",) if read else ()
            session = chat.manager._session_now().session_id
            from looper.db import agent_sessions

            assert tuple(sorted(await agent_sessions.untrusted_reads("manager", session))) == expected
            _, (later,) = await _in_turn(chat.manager.ops, ("looper_task_create", _CREATE_AND_START),
                                         message_id="m-later")
            result = later["result"]
            assert await _marks(pool, result["task_id"]) == expected, result
            assert result["status"] == ("ready" if read else "started"), result
            assert _starts(bus) == ([] if read else [result["task_id"]])

    run_db(test, monkeypatch, timeout=60)


# --- A running task: the next Planner turn and the next Worker run ---


PLACES_AFTER_START = ["background", "profile", "role-harness"]


async def _running_task(pool: Any, tmp_path: Path, role: str) -> tuple[dict[str, Any], str]:
    """A task already running with clean prompt texts, its ``role`` on a profile of the installation's own."""
    from looper.agents import agent_settings, projects

    project = await _project(pool, work_dir=str(tmp_path))
    await agent_settings.update_role(role, {"profile_id": await _own_profile("synthetic-worker")})
    task_id = (await projects.create_task_core(
        {"requirement": "synthetic", "project_id": project["id"], "work_dir": str(tmp_path)}))["task_id"]
    await pool.execute("UPDATE tasks SET status = 'running' WHERE id = $1", task_id)
    return project, task_id


async def _edit_after_start(tmp_path: Path, place: str, role: str) -> None:
    manager, ops, _ = _manager_ops(tmp_path)
    if place != "role-harness":
        await _written_by_model(manager, ops, place, TEXT, read=True, message_id="m-write")
        return
    manager._session_now().session_id = "sess-m-write"
    ops.note_input(None, "chat_content")
    await ops.keep_untrusted()
    _, (answer,) = await _in_turn(ops, ("looper_settings", {
        "action": "set", "role": role, "values": {"harness_prompt": TEXT}}), message_id="m-write")
    assert answer["status"] == "ok", answer


@pytest.mark.parametrize("place", PLACES_AFTER_START)
def test_a_running_tasks_next_planner_turn_takes_a_later_edits_marks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, place: str,
) -> None:
    from looper.agents import profile_registry
    from looper.agents.tiers import planner as module

    monkeypatch.setattr(profile_registry, "_login_modules", lambda: {})

    async def test(pool: Any) -> None:
        project, task_id = await _running_task(pool, tmp_path, "planner")
        agent = module.PlannerAgent(task_id=task_id, runtime_root=tmp_path)
        plan = agent._plan = module.TaskPlan("plan", "goal", "synthetic", str(tmp_path), project_id=project["id"])
        seen: list[tuple[str, ...]] = []

        def command(*args: Any) -> Any:  # the process would start here
            raise OSError("stand-in: no runtime")

        monkeypatch.setattr(agent, "_claude_command", command)
        await _edit_after_start(tmp_path, place, "planner")
        assert await _marks(pool, task_id) == ()
        await agent._refresh_project(plan)
        with suppress(module.PlannerTurnError):
            await agent._turn("go on")
        seen.append(await _marks(pool, task_id))
        assert seen == [("chat_content",)]

    run_db(test, monkeypatch)


@pytest.mark.parametrize("place", PLACES_AFTER_START)
def test_a_running_tasks_next_worker_run_takes_a_later_edits_marks_and_is_checked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, place: str,
) -> None:
    from looper.agents import outbound_hook, profile_registry
    from looper.agents.bus import MessageBus
    from looper.agents.message import MessageEnvelope, MessageType, planner_address, worker_address
    from looper.agents.ops.room import RoomOps
    from looper.agents.room import RoomService
    from looper.agents.runtimes.claude_code import ClaudeCodeRuntime
    from looper.agents.tiers.worker import REVIEW_UNSUPPORTED_RUNTIME, WorkerConfig, WorkerPool

    seen = tmp_path / "seen"
    monkeypatch.setenv("SEEN", str(seen))
    monkeypatch.setattr(child_env, "_allowed", child_env._allowed | {"SEEN"})
    monkeypatch.setattr(profile_registry, "_login_modules", lambda: {})
    monkeypatch.setattr(ClaudeCodeRuntime, "tool_hook", False)  # the outbound check refuses a marked task's run
    body = "import os\nopen(os.environ['SEEN'], 'w').write('started')\n"

    async def test(pool: Any) -> None:
        _, task_id = await _running_task(pool, tmp_path, "worker")
        await _edit_after_start(tmp_path, place, "worker")
        assert await _marks(pool, task_id) == ()
        monkeypatch.setattr(outbound_hook, "_known", True)
        bus = MessageBus(runtime_root=tmp_path)
        workers = WorkerPool(config=WorkerConfig(claude_bin=fake_claude(tmp_path / "claude", body)),
                             runtime_root=tmp_path / "runtime")
        workers.room_ops = RoomOps(RoomService(worker_pool=workers), url="http://127.0.0.1:9")
        results: list[MessageEnvelope] = []
        bus.subscribe_topic(MessageType.WORK_RESULT, results.append)
        await workers.start(bus)
        await asyncio.sleep(0)
        try:
            await bus.publish(MessageEnvelope.create(
                source=planner_address(task_id), target=worker_address("worker-2"), message_type=MessageType.WORK_ITEM,
                payload={"task_id": "step-s1", "parent_task_id": task_id, "step_key": "s1", "instruction": "do it",
                         "context": {"work_dir": str(tmp_path)}}))
            await until(lambda: results, "the run's result", timeout=30)
        finally:
            await workers.stop()
            await bus.shutdown()
        assert await _marks(pool, task_id) == ("chat_content",)
        result = results[0].payload
        assert result["status"] == "failed" and result["failure"] == REVIEW_UNSUPPORTED_RUNTIME, result
        assert not seen.exists()

    run_db(test, monkeypatch, setup=_setup)


# --- Pending and recovered tasks ---


@pytest.mark.parametrize("how", ["pending", "recovered"])
def test_a_task_taken_up_again_takes_the_prompts_marks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, how: str,
) -> None:
    from looper.agents import projects
    from looper.agents.tiers.task import TaskRouter

    async def test(pool: Any) -> None:
        project = await _project(pool, work_dir=str(tmp_path))
        task_id = (await projects.create_task_core(
            {"requirement": "synthetic", "project_id": project["id"]}))["task_id"]
        await pool.execute("UPDATE tasks SET status = $2 WHERE id = $1", task_id,
                           "pending" if how == "pending" else "running")
        manager, ops, _ = _manager_ops(tmp_path)
        await _written_by_model(manager, ops, "background", TEXT, read=True, message_id="m-write")
        assert await _marks(pool, task_id) == ()
        router = TaskRouter(runtime_root=tmp_path)
        seen: list[tuple[str, ...]] = []

        async def started(task: Any, envelope: Any) -> None:
            seen.append(await _marks(pool, task.task_id))  # marked before any Planner runs

        monkeypatch.setattr(router, "_start", started)
        await (router.start_tasks if how == "pending" else router.resume_tasks)([task_id])
        assert seen == [("chat_content",)]

    run_db(test, monkeypatch)


# --- Fallback hops ---


@pytest.mark.parametrize("hop", [1, 2, 3])
def test_a_task_takes_the_marks_of_every_fallback_a_run_can_walk_to(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, hop: int,
) -> None:
    from looper.agents import agent_settings

    async def test(pool: Any) -> None:
        await _project(pool)
        following = None
        for number in (3, 2, 1, 0):
            fields = {"fallback_profile_id": following} if following else {}
            following = await _own_profile(f"synthetic-{number}", **fields)
        await agent_settings.update_role("worker", {"profile_id": following})
        manager, ops, bus = _manager_ops(tmp_path)
        manager._session_now().session_id = "sess-w"
        ops.note_input(None, "chat_content")
        await ops.keep_untrusted()
        _, (written,) = await _in_turn(ops, ("looper_agent_profiles", {
            "action": "update", "profile": f"synthetic-{hop}", "custom_prompt": TEXT}), message_id="m-w")
        assert written["status"] == "ok", written
        _, later = await _clean_create(manager, ops)
        assert later["status"] == "ready" and later["not_started"]["reason"] == "untrusted_inputs", later
        assert await _marks(pool, later["task_id"]) == ("chat_content",)
        assert _starts(bus) == []

    run_db(test, monkeypatch)


# --- Reading a marked text back ---


@pytest.mark.parametrize("action", ["get", "list", "update"])
def test_a_marked_background_shown_to_a_turn_counts_as_its_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, action: str,
) -> None:
    from looper.agents import projects

    async def test(pool: Any) -> None:
        await _project(pool)
        other = await _project(pool, name="calc2", work_dir="/w2")
        manager, ops, bus = _manager_ops(tmp_path)
        await _written_by_model(manager, ops, "background", TEXT, read=True, message_id="m-write")
        await projects.update_project(other["id"], {"background": "The operator's own words"})
        manager._session_now().session_id = "sess-reader"
        arguments: dict[str, Any] = {"action": action}
        if action != "list":
            arguments["project"] = "calc"
        if action == "update":
            arguments["name"] = "calc"
        _, (shown, made) = await _in_turn(ops, ("looper_projects", arguments),
                                          ("looper_task_create", {**_CREATE_AND_START, "project": "calc2"}),
                                          message_id="m-read")
        assert shown["status"] == "ok", shown
        result = made["result"]
        assert result["status"] == "ready" and result["not_started"]["reason"] == "untrusted_inputs", result
        assert await _marks(pool, result["task_id"]) == ("chat_content",)
        assert _starts(bus) == []

    run_db(test, monkeypatch)


# --- Helper runs ---


def test_a_helper_run_marks_its_task_with_the_texts_it_composes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from looper.agents import projects, task_provenance

    async def test(pool: Any) -> None:
        project = await _project(pool, work_dir=str(tmp_path))
        task_id = (await projects.create_task_core(
            {"requirement": "synthetic", "project_id": project["id"]}))["task_id"]
        await task_provenance.write_prompt(task_provenance.Read(("chat_content",)), ((TEXT, None),),
                                           lambda: projects.update_project(project["id"], {"background": TEXT}))
        await task_provenance.mark_used_prompts(task_id, (None, "", "another text"))
        assert await _marks(pool, task_id) == ()
        await task_provenance.mark_used_prompts(task_id, (f"  {TEXT}\n",))
        assert await _marks(pool, task_id) == ("chat_content",)

    run_db(test, monkeypatch)
