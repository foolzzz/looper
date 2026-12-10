"""A Planner's token stops working no later than the moment its task shows as ended, on every path that ends it
(completed, failed, stopped, cancelled, a resume that cannot read its plan, deleted), and every tool call of an
ended task's token is refused whatever order its ending ran in. Once the token is revoked, the task still ends
when a later step of the ending fails. No database and no sleeps: the writes that show the task as ended are
stand-ins that record whether the token still worked when they ran."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents.message import TASK_ROUTER_ADDRESS, MessageEnvelope, MessageType, planner_address
from looper.agents.ops import planner as planner_ops
from looper.agents.ops import room as room_tools, subagents as subagent_tools, vault as vault_tools
from looper.agents.ops.planner import PlannerOps
from looper.agents.tiers import planner
from looper.agents.tiers.task import Task, TaskRouter

ENDINGS = ("completed", "failed")
# The statuses of a task that has ended, and None: its row was deleted.
ENDED = ("completed", "failed", "stopped", "cancelled", None)


def _ops() -> PlannerOps:
    return PlannerOps(SimpleNamespace(bus=None, task_router=None, worker_pool=None), url="http://x")


def _agent(tmp_path: Path, ops: PlannerOps) -> planner.PlannerAgent:
    agent = planner.PlannerAgent(task_id="t1", runtime_root=tmp_path, ops=ops)
    agent._run_no = 1
    agent._bus = SimpleNamespace(publish=AsyncMock())
    agent._save = AsyncMock()
    agent._activity = AsyncMock()
    agent._remove_workspaces = AsyncMock()
    agent._process_record = AsyncMock(return_value=None)
    agent._token = ops.issue("t1")
    return agent


def _plan(ending: str) -> planner.TaskPlan:
    status, result = (("verified", {"status": "completed", "summary": "done"}) if ending == "completed" else
                      ("failed", {"status": "failed", "error": "no"}))
    steps = [planner.PlanStep("step-1", 1, "Do it.", key="s1", status=status, result=result)]
    return planner.TaskPlan("plan-1", "goal-1", "Do it.", "work", steps=steps, final_summary="done")


async def _end(agent: planner.PlannerAgent, plan: planner.TaskPlan, ending: str) -> None:
    if ending == "completed":
        await agent._complete_plan(plan)
    else:
        await agent._fail_plan(plan, reason="no")


# --- The Planner's own endings ---


@pytest.mark.parametrize("ending", ENDINGS)
def test_the_token_is_dead_when_the_terminal_status_is_written(tmp_path, monkeypatch, ending) -> None:
    ops = _ops()
    agent = _agent(tmp_path, ops)
    header = f"Bearer {agent._token}"
    assert ops.authorized(header)
    seen: list[tuple[str, bool]] = []

    async def closeout(plan, ended):
        assert ops.authorized(header)  # the closeout still runs on the token
    agent._vault_closeout = closeout

    async def phase(task_id, status, **kwargs):
        seen.append((status, ops.authorized(header)))
        return True

    async def settle(task_id, **kwargs):
        seen.append(("completed", ops.authorized(header)))
        return True

    monkeypatch.setattr(planner, "update_task_phase", phase)
    monkeypatch.setattr(planner, "settle_completion", settle)
    asyncio.run(_end(agent, _plan(ending), ending))
    assert seen == [(ending, False)]


def test_a_resume_that_cannot_read_its_plan_revokes_before_it_reports_failed(tmp_path) -> None:
    ops = _ops()
    agent = _agent(tmp_path, ops)
    header = f"Bearer {agent._token}"
    sent: list[tuple[str, bool]] = []

    async def publish(envelope):
        sent.append((envelope.payload["status"], ops.authorized(header)))
    agent._bus = SimpleNamespace(publish=publish)
    agent._plan = None
    asyncio.run(agent._resume(MessageEnvelope.create(
        source=TASK_ROUTER_ADDRESS, target=planner_address("t1"), message_type=MessageType.TASK_RESUME,
        payload={"task_id": "t1"})))
    assert sent == [("failed", False)]


@pytest.mark.parametrize("broken", ["phase", "summary"])
@pytest.mark.parametrize("ending", ENDINGS)
def test_a_step_that_fails_after_the_revoke_still_ends_the_task(tmp_path, monkeypatch, ending, broken) -> None:
    """The token is gone, so the Planner can do nothing more: the router still gets the final status."""
    ops = _ops()
    agent = _agent(tmp_path, ops)
    header = f"Bearer {agent._token}"
    agent._vault_closeout = AsyncMock()
    sent: list[tuple[dict[str, Any], bool]] = []

    async def publish(envelope):
        sent.append((dict(envelope.payload), ops.authorized(header)))
    agent._bus = SimpleNamespace(publish=publish)

    async def phase(task_id, status, **kwargs):
        if broken == "phase":
            raise ConnectionError("the database is down")
        return True

    async def settle(task_id, **kwargs):
        if broken == "phase":
            raise ConnectionError("the database is down")
        return True

    monkeypatch.setattr(planner, "update_task_phase", phase)
    monkeypatch.setattr(planner, "settle_completion", settle)
    if broken == "summary":
        agent._advisor_summary = AsyncMock(side_effect=RuntimeError("cannot read the consults"))
    asyncio.run(_end(agent, _plan(ending), ending))
    [(payload, token_works)] = sent
    # An uncommitted completed settlement must never publish ``completed``; it falls back to ``failed``.
    expected_status = "failed"
    assert payload["status"] == expected_status and payload["task_id"] == "t1" and token_works is False
    error = "ConnectionError" if broken == "phase" else "RuntimeError"
    assert f"could not finish writing the task's ending ({error})" in payload["summary"]
    if ending == "failed":
        assert payload["summary"].startswith("no\n\n")
        assert payload["outcome_failure_kind"] == "steps_failed" and payload["fail_kind"] is None


# --- The TaskRouter's endings: stop, cancel and every final status it writes ---


def _router(tmp_path: Path, planner_stop: AsyncMock | None = None) -> tuple[TaskRouter, PlannerOps, str]:
    router = TaskRouter(runtime_root=tmp_path)
    router._bus = SimpleNamespace(publish=AsyncMock())
    ops = router.planner_ops = _ops()
    router._tasks = {"t1": Task(task_id="t1", requirement="r", goal_id="g1", work_dir="", project_id="proj-1",
                                status="running")}
    if planner_stop is not None:
        # A Planner whose own stop does not revoke: only the router's revoke can make the token dead.
        router._planners = {"t1": SimpleNamespace(agent_address=planner_address("t1"), stop=planner_stop,
                                                  agent_id="planner-t1")}
    return router, ops, f"Bearer {ops.issue('t1')}"


def _recording(agent_db: Any, ops: PlannerOps, header: str, *, fail: bool = False) -> list[tuple[str, bool]]:
    written: list[tuple[str, bool]] = []

    async def update(task_id, status, **fields):
        written.append((status, ops.authorized(header)))
        if fail:
            raise ConnectionError("the database is down")
        return True
    agent_db.update_task_status.side_effect = update
    return written


def test_a_stop_revokes_before_the_task_shows_as_stopped(tmp_path, agent_db) -> None:
    stop = AsyncMock()
    router, ops, header = _router(tmp_path, stop)
    written = _recording(agent_db, ops, header)
    asyncio.run(router._handle_stop(MessageEnvelope.create(
        source=TASK_ROUTER_ADDRESS, target=TASK_ROUTER_ADDRESS, message_type=MessageType.TASK_STOP,
        payload={"task_id": "t1"})))
    assert written and written[0] == ("stopped", False)
    stop.assert_awaited_once()


def test_a_stop_whose_status_write_fails_after_the_revoke_still_ends_the_task(tmp_path, agent_db) -> None:
    stop, ended = AsyncMock(), AsyncMock()
    router, ops, header = _router(tmp_path, stop)
    router._on_task_end = ended
    written = _recording(agent_db, ops, header, fail=True)
    asyncio.run(router._handle_stop(MessageEnvelope.create(
        source=TASK_ROUTER_ADDRESS, target=TASK_ROUTER_ADDRESS, message_type=MessageType.TASK_STOP,
        payload={"task_id": "t1"})))
    assert written[0] == ("stopped", False)
    stop.assert_awaited_once()  # the Planner is ended in this process, not at the next restart
    assert "t1" not in router._planners and router._tasks["t1"].status == "stopped"
    ended.assert_awaited_once_with("t1", "stopped")


def test_a_cancel_revokes_before_the_task_shows_as_cancelled(tmp_path, agent_db) -> None:
    router, ops, header = _router(tmp_path, AsyncMock())
    seen: list[tuple[str, bool]] = []
    task = router._tasks["t1"]

    async def publish(envelope):  # the cancel the Planner is sent; the task shows as cancelled from here on
        seen.append((task.status, ops.authorized(header)))
    router._bus = SimpleNamespace(publish=publish)
    written = _recording(agent_db, ops, header)
    asyncio.run(router._handle_cancel(MessageEnvelope.create(
        source=TASK_ROUTER_ADDRESS, target=TASK_ROUTER_ADDRESS, message_type=MessageType.TASK_CANCEL,
        payload={"task_id": "t1"})))
    assert seen == [("cancelled", False)]
    assert written and written[-1] == ("cancelled", False)


@pytest.mark.parametrize("ending", ENDINGS)
def test_the_router_revokes_the_token_after_accepting_completion(tmp_path, agent_db, ending) -> None:
    """Whoever sent it (the Planner, a resume that cannot read its plan, the router itself)."""
    router, ops, header = _router(tmp_path)
    written = _recording(agent_db, ops, header)
    asyncio.run(router._handle_planner_status(MessageEnvelope.create(
        source=planner_address("t1"), target=TASK_ROUTER_ADDRESS, message_type=MessageType.GOAL_STATUS,
        payload={"task_id": "t1", "run_no": 1, "status": ending, "summary": "done"})))
    assert written[0] == (ending, ending == "completed")
    assert not ops.authorized(header)


def test_a_progress_status_leaves_the_token_working(tmp_path, agent_db) -> None:
    router, ops, header = _router(tmp_path)
    _recording(agent_db, ops, header)
    asyncio.run(router._handle_planner_status(MessageEnvelope.create(
        source=planner_address("t1"), target=TASK_ROUTER_ADDRESS, message_type=MessageType.GOAL_STATUS,
        payload={"task_id": "t1", "status": "executing", "summary": "progress"})))
    assert ops.authorized(header)


# --- Every tool call of an ended task's token is refused, whatever the order ---


class _Writer:
    def __init__(self) -> None:
        self.data = b""

    def write(self, data: bytes) -> None:
        self.data += data

    async def drain(self) -> None:
        pass


def _tools_stand_ins(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ops: PlannerOps, *,
                     writable: tuple[str, ...] = ("notes",)) -> SimpleNamespace:
    """The room, the vault and the explorers as stand-ins that record what runs.

    ``writable`` is also the registered generated folder, so a running task's
    ``looper_vault_write`` of ``notes/build.md`` targets it. An empty tuple is a vault
    with no writable folder, and that write is refused.
    """
    from looper.agents import vault

    ran = SimpleNamespace(room=AsyncMock(return_value={"posted": 1}), vault=AsyncMock(return_value={"bytes": 1}),
                          explorers=AsyncMock(return_value={"status": "ok", "result": {}}))
    ops.room = SimpleNamespace(enabled=AsyncMock(return_value=True))
    monkeypatch.setattr(planner_ops, "run_room_tool", ran.room)
    monkeypatch.setattr(vault, "for_task", AsyncMock(return_value=(
        vault.VaultConfig(tmp_path, writable, None, generated=writable), "")))
    monkeypatch.setattr(vault_tools, "run_tool", ran.vault)
    monkeypatch.setattr(vault_tools, "note_refusal", AsyncMock())
    ops.subagents = SimpleNamespace(call=ran.explorers)
    monkeypatch.setattr(planner_ops, "_activity", AsyncMock())
    return ran


CALLS = (
    (room_tools.POST, {"kind": "info", "body": "the build is green"}),
    (room_tools.READ, {}),
    (vault_tools.WRITE, {"path": "notes/build.md", "content": "x", "reason": "keep it"}),
    (vault_tools.READ, {"path": "notes/build.md"}),
    (subagent_tools.SPAWN, {"brief": "look"}),
    (subagent_tools.WAIT, {}),
    ("looper_task_concurrency", {"limits": {"worker": 1}, "reason": "one database"}),
    ("looper_task_profiles", {}),
)


@pytest.mark.parametrize("status", ENDED)
@pytest.mark.parametrize(("name", "arguments"), CALLS, ids=[name for name, _ in CALLS])
def test_an_ended_tasks_token_is_refused_by_every_tool(tmp_path, monkeypatch, status, name, arguments) -> None:
    """Inside a turn Looper sent (writes allowed while the task runs), with the token still issued."""
    ops = _ops()
    ran = _tools_stand_ins(monkeypatch, tmp_path, ops)
    monkeypatch.setattr(planner_ops.db_tasks, "get_task",
                        AsyncMock(return_value=None if status is None else {"id": "t1", "status": status}))
    token = ops.issue("t1")
    ops.begin_turn(token)
    answer = asyncio.run(ops.call(f"Bearer {token}", name, arguments))
    assert answer["status"] == "error" and answer["error"]["code"] == "forbidden", answer
    assert "task t1 has ended" in answer["error"]["message"]
    assert not (ran.room.await_count or ran.vault.await_count or ran.explorers.await_count)
    assert not ops.authorized(f"Bearer {token}")  # and the token is dropped


@pytest.mark.parametrize(("name", "arguments"), CALLS[:6], ids=[name for name, _ in CALLS[:6]])
def test_a_running_tasks_token_reaches_the_tool(tmp_path, monkeypatch, name, arguments) -> None:
    """The control: the same calls run while the task runs."""
    ops = _ops()
    ran = _tools_stand_ins(monkeypatch, tmp_path, ops)
    monkeypatch.setattr(planner_ops.db_tasks, "get_task", AsyncMock(return_value={"id": "t1", "status": "executing"}))
    token = ops.issue("t1")
    ops.begin_turn(token)
    answer = asyncio.run(ops.call(f"Bearer {token}", name, arguments))
    assert answer["status"] == "ok", answer
    assert ran.room.await_count + ran.vault.await_count + ran.explorers.await_count == 1


def test_a_running_tasks_vault_write_is_refused_with_no_writable_folder(tmp_path, monkeypatch) -> None:
    """The same write is refused when the vault has no writable folder."""
    ops = _ops()
    ran = _tools_stand_ins(monkeypatch, tmp_path, ops, writable=())
    monkeypatch.setattr(planner_ops.db_tasks, "get_task", AsyncMock(return_value={"id": "t1", "status": "executing"}))
    token = ops.issue("t1")
    ops.begin_turn(token)
    name, arguments = next(pair for pair in CALLS if pair[0] == vault_tools.WRITE)
    answer = asyncio.run(ops.call(f"Bearer {token}", name, arguments))
    assert answer["status"] == "error" and answer["error"]["code"] == "forbidden", answer
    assert answer["error"]["message"] == "the knowledge vault is read only: no folder is writable"
    assert ran.vault.await_count == 0


@pytest.mark.parametrize("status", (*ENDED, "executing"))
def test_the_endpoint_answers_401_for_an_ended_tasks_token(monkeypatch, status) -> None:
    from looper.agents.http_server import AgentHTTPServer

    ops = _ops()
    monkeypatch.setattr(planner_ops.db_tasks, "get_task",
                        AsyncMock(return_value=None if status is None else {"id": "t1", "status": status}))
    monkeypatch.setattr(ops, "listing", AsyncMock(return_value=[]))
    monkeypatch.setattr(ops, "retry_safety", AsyncMock(return_value=None))
    token = ops.issue("t1")
    writer = _Writer()
    asyncio.run(AgentHTTPServer._handle_planner_api(SimpleNamespace(_planner_ops=ops), "GET", "/api/agent/v1/tools",
                                                    {"authorization": f"Bearer {token}"}, b"", writer))
    assert int(writer.data.split()[1]) == (200 if status == "executing" else 401)
