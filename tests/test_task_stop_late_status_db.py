"""A stopped task stays stopped when a late Planner status reaches the router."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents.bus import MessageBus
from looper.agents.message import TASK_ROUTER_ADDRESS, MessageEnvelope, MessageType, channel_address
from looper.agents.tiers.task import Task, TaskRouter
from looper.db import projects as db_projects, tasks
from tests.db_support import DSN, run_db

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
SOURCE = channel_address("web")
PLANNER = channel_address("planner-stub")


def _stop(task_id):
    return MessageEnvelope.create(source=SOURCE, target=TASK_ROUTER_ADDRESS, message_type=MessageType.TASK_STOP,
                                  payload={"task_id": task_id})


def _status(status):
    return MessageEnvelope.create(source=PLANNER, target=TASK_ROUTER_ADDRESS, message_type=MessageType.GOAL_STATUS,
                                  payload={"task_id": "task-stop", "status": status, "summary": "late"})


async def _setup(pool, tmp_path, db_status="waiting_user"):
    project = await db_projects.create_project(name="Example", pool=pool)
    await tasks.create_task(task_id="task-stop", requirement="Build", project_id=project["id"], work_dir="",
                            status=db_status, manager_id="manager", pool=pool)
    row = await tasks.get_task("task-stop", pool=pool)
    ended = []

    async def on_end(task_id, status):
        ended.append((task_id, status))

    router = TaskRouter(runtime_root=tmp_path, on_task_end=on_end)
    router._bus = MessageBus(runtime_root=tmp_path)
    router._tasks["task-stop"] = Task.from_row("task-stop", row)
    router._planners["task-stop"] = SimpleNamespace(agent_address=PLANNER, stop=AsyncMock())
    return router, ended


def test_a_late_planner_status_does_not_overwrite_a_stop(monkeypatch, tmp_path):
    async def run(pool):
        router, ended = await _setup(pool, tmp_path)
        await router._handle(_stop("task-stop"))
        assert ended == [("task-stop", "stopped")]
        published = []
        monkeypatch.setattr(router._bus, "publish", AsyncMock(side_effect=published.append))
        for status in ("executing", "completed", "failed"):
            await router._handle(_status(status))
            assert (await tasks.get_task("task-stop"))["status"] == "stopped"
        assert router._tasks["task-stop"].status == "stopped"
        assert ended == [("task-stop", "stopped")]
        assert published == []

    run_db(run, monkeypatch, timeout=20)


@pytest.mark.parametrize("ended_status", ["stopped", "cancelled"])
def test_the_row_refuses_a_planner_status_once_it_is_stopped_or_cancelled(monkeypatch, tmp_path, ended_status):
    async def run(pool):
        # The router's memory still says running: only the row knows the task has ended.
        router, ended = await _setup(pool, tmp_path, db_status=ended_status)
        router._tasks["task-stop"].status = "running"
        published = []
        monkeypatch.setattr(router._bus, "publish", AsyncMock(side_effect=published.append))
        for status in ("executing", "completed"):
            await router._handle(_status(status))
            assert (await tasks.get_task("task-stop"))["status"] == ended_status
        assert ended == []
        assert published == []
        assert router._tasks["task-stop"].status == ended_status

    run_db(run, monkeypatch, timeout=20)


def test_a_task_restarts_through_the_normal_path_after_a_stop(monkeypatch, tmp_path):
    async def run(pool):
        router, _ended = await _setup(pool, tmp_path)
        await router._handle(_stop("task-stop"))
        assert (await tasks.get_task("task-stop"))["status"] == "stopped"
        monkeypatch.setattr(router, "_assign_task", AsyncMock())
        router._tasks.pop("task-stop")
        await router._handle_restart(MessageEnvelope.create(
            source=SOURCE, target=TASK_ROUTER_ADDRESS, message_type=MessageType.TASK_RESTART,
            payload={"task_id": "task-stop", "mode": "continue"}))
        assert (await tasks.get_task("task-stop"))["status"] == "pending"
        # The restarted task takes the Planner's status again.
        router._tasks["task-stop"].status = "running"
        await router._handle(_status("executing"))
        assert (await tasks.get_task("task-stop"))["status"] == "executing"

    run_db(run, monkeypatch, timeout=20)


def test_stop_expected_run_no_and_claim_race_never_report_stopped_when_nothing_stops(monkeypatch, tmp_path):
    """Cover both cases of #2297 with DB readback:
    1) A stop addressed to run r while the task runs at r+1 returns 409 task_run_changed and leaves r+1 running.
    2) A stop issued after the race with no expected_run_no stops the current active run (r+1) and persists stopped.
    """
    import asyncio
    import json
    from looper.agents.api_v1 import OPERATOR
    from looper.agents.channels.web import WebChannelAdapter
    from looper.agents.http_server import AgentHTTPServer
    from looper.agents.ops.clients import ClientOps
    from looper.agents.ops.service import Platform
    from looper.agents import projects as project_ops

    class _Writer:
        def __init__(self) -> None:
            self.data = b""

        def write(self, data: bytes) -> None:
            self.data += data

        async def drain(self) -> None:
            pass

    async def _post_raw(server: AgentHTTPServer, path: str, body: dict):
        w = _Writer()
        await server._handle_v1("POST", path, {}, {}, json.dumps(body).encode(), w, OPERATOR)
        head, _, payload = w.data.partition(b"\r\n\r\n")
        return int(head.split()[1]), json.loads(payload)

    async def run(pool):
        router, ended = await _setup(pool, tmp_path, db_status="executing")
        # Advance run_no to 2 (simulating a claim/restart race where run 2 is now active).
        await pool.execute("UPDATE tasks SET run_no = 2 WHERE id = 'task-stop'")

        adapter = WebChannelAdapter()
        adapter._bus = router._bus
        router._running = True
        loop_task = asyncio.create_task(router._message_loop())
        server = AgentHTTPServer(
            web_adapter=adapter,
            task_router=router,
            supervisor=SimpleNamespace(bus=router._bus),
            runtime_root=tmp_path,
            client_ops=ClientOps(Platform(bus=router._bus, task_router=router)),
        )
        try:
            # Case 1a: explicit expected_run_no=1 while task runs at run_no=2 -> 409 task_run_changed.
            status, body = await _post_raw(
                server, "/api/v1/ops/task_control/stop", {"task_id": "task-stop", "expected_run_no": 1},
            )
            assert status == 409, body
            assert body["error"]["code"] == "task_run_changed"
            assert body["error"]["details"]["current_run_no"] == 2
            row = await tasks.get_task("task-stop", pool=pool)
            assert row["status"] == "executing" and row["run_no"] == 2
            assert ended == []

            # Case 1b: concurrent claim race bumps run_no after check_task_control snapshots run_no=2 -> 3
            # before TaskRouter processes TASK_STOP -> must still answer 409 task_run_changed, NOT 200 stopped:true.
            real_check = project_ops.check_task_control

            async def racing_check(task_id, action, **kw):
                snap = await real_check(task_id, action, **kw)
                if action == "stop" and kw.get("expected_run_no") is None:
                    await pool.execute("UPDATE tasks SET run_no = 3 WHERE id = $1", task_id)
                return snap

            monkeypatch.setattr(project_ops, "check_task_control", racing_check)
            status, body = await _post_raw(server, "/api/v1/ops/task_control/stop", {"task_id": "task-stop"})
            monkeypatch.setattr(project_ops, "check_task_control", real_check)
            assert status == 409, body
            assert body["error"]["code"] == "task_run_changed"
            assert body["error"]["details"]["current_run_no"] == 3
            row = await tasks.get_task("task-stop", pool=pool)
            assert row["status"] == "executing" and row["run_no"] == 3
            assert ended == []

            # Case 2: stop issued after the race with NO expected_run_no stops the current active run (run_no=3).
            status, body = await _post_raw(server, "/api/v1/ops/task_control/stop", {"task_id": "task-stop"})
            assert status == 200, body
            assert body["result"] == {"task_id": "task-stop", "stopped": True}
            row = await tasks.get_task("task-stop", pool=pool)
            assert row["status"] == "stopped" and row["run_no"] == 3
            assert ended == [("task-stop", "stopped")]
            assert not router.has_planner("task-stop")
            # Stop replies resolve pending futures directly without polluting any agent inbox or journal.
            assert router._bus.get_queue("manager").empty()
            assert router._bus.get_queue("channel-web").empty()
        finally:
            router._running = False
            loop_task.cancel()
            await asyncio.gather(loop_task, return_exceptions=True)

    run_db(run, monkeypatch, timeout=20)
