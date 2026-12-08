"""Tests for TaskRouter: per-task Planner lifecycle management."""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents.bus import MessageBus
from looper.agents.message import (
    MANAGER_ADDRESS,
    TASK_ROUTER_ADDRESS,
    MessageEnvelope,
    MessageType,
    planner_address,
)
from looper.agents.tiers.task import Task, TaskRouter
from tests.db_support import until


@pytest.mark.usefixtures("agent_db")
class TestTaskRouter:
    def test_task_cancel(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                bus = MessageBus(runtime_root=Path(tmp))
                router = TaskRouter(runtime_root=Path(tmp))
                await router.start(bus)

                envelope = MessageEnvelope.create(
                    source=MANAGER_ADDRESS,
                    target=TASK_ROUTER_ADDRESS,
                    message_type=MessageType.TASK_REQUEST,
                    payload={
                        "task_id": "task-c1",
                        "goal_id": "g1",
                        "requirement": "some work",
                        "work_dir": "/tmp",
                        "project_id": "proj-1",
                    },
                    metadata={"origin_channel_id": "channel-web"},
                )
                await bus.publish(envelope)
                await bus.publish(_start("task-c1"))
                await until(lambda: len(router._planners) == 1, timeout=5)

                task_id = list(router._tasks.keys())[0]

                cancel_env = MessageEnvelope.create(
                    source=MANAGER_ADDRESS,
                    target=TASK_ROUTER_ADDRESS,
                    message_type=MessageType.TASK_CANCEL,
                    payload={"task_id": task_id},
                )
                await bus.publish(cancel_env)
                await until(lambda: task_id not in router._planners, timeout=5)

                assert router._tasks[task_id].status == "cancelled"
                assert task_id not in router._planners

                await router.stop()
                await bus.shutdown()

        asyncio.run(_run())

    def test_forwards_status_to_manager(self, planner_claude: Any) -> None:
        from tests.test_planner_agent import plan, step

        claude = planner_claude(plan(step("s1")))  # the Planner's Claude plans one step

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                bus = MessageBus(runtime_root=Path(tmp))
                router = TaskRouter(runtime_root=Path(tmp), claude_bin=claude.bin)
                await router.start(bus)

                envelope = MessageEnvelope.create(
                    source=MANAGER_ADDRESS,
                    target=TASK_ROUTER_ADDRESS,
                    message_type=MessageType.TASK_REQUEST,
                    payload={
                        "task_id": "task-p1",
                        "goal_id": "g1",
                        "requirement": "progress test",
                        "work_dir": "/tmp",
                        "project_id": "proj-1",
                    },
                    metadata={"origin_channel_id": "channel-web"},
                )
                await bus.publish(envelope)
                await bus.publish(_start("task-p1"))
                manager_q = bus.get_queue("manager")
                for _ in range(500):
                    if manager_q.qsize() >= 2:
                        break
                    await asyncio.sleep(0.01)

                # Collect messages forwarded to manager
                messages: list[MessageEnvelope] = []
                while not manager_q.empty():
                    messages.append(await manager_q.get())

                # TaskRouter should have forwarded TASK_ACCEPTED + GOAL_STATUS
                types = [m.message_type for m in messages]
                assert MessageType.TASK_ACCEPTED in types and MessageType.GOAL_STATUS in types

                await router.stop()
                await bus.shutdown()

        asyncio.run(_run())


def _planner_limits(agent_db: Any, *, role: int | None = None, projects: dict[str, int] | None = None) -> None:
    """Store a Planner's concurrency limit as a database from before concurrency was per task might hold one: on its
    role layer and on its layer in some projects. Nothing reads them any more."""
    rows = [{"scope": "role", "role": "planner", "project_id": None, "max_concurrency": role}] if role else []
    rows += [{"scope": "role_project", "role": "planner", "project_id": project_id, "max_concurrency": limit}
             for project_id, limit in (projects or {}).items()]
    agent_db.list_layers.return_value = rows


def _request(project_id: str, requirement: str) -> MessageEnvelope:
    """The Manager asking for a task, named after its requirement (``task-<requirement>``)."""
    return MessageEnvelope.create(
        source=MANAGER_ADDRESS, target=TASK_ROUTER_ADDRESS, message_type=MessageType.TASK_REQUEST,
        payload={"task_id": f"task-{requirement}", "goal_id": "g", "requirement": requirement, "work_dir": "/tmp",
                 "project_id": project_id},
        metadata={"origin_channel_id": "channel-web"},
    )


def _start(task_id: str) -> MessageEnvelope:
    """A user starting a ready task (the dashboard's Start, or the Manager's ``task_start``)."""
    return MessageEnvelope.create(source=MANAGER_ADDRESS, target=TASK_ROUTER_ADDRESS,
                                  message_type=MessageType.TASK_START, payload={"task_id": task_id})


async def _ask_and_start(bus: MessageBus, project_id: str, requirement: str) -> None:
    """Ask for a task, then start it."""
    await bus.publish(_request(project_id, requirement))
    await bus.publish(_start(f"task-{requirement}"))


def _ended(task_id: str) -> MessageEnvelope:
    """The task's Planner reporting it completed."""
    return MessageEnvelope.create(
        source=planner_address(task_id), target=TASK_ROUTER_ADDRESS, message_type=MessageType.GOAL_STATUS,
        payload={"task_id": task_id, "status": "completed", "run_no": 1, "summary": "done"},
    )


class TestEveryTaskStarts:
    """Nothing limits how many tasks run: a started, restarted or resumed task gets its Planner at once, however many
    of its project's run."""

    @staticmethod
    def _statuses(router: TaskRouter) -> dict[str, str]:
        return {task.requirement: task.status for task in router._tasks.values()}

    @staticmethod
    def _id(router: TaskRouter, requirement: str) -> str:
        return next(task.task_id for task in router._tasks.values() if task.requirement == requirement)

    def test_more_tasks_than_the_old_planner_limit_all_run_at_once(self, agent_db: Any) -> None:
        # A limit an older database still holds (2 for the role, 1 in the project) holds nothing back.
        _planner_limits(agent_db, role=2, projects={"proj-a": 1})
        names = [f"a{n}" for n in range(1, 11)]  # more than the old built-in 8 too

        async def _run() -> dict[str, str]:
            with tempfile.TemporaryDirectory() as tmp:
                bus = MessageBus(runtime_root=Path(tmp))
                router = TaskRouter(runtime_root=Path(tmp))
                await router.start(bus)
                for requirement in names:
                    await _ask_and_start(bus, "proj-a", requirement)
                await until(lambda: len(router._planners) == len(names), timeout=5)
                statuses = self._statuses(router)
                await router.stop()
                await bus.shutdown()
                return statuses

        assert asyncio.run(_run()) == {name: "running" for name in names}

    @pytest.mark.parametrize("arrival", ["start", "restart", "resume"])
    def test_a_started_restarted_or_resumed_task_starts_beside_its_projects_running_one(
        self, agent_db: Any, monkeypatch: pytest.MonkeyPatch, arrival: str,
    ) -> None:
        from looper.db import tasks as db_tasks

        _planner_limits(agent_db, projects={"proj-a": 1})
        row = {"id": "task-old", "requirement": "a2", "goal_id": "g", "work_dir": "/tmp", "project_id": "proj-a",
               "status": "stopped" if arrival == "restart" else "executing", "correlation_id": "c-old",
               "origin_channel_id": "", "run_no": 1}
        monkeypatch.setattr(db_tasks, "get_task", AsyncMock(return_value=row))
        monkeypatch.setattr(db_tasks, "reset_task_for_restart", AsyncMock(return_value=True))

        async def _run() -> dict[str, str]:
            with tempfile.TemporaryDirectory() as tmp:
                bus = MessageBus(runtime_root=Path(tmp))
                router = TaskRouter(runtime_root=Path(tmp))
                await router.start(bus)
                await _ask_and_start(bus, "proj-a", "a1")
                await until(lambda: len(router._planners) == 1, timeout=5)
                if arrival == "start":
                    await _ask_and_start(bus, "proj-a", "a2")
                elif arrival == "restart":
                    await bus.publish(MessageEnvelope.create(
                        source=MANAGER_ADDRESS, target=TASK_ROUTER_ADDRESS, message_type=MessageType.TASK_RESTART,
                        payload={"task_id": "task-old"}))
                else:
                    await router.resume_tasks(["task-old"])
                await until(lambda: len(router._planners) == 2, timeout=5)
                statuses = self._statuses(router)
                await router.stop()
                await bus.shutdown()
                return statuses

        assert asyncio.run(_run()) == {"a1": "running", "a2": "running"}

    @pytest.mark.parametrize(("saved", "payload"), [
        (None, {}),  # started, never planned: it is planned
        ({"plan": {}, "steps": [{"id": "s1"}]}, {"restart": "continue", "ended": "stopped"}),  # a restart held back
    ])
    def test_a_task_left_started_without_a_planner_starts_at_server_start(
        self, agent_db: Any, monkeypatch: pytest.MonkeyPatch, saved: Any, payload: dict[str, str],
    ) -> None:
        from looper.db import plans as db_plans, tasks as db_tasks

        row = {"id": "task-left", "requirement": "left", "goal_id": "g", "work_dir": "/tmp", "project_id": "proj-a",
               "status": "pending", "correlation_id": "c-left", "origin_channel_id": "", "run_no": 1}
        monkeypatch.setattr(db_tasks, "get_task", AsyncMock(return_value=row))
        monkeypatch.setattr(db_plans, "load", AsyncMock(return_value=saved))

        async def _run() -> list[MessageEnvelope]:
            with tempfile.TemporaryDirectory() as tmp:
                bus = MessageBus(runtime_root=Path(tmp))
                router = TaskRouter(runtime_root=Path(tmp))
                started: list[MessageEnvelope] = []
                assign = router._assign_task

                async def recording(task: Task, envelope: MessageEnvelope) -> None:
                    started.append(envelope)
                    await assign(task, envelope)

                router._assign_task = recording  # type: ignore[method-assign]
                await router.start(bus)
                await router.start_tasks(["task-left"])
                await router.stop()
                await bus.shutdown()
                return started

        [envelope] = asyncio.run(_run())
        assert envelope.message_type is MessageType.TASK_REQUEST
        assert {k: v for k, v in envelope.payload.items() if k in ("restart", "ended")} == payload
        assert envelope.payload["requirement"] == "left"


class TestPlannerOutcome:
    @pytest.mark.parametrize(
        ("outcome", "fields"),
        [
            ("completed", {"result_summary": "calc is built", "error": None}),
            ("failed", {"result_summary": None, "error": "calc is built"}),
            ("executing", {"result_summary": None, "error": None}),
        ],
    )
    def test_final_summary_is_the_tasks_result_or_error(
        self, outcome: str, fields: dict[str, Any], agent_db: Any,
    ) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                bus = MessageBus(runtime_root=Path(tmp))
                router = TaskRouter(runtime_root=Path(tmp))
                router._bus = bus
                router._tasks = {"t1": Task(task_id="t1", requirement="r", goal_id="", work_dir="",
                                            project_id="proj-1", status="running")}
                await router._handle_planner_status(MessageEnvelope.create(
                    source=planner_address("t1"), target=TASK_ROUTER_ADDRESS,
                    message_type=MessageType.GOAL_STATUS,
                    payload={"task_id": "t1", "status": outcome, "run_no": 1, "summary": "calc is built"},
                ))
                await bus.shutdown()

        asyncio.run(_run())
        first = agent_db.update_task_status.await_args_list[0]
        assert first.args == ("t1", outcome)
        assert {key: first.kwargs.get(key) for key in fields} == fields
        # Teardown persists the Planner's outcome; it never turns a failed task into a completed one.
        assert agent_db.update_task_status.await_args_list[-1].args == ("t1", outcome)


@pytest.mark.usefixtures("agent_db")
class TestTaskProject:
    def _request(self, **payload: Any) -> MessageEnvelope:
        return MessageEnvelope.create(
            source=MANAGER_ADDRESS,
            target=TASK_ROUTER_ADDRESS,
            message_type=MessageType.TASK_REQUEST,
            payload={"goal_id": "g1", "requirement": "build it", "work_dir": "/tmp", **payload},
            metadata={"origin_channel_id": "channel-web"},
        )

    def test_a_request_creates_the_task_ready_and_only_a_start_runs_it_once(self, agent_db: Any) -> None:
        async def _run() -> tuple[dict[str, Task], list[Any]]:
            with tempfile.TemporaryDirectory() as tmp:
                bus = MessageBus(runtime_root=Path(tmp))
                router = TaskRouter(runtime_root=Path(tmp))
                router._bus = bus
                assign = AsyncMock()
                router._assign_task = assign  # type: ignore[method-assign]
                await router._handle_task_request(self._request(project_id="proj-1", task_id="task-r1"))
                waiting = dict(router._tasks)
                assign.assert_not_awaited()  # no Planner until a user starts it
                for _ in range(2):  # starting it again does nothing
                    await router._handle_start(_start("task-r1"))
                await bus.shutdown()
                return waiting, [call.args for call in assign.await_args_list]

        waiting, assigned = asyncio.run(_run())
        assert waiting == {}
        created = agent_db.create_task.await_args.kwargs
        assert (created["task_id"], created["project_id"], created["status"]) == ("task-r1", "proj-1", "init")
        ((task, envelope),) = assigned
        assert (task.task_id, task.project_id, task.requirement) == ("task-r1", "proj-1", "build it")
        assert (envelope.payload["project_id"], envelope.metadata["origin_channel_id"]) == ("proj-1", "channel-web")

    def test_request_without_a_project_is_dropped(
        self, agent_db: Any, caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A request from before projects existed, replayed from the bus journal, creates nothing."""

        async def _run() -> TaskRouter:
            with tempfile.TemporaryDirectory() as tmp:
                bus = MessageBus(runtime_root=Path(tmp))
                router = TaskRouter(runtime_root=Path(tmp))
                router._bus = bus
                router._assign_task = AsyncMock()  # type: ignore[method-assign]
                await router._handle_task_request(self._request())
                await bus.shutdown()
                return router

        with caplog.at_level("ERROR", logger="looper.agents.tiers.task"):
            router = asyncio.run(_run())
        assert router._tasks == {}
        router._assign_task.assert_not_awaited()  # type: ignore[attr-defined]
        agent_db.create_task.assert_not_awaited()
        assert any("project" in record.getMessage() for record in caplog.records)

    @pytest.mark.parametrize("reset", [True, False])
    def test_restart_keeps_the_project(self, monkeypatch: pytest.MonkeyPatch, reset: bool) -> None:
        from looper.db import tasks as db_tasks

        row = {"id": "t1", "requirement": "build it", "goal_id": "g1", "work_dir": "/tmp/p",
               "project_id": "proj-7", "status": "stopped", "correlation_id": "c1", "origin_channel_id": "", "run_no": 1}
        monkeypatch.setattr(db_tasks, "get_task", AsyncMock(return_value=row))
        monkeypatch.setattr(db_tasks, "reset_task_for_restart", AsyncMock(return_value=reset))

        async def _run() -> Any:
            with tempfile.TemporaryDirectory() as tmp:
                bus = MessageBus(runtime_root=Path(tmp))
                router = TaskRouter(runtime_root=Path(tmp))
                router._bus = bus
                assign = AsyncMock()
                router._assign_task = assign  # type: ignore[method-assign]
                await router._handle_restart(MessageEnvelope.create(
                    source=MANAGER_ADDRESS, target=TASK_ROUTER_ADDRESS,
                    message_type=MessageType.TASK_RESTART, payload={"task_id": "t1"},
                ))
                await bus.shutdown()
                if not reset:
                    assert router._tasks == {}
                return assign.await_args

        assigned = asyncio.run(_run())
        if not reset:
            assert assigned is None
            return
        task, envelope = assigned.args
        assert task.project_id == "proj-7"
        assert envelope.payload["project_id"] == "proj-7"


@pytest.mark.usefixtures("agent_db")
def test_a_task_whose_workspace_cannot_be_prepared_fails_with_why(agent_db: Any,
                                                                monkeypatch: pytest.MonkeyPatch) -> None:
    from looper.agents import task_workspaces

    async def broken(*args: Any, **kwargs: Any) -> str:
        raise OSError("disk full")

    monkeypatch.setattr(task_workspaces, "prepare", broken)

    async def _run() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bus = MessageBus(runtime_root=Path(tmp))
            router = TaskRouter(runtime_root=Path(tmp))
            await router.start(bus)
            task = Task(task_id="task-w", requirement="r", goal_id="g", work_dir="/w", project_id="p",
                        workspace_mode="worktree")
            router._tasks["task-w"] = task
            await router._start(task, _start("task-w"))
            assert "task-w" not in router._planners and task.status == "failed"
            await router.stop()
            await bus.shutdown()

    asyncio.run(_run())
    failed = [c for c in agent_db.update_task_status.await_args_list if c.args[1] == "failed"]
    assert failed and "its workspace could not be prepared: disk full" in failed[0].kwargs["error"]


@pytest.mark.usefixtures("agent_db")
def test_a_task_whose_stored_run_number_is_not_usable_fails_with_why(agent_db: Any) -> None:
    """A stored run number that cannot own the task fails it, and the Planner does not stay registered.

    ``run_no`` is None here on purpose: that value is unusable, and this row is the negative case.
    """
    row = {"id": "task-bad", "requirement": "r", "goal_id": "g", "work_dir": "/tmp", "project_id": "proj-a",
           "status": "stopped", "correlation_id": "c-bad", "origin_channel_id": "", "run_no": None}
    reason = "The task could not start: task task-bad cannot start because its stored run number is not usable"

    async def _run() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bus = MessageBus(runtime_root=Path(tmp))
            router = TaskRouter(runtime_root=Path(tmp))
            await router.start(bus)
            task = Task.from_row(row["id"], row)
            router._tasks[task.task_id] = task
            # Teardown also drops a Planner it still finds. The refusal itself must have dropped it first.
            original = router._teardown_task

            async def teardown(task_id: str, *, status_persisted: bool = False) -> None:
                assert task_id not in router._planners
                await original(task_id, status_persisted=status_persisted)

            router._teardown_task = teardown  # type: ignore[method-assign]
            await router._start(task, _start(task.task_id))
            assert task.task_id not in router._planners
            assert task.status == "failed"
            await router.stop()
            await bus.shutdown()

    asyncio.run(_run())
    failed = [c for c in agent_db.update_task_status.await_args_list if c.args[1] == "failed"]
    error = failed[0].kwargs["error"]
    assert error == reason
    assert "Traceback" not in error and "ValueError" not in error and "NoneType" not in error and ".py" not in error
