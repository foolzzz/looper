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
    launch = Launch(AgentSettings(), role=module.AgentType.PLANNER)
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
