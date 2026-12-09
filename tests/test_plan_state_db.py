"""A task's plan and the agents' Claude sessions in a real PostgreSQL.

The Planner saves its plan row by row and a Planner started later reads it
back; the Manager's and the Planner's sessions live in ``agent_sessions``;
the server resumes the tasks it left running with a live plan. Runs only when
LOOPER_TEST_DATABASE_URL points at a disposable database.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from looper.agents.run_usage import Usage
from looper.agents.tiers.planner import PlannerAgent, PlanStep, TaskPlan
from tests.db_support import DSN, run_db

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")


async def _task(pool: Any, task_id: str = "task-a", *, status: str = "running") -> str:
    from looper.db import projects, tasks

    project = await projects.create_project(name=f"calc-{task_id}", work_dir="/w", pool=pool)
    await tasks.create_task(task_id=task_id, requirement="build calc", goal_id="g1", project_id=project["id"],
                            work_dir="/w", correlation_id="corr-1", status=status, pool=pool)
    return project["id"]


def _plan() -> TaskPlan:
    plan = TaskPlan(plan_id="plan-1", goal_id="g1", requirement="build calc", work_dir="/w", status="executing",
                    correlation_id="corr-1", origin_channel_id="channel-web", session_id="sess-p",
                    session_totals=Usage(cost_usd=0.75, input_tokens=12))
    plan.steps = [
        PlanStep(step_id="step-1", index=0, instruction="do s1", key="s1", status="verified",
                 acceptance_criteria=["s1 works"], worker_id="worker-1", result={"status": "completed",
                                                                                "summary": "did s1"}),
        PlanStep(step_id="step-2", index=1, instruction="do s2", key="s2", status="dispatched", review=True,
                 depends_on=["step-1"], worker_id="worker-3", retries=1, feedback=["fix the parser"],
                 missed_messages=["also add tests"], target_files=["calc.py"],
                 started_at=datetime(2026, 10, 17, 8, 0, 5, 123456, tzinfo=timezone.utc)),
    ]
    return plan


def test_a_restarted_planner_reads_back_its_plan_and_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every field the Planner decides with comes back, from rows written one change at a time."""
    from looper.db import tasks

    async def test(pool: Any) -> None:
        project_id = await _task(pool)
        first = PlannerAgent(task_id="task-a", runtime_root=tmp_path)
        saved = _plan()
        await first._save(saved, *saved.steps, plan_row=True)
        await first._save_session(saved)
        # A later change writes only its step's row.
        saved.steps[0].reviewer_id = "reviewer-9"
        await first._save(saved, saved.steps[0])

        second = PlannerAgent(task_id="task-a", runtime_root=tmp_path)
        await second._load_plan()
        loaded = second._plan
        assert loaded is not None
        assert (loaded.plan_id, loaded.status, loaded.requirement, loaded.work_dir, loaded.goal_id) == (
            "plan-1", "executing", "build calc", "/w", "g1")
        assert (loaded.correlation_id, loaded.origin_channel_id, loaded.project_id) == (
            "corr-1", "channel-web", project_id)
        assert (loaded.session_id, loaded.session_totals) == ("sess-p", Usage(cost_usd=0.75, input_tokens=12))
        assert loaded.steps == saved.steps

        # A plan that ended is not read back as live, and the dashboard reads the same rows.
        saved.status = "completed"
        await first._save(saved, plan_row=True)
        third = PlannerAgent(task_id="task-a", runtime_root=tmp_path)
        await third._load_plan()
        assert third._plan is None
        detail = await tasks.get_task_with_steps("task-a", pool=pool)
        assert [(s["step_key"], s["status"], s["retries"]) for s in detail["steps"]] == [
            ("s1", "verified", 0), ("s2", "dispatched", 1)]
        assert not (tmp_path / ".local").exists()  # no plan file

    run_db(test, monkeypatch)


def test_resumable_tasks_and_restart_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    """At server start a running task with a live plan is resumed (one whose user gate waits, and one a wait holds,
    too), a started one without a Planner yet (``pending``) started, any other running one stopped; a new start
    drops the plan."""
    from looper.agents.serve import carry_on_tasks, tasks_left_running
    from looper.db import agent_sessions, plans, tasks

    async def test(pool: Any) -> None:
        for task_id, status, plan_status in (("task-live", "running", "executing"),
                                             ("task-review", "running", "verifying"),
                                             ("task-verifying", "verifying", "executing"),
                                             ("task-ended", "running", "failed"),
                                             ("task-stopped", "stopped", "executing"),
                                             ("task-unplanned", "running", None),
                                             ("task-planning", "planning", "planning"),
                                             ("task-no-plan-row", "planning", None),
                                             ("task-gated", "waiting_user", "executing"),
                                             # A wait holds it and its plan is still live, so a start resumes it.
                                             ("task-waits", "waiting", "executing"),
                                             # Held back for room under its project's old Planner limit: a start,
                                             # and a continued restart that kept its (ended) plan.
                                             ("task-waiting", "pending", None),
                                             ("task-restarting", "pending", "failed")):
            await _task(pool, task_id, status=status)
            if plan_status:
                await plans.save(task_id, plan={"plan_id": f"plan-{task_id}", "status": plan_status},
                                 steps=[{"id": f"step-{task_id}", "index": 0, "instruction": "x"}], pool=pool)
                await agent_sessions.save_session(f"planner-{task_id}", "sess", {"cost_usd": 0.1}, pool=pool)
        left = await tasks_left_running(pool)
        # A task the Planner left in one of its own statuses counts as running too, and so does one whose user gate
        # waits for the user, and one a wait holds.
        assert left.resumable == ["task-live", "task-review", "task-verifying", "task-gated", "task-waits"]
        assert left.starting == ["task-waiting", "task-restarting"]
        statuses = {t["id"]: t["status"] for t in await tasks.list_tasks(pool=pool)}
        assert statuses == {"task-live": "running", "task-review": "running", "task-verifying": "verifying",
                            "task-ended": "stopped", "task-stopped": "stopped", "task-unplanned": "stopped",
                            "task-planning": "stopped", "task-no-plan-row": "stopped", "task-gated": "waiting_user", "task-waits": "waiting",
                            "task-waiting": "pending", "task-restarting": "pending"}
        # Once the agents are up, the TaskRouter resumes the one and starts the other.
        called: list[tuple[str, list[str]]] = []

        class Router:
            async def resume_tasks(self, task_ids: list[str]) -> None:
                called.append(("resume", task_ids))

            async def start_tasks(self, task_ids: list[str]) -> None:
                called.append(("start", task_ids))

        await carry_on_tasks(Router(), left)  # type: ignore[arg-type]
        assert called == [("resume", left.resumable), ("start", left.starting)]

        # Continuing keeps the plan and the session; starting anew and deleting drop them.
        await tasks.reset_task_for_restart("task-live", keep_steps=True, pool=pool)
        assert await plans.load("task-live", pool=pool) is not None
        assert await agent_sessions.get_session("planner-task-live", pool=pool) is not None
        await tasks.reset_task_for_restart("task-review", pool=pool)
        await tasks.delete_task("task-ended", pool=pool)
        for task_id in ("task-review", "task-ended"):
            assert await plans.load(task_id, pool=pool) is None
            assert await agent_sessions.get_session(f"planner-{task_id}", pool=pool) is None

    run_db(test, monkeypatch)


def test_resumable_planning_tasks_cover_budget_holds_and_pre_plan_spawns(monkeypatch: pytest.MonkeyPatch) -> None:
    """A planning task waiting on budget, a pending cost hold, or a pre-plan active agent_spawn survives restart."""
    from looper.db import plans, tasks

    async def test(pool: Any) -> None:
        cases = (
            ("task-awaiting-budget", "awaiting_budget"),
            ("task-cost-hold", "planning"),
            ("task-resolved-hold", "planning"),
            ("task-open-spawn", "planning"),
            ("task-finished-spawn", "planning"),
            ("task-step-spawn", "planning"),
            ("task-plain-planning", "planning"),
        )
        for task_id, status in cases:
            await _task(pool, task_id, status=status)
            await plans.save(task_id, plan={"plan_id": f"plan-{task_id}", "status": "planning"}, pool=pool)
        await plans.save(
            "task-step-spawn",
            plan={"plan_id": "plan-task-step-spawn", "status": "planning"},
            steps=[{"id": "step-1", "index": 0, "instruction": "x"}],
            pool=pool,
        )
        await pool.execute(
            "INSERT INTO cost_holds (scope, scope_ref, currency, limit_usd, spent_usd, reason, state, task_ids) "
            "VALUES ('task', 'task-cost-hold', 'provider_priced_usd', 1.0, 1.0, 'budget', 'pending', ARRAY['task-cost-hold'])"
        )
        await pool.execute(
            "INSERT INTO cost_holds (scope, scope_ref, currency, limit_usd, spent_usd, reason, state, task_ids) "
            "VALUES ('task', 'task-resolved-hold', 'provider_priced_usd', 1.0, 1.0, 'budget', 'continued', ARRAY['task-resolved-hold'])"
        )
        await pool.execute(
            "INSERT INTO agent_spawns (task_id, step_id, kind, brief, inputs, budget_usd, state) "
            "VALUES ('task-open-spawn', NULL, 'advisor', '{}'::jsonb, '{}'::jsonb, 1.0, 'asking')"
        )
        await pool.execute(
            "INSERT INTO agent_spawns (task_id, step_id, kind, brief, inputs, budget_usd, state, finished_at) "
            "VALUES ('task-finished-spawn', NULL, 'advisor', '{}'::jsonb, '{}'::jsonb, 1.0, 'failed', now())"
        )
        await pool.execute(
            "INSERT INTO agent_spawns (task_id, step_id, kind, brief, inputs, budget_usd, state) "
            "VALUES ('task-step-spawn', 'step-1', 'advisor', '{}'::jsonb, '{}'::jsonb, 1.0, 'asking')"
        )

        resumable = await plans.resumable_task_ids(tasks.ACTIVE_STATUSES, pool=pool)
        assert resumable == ["task-awaiting-budget", "task-cost-hold", "task-open-spawn"]

    run_db(test, monkeypatch)


# --- The one-time import of the state files ---

def test_a_manager_session_dropped_with_new_stays_clean_after_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """/new drops the Manager's session with ``clean_start``, so a Manager started later begins without a resume
    brief; the reset is a run under the session it ended."""
    from looper.agents.bus import MessageBus
    from looper.agents.tiers.manager import ManagerAgent, ManagerConfig
    from looper.db import agent_sessions, llm_records
    from tests.test_manager_new_session import _web

    async def test(pool: Any) -> None:
        await agent_sessions.save_session("manager", "sess-old", {"cost_usd": 1.0}, runtime_type="claude-code",
                                          pool=pool)
        first = ManagerAgent(config=ManagerConfig(work_dir=tmp_path), runtime_root=tmp_path)
        first._bus = MessageBus(runtime_root=tmp_path)
        await first._handle(_web("/new"))
        saved = await agent_sessions.get_session("manager", pool=pool)
        assert saved is not None and (saved["session_id"], saved["clean_start"]) == (None, True)
        assert saved["selected_profile_id"] is None
        later = ManagerAgent(config=ManagerConfig(work_dir=tmp_path), runtime_root=tmp_path)  # after a restart
        await later._load_session_state()
        assert (later._sessions["main"].session_id, later._clean_start) == (None, True)
        (reset,) = await llm_records.list_records(agent_id="manager", pool=pool)
        assert (reset["session_id"], reset["status"], reset["cost_usd"]) == ("sess-old", "completed", 0.0)
        assert reset["metadata"]["session_reset"] == {"channel": "web", "sender": None, "chat": "session-a",
                                                      "group": False, "previous_session_id": "sess-old",
                                                      "selected_profile_id": None}  # /new clears the choice

    run_db(test, monkeypatch)
