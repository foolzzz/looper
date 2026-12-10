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
    monkeypatch.setattr(PlannerAgent, "_validate_ladder_strong_profile", AsyncMock(return_value=True))
    decide_calls: list[tuple[Any, Any, Any]] = []
    monkeypatch.setattr(
        attempts, "decide_attempt",
        AsyncMock(side_effect=lambda aid, dec, **kw: decide_calls.append((aid, dec, kw.get("record_id")))),
    )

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
        "max_step_retries": 3,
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
    assert h.planner._plan.steps[0].status == "skipped"
    assert h.planner._idle_waiting(h.planner._plan) is True
    assert decide_calls[-1] == (4, attempts.Decision.REPLAN, None)
    # Deterministic ladder retry (attempt 1 -> EVIDENCE_RETRY, attempt 3 -> STRONG) and handoff (attempt 4)
    # never run a Planner decision turn and must always pass record_id=None.
    assert decide_calls[0] == (1, attempts.Decision.RETRY, None)
    assert decide_calls[2] == (3, attempts.Decision.RETRY, None)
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
    monkeypatch.setattr(PlannerAgent, "_validate_ladder_strong_profile", AsyncMock(return_value=True))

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
    assert h.planner._plan.steps[0].status == "skipped"
    assert len(h.work_items) == 3
    assert h.work_items[2].payload.get("ladder_profile_id") == "agent-strong-2"


def test_ladder_handoff_gate_close_settles_plan_and_restart_creates_no_duplicate_gate(
    planner_claude, agent_db, monkeypatch: pytest.MonkeyPatch, tmp_path,
):
    from looper.agents.ladder import FailureClass, FailureSignature, LadderTransition
    from looper.agents.user_gates import GateState

    history: list[dict[str, Any]] = []
    _install_failing_check(monkeypatch, history)
    monkeypatch.setattr(attempts, "dispatch_attempt", AsyncMock(side_effect=[1, 2]))
    monkeypatch.setattr(attempts, "latest_ladder_level", AsyncMock(side_effect=["base", "base", "evidence_retry", "evidence_retry"]))
    monkeypatch.setattr(attempts, "decide_attempt", AsyncMock())
    monkeypatch.setattr(agent_spawns, "latest_ladder_consult", AsyncMock(return_value=None))

    claude = planner_claude(plan(step("s1")))
    agent_db.get_task_project.return_value = {
        **_project(), "advisor": "off", "acceptance_checks": "local", "ladder": "on", "ladder_repeat": 2,
    }

    async def run():
        h = Harness(tmp_path, claude, lambda env: WORK_OK)
        await h.start("Handoff settle test")
        try:
            await h.until(lambda: (
                h.planner._plan is not None
                and any(s.gate is not None and s.status == "waiting_user" for s in h.planner._plan.steps)
            ))
            plan_obj = h.planner._plan
            assert plan_obj is not None
            work_step = plan_obj.steps[0]
            gate_step = next(s for s in plan_obj.steps if s.gate is not None)
            # Failed step is skipped (not stuck in "deciding"), so idle-stop is active.
            assert work_step.status == "skipped"
            assert h.planner._idle_waiting(plan_obj) is True

            # Closing the handoff gate lets _settle_plan settle the task cleanly without wedging.
            gate_step.gate.state = GateState.PASSED
            gate_step.status = "verified"
            plan_obj.final_summary = "Resolved via handoff gate"
            await h.planner._settle_plan(plan_obj)
            assert plan_obj.status == "completed"

            # Re-invoking _ladder_handoff_gate (e.g. after restart) MUST NOT create a duplicate gate.
            gate_count_before = sum(1 for s in plan_obj.steps if s.gate is not None)
            await h.planner._ladder_handoff_gate(
                plan_obj, work_step, DecisionContext("s1", ResultKind.WORK, False, False, 2, 3),
                (FailureSignature("c1", FailureClass.EXIT_NONZERO),),
                LadderTransition(LadderLevel.HANDOFF, "already_handed_off"),
            )
            assert sum(1 for s in plan_obj.steps if s.gate is not None) == gate_count_before
        finally:
            await h.planner.stop()

    asyncio.run(run())


@pytest.mark.parametrize("ineligible_kind", ["deleted", "project_disallowed", "acp", "non_worker", "plugin_room"])
def test_ladder_ineligible_strong_profile_hands_off_with_no_strong_profile(
    planner_claude, agent_db, monkeypatch: pytest.MonkeyPatch, tmp_path, ineligible_kind: str,
):
    from looper.agents import acp_guards, profile_registry as agent_profiles, projects as agent_projects
    from looper.agents.profile_registry import RegistryError

    history: list[dict[str, Any]] = []
    _install_failing_check(monkeypatch, history)
    consults = FakeConsults(advisor.Ended(SpawnState.BLOCKED, failure="lint"))
    consults.install(monkeypatch)
    monkeypatch.setattr(agent_spawns, "latest_ladder_consult", AsyncMock(return_value=None))
    monkeypatch.setattr(attempts, "dispatch_attempt", AsyncMock(side_effect=[1, 2]))
    monkeypatch.setattr(attempts, "latest_ladder_level", AsyncMock(side_effect=["base", "base", "evidence_retry", "evidence_retry"]))
    monkeypatch.setattr(attempts, "decide_attempt", AsyncMock())

    if ineligible_kind == "deleted":
        monkeypatch.setattr(profile_registry, "get_profile_id_by_name", AsyncMock(return_value=None))
    else:
        monkeypatch.setattr(profile_registry, "get_profile_id_by_name", AsyncMock(return_value="agent-bad"))
        monkeypatch.setattr(
            profile_registry, "get_profile",
            AsyncMock(side_effect=lambda pid, **kw: {"id": "agent-bad", "name": "bad"} if pid == "agent-bad" else None),
        )
        if ineligible_kind == "acp":
            monkeypatch.setattr(
                acp_guards, "refuse_profile",
                AsyncMock(side_effect=acp_guards.AcpSelectionError("ACP pilot cannot be selected")),
            )
        else:
            monkeypatch.setattr(acp_guards, "refuse_profile", AsyncMock(return_value=None))
            if ineligible_kind == "project_disallowed":
                monkeypatch.setattr(agent_projects, "choosable_profiles", AsyncMock(return_value=([{"id": "agent-other"}], True)))
            else:
                monkeypatch.setattr(agent_projects, "choosable_profiles", AsyncMock(return_value=([{"id": "agent-bad"}], False)))
                if ineligible_kind == "non_worker":
                    monkeypatch.setattr(
                        agent_profiles, "check_selection",
                        AsyncMock(side_effect=RegistryError("cannot run worker")),
                    )
                else:  # plugin_room
                    monkeypatch.setattr(agent_profiles, "check_selection", AsyncMock(return_value=None))
                    real_from_row = agent_profiles.ResolvedAgentProfile.from_row
                    monkeypatch.setattr(
                        agent_profiles.ResolvedAgentProfile, "from_row",
                        classmethod(lambda cls, r: r if r.get("id") == "agent-bad" else real_from_row(r)),
                    )
                    from looper.agents import agent_settings as agent_settings_mod
                    real_problem = agent_settings_mod.profile_problem
                    monkeypatch.setattr(
                        agent_settings_mod, "profile_problem",
                        lambda profile, role: None if isinstance(profile, dict) and profile.get("id") == "agent-bad"
                        else real_problem(profile, role),
                    )
                    monkeypatch.setattr(
                        agent_profiles, "check_plugin_room",
                        AsyncMock(side_effect=RegistryError("plugin profile refused with room on")),
                    )

    claude = planner_claude(
        plan(step("s1")),
        reply({"decision": "advise", "advice_request": _request(kind="diagnose")}),
    )
    agent_db.get_task_project.return_value = {
        **_project(), "advisor": "on", "acceptance_checks": "local", "ladder": "on",
        "ladder_repeat": 2, "ladder_strong_profile": "bad-strong",
    }

    async def run():
        h = Harness(tmp_path, claude, lambda env: WORK_OK)
        await h.start(f"Ineligible strong profile ({ineligible_kind})")
        try:
            await h.until(lambda: (
                h.planner._plan is not None
                and any(s.gate is not None and s.status == "waiting_user" for s in h.planner._plan.steps)
            ))
            return h
        finally:
            await h.planner.stop()

    h = asyncio.run(run())
    gates = [s for s in h.planner._plan.steps if s.gate is not None]
    assert len(gates) == 1
    assert "no_strong_profile" in gates[0].gate.findings
    assert len(h.work_items) == 2
    assert all("ladder_profile_id" not in item.payload for item in h.work_items)


def test_dispatch_step_revalidates_cached_strong_profile_on_restart(
    planner_claude, agent_db, monkeypatch: pytest.MonkeyPatch, tmp_path,
):
    from looper.agents.project_execution import ProjectExecution

    monkeypatch.setattr(attempts, "dispatch_attempt", AsyncMock(return_value=9))
    monkeypatch.setattr(attempts, "latest_ladder_level", AsyncMock(return_value="strong"))
    monkeypatch.setattr(agent_spawns, "latest_ladder_consult", AsyncMock(return_value=None))
    # Cached strong profile was deleted before restart -> must NOT be sent in WORK_ITEM payload.
    monkeypatch.setattr(profile_registry, "get_profile", AsyncMock(return_value=None))
    monkeypatch.setattr(profile_registry, "get_profile_id_by_name", AsyncMock(return_value=None))

    claude = planner_claude()
    h = Harness(tmp_path, claude, lambda env: None)

    async def run():
        await h.planner.start(h.bus, run_no=1)
        try:
            h.planner._execution = ProjectExecution.from_row({
                "ladder": "on", "ladder_strong_profile": "deleted-profile",
            })
            step_obj = PlanStep(
                step_id="step-r1", index=0, instruction="retry strong", key="s1",
                status="pending", ladder_level=LadderLevel.STRONG,
                ladder_strong_profile_id="agent-deleted-1",
                result={"ladder_level": "strong", "ladder_strong_profile_id": "agent-deleted-1"},
            )
            plan_obj = TaskPlan(plan_id="p1", goal_id="g1", requirement="req", work_dir=str(tmp_path),
                                project_id="proj-1", steps=[step_obj], status="executing")
            h.planner._plan = plan_obj
            await h.planner._dispatch_step(plan_obj, step_obj, same_attempt=True)
            assert len(h.work_items) == 1
            assert "ladder_profile_id" not in h.work_items[0].payload
            assert step_obj.ladder_strong_profile_id is None
        finally:
            await h.planner.stop()

    asyncio.run(run())


def test_ladder_budget_fails_closed_with_warning_on_db_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path, caplog,
):
    from looper.agents.ladder import BudgetVerdict
    from looper.agents.project_execution import ProjectExecution
    from looper.db import llm_records

    monkeypatch.setattr(llm_records, "task_costs", AsyncMock(side_effect=RuntimeError("db down")))
    monkeypatch.setattr(attempts, "last_attempt_cost", AsyncMock(return_value=0.0))

    planner = PlannerAgent(task_id="t-budget", runtime_root=tmp_path)
    planner._execution = ProjectExecution.from_row({"ladder": "on", "task_budget_usd": 10.0})
    step_obj = PlanStep(step_id="s1", index=0, instruction="x", key="s1")

    with caplog.at_level("WARNING"):
        verdict = asyncio.run(planner._ladder_budget(step_obj))
    assert verdict == BudgetVerdict(advisor_ok=False, strong_ok=False)
    assert "failing closed" in caplog.text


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
        assert await restarted._resolve_ladder_strong_profile(project_id=project["id"]) == "agent-claude-code-opus"

        # Restricting the project's allowed profiles to a different profile makes the strong profile ineligible.
        other_profile = await pool.fetchval(
            "SELECT id FROM agent_profiles WHERE id <> 'agent-claude-code-opus' ORDER BY id LIMIT 1",
        )
        assert other_profile
        await projects.set_allowed_profiles(project["id"], [other_profile], pool=pool)
        assert await restarted._resolve_ladder_strong_profile(project_id=project["id"]) is None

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


@pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
def test_ladder_retry_and_handoff_preserve_other_step_decision_record_db(
    monkeypatch: pytest.MonkeyPatch, tmp_path,
):
    from looper.agents.ladder import FailureClass, FailureSignature, LadderTransition
    from looper.agents.project_execution import ProjectExecution
    from looper.db import llm_records

    async def run(pool):
        project = await projects.create_project(name="LadderIsolationDB", pool=pool)
        task_id = "task-ladder-iso-1"
        await tasks.create_task(task_id=task_id, goal_id="goal-iso", requirement="verify record isolation",
                                project_id=project["id"], pool=pool)
        await pool.execute(
            "INSERT INTO task_steps (id, task_id, step_index, step_key, instruction, status) "
            "VALUES ('step-s1', $1, 0, 's1', 'step one', 'deciding'), "
            "       ('step-s2', $1, 1, 's2', 'step two', 'deciding')",
            task_id,
        )
        a_s1 = await attempts.dispatch_attempt(task_id, "step-s1", "s1", ladder_level=LadderLevel.BASE.value)
        a_s2 = await attempts.dispatch_attempt(task_id, "step-s2", "s2", ladder_level=LadderLevel.BASE.value)
        rec_s2 = await llm_records.start_record(agent_id=f"planner-{task_id}", task_id=task_id, pool=pool)
        await attempts.decide_attempt(a_s2, attempts.Decision.ACCEPT, record_id=rec_s2, pool=pool)
        assert await pool.fetchval("SELECT attempt_id FROM llm_records WHERE id = $1", rec_s2) == a_s2

        planner = PlannerAgent(task_id=task_id, runtime_root=tmp_path)
        planner._execution = ProjectExecution.from_row({"ladder": "on", "user_gates": "on"})
        planner._last_record_id = rec_s2  # Last Planner turn belonged to s2!
        planner._save = AsyncMock()
        planner._dispatch_step = AsyncMock()
        planner._report_progress = AsyncMock()
        planner._open_gate = AsyncMock()
        planner._activity = AsyncMock()

        step_s1 = PlanStep(step_id="step-s1", index=0, instruction="step one", key="s1", status="deciding",
                           attempt_id=a_s1, attempt_loaded=True)
        plan_obj = TaskPlan(plan_id="p-iso", goal_id="goal-iso", requirement="iso", work_dir=str(tmp_path),
                            project_id=project["id"], steps=[step_s1], status="executing")

        await planner._ladder_retry(
            plan_obj, step_s1, DecisionContext("s1", ResultKind.WORK, False, False, 0, 3),
            LadderTransition(LadderLevel.EVIDENCE_RETRY, "required_check_failed_first_time"),
            level=LadderLevel.EVIDENCE_RETRY,
        )
        assert await pool.fetchval("SELECT attempt_id FROM llm_records WHERE id = $1", rec_s2) == a_s2
        assert await pool.fetchval("SELECT decision FROM step_attempts WHERE id = $1", a_s1) == "retry"

        a_s1_2 = await attempts.dispatch_attempt(task_id, "step-s1", "s1",
                                                 ladder_level=LadderLevel.EVIDENCE_RETRY.value)
        step_s1.attempt_id = a_s1_2
        step_s1.status = "deciding"
        await planner._ladder_handoff_gate(
            plan_obj, step_s1, DecisionContext("s1", ResultKind.WORK, False, False, 1, 3),
            (FailureSignature("c1", FailureClass.EXIT_NONZERO),),
            LadderTransition(LadderLevel.HANDOFF, "no_strong_profile"),
        )
        assert await pool.fetchval("SELECT attempt_id FROM llm_records WHERE id = $1", rec_s2) == a_s2
        assert await pool.fetchval("SELECT decision FROM step_attempts WHERE id = $1", a_s1_2) == "replan"

    run_db(run, monkeypatch)


def test_ladder_handoff_fails_cleanly_when_user_gates_off(
    planner_claude, agent_db, monkeypatch: pytest.MonkeyPatch, tmp_path,
):
    history: list[dict[str, Any]] = []
    _install_failing_check(monkeypatch, history)
    monkeypatch.setattr(attempts, "dispatch_attempt", AsyncMock(side_effect=[1, 2]))
    monkeypatch.setattr(attempts, "latest_ladder_level", AsyncMock(side_effect=["base", "base", "evidence_retry", "evidence_retry"]))
    decide_calls: list[tuple[Any, Any, Any]] = []
    monkeypatch.setattr(
        attempts, "decide_attempt",
        AsyncMock(side_effect=lambda aid, dec, **kw: decide_calls.append((aid, dec, kw.get("record_id")))),
    )
    monkeypatch.setattr(agent_spawns, "latest_ladder_consult", AsyncMock(return_value=None))

    claude = planner_claude(plan(step("s1")))
    agent_db.get_task_project.return_value = {
        **_project(), "advisor": "off", "acceptance_checks": "local", "ladder": "on",
        "ladder_repeat": 2, "user_gates": "off",
    }

    h = drive(claude, lambda env: WORK_OK)
    assert h.final().payload["status"] == "failed"
    assert not any(s.gate is not None for s in h.planner._plan.steps)
    assert h.planner._plan.steps[0].status == "failed"
    assert h.planner._plan.steps[0].ladder_level is LadderLevel.HANDOFF
    assert h.planner._plan.steps[0].result["ladder_handoff_reason"] == "advisor_disabled"
    assert "advisor_disabled" in h.planner._plan.fail_reason
    assert decide_calls[-1] == (2, attempts.Decision.FAIL, None)


def test_ladder_db_lookup_errors_log_warnings(monkeypatch: pytest.MonkeyPatch, tmp_path, caplog):
    from looper.agents.project_execution import ProjectExecution

    monkeypatch.setattr(attempts, "latest_ladder_level", AsyncMock(return_value=None))
    monkeypatch.setattr(agent_spawns, "latest_ladder_consult", AsyncMock(side_effect=RuntimeError("consult db down")))

    planner = PlannerAgent(task_id="t-warn", runtime_root=tmp_path)
    planner._execution = ProjectExecution.from_row({"ladder": "on"})
    step_obj = PlanStep(step_id="step-w1", index=0, instruction="x", key="s1")

    with caplog.at_level("WARNING"):
        level = asyncio.run(planner._current_ladder_level(step_obj))
        consult_state = asyncio.run(planner._ladder_consult_state(step_obj))
    assert level is LadderLevel.BASE
    assert consult_state is None
    assert "Cannot read latest_ladder_consult for ladder level" in caplog.text
    assert "Cannot read latest_ladder_consult for ladder consult state" in caplog.text
    assert "RuntimeError: consult db down" in caplog.text


@pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
def test_ladder_strong_profile_records_profile_source_provenance_db(monkeypatch: pytest.MonkeyPatch, tmp_path):
    from looper.agents import agent_settings, mode_selection
    from looper.agents.agent_settings import AgentType, Launch, Layer, load_agent_settings
    from looper.agents.project_execution import ProjectExecution

    async def run(pool):
        monkeypatch.setattr(agent_settings, "_check_profile_settings",
                            AsyncMock(side_effect=lambda s, role, wait=True: s))
        settings = await load_agent_settings(
            AgentType.WORKER,
            profile_id="agent-claude-code-opus",
            profile_source=Layer.LADDER_STRONG,
            static=True,
        )
        assert settings.profile.id == "agent-claude-code-opus"
        assert settings.profile_source is Layer.LADDER_STRONG
        assert settings.profile_chosen_by is None
        assert mode_selection.source_for(settings) is mode_selection.ChoiceSource.OPERATOR
        launch_rec = Launch(settings, role=AgentType.WORKER, use_id="worker").record()
        assert launch_rec["profile"]["source"] == "ladder_strong"
        assert launch_rec["settings_sources"]["profile"] == "ladder_strong"

        # Planner dispatch activity also records ladder_strong provenance.
        planner = PlannerAgent(task_id="t-strong-prov", runtime_root=tmp_path)
        planner._execution = ProjectExecution.from_row({"ladder": "on", "ladder_strong_profile": "Opus Strong"})
        planner._bus = AsyncMock()
        planner._save = AsyncMock()
        planner._activity = AsyncMock()
        monkeypatch.setattr(attempts, "dispatch_attempt", AsyncMock(return_value=7))
        monkeypatch.setattr(attempts, "latest_ladder_level", AsyncMock(return_value="strong"))
        monkeypatch.setattr(agent_spawns, "latest_ladder_consult", AsyncMock(return_value=None))
        monkeypatch.setattr(PlannerAgent, "_validate_ladder_strong_profile", AsyncMock(return_value=True))
        step_obj = PlanStep(
            step_id="step-sp1", index=0, instruction="retry strong", key="s1",
            status="pending", ladder_level=LadderLevel.STRONG,
            ladder_strong_profile_id="agent-claude-code-opus",
            result={"ladder_level": "strong", "ladder_strong_profile_id": "agent-claude-code-opus"},
        )
        plan_obj = TaskPlan(plan_id="p-sp", goal_id="g-sp", requirement="req", work_dir=str(tmp_path),
                            steps=[step_obj], status="executing")
        await planner._dispatch_step(plan_obj, step_obj, same_attempt=True)
        activity_msgs = [call.args[1] for call in planner._activity.await_args_list]
        assert any("ladder_strong=Opus Strong" in msg for msg in activity_msgs)

    run_db(run, monkeypatch)


def test_ladder_restart_recovers_answered_consult_before_retry_dispatch(
    monkeypatch: pytest.MonkeyPatch, tmp_path,
):
    from looper.agents.ladder import ConsultState, FailureClass, FailureSignature
    from looper.agents.project_execution import ProjectExecution
    from looper.db import advisor_advice

    history = [
        _failed_run("step-rec1", 1),
        _failed_run("step-rec1", 2),
    ]
    monkeypatch.setattr(step_check_runs, "list_runs", AsyncMock(return_value=history))
    monkeypatch.setattr(attempts, "latest_ladder_level", AsyncMock(return_value="evidence_retry"))
    monkeypatch.setattr(attempts, "decide_attempt", AsyncMock())
    monkeypatch.setattr(
        agent_spawns, "latest_ladder_consult",
        AsyncMock(return_value={"id": 42, "state": SpawnState.ANSWERED.value, "brief": {"attempt": 3, "source": "ladder"}}),
    )
    monkeypatch.setattr(
        advisor_advice, "get",
        AsyncMock(return_value={
            "spawn_id": 42, "attempt_id": None,
            "advice": {"answers": [{"question_id": "q1", "conclusion": "Use exact fixture path"}]},
        }),
    )

    planner = PlannerAgent(task_id="t-rec", runtime_root=tmp_path)
    planner._execution = ProjectExecution.from_row({
        "ladder": "on", "advisor": "on", "ladder_repeat": 2, "ladder_strong_profile": "strong-worker",
    })
    planner._save = AsyncMock()
    planner._dispatch_step = AsyncMock()
    planner._report_progress = AsyncMock()
    planner._activity = AsyncMock()
    planner._ladder_advise = AsyncMock()
    planner._ladder_handoff_gate = AsyncMock()
    planner._resolve_ladder_strong_profile = AsyncMock(return_value="agent-strong-1")

    step_obj = PlanStep(
        step_id="step-rec1", index=0, instruction="fix", key="s1",
        status="deciding", retries=1, ladder_level=LadderLevel.ADVISOR,
        result={"ladder_level": "advisor"},
        attempt_id=2, attempt_loaded=True,
    )
    plan_obj = TaskPlan(plan_id="p-rec", goal_id="g-rec", requirement="req", work_dir=str(tmp_path),
                        steps=[step_obj], status="executing")
    ctx = DecisionContext("s1", ResultKind.WORK, False, False, 1, 3)

    # First recovery after restart: advisor answered, but advisor retry has NOT run yet ->
    # must recover into ADVISOR retry with the saved guidance (not skip to STRONG, not re-ask advisor).
    handled = asyncio.run(planner._handle_ladder(plan_obj, step_obj, ctx, []))
    assert handled is True
    assert step_obj.ladder_level is LadderLevel.ADVISOR
    assert step_obj.retries == 2
    assert step_obj.consult == 42
    assert any("Use exact fixture path" in fb for fb in step_obj.feedback)
    planner._dispatch_step.assert_awaited_once()
    planner._ladder_advise.assert_not_awaited()
    planner._ladder_handoff_gate.assert_not_awaited()
    assert attempts.decide_attempt.await_args.kwargs["record_id"] is None

    # After that advisor-level retry runs and fails (latest_ladder_level == "advisor"),
    # the next ladder handling escalates cleanly to STRONG.
    history.append(_failed_run("step-rec1", 3))
    monkeypatch.setattr(attempts, "latest_ladder_level", AsyncMock(return_value="advisor"))
    step_obj.attempt_id = 3
    handled_next = asyncio.run(planner._handle_ladder(
        plan_obj, step_obj, DecisionContext("s1", ResultKind.WORK, False, False, 2, 3), [],
    ))
    assert handled_next is True
    assert step_obj.ladder_level is LadderLevel.STRONG
    assert step_obj.ladder_strong_profile_id == "agent-strong-1"

    # A cancelled ladder consult maps to ConsultState.FAILED instead of None (avoiding infinite advisor loop).
    monkeypatch.setattr(
        agent_spawns, "latest_ladder_consult",
        AsyncMock(return_value={"id": 43, "state": SpawnState.CANCELLED.value}),
    )
    assert asyncio.run(planner._ladder_consult_state(step_obj)) is ConsultState.FAILED


@pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
def test_ladder_restart_recovers_answered_consult_with_pre_attempt_link_db(
    monkeypatch: pytest.MonkeyPatch, tmp_path,
):
    from looper.agents.project_execution import ProjectExecution
    from looper.db import advisor_advice

    async def run(pool):
        project = await projects.create_project(name="LadderRestartConsultDB", pool=pool)
        profile_name = await pool.fetchval("SELECT name FROM agent_profiles WHERE id = 'agent-claude-code-opus'")
        assert profile_name
        await projects.set_ladder_settings(
            project["id"], ladder="on", ladder_strong_profile=profile_name, ladder_repeat=2, pool=pool,
        )
        task_id = "task-ladder-consult-rec-1"
        await tasks.create_task(task_id=task_id, goal_id="goal-rec", requirement="recover answered consult",
                                project_id=project["id"], pool=pool)
        step_id = "step-consult-rec-1"
        await pool.execute(
            "INSERT INTO task_steps (id, task_id, step_index, step_key, instruction, status, retries) "
            "VALUES ($1, $2, 0, 's1', 'fix failing check', 'deciding', 1)",
            step_id, task_id,
        )

        # Attempts 1 (base) and 2 (evidence_retry) both failed check c1.
        check_def = {"id": "c1", "criterion": 1, "type": "command", "required": True}
        a1 = await attempts.dispatch_attempt(task_id, step_id, "s1", ladder_level=LadderLevel.BASE.value)
        r1 = await step_check_runs.create_run(task_id, step_id, check_def, attempt=1, pool=pool)
        await step_check_runs.finish_run(r1["id"], CheckState.FAILED, exit_code=1, pool=pool)
        await attempts.decide_attempt(a1, attempts.Decision.RETRY, failure_kind=attempts.FailureKind.CHECK_FAILED)

        pre_attempt_id = await attempts.dispatch_attempt(
            task_id, step_id, "s1", ladder_level=LadderLevel.EVIDENCE_RETRY.value,
        )
        assert pre_attempt_id is not None
        r2 = await step_check_runs.create_run(task_id, step_id, check_def, attempt=2, pool=pool)
        await step_check_runs.finish_run(r2["id"], CheckState.FAILED, exit_code=1, pool=pool)

        # Ladder opened consult for upcoming attempt 3; advisor.submit linked advisor_advice.attempt_id to
        # pre_attempt_id and finished ANSWERED before the Planner crashed prior to dispatching attempt 3.
        spawn = await agent_spawns.create(
            kind="advisor", task_id=task_id, step_id=step_id, parent_record_id=None,
            brief={"task_id": task_id, "step_id": step_id, "attempt": 3, "attempt_id": pre_attempt_id, "source": "ladder"},
            inputs={}, budget_usd=1.0, pool=pool,
        )
        await advisor_advice.record_question(
            spawn_id=spawn["id"], task_id=task_id, step_id=step_id, attempt=3,
            source="ladder", kind="diagnose", question={"summary": "c1 failed twice"}, pool=pool,
        )
        await attempts.link_advice(pre_attempt_id, spawn["id"], pool=pool)
        await advisor_advice.record_advice(
            spawn["id"], {"answers": [{"question_id": "q1", "conclusion": "Fix import cycle in module"}]}, pool=pool,
        )
        await agent_spawns.move(spawn["id"], SpawnState.LINTING, expect=SpawnState.DRAFTING, pool=pool)
        await agent_spawns.move(spawn["id"], SpawnState.ASKING, expect=SpawnState.LINTING, pool=pool)
        await agent_spawns.move(spawn["id"], SpawnState.ANSWERED, expect=SpawnState.ASKING, pool=pool)

        # Verify precondition: advisor_advice.attempt_id IS already set to pre_attempt_id in PostgreSQL.
        assert (await advisor_advice.get(spawn["id"], pool=pool))["attempt_id"] == pre_attempt_id

        planner = PlannerAgent(task_id=task_id, runtime_root=tmp_path)
        planner._execution = ProjectExecution.from_row({
            **(await projects.get_project(project["id"], pool=pool)),
            "advisor": "on",
        })
        planner._save = AsyncMock()
        planner._dispatch_step = AsyncMock()
        planner._report_progress = AsyncMock()
        planner._activity = AsyncMock()
        planner._ladder_advise = AsyncMock()
        planner._ladder_handoff_gate = AsyncMock()

        step_obj = PlanStep(
            step_id=step_id, index=0, instruction="fix failing check", key="s1",
            status="deciding", retries=1, ladder_level=LadderLevel.ADVISOR,
            result={"ladder_level": "advisor"},
            checks=(CommandCheck(id="c1", criterion=1, command="pytest", required=True),),
            attempt_id=pre_attempt_id, attempt_loaded=True,
        )
        plan_obj = TaskPlan(plan_id="p-rec-db", goal_id="goal-rec", requirement="recover",
                            work_dir=str(tmp_path), project_id=project["id"], steps=[step_obj], status="executing")

        # Restart recovery MUST dispatch the ADVISOR retry (not skip straight to STRONG despite attempt_id == pre_attempt_id).
        handled = await planner._handle_ladder(
            plan_obj, step_obj, DecisionContext("s1", ResultKind.WORK, False, False, 1, 3), [],
        )
        assert handled is True
        assert step_obj.ladder_level is LadderLevel.ADVISOR
        assert step_obj.retries == 2
        assert step_obj.consult == spawn["id"]
        assert any("Fix import cycle in module" in fb for fb in step_obj.feedback)
        planner._dispatch_step.assert_awaited_once()
        planner._ladder_advise.assert_not_awaited()

        # Once attempt 3 runs and fails (step.retries == 2 => retries + 1 >= brief["attempt"]),
        # ladder advances cleanly to STRONG even if latest_ladder_level is checked or unavailable.
        a3 = await attempts.dispatch_attempt(task_id, step_id, "s1", ladder_level=LadderLevel.ADVISOR.value)
        r3 = await step_check_runs.create_run(task_id, step_id, check_def, attempt=3, pool=pool)
        await step_check_runs.finish_run(r3["id"], CheckState.FAILED, exit_code=1, pool=pool)
        step_obj.attempt_id = a3
        handled_next = await planner._handle_ladder(
            plan_obj, step_obj, DecisionContext("s1", ResultKind.WORK, False, False, 2, 3), [],
        )
        assert handled_next is True
        assert step_obj.ladder_level is LadderLevel.STRONG
        assert step_obj.ladder_strong_profile_id == "agent-claude-code-opus"

    run_db(run, monkeypatch)


def test_ladder_respects_max_step_retries_and_settles_advisor_advice(
    planner_claude, agent_db, monkeypatch: pytest.MonkeyPatch, tmp_path,
):
    history: list[dict[str, Any]] = []
    _install_failing_check(monkeypatch, history)
    consults = FakeConsults()
    consults.install(monkeypatch)
    monkeypatch.setattr(attempts, "dispatch_attempt", AsyncMock(side_effect=[1, 2]))
    monkeypatch.setattr(attempts, "latest_ladder_level", AsyncMock(side_effect=["base", "base", "evidence_retry", "evidence_retry"]))
    monkeypatch.setattr(attempts, "decide_attempt", AsyncMock())
    monkeypatch.setattr(agent_spawns, "latest_ladder_consult", AsyncMock(return_value=None))

    # max_step_retries=1: attempt 1 -> EVIDENCE_RETRY (retries becomes 1);
    # attempt 2 -> retries == max_retries -> ladder must NOT retry again; classic DECISION turn runs (only replan/fail).
    claude = planner_claude(
        plan(step("s1")),
        decide("fail", reason="Exhausted retries"),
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
    h = drive(claude, lambda env: WORK_OK)
    assert h.final().payload["status"] == "failed"
    assert len(h.work_items) == 2
    # Advisor advice was settled before the ladder ran on BOTH attempts (including the ladder-handled attempt 1).
    step_id = h.work_items[0].payload["task_id"]
    assert (step_id, 1, False) in consults.unlocked
    assert (step_id, 2, False) in consults.unlocked
    assert all(passed is False for *_, passed in consults.unlocked)


def test_ladder_yields_to_recheck_on_errored_check_and_stops_on_budget_spent(
    monkeypatch: pytest.MonkeyPatch, tmp_path,
):
    from looper.agents import acceptance_gate
    from looper.agents.project_execution import ProjectExecution

    planner = PlannerAgent(task_id="t-limits", runtime_root=tmp_path)
    planner._execution = ProjectExecution.from_row({"ladder": "on", "advisor": "off"})
    planner._activity = AsyncMock()
    planner._ladder_retry = AsyncMock()
    planner._ladder_handoff_gate = AsyncMock()

    step_obj = PlanStep(
        step_id="step-l1", index=0, instruction="x", key="s1", status="deciding",
        checks=(CommandCheck(id="c1", criterion=1, command="pytest", required=True),),
        retries=0,
    )
    plan_obj = TaskPlan(plan_id="p-l", goal_id="g-l", requirement="req", work_dir=str(tmp_path),
                        steps=[step_obj], status="executing")

    # 1) Errored required check with recheck allowed -> ladder returns False so classic RECHECK is offered.
    errored_row = {**_failed_run("step-l1", 1), "state": "error", "error_kind": "timeout", "exit_code": None}
    errored_gate = acceptance_gate.gate(step_obj.checks, [errored_row], ("deadbeef", "cafebabe"))
    ctx_err = DecisionContext("s1", ResultKind.WORK, True, False, 0, 3, evidence=errored_gate)
    assert asyncio.run(planner._handle_ladder(plan_obj, step_obj, ctx_err, [])) is False
    planner._ladder_retry.assert_not_awaited()

    # 2) Budget-spent check -> ladder returns False so classic REPLAN/FAIL runs.
    budget_row = {**_failed_run("step-l1", 1), "state": "error", "error_kind": "budget", "exit_code": None}
    budget_gate = acceptance_gate.gate(step_obj.checks, [budget_row], ("deadbeef", "cafebabe"))
    assert budget_gate.budget_spent is True
    ctx_budget = DecisionContext("s1", ResultKind.WORK, True, False, 0, 3, evidence=budget_gate)
    assert asyncio.run(planner._handle_ladder(plan_obj, step_obj, ctx_budget, [])) is False
    planner._ladder_retry.assert_not_awaited()

    # 3) escalate_on_exhaustion (context.escalate=True) -> ladder returns False so classic escalation runs.
    failed_gate = acceptance_gate.gate(step_obj.checks, [_failed_run("step-l1", 1)], ("deadbeef", "cafebabe"))
    ctx_esc = DecisionContext("s1", ResultKind.WORK, True, False, 0, 3, escalate=True, evidence=failed_gate)
    assert asyncio.run(planner._handle_ladder(plan_obj, step_obj, ctx_esc, [])) is False
    planner._ladder_retry.assert_not_awaited()


def test_ladder_carries_missed_messages_cleans_up_handoff_and_fails_closed_on_last_cost(
    monkeypatch: pytest.MonkeyPatch, tmp_path, caplog,
):
    from looper.agents.ladder import BudgetVerdict, FailureClass, FailureSignature, LadderTransition
    from looper.agents.project_execution import ProjectExecution
    from looper.db import llm_records, step_attempts as db_step_attempts

    # 1) attempts.last_attempt_cost returns None on DB error -> _ladder_budget fails closed on strong_ok.
    monkeypatch.setattr(db_step_attempts, "last_attempt_cost", AsyncMock(side_effect=RuntimeError("db down")))
    assert asyncio.run(attempts.last_attempt_cost("t-c", "s1")) is None
    monkeypatch.setattr(llm_records, "task_costs", AsyncMock(return_value={"t-c": {"cost_usd": 1.0}}))
    planner = PlannerAgent(task_id="t-c", runtime_root=tmp_path)
    planner._execution = ProjectExecution.from_row({"ladder": "on", "task_budget_usd": 10.0, "user_gates": "on"})
    step_obj = PlanStep(step_id="s1", index=0, instruction="x", key="s1", status="deciding",
                        missed_messages=["Please also check edge case B"])
    with caplog.at_level("WARNING"):
        verdict = asyncio.run(planner._ladder_budget(step_obj))
    assert verdict == BudgetVerdict(advisor_ok=True, strong_ok=False)
    assert "failing closed" in caplog.text

    # 2) _ladder_retry includes and clears step.missed_messages.
    planner._save = AsyncMock()
    planner._dispatch_step = AsyncMock()
    planner._report_progress = AsyncMock()
    planner._activity = AsyncMock()
    planner._open_gate = AsyncMock()
    planner._drop_workspace = AsyncMock()
    planner._reset_reviews = AsyncMock()
    monkeypatch.setattr(attempts, "decide_attempt", AsyncMock())
    plan_obj = TaskPlan(plan_id="p-c", goal_id="g-c", requirement="req", work_dir=str(tmp_path),
                        steps=[step_obj], status="executing")
    planner._plan = plan_obj
    step_obj.attempt_id = 1
    step_obj.attempt_loaded = True
    asyncio.run(planner._ladder_retry(
        plan_obj, step_obj, DecisionContext("s1", ResultKind.WORK, False, False, 0, 3),
        LadderTransition(LadderLevel.EVIDENCE_RETRY, "required_check_failed_first_time"),
        level=LadderLevel.EVIDENCE_RETRY,
    ))
    assert step_obj.missed_messages == []
    assert any("Please also check edge case B" in fb for fb in step_obj.feedback)

    # 3) _ladder_handoff_gate cleans up step workspace & reviews when skipping the step.
    step_obj.status = "deciding"
    step_obj.missed_messages = ["Carry this note to handoff"]
    asyncio.run(planner._ladder_handoff_gate(
        plan_obj, step_obj, DecisionContext("s1", ResultKind.WORK, False, False, 2, 3),
        (FailureSignature("c1", FailureClass.EXIT_NONZERO),),
        LadderTransition(LadderLevel.HANDOFF, "no_strong_profile"),
    ))
    assert step_obj.status == "skipped"
    assert step_obj.missed_messages == []
    planner._drop_workspace.assert_awaited_once_with(step_obj)
    gate = next(s for s in plan_obj.steps if s.gate is not None)
    assert "Carry this note to handoff" in gate.gate.findings

    # 4) When _ladder_advise._ask raises PlannerTurnError, step.missed_messages is preserved for fallback.
    from types import SimpleNamespace
    from looper.agents.tiers.planner import PlannerTurnError

    step_adv = PlanStep(step_id="s-adv", index=0, instruction="x", key="s-adv", status="deciding",
                        missed_messages=["Keep this message on advisor turn failure"])
    plan_adv = TaskPlan(plan_id="p-adv", goal_id="g-adv", requirement="req", work_dir=str(tmp_path),
                        steps=[step_adv], status="executing")
    planner._plan = plan_adv
    planner._advice_offer = AsyncMock(return_value=SimpleNamespace(line=lambda: "budget $1"))
    planner._ask = AsyncMock(side_effect=PlannerTurnError("advisor drafting turn failed"))
    captured_missed: list[list[str]] = []

    async def capture_fallback(p, s, ctx, rep, **kw):
        captured_missed.append(list(s.missed_messages))
        return True

    planner._handle_ladder = AsyncMock(side_effect=capture_fallback)
    asyncio.run(planner._ladder_advise(
        plan_adv, step_adv, DecisionContext("s-adv", ResultKind.WORK, False, False, 1, 3), [],
        (FailureSignature("c1", FailureClass.EXIT_NONZERO),),
        LadderTransition(LadderLevel.ADVISOR, "repeat_threshold_reached"),
    ))
    assert captured_missed == [["Keep this message on advisor turn failure"]]
