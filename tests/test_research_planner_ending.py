"""What a research task's Planner does at its ending: writes its result file, keeps nothing in the vault, and says so
when the task changed its work tree. The mutation that turns each red is removing that line of the ending."""
from __future__ import annotations

import asyncio
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import research
from looper.agents.tiers import planner
from looper.db import step_check_runs

FINAL = "## Delivered\nThe findings.\n\n## Verification\nRead the code.\n\n## Open issues\nNone."


def _agent(tmp_path, monkeypatch, *, is_research):
    agent = planner.PlannerAgent(task_id="task-r1", runtime_root=tmp_path)
    agent._bus = SimpleNamespace(publish=AsyncMock())
    agent._save = AsyncMock()
    agent._activity = AsyncMock()
    agent._remove_workspaces = AsyncMock()
    agent._process_record = AsyncMock(return_value=None)
    agent._research = is_research
    agent._run_no = 1
    monkeypatch.setattr(planner, "settle_completion", AsyncMock(return_value=True))
    monkeypatch.setattr(step_check_runs, "list_runs", AsyncMock(return_value=[]))
    return agent


def _plan(tmp_path):
    step = planner.PlanStep("step-1", 1, "Read the code.", key="s1", status="verified",
                            result={"status": "completed", "summary": "Read."})
    return planner.TaskPlan("plan-r1", "goal-r1", "Find out how X works.", str(tmp_path), steps=[step],
                            final_summary=FINAL)


@pytest.mark.parametrize("is_research", [True, False], ids=["research", "ordinary"])
def test_the_result_of_a_research_task_is_written_to_disk_and_an_ordinary_task_writes_none(
        tmp_path, monkeypatch, is_research):
    agent = _agent(tmp_path, monkeypatch, is_research=is_research)
    agent._vault_closeout = AsyncMock()
    asyncio.run(agent._complete_plan(_plan(tmp_path)))
    path = research.result_path(tmp_path, "task-r1")
    if is_research:
        assert path.read_text(encoding="utf-8") == FINAL and path.stat().st_mode & 0o777 == 0o600
    else:
        assert not path.exists()


def test_a_research_task_does_not_close_out_into_the_vault_or_memory(tmp_path, monkeypatch):
    agent = _agent(tmp_path, monkeypatch, is_research=True)
    applies = AsyncMock(return_value=True)
    monkeypatch.setattr(planner.memory_closeout, "applies", applies)
    monkeypatch.setattr(planner.memory_closeout, "run", AsyncMock())
    asyncio.run(agent._vault_closeout(_plan(tmp_path), "completed"))
    applies.assert_not_called()
    planner.memory_closeout.run.assert_not_called()


def test_a_recovered_research_task_writes_its_result_and_skips_memory_closeout(tmp_path, monkeypatch):
    """A restart can complete the plan before any turn. The stored marker still writes the result and skips closeout."""
    agent = _agent(tmp_path, monkeypatch, is_research=False)
    monkeypatch.setattr(planner.db_tasks, "get_task", AsyncMock(return_value={"id": "task-r1", "research": {
        "source": {"kind": "intent", "id": "I-1"}, "budget_usd": 3.0, "created_via": "test"}}))
    applies = AsyncMock(return_value=True)
    monkeypatch.setattr(planner.memory_closeout, "applies", applies)
    monkeypatch.setattr(planner.memory_closeout, "run", AsyncMock())
    asyncio.run(agent._complete_plan(_plan(tmp_path)))
    path = research.result_path(tmp_path, "task-r1")
    assert path.is_file() and path.read_text(encoding="utf-8") == FINAL
    applies.assert_not_called()
    planner.memory_closeout.run.assert_not_called()


def test_a_recovered_ordinary_task_still_reaches_memory_closeout_and_writes_no_result(tmp_path, monkeypatch):
    agent = _agent(tmp_path, monkeypatch, is_research=False)
    monkeypatch.setattr(planner.db_tasks, "get_task", AsyncMock(return_value={"id": "task-r1", "research": None}))
    applies = AsyncMock(return_value=True)
    monkeypatch.setattr(planner.memory_closeout, "applies", applies)
    monkeypatch.setattr(planner.memory_closeout, "run", AsyncMock())
    asyncio.run(agent._complete_plan(_plan(tmp_path)))
    assert not research.result_path(tmp_path, "task-r1").exists()
    applies.assert_awaited()


def test_the_positive_control_an_ordinary_task_reaches_the_memory_closeout(tmp_path, monkeypatch):
    agent = _agent(tmp_path, monkeypatch, is_research=False)
    applies = AsyncMock(return_value=True)
    monkeypatch.setattr(planner.memory_closeout, "applies", applies)
    monkeypatch.setattr(planner.memory_closeout, "run", AsyncMock())
    asyncio.run(agent._vault_closeout(_plan(tmp_path), "completed"))
    applies.assert_awaited_once()


def _repo(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    for command in (["init", "-q"], ["config", "user.email", "t@users.noreply.github.com"],
                    ["config", "user.name", "t"], ["commit", "-q", "--allow-empty", "-m", "init"]):
        subprocess.run(["git", *command], cwd=work, check=True, capture_output=True)
    return work


def _warnings(agent):
    return [call.args[1] for call in agent._activity.await_args_list if call.args[0] == "error"]


def test_a_research_task_that_changed_its_work_tree_says_so_in_its_activity(tmp_path, monkeypatch):
    work = _repo(tmp_path)
    agent = _agent(tmp_path, monkeypatch, is_research=True)
    monkeypatch.setattr(planner.db_tasks, "others_active_in", AsyncMock(return_value=False))
    plan = planner.TaskPlan("plan-r1", "goal-r1", "Find out.", str(work))
    asyncio.run(agent._note_research_start(plan))
    assert agent._research_tree is not None
    (work / "new.txt").write_text("written by the task")
    asyncio.run(agent._check_research_tree(plan))
    assert any("changed its work tree" in text and "new.txt" in text for text in _warnings(agent))


def test_a_research_task_that_changed_nothing_says_nothing(tmp_path, monkeypatch):
    work = _repo(tmp_path)
    agent = _agent(tmp_path, monkeypatch, is_research=True)
    monkeypatch.setattr(planner.db_tasks, "others_active_in", AsyncMock(return_value=False))
    plan = planner.TaskPlan("plan-r1", "goal-r1", "Find out.", str(work))
    asyncio.run(agent._note_research_start(plan))
    asyncio.run(agent._check_research_tree(plan))
    assert _warnings(agent) == []


def test_the_work_tree_is_not_judged_while_another_task_works_in_it(tmp_path, monkeypatch):
    work = _repo(tmp_path)
    agent = _agent(tmp_path, monkeypatch, is_research=True)
    others = AsyncMock(return_value=True)
    monkeypatch.setattr(planner.db_tasks, "others_active_in", others)
    plan = planner.TaskPlan("plan-r1", "goal-r1", "Find out.", str(work))
    asyncio.run(agent._note_research_start(plan))
    assert agent._research_tree is None
    (work / "other.txt").write_text("another task")
    asyncio.run(agent._check_research_tree(plan))
    assert _warnings(agent) == []


def test_the_ending_of_a_research_task_looks_at_its_work_tree(tmp_path, monkeypatch):
    work = _repo(tmp_path)
    agent = _agent(tmp_path, monkeypatch, is_research=True)
    agent._vault_closeout = AsyncMock()
    monkeypatch.setattr(planner.db_tasks, "others_active_in", AsyncMock(return_value=False))
    plan = _plan(work)
    asyncio.run(agent._note_research_start(plan))
    (work / "new.txt").write_text("written by the task")
    asyncio.run(agent._complete_plan(plan))
    assert any("changed its work tree" in text for text in _warnings(agent))
