"""A Planner's token stops working before its task shows as completed or failed (no window after the status)."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents.ops.planner import PlannerOps
from looper.agents.tiers import planner

ENDINGS = ("completed", "failed")


@pytest.mark.parametrize("ending", ENDINGS)
def test_the_token_is_dead_when_the_terminal_status_is_written(tmp_path, monkeypatch, ending) -> None:
    import asyncio

    ops = PlannerOps(SimpleNamespace(bus=None, task_router=None, worker_pool=None), url="http://x")
    agent = planner.PlannerAgent(task_id="t1", runtime_root=tmp_path, ops=ops)
    agent._bus = SimpleNamespace(publish=AsyncMock())
    agent._save = AsyncMock()
    agent._activity = AsyncMock()
    agent._remove_workspaces = AsyncMock()
    agent._process_record = AsyncMock(return_value=None)
    agent._token = ops.issue("t1")
    header = f"Bearer {agent._token}"
    assert ops.authorized(header)
    seen: list[tuple[str, bool]] = []

    async def closeout(plan, ended):
        assert ops.authorized(header)  # the closeout still runs on the token
    agent._vault_closeout = closeout

    async def phase(task_id, status):
        seen.append((status, ops.authorized(header)))
    monkeypatch.setattr(planner, "update_task_phase", phase)
    steps = [planner.PlanStep("step-1", 1, "Do it.", key="s1", status="verified",
                              result={"status": "completed", "summary": "done"})]
    plan = planner.TaskPlan("plan-1", "goal-1", "Do it.", "work", steps=steps, final_summary="done")
    if ending == "completed":
        asyncio.run(agent._complete_plan(plan))
    else:
        steps[0].status, steps[0].result = "failed", {"status": "failed", "error": "no"}
        asyncio.run(agent._fail_plan(plan, reason="no"))
    assert seen == [(ending, False)]
