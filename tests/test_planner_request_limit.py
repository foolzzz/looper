"""A Planner turn that stops at its model-request limit is continued, not failed (the limit is the role's max_turns)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from looper.agents.agent_settings import AgentSettings, Launch
from looper.agents.claude_cli import ResidentTurn
from looper.agents.run_usage import Usage
from looper.agents.tiers import planner as module
from looper.agents.tiers.planner import PlannerAgent, PlannerTurnError, REQUEST_LIMIT_CONTINUATIONS
from looper.agents.tiers.planner_protocol import TurnKind
from tests.launch_test_support import launch_use_id

CAPPED = {"subtype": "error_max_turns", "is_error": True}


async def _exchange(agent, tmp_path, runtime_caps: bool, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    agent._plan = module.TaskPlan("plan", "goal", "Plan it", str(tmp_path))
    agent._token = "token"
    agent._turn_read_only = False
    agent._ops = SimpleNamespace(begin_turn=Mock(), end_turn=Mock())
    agent._claude = SimpleNamespace(set_turn_tools=Mock(), set_turn_budget=Mock(), totals=Usage(), started=False,
                                    pid=None, run_turn=AsyncMock(return_value=ResidentTurn(dict(CAPPED))))
    launch = Launch(AgentSettings(), role=module.AgentType.PLANNER, use_id=launch_use_id(module.AgentType.PLANNER))
    monkeypatch.setattr(launch.runtime, "caps_turn_requests", runtime_caps, raising=False)
    process = module._Process([], None, module.SystemPrompt("Plan it"), launch)
    return await agent._exchange("Plan it", process, 2)


@pytest.mark.parametrize("runtime_caps", [True, False])
def test_a_turn_at_the_request_limit_is_marked_only_where_the_runtime_applies_it(
        agent_db, monkeypatch, tmp_path, runtime_caps):
    agent = PlannerAgent(task_id="limit-task", runtime_root=tmp_path)
    monkeypatch.setattr(agent, "_read_execution", AsyncMock(return_value=module.ProjectExecution()))
    monkeypatch.setattr(module, "load_agent_settings", AsyncMock(return_value=AgentSettings()))

    with pytest.raises(PlannerTurnError) as raised:
        asyncio.run(_exchange(agent, tmp_path, runtime_caps, monkeypatch))
    assert raised.value.request_limit is runtime_caps  # Claude Code's --max-turns stays the failure it was


def _agent(tmp_path, monkeypatch, replies):
    """A Planner whose ``run`` answers from ``replies``: an exception is raised, a string is the turn's reply."""
    agent = PlannerAgent(task_id="limit-task", runtime_root=tmp_path)
    agent._plan = module.TaskPlan("plan", "goal", "Plan it", str(tmp_path))
    for name in ("_wait_network", "_read_run_deadline", "_read_roles", "_activity"):
        monkeypatch.setattr(agent, name, AsyncMock())
    sent: list[str] = []

    async def run(text: str) -> str:
        sent.append(text)
        reply = replies[len(sent) - 1]
        if isinstance(reply, Exception):
            raise reply
        return reply

    return agent, run, sent


def _capped() -> PlannerTurnError:
    return PlannerTurnError("DSH turn did not succeed: runner reached its request limit", request_limit=True)


def test_a_planning_turn_that_hits_the_limit_continues_and_the_task_does_not_fail(agent_db, monkeypatch, tmp_path):
    agent, run, sent = _agent(tmp_path, monkeypatch, [_capped(), _capped(), "the plan"])
    reply = asyncio.run(agent._ask(TurnKind.PLAN, "Plan it", lambda text: text, run=run))
    assert reply == "the plan" and len(sent) == 3
    assert sent[0] == "Plan it"
    assert all("model-request limit" in text and "Continue" in text and text.startswith("[PLAN]") for text in sent[1:])
    notes = [call.args[1] for call in agent._activity.await_args_list]
    assert len(notes) == 2 and "(2/3)" in notes[1]  # operator-visible, never a silent loop


def test_the_continuations_are_bounded_and_the_failure_says_so(agent_db, monkeypatch, tmp_path):
    assert REQUEST_LIMIT_CONTINUATIONS == 3
    agent, run, sent = _agent(tmp_path, monkeypatch, [_capped()] * 10)
    with pytest.raises(PlannerTurnError, match="still at the limit after 3 continuation turns") as raised:
        asyncio.run(agent._ask(TurnKind.PLAN, "Plan it", lambda text: text, run=run))
    assert len(sent) == 1 + REQUEST_LIMIT_CONTINUATIONS and raised.value.request_limit


def test_another_failure_is_not_continued(agent_db, monkeypatch, tmp_path):
    agent, run, sent = _agent(tmp_path, monkeypatch, [PlannerTurnError("DSH turn did not succeed: HTTP 500")])
    with pytest.raises(PlannerTurnError, match="HTTP 500"):
        asyncio.run(agent._ask(TurnKind.PLAN, "Plan it", lambda text: text, run=run))
    assert len(sent) == 1


# --- Planning that stays at the limit stops the task; a restart continues it ---

from looper.agents.message import (  # noqa: E402
    TASK_ROUTER_ADDRESS, MessageEnvelope, MessageType, RestartMode, planner_address,
)
from looper.agents.tiers.planner import CONTINUE_PLANNING  # noqa: E402
from tests.test_planner_agent import WORK_OK, activity, decide, drive, plan, step  # noqa: E402

PAUSED = "Planning paused at the Planner's model-request limit"


def _capping(agent: PlannerAgent, monkeypatch, times: int) -> list[str]:
    """The Planner's first ``times`` turns stop at the request limit; later ones run on its Claude."""
    real, sent = agent._turn, []

    async def turn(text: str, *args, **kwargs) -> str:
        sent.append(text)
        if len(sent) <= times:
            raise _capped()
        return await real(text, *args, **kwargs)

    monkeypatch.setattr(agent, "_turn", turn)
    return sent


def _stops(h) -> list[MessageEnvelope]:
    return [e for e in h.stops if e.message_type is MessageType.TASK_STOP]


def _stopped_at_the_limit(claude, monkeypatch, agent_db):
    """Start a task whose planning turns all stop at the limit, then wait for the Planner to stop it."""
    async def scenario(h) -> None:
        h.stops = []
        h.bus.subscribe_topic(MessageType.TASK_STOP, h.stops.append)
        _capping(h.planner, monkeypatch, 100)
        await h.start()
        await h.until(lambda: _stops(h))
        await asyncio.sleep(0.05)  # nothing else follows the stop

    return drive(claude, lambda e: WORK_OK, scenario)


def test_planning_that_stays_at_the_limit_stops_the_task_once_instead_of_failing_it(
        planner_claude, agent_db, monkeypatch):
    h = _stopped_at_the_limit(planner_claude(), monkeypatch, agent_db)

    assert h.final() is None  # neither failed nor completed
    (stop,) = _stops(h)
    assert stop.source == planner_address("t1") and stop.target == TASK_ROUTER_ADDRESS
    assert stop.payload["fail_kind"] == "planner_request_cap" and PAUSED in stop.payload["stop_note"]
    assert "max_turns" in stop.payload["stop_note"] and "Start the task again" in stop.payload["stop_note"]
    notices = [e for e in h.statuses if e.message_type is MessageType.GOAL_STATUS and PAUSED in e.payload["summary"]]
    assert len(notices) == 1 and notices[0].payload["status"] == "planning"  # told once, as progress
    assert ("t1", "failed") not in [c.args for c in agent_db.update_task_phase.await_args_list]
    assert not any(line.startswith("Task failed") for line in activity(agent_db))
    continued = [line for line in activity(agent_db) if "Planner continues it" in line]
    assert len(continued) == REQUEST_LIMIT_CONTINUATIONS  # the 4th time at the limit stops instead


def test_a_restart_continues_planning_in_its_session_with_new_continuations(planner_claude, agent_db, monkeypatch):
    claude = planner_claude(plan(step("s1")), decide("accept"))
    turns: list[list[str]] = []

    async def scenario(h) -> None:
        h.stops = []
        h.bus.subscribe_topic(MessageType.TASK_STOP, h.stops.append)
        _capping(h.planner, monkeypatch, 100)
        await h.start()
        await h.until(lambda: _stops(h))
        await h.planner.stop()
        agent_db.store.tasks["t1"] = {"requirement": "build the calc package", "work_dir": str(h.work_dir), "run_no": 1}
        h.planner = PlannerAgent(task_id="t1", runtime_root=h.work_dir.parent, claude_bin=claude.bin)
        turns.append(_capping(h.planner, monkeypatch, REQUEST_LIMIT_CONTINUATIONS))  # all of a fresh budget
        await h.planner.start(h.bus, run_no=1)
        await h.bus.publish(MessageEnvelope.create(
            source=TASK_ROUTER_ADDRESS, target=h.planner.agent_address, message_type=MessageType.TASK_REQUEST,
            payload={"requirement": "build the calc package", "goal_id": "g1", "work_dir": str(h.work_dir),
                     "project_id": "proj-1", "restart": RestartMode.CONTINUE.value, "ended": "stopped",
                     "fail_kind": "planner_request_cap"},
            correlation_id="corr-1"))
        await h.finished()

    h = drive(claude, lambda e: WORK_OK, scenario)

    assert h.final().payload["status"] == "completed"
    assert len(_stops(h)) == 1
    # Its first turn continues the planning; its continuations start again from none (the old ones are spent).
    (sent,) = turns
    assert sent[0].startswith("[PLAN]") and CONTINUE_PLANNING in sent[0]
    assert all("stopped at its model-request limit" in text for text in sent[1:1 + REQUEST_LIMIT_CONTINUATIONS])
    assert claude.turns()[0]["text"] == sent[REQUEST_LIMIT_CONTINUATIONS]
    lines = activity(agent_db)
    assert any("Planner continues planning where the model-request limit stopped it" in line for line in lines)
    assert not any("planning anew" in line for line in lines)


def test_a_restart_of_a_task_stopped_otherwise_plans_anew_as_before(planner_claude, agent_db, monkeypatch):
    claude = planner_claude(plan(step("s1")), decide("accept"))

    async def scenario(h) -> None:
        h.stops = []
        h.bus.subscribe_topic(MessageType.TASK_STOP, h.stops.append)
        _capping(h.planner, monkeypatch, 100)
        await h.start()
        await h.until(lambda: _stops(h))
        await h.planner.stop()
        agent_db.store.tasks["t1"] = {"requirement": "build the calc package", "work_dir": str(h.work_dir), "run_no": 1}
        h.planner = PlannerAgent(task_id="t1", runtime_root=h.work_dir.parent, claude_bin=claude.bin)
        await h.planner.start(h.bus, run_no=1)
        await h.bus.publish(MessageEnvelope.create(
            source=TASK_ROUTER_ADDRESS, target=h.planner.agent_address, message_type=MessageType.TASK_REQUEST,
            payload={"requirement": "build the calc package", "goal_id": "g1", "work_dir": str(h.work_dir),
                     "project_id": "proj-1", "restart": RestartMode.CONTINUE.value, "ended": "stopped"},
            correlation_id="corr-1"))
        await h.finished()

    h = drive(claude, lambda e: WORK_OK, scenario)

    assert h.final().payload["status"] == "completed"
    first = claude.turns()[0]["text"]
    assert first.startswith("[PLAN]") and CONTINUE_PLANNING not in first
    assert any("Restarted without a saved plan to continue from: planning anew" in line
               for line in activity(agent_db))
