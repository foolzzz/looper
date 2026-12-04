"""A task stop and restart reach the container guard, and a failing guard never keeps a stop from landing."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import task_containers
from looper.agents.bus import MessageBus
from looper.agents.message import TASK_ROUTER_ADDRESS, MessageEnvelope, MessageType, channel_address
from looper.agents.task_workspaces import TaskWorktree
from looper.agents.tiers.task import Task, TaskRouter
from looper.db import projects as db_projects, system_settings, task_worktrees, tasks
from tests.db_support import DSN, run_db
from tests.test_task_containers import FakeDocker, view

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
PLANNER = channel_address("planner-stub")


def _envelope(kind: MessageType, **payload: Any) -> MessageEnvelope:
    return MessageEnvelope.create(source=channel_address("web"), target=TASK_ROUTER_ADDRESS, message_type=kind,
                                  payload={"task_id": "task-c", **payload})


async def _setup(pool, tmp_path: Path, monkeypatch, *, registered: bool, status: str, switch: bool):
    project = await db_projects.create_project(name="Example", pool=pool)
    await tasks.create_task(task_id="task-c", requirement="Build", project_id=project["id"], work_dir=str(tmp_path),
                            status=status, manager_id="manager", pool=pool)
    tree = tmp_path / "tree"
    tree.mkdir()
    await task_worktrees.save(TaskWorktree("task-c", str(tmp_path), "", str(tree), "looper/task-c/task",
                                           "a" * 40).row(), pool=pool)
    if switch:
        await system_settings.put_settings({task_containers.ENABLED_KEY: "true"}, pool=pool)
    docker = FakeDocker([view("mine", directory=str(tree)), view("stack", directory=str(tree), oneoff=False)])
    monkeypatch.setattr(task_containers, "docker_runner", docker)
    ended = []

    async def on_end(task_id, state):
        ended.append((task_id, state))

    router = TaskRouter(runtime_root=tmp_path, on_task_end=on_end)
    router._bus = MessageBus(runtime_root=tmp_path)
    if registered:
        row = await tasks.get_task("task-c", pool=pool)
        router._tasks["task-c"] = Task.from_row("task-c", row)
        router._planners["task-c"] = SimpleNamespace(agent_address=PLANNER, stop=AsyncMock())
    return router, docker, ended


@pytest.mark.parametrize("registered", [True, False], ids=["task in memory", "orphan"])
def test_stop_pauses_the_worktree_containers_and_restart_unpauses_them(monkeypatch, tmp_path, registered):
    async def run(pool):
        router, docker, ended = await _setup(pool, tmp_path, monkeypatch, registered=registered,
                                             status="running", switch=True)
        await router._handle_stop(_envelope(MessageType.TASK_STOP))
        assert ended == [("task-c", "stopped")]
        assert (await tasks.get_task("task-c", pool=pool))["status"] == "stopped"
        assert docker.containers["id-mine"].state == "paused"
        assert docker.containers["id-stack"].state == "running"  # listed, never touched

        router._tasks.pop("task-c", None)
        monkeypatch.setattr(router, "_assign_task", AsyncMock())
        await router._handle_restart(_envelope(MessageType.TASK_RESTART, mode="continue"))
        assert docker.containers["id-mine"].state == "running"
        assert docker.verbs().count("unpause") == 1

    run_db(run, monkeypatch, timeout=30)


def test_with_the_switch_off_a_stop_never_reaches_docker(monkeypatch, tmp_path):
    async def run(pool):
        router, docker, ended = await _setup(pool, tmp_path, monkeypatch, registered=True, status="running",
                                             switch=False)
        await router._handle_stop(_envelope(MessageType.TASK_STOP))
        assert ended == [("task-c", "stopped")] and docker.calls == []

    run_db(run, monkeypatch, timeout=30)


def test_an_unreachable_docker_does_not_keep_the_stop_from_landing(monkeypatch, tmp_path):
    async def run(pool):
        router, docker, ended = await _setup(pool, tmp_path, monkeypatch, registered=True, status="running",
                                             switch=True)
        docker.down = True
        await router._handle_stop(_envelope(MessageType.TASK_STOP))
        assert ended == [("task-c", "stopped")]
        assert (await tasks.get_task("task-c", pool=pool))["status"] == "stopped"
        assert "pause" not in docker.verbs()

    run_db(run, monkeypatch, timeout=30)


def test_a_crashing_guard_does_not_keep_the_stop_from_landing(monkeypatch, tmp_path):
    async def run(pool):
        router, docker, ended = await _setup(pool, tmp_path, monkeypatch, registered=True, status="running",
                                             switch=True)
        monkeypatch.setattr(task_containers, "on_stop", AsyncMock(side_effect=RuntimeError("boom")))
        await router._handle_stop(_envelope(MessageType.TASK_STOP))
        assert ended == [("task-c", "stopped")]
        assert (await tasks.get_task("task-c", pool=pool))["status"] == "stopped"

    run_db(run, monkeypatch, timeout=30)
