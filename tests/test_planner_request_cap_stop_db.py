"""A Planner whose planning stays at its model-request limit stops its task, resumably, against a real PostgreSQL.

The task's own Planner sends the stop with ``fail_kind`` ``planner_request_cap``: the task is ``stopped`` (not
failed) with that kind, and a restart hands the kind to the Planner, which continues planning. The same stop from
anyone else is an ordinary stop.
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import attempts
from looper.agents.message import TASK_ROUTER_ADDRESS, MessageEnvelope, MessageType, channel_address, planner_address
from looper.agents.tiers.task import Task, TaskRouter
from tests.db_support import DSN, run_db

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

NOTE = "Planning paused at the Planner's model-request limit (synthetic note)"


async def _running(pool: Any, router: TaskRouter) -> None:
    from looper.db import projects, tasks

    project = await projects.create_project(name="calc", pool=pool)
    await tasks.create_task(task_id="task-a", requirement="build calc", project_id=project["id"], work_dir="/w",
                            pool=pool)
    await tasks.update_task_status("task-a", "planning", pool=pool)
    router._tasks["task-a"] = Task(task_id="task-a", requirement="build calc", goal_id="", work_dir="/w",
                                   project_id=project["id"], status="planning")


def _stop(source: Any) -> MessageEnvelope:
    return MessageEnvelope.create(source=source, target=TASK_ROUTER_ADDRESS, message_type=MessageType.TASK_STOP,
                                  payload={"task_id": "task-a", "stop_note": NOTE, "fail_kind": "planner_request_cap"})


def _router(monkeypatch: pytest.MonkeyPatch) -> tuple[TaskRouter, list[Any]]:
    router = TaskRouter(runtime_root=Path(tempfile.mkdtemp()))
    router._bus = SimpleNamespace(publish=AsyncMock())  # type: ignore[assignment]
    causes: list[Any] = []
    real = attempts.record_outcome

    async def record_outcome(task_id, outcome, cause, *args, **kwargs):
        causes.append((outcome, cause))
        return await real(task_id, outcome, cause, *args, **kwargs)

    monkeypatch.setattr(attempts, "record_outcome", record_outcome)
    return router, causes


async def _restarted(router: TaskRouter, monkeypatch: pytest.MonkeyPatch) -> MessageEnvelope:
    assign = AsyncMock()
    monkeypatch.setattr(router, "_assign_task", assign)
    del router._tasks["task-a"]
    await router._handle_restart(MessageEnvelope.create(
        source=channel_address("web"), target=TASK_ROUTER_ADDRESS, message_type=MessageType.TASK_RESTART,
        payload={"task_id": "task-a", "mode": "continue"}))
    _, request = assign.await_args.args
    return request


def test_the_planner_stops_its_task_at_the_limit_and_a_restart_continues_the_planning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from looper.db import tasks

    async def test(pool: Any) -> None:
        router, causes = _router(monkeypatch)
        await _running(pool, router)

        await router._handle(_stop(planner_address("task-a")))

        row = await tasks.get_task("task-a", pool=pool)
        assert (row["status"], row["fail_kind"], row["error"]) == ("stopped", "planner_request_cap", None)
        assert NOTE in row["result_summary"]
        assert causes == [(attempts.TaskOutcome.STOPPED, attempts.StopCause.PLANNER_END)]

        request = await _restarted(router, monkeypatch)
        assert (request.payload["restart"], request.payload["ended"], request.payload["fail_kind"]) == (
            "continue", "stopped", "planner_request_cap")
        row = await tasks.get_task("task-a", pool=pool)
        assert (row["status"], row["fail_kind"]) == ("pending", None)

    run_db(test, monkeypatch)


def test_the_same_stop_from_anyone_but_the_tasks_planner_is_an_ordinary_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    from looper.db import tasks

    async def test(pool: Any) -> None:
        router, causes = _router(monkeypatch)
        await _running(pool, router)

        await router._handle(_stop(planner_address("task-b")))  # another task's Planner, or a client

        row = await tasks.get_task("task-a", pool=pool)
        assert (row["status"], row["fail_kind"]) == ("stopped", None)
        assert causes == [(attempts.TaskOutcome.STOPPED, attempts.StopCause.USER_STOP)]

        request = await _restarted(router, monkeypatch)
        assert request.payload == {"requirement": "build calc", "goal_id": "", "work_dir": "/w",
                                   "project_id": row["project_id"], "restart": "continue", "ended": "stopped"}

    run_db(test, monkeypatch)
