"""Planner escalation ladder wiring: deterministic progression on repeated failed required checks,
recording ``step_attempts.ladder_level``, and zero behavior change when the project's ladder switch is off."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import acceptance_decisions, acceptance_gate, advisor, attempts
from looper.agents.acceptance_checks import CommandCheck
from looper.agents.advice import AdviceResponse, AdviceStatus
from looper.agents.ladder import LadderLevel
from looper.agents.tiers.planner import PlanStep, PlannerAgent, TaskPlan
from looper.agents.tiers.planner_protocol import DecisionContext, ResultKind
from looper.db import agent_spawns, profile_registry, projects, step_attempts, step_check_runs, tasks
from looper.db.agent_spawns import SpawnState
from looper.db.step_check_runs import CheckState
from tests.db_support import DSN, run_db
from tests.test_advice import _request
from tests.test_planner_advisor import ADOPTION, ADVICE, FakeConsults
from tests.test_planner_agent import WORK_OK, Harness, _project, decide, drive, plan, reply, step


def _failed_run(step_id: str, attempt: int, *, check_id: str = "c1", run: int = 1,
                required: bool = True, check_type: str = "command") -> dict[str, Any]:
    return {
        "id": attempt * 10 + run,
        "task_id": "task-1",
        "step_id": step_id,
        "check_id": check_id,
        "attempt": attempt,
        "run": run,
        "criterion": 1,
        "type": check_type,
        "required": required,
        "state": "failed",
        "exit_code": 1,
        "error_kind": None,
        "output_tail": "AssertionError",
        "output_bytes": 14,
        "output_sha256": "abc",
        "artifacts": [],
        "protected_changed": [],
        "head_sha": "deadbeef",
        "content_sha": "cafebabe",
        "guarded": True,
    }


def _install_failing_check(monkeypatch: pytest.MonkeyPatch, history: list[dict[str, Any]],
                           *, check_id: str = "c1") -> None:
    check = CommandCheck(id=check_id, criterion=1, command="pytest", required=True)

    async def fake_decision_context(agent, current_plan, current_step, context):
        if not current_step.checks:
            current_step.checks = (check,)
        attempt_no = current_step.retries + 1
        if not any(r["attempt"] == attempt_no and r["check_id"] == check_id for r in history):
            history.append(_failed_run(current_step.step_id, attempt_no, check_id=check_id))
        current = [r for r in history if r["attempt"] == attempt_no]
        measured = acceptance_gate.gate(current_step.checks, current, ("deadbeef", "cafebabe"))
        return replace(context, evidence=measured)

    async def fake_list_runs(task_id: str, step_id: str | None = None, *, pool=None):
        return [r for r in history if step_id is None or r["step_id"] == step_id]

    monkeypatch.setattr(acceptance_decisions, "decision_context", fake_decision_context)
    monkeypatch.setattr(step_check_runs, "list_runs", fake_list_runs)


def _answered() -> advisor.Ended:
    return advisor.Ended(SpawnState.ANSWERED, response=AdviceResponse(AdviceStatus.ANSWERED, ADVICE))


def test_ladder_enabled_escalates_base_evidence_advisor_strong_handoff(
    planner_claude, agent_db, monkeypatch: pytest.MonkeyPatch, tmp_path,
):
    history: list[dict[str, Any]] = []
    _install_failing_check(monkeypatch, history)
    consults = FakeConsults(_answered())
    consults.install(monkeypatch)
    monkeypatch.setattr(agent_spawns, "latest_ladder_consult", AsyncMock(side_effect=lambda *a, **k: (
        {"id": 1, "state": SpawnState.ANSWERED.value} if consults.rounds >= 1 else None
    )))
    monkeypatch.setattr(profile_registry, "get_profile_id_by_name", AsyncMock(return_value="agent-strong-1"))

    recorded_levels: list[str | None] = []

    async def fake_dispatch_attempt(task_id, step_id, step_key, trigger=None, same_attempt=False, *,
                                    ladder_level=None, pool=None):
        recorded_levels.append(ladder_level)
        return len(recorded_levels)

    monkeypatch.setattr(attempts, "dispatch_attempt", fake_dispatch_attempt)
    monkeypatch.setattr(attempts, "latest_ladder_level", AsyncMock(side_effect=lambda *a, **k: (
        recorded_levels[-1] if recorded_levels else None
    )))

    # Planner turns:
    # 1) PLAN -> step s1
    # 2) Attempt 1 fails c1 -> deterministic EVIDENCE_RETRY (NO Planner turn!)
    # 3) Attempt 2 fails c1 -> deterministic ADVISOR(Source.LADDER) drafting turn -> advise
    # 4) Advisor answers -> adoption DECISION turn -> retry
    # 5) Attempt 3 fails c1 -> deterministic STRONG retry with ladder_profile_id (NO Planner turn!)
    # 6) Attempt 4 fails c1 -> deterministic HANDOFF user gate (NO Planner turn!)
    claude = planner_claude(
        plan(step("s1")),
        reply({"decision": "advise", "advice_request": _request(kind="diagnose")}),
        decide("retry", feedback="Apply advisor fix", advice_adoption=ADOPTION),
    )

    agent_db.get_task_project.return_value = {
        **_project(),
        "advisor": "on",
        "max_step_retries": 1,
        "acceptance_checks": "local",
        "ladder": "on",
        "ladder_repeat": 2,
        "ladder_strong_profile": "strong-worker",
    }

    async def run():
        h = Harness(tmp_path, claude, lambda env: WORK_OK)
        await h.start("Fix failing check")
        try:
            await h.until(lambda: (
                h.planner._plan is not None
                and any(s.gate is not None and s.status == "waiting_user" for s in h.planner._plan.steps)
            ))
            return h
        finally:
            await h.planner.stop()

    h = asyncio.run(run())
    assert recorded_levels == ["base", "evidence_retry", "advisor", "strong"]
    assert len(consults.opened) == 1
    assert consults.opened[0][0].source is advisor.Source.LADDER
    assert h.planner._plan.steps[0].ladder_level is LadderLevel.HANDOFF
    gates = [s for s in h.planner._plan.steps if s.gate is not None]
    assert len(gates) == 1
    assert gates[0].status == "waiting_user"
    assert "strong_profile_attempt_failed" in gates[0].gate.findings
    assert len(h.work_items) == 4
    assert [item.payload["attempt"] for item in h.work_items] == [1, 2, 3, 4]
    assert all("ladder_profile_id" not in item.payload for item in h.work_items[:3])
    assert h.work_items[3].payload.get("ladder_profile_id") == "agent-strong-1"


def test_ladder_enabled_unanswered_advisor_skips_directly_to_strong_then_handoff(
    planner_claude, agent_db, monkeypatch: pytest.MonkeyPatch, tmp_path,
):
    history: list[dict[str, Any]] = []
    _install_failing_check(monkeypatch, history)
    consults = FakeConsults(advisor.Ended(SpawnState.BLOCKED, failure="lint"))
    consults.install(monkeypatch)
    monkeypatch.setattr(agent_spawns, "latest_ladder_consult", AsyncMock(return_value=None))
    monkeypatch.setattr(profile_registry, "get_profile_id_by_name", AsyncMock(return_value="agent-strong-2"))

    recorded_levels: list[str | None] = []

    async def fake_dispatch_attempt(*args, ladder_level=None, **kwargs):
        recorded_levels.append(ladder_level)
        return len(recorded_levels)

    monkeypatch.setattr(attempts, "dispatch_attempt", fake_dispatch_attempt)
    monkeypatch.setattr(attempts, "latest_ladder_level", AsyncMock(side_effect=lambda *a, **k: (
        recorded_levels[-1] if recorded_levels else None
    )))

    claude = planner_claude(
        plan(step("s1")),
        reply({"decision": "advise", "advice_request": _request(kind="diagnose")}),
    )
    agent_db.get_task_project.return_value = {
        **_project(),
        "advisor": "on",
        "acceptance_checks": "local",
        "ladder": "on",
        "ladder_repeat": 2,
        "ladder_strong_profile": "strong-worker",
    }

    async def run():
        h = Harness(tmp_path, claude, lambda env: WORK_OK)
        await h.start("Handle blocked advisor")
        try:
            await h.until(lambda: (
                h.planner._plan is not None
                and any(s.gate is not None and s.status == "waiting_user" for s in h.planner._plan.steps)
            ))
            return h
        finally:
            await h.planner.stop()

    h = asyncio.run(run())
    assert recorded_levels == ["base", "evidence_retry", "strong"]
    assert consults.opened[0][0].source is advisor.Source.LADDER
    assert h.planner._plan.steps[0].ladder_level is LadderLevel.HANDOFF
    assert len(h.work_items) == 3
    assert h.work_items[2].payload.get("ladder_profile_id") == "agent-strong-2"


def test_ladder_off_keeps_classic_behavior_and_never_sets_ladder_level(
    planner_claude, agent_db, monkeypatch: pytest.MonkeyPatch,
):
    history: list[dict[str, Any]] = []
    _install_failing_check(monkeypatch, history)
    consults = FakeConsults(_answered())
    consults.install(monkeypatch)

    seen_ladder_levels: list[str | None] = []

    async def fake_dispatch_attempt(*args, ladder_level=None, **kwargs):
        seen_ladder_levels.append(ladder_level)
        return len(seen_ladder_levels)

    monkeypatch.setattr(attempts, "dispatch_attempt", fake_dispatch_attempt)

    # Classic Planner gets a DECISION turn after EVERY failed required check (no automatic ladder retry).
    claude = planner_claude(
        plan(step("s1")),
        decide("retry", feedback="Classic retry 1"),
        decide("fail", reason="Giving up in classic mode"),
    )
    agent_db.get_task_project.return_value = {
        **_project(), "advisor": "on", "max_step_retries": 2, "acceptance_checks": "local", "ladder": "off",
    }
    h = drive(claude, lambda envelope: WORK_OK)

    assert h.final().payload["status"] == "failed"
    assert len(h.work_items) == 2
    assert seen_ladder_levels == [None, None]
    assert consults.opened == []
    assert not any(s.gate is not None for s in h.planner._plan.steps)
    assert all("ladder_profile_id" not in item.payload for item in h.work_items)


@pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
def test_planner_ladder_records_step_attempts_and_persists_across_restart_db(
    monkeypatch: pytest.MonkeyPatch, tmp_path,
):
    async def run(pool):
        project = await projects.create_project(name="LadderDB", pool=pool)
        profile_name = await pool.fetchval("SELECT name FROM agent_profiles WHERE id = 'agent-claude-code-opus'")
        assert profile_name
        await projects.set_ladder_settings(
            project["id"], ladder="on", ladder_strong_profile=profile_name, ladder_repeat=2, pool=pool,
        )
        task_id = "task-ladder-db-1"
        await tasks.create_task(task_id=task_id, goal_id="goal-1", requirement="verify ladder db",
                                project_id=project["id"], pool=pool)
        step_id = "step-ladder-1"
        await pool.execute(
            "INSERT INTO task_steps (id, task_id, step_index, step_key, instruction, status) "
            "VALUES ($1, $2, 0, 's1', 'run checks', 'dispatched')",
            step_id, task_id,
        )

        # Open attempt 1 at base level and verify step_attempts.ladder_level is stored in PostgreSQL.
        a1 = await attempts.dispatch_attempt(task_id, step_id, "s1", ladder_level=LadderLevel.BASE.value)
        assert a1 is not None
        assert await pool.fetchval("SELECT ladder_level FROM step_attempts WHERE id = $1", a1) == "base"
        assert await attempts.latest_ladder_level(task_id, step_id) == "base"

        check_def = {"id": "c1", "criterion": 1, "type": "command", "required": True}
        r1 = await step_check_runs.create_run(task_id, step_id, check_def, attempt=1, pool=pool)
        await step_check_runs.finish_run(r1["id"], CheckState.FAILED, exit_code=1, pool=pool)

        # Build a Planner instance pointed at this task (simulating a fresh/restarted Planner).
        planner = PlannerAgent(task_id=task_id, runtime_root=tmp_path)
        from looper.agents.project_execution import ProjectExecution
        planner._execution = ProjectExecution.from_row(await projects.get_project(project["id"], pool=pool))
        assert planner._execution.ladder_on is True
        step_obj = PlanStep(
            step_id=step_id, index=0, instruction="run checks", key="s1",
            checks=(CommandCheck(id="c1", criterion=1, command="pytest", required=True),),
            retries=0,
        )
        assert await planner._current_ladder_level(step_obj) is LadderLevel.BASE

        # Attempt 2 opens at evidence_retry and records a second identical failure signature.
        await attempts.decide_attempt(a1, attempts.Decision.RETRY, failure_kind=attempts.FailureKind.CHECK_FAILED)
        a2 = await attempts.dispatch_attempt(task_id, step_id, "s1", ladder_level=LadderLevel.EVIDENCE_RETRY.value)
        assert a2 is not None
        assert await pool.fetchval("SELECT ladder_level FROM step_attempts WHERE id = $1", a2) == "evidence_retry"
        r2 = await step_check_runs.create_run(task_id, step_id, check_def, attempt=2, pool=pool)
        await step_check_runs.finish_run(r2["id"], CheckState.FAILED, exit_code=1, pool=pool)

        # Restarted Planner derives level and signature_counts purely from PostgreSQL rows.
        restarted = PlannerAgent(task_id=task_id, runtime_root=tmp_path)
        restarted._execution = planner._execution
        step_after_restart = PlanStep(
            step_id=step_id, index=0, instruction="run checks", key="s1",
            checks=step_obj.checks, retries=1,
        )
        assert await restarted._current_ladder_level(step_after_restart) is LadderLevel.EVIDENCE_RETRY
        sigs, counts = await restarted._ladder_signatures_and_counts(
            step_after_restart, DecisionContext("s1", ResultKind.WORK, True, False, 1, 3),
        )
        assert len(sigs) == 1 and counts[sigs[0]] == 2

        # Record a Source.LADDER advisor consult in agent_spawns and verify latest_ladder_consult reads it.
        spawn = await agent_spawns.create(
            kind="advisor", task_id=task_id, step_id=step_id, parent_record_id=None,
            brief={"task_id": task_id, "step_id": step_id, "attempt": 2, "source": "ladder"},
            inputs={}, budget_usd=1.0, pool=pool,
        )
        await agent_spawns.move(spawn["id"], SpawnState.LINTING, expect=SpawnState.DRAFTING, pool=pool)
        await agent_spawns.move(spawn["id"], SpawnState.ASKING, expect=SpawnState.LINTING, pool=pool)
        await agent_spawns.move(spawn["id"], SpawnState.ANSWERED, expect=SpawnState.ASKING, pool=pool)
        found = await agent_spawns.latest_ladder_consult(task_id, step_id, pool=pool)
        assert found is not None and found["id"] == spawn["id"] and found["state"] == "answered"
        assert await restarted._ladder_consult_state(step_after_restart) is not None
        assert await restarted._resolve_ladder_strong_profile() == "agent-claude-code-opus"

        # Ladder-off attempt leaves step_attempts.ladder_level NULL.
        task_off = "task-ladder-off-1"
        await tasks.create_task(task_id=task_off, goal_id="goal-2", requirement="classic",
                                project_id=project["id"], pool=pool)
        await pool.execute(
            "INSERT INTO task_steps (id, task_id, step_index, step_key, instruction, status) "
            "VALUES ('step-off-1', $1, 0, 's1', 'classic step', 'dispatched')",
            task_off,
        )
        a_off = await attempts.dispatch_attempt(task_off, "step-off-1", "s1")
        assert await pool.fetchval("SELECT ladder_level FROM step_attempts WHERE id = $1", a_off) is None

    run_db(run, monkeypatch)
