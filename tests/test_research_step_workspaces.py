"""A research task does not checkpoint the checkout or open a step branch.

The project may set step workspaces to worktree. A research task's execution
is the researched one, and two steps that are ready together must still leave
the operator's branch, index and worktrees untouched.
"""
from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents.project_execution import ProjectExecution, StepWorkspaces
from looper.agents.tiers import planner


@pytest.fixture(autouse=True)
def _git_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL",
                 "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
        monkeypatch.delenv(name, raising=False)


def git(cwd: Path, *args: str) -> str:
    run = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgSign=false", *args],
                         cwd=cwd, capture_output=True, text=True, check=True)
    return run.stdout.rstrip()


def _repo(tmp_path: Path) -> Path:
    path = tmp_path / "checkout"
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.name", "User")
    git(path, "config", "user.email", "user@example.com")
    (path / "README").write_text("kept\n")
    (path / "vendor").mkdir()
    (path / "vendor" / "lib.txt").write_text("linked\n")
    git(path, "add", "-A")
    git(path, "commit", "-qm", "init")
    (path / "pending.txt").write_text("not committed\n")
    return path


def _agent(tmp_path: Path, repo: Path, *, research: bool) -> planner.PlannerAgent:
    execution = ProjectExecution(step_workspaces=StepWorkspaces.WORKTREE, workspace_links=("vendor",))
    agent = planner.PlannerAgent(task_id="task-r1", runtime_root=tmp_path)
    agent._execution = execution.researched() if research else execution
    agent._bus = SimpleNamespace(publish=AsyncMock())
    agent._save = AsyncMock()
    agent._activity = AsyncMock()
    agent._within_budget = AsyncMock(return_value=True)
    return agent


def _plan(repo: Path) -> planner.TaskPlan:
    steps = [planner.PlanStep(f"step-{index}", index, "Read one area.", key=f"s{index}") for index in (1, 2)]
    return planner.TaskPlan("plan-r1", "goal-r1", "Find out how it works.", str(repo), steps=steps,
                            status="executing")


async def _dispatch(agent: planner.PlannerAgent, plan: planner.TaskPlan, monkeypatch: pytest.MonkeyPatch) -> None:
    issued = 0

    async def next_id() -> int:
        nonlocal issued
        issued += 1
        return issued

    monkeypatch.setattr(planner.db_step_workspaces, "next_id", next_id)
    monkeypatch.setattr(planner.db_step_workspaces, "save", AsyncMock())
    monkeypatch.setattr(planner.attempts, "dispatch_attempt", AsyncMock(return_value=1))
    await agent._dispatch_ready_impl(plan)


def test_a_research_task_does_not_checkpoint_or_branch_for_parallel_steps(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path)
    head = git(repo, "rev-parse", "HEAD")
    asyncio.run(_dispatch(_agent(tmp_path, repo, research=True), _plan(repo), monkeypatch))
    assert git(repo, "rev-parse", "HEAD") == head
    assert "pending.txt" in git(repo, "status", "--porcelain")
    assert git(repo, "branch", "--list", "looper/*") == ""
    assert list(tmp_path.joinpath("worktrees").rglob("vendor")) == []


def test_an_ordinary_worktree_project_still_checkpoints_and_branches(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path)
    head = git(repo, "rev-parse", "HEAD")
    asyncio.run(_dispatch(_agent(tmp_path, repo, research=False), _plan(repo), monkeypatch))
    assert git(repo, "rev-parse", "HEAD") != head
    assert "pending.txt" not in git(repo, "status", "--porcelain")
    assert git(repo, "branch", "--list", "looper/*") != ""
    assert list(tmp_path.joinpath("worktrees").rglob("vendor"))
