"""Typed enforcement of the three workflow contracts:

(A) a review-panel step cannot be retried before its current attempt was reviewed, and acceptance only
    counts verdicts on the latest attempt. A retry commits the seats and the target attempt together, an
    invalidated round stays on that attempt, and a seat that did not run cannot pass;
(B) a content failure of a verification step stays unresolved until the repair it depends on has passed
    and a later verification of that same step, or a later verification step, succeeds. A round with no
    infra classification blocks completion until a classified round exists;
(C) with escalate_on_exhaustion the Planner cannot fail a step while its retries remain, or at exhaustion.
    Exhaustion opens a gate whose question stays bound to the failing step and its typed error.
"""
from __future__ import annotations

from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from looper.agents.message import MessageType
from looper.agents.task_roles import RoleKind
from looper.agents.tiers.planner import PlanStep
from looper.agents.tiers.planner_protocol import (
    Decision, DecisionContext, PlanView, ProtocolError, ResultKind, parse_decision,
)
from looper.agents.tiers import review_panel
from looper.db import task_roles
from tests.test_planner_agent import (
    REVIEW_PASS, WORK_FAILED, WORK_OK, _project, decide, drive, plan, step,
)

VERIFY = "verify_staging"
MEMBERS = ("review_a", "review_b")
GATE = {"id": "g1", "kind": "gate", "topic": "the deployment token",
        "agenda": [{"question": "What is the DEPLOY_TOKEN value for the staging registry?"}],
        "depends_on": []}
BLOCK = {"passed": False, "summary": "Needs a fix", "findings": [
    {"severity": "blocking", "where": "left.txt:1", "text": "Expected left."}]}


def verification_workflow(**overrides):
    return {"key": "checked", "name": "Checked work", "review_all": False,
            "roles": [{"key": "dev", "kind": "work"}, {"key": VERIFY, "kind": "work"}],
            "verification": {"role": VERIFY, "max_rounds": 2}, **overrides}


def panel_workflow(**overrides):
    return {"key": "panel", "name": "Review panel", "work_role": "dev", "review_all": True,
            "distinct_reviewer_runtime": True,
            "review_panel": {"members": list(MEMBERS), "accept_when": {"all_of": list(MEMBERS)}},
            "roles": [{"key": "dev", "kind": "work", "role_prompt": "Write the requested files."},
                      *[{"key": member, "kind": "review", "role_prompt": "Review the work."}
                        for member in MEMBERS]], **overrides}


def configure(agent_db, monkeypatch, workflow):
    agent_db.get_task_project.return_value = {**_project(), "max_step_retries": 4,
                                              "task_workflow": workflow}
    keys = [r["key"] for r in workflow["roles"]]
    rows = [{"task_id": "t1", "role_key": key, "version": 1, "kind": "work", "via": "workflow",
             "role_prompt": "Run the assigned work.", "harness": None, "profile_id": None,
             "reason": "", "profile_name": None, "profile_allowed": False} for key in keys]
    monkeypatch.setattr(task_roles, "current", AsyncMock(return_value=rows))
    monkeypatch.setattr(task_roles, "get", AsyncMock(side_effect=lambda task, key, *a, **kw:
                                                    next(r for r in rows if r["role_key"] == key)))


# --- (A) review panel -------------------------------------------------------------------------------

def test_panel_retry_before_the_first_review_round_is_refused_at_admission():
    context = DecisionContext("s1", ResultKind.WORK, True, True, 0, panel_review_pending=True)
    assert Decision.RETRY not in context.allowed()
    assert Decision.REVIEW in context.allowed()
    view = PlanView(started={"s1": ()}, pending={})
    with pytest.raises(ProtocolError, match="retry is not allowed"):
        parse_decision(decide("retry", feedback="Fix it without a review"), context, view)
    # The same step once its round ran is retryable again.
    settled = replace(context, panel_review_pending=False, retries=1)
    assert Decision.RETRY in settled.allowed()


def test_panel_acceptance_only_counts_verdicts_on_the_latest_attempt():
    target = PlanStep("s1", 0, "work", key="s1", review=True, retries=1, status="completed")
    seats = []
    for index, member in enumerate(MEMBERS):
        seat = PlanStep(f"seat-{index}", index + 1, "review", key=f"s1/{member}", reviews="s1",
                        role=member, status="verified", result={"passed": True, "findings": []})
        seats.append(seat)
    target.accept_when = {"all_of": [{"step": seat.step_id, "on": "passed"} for seat in seats]}
    plan_shim = type("Plan", (), {"step": lambda self, sid: next(s for s in seats if s.step_id == sid)})()

    # One seat still holds its attempt-0 verdict: the accept rule must not be satisfied.
    seats[0].retries, seats[1].retries = 0, 1
    assert review_panel.state(plan_shim, target) is not review_panel.State.SATISFIED
    # Both verdicts on the current attempt satisfy the all_of rule.
    seats[0].retries = 1
    assert review_panel.state(plan_shim, target) is review_panel.State.SATISFIED


def test_panel_step_replays_the_real_sample_retry_before_review_then_reviews_every_attempt(
    planner_claude, agent_db, monkeypatch,
):
    configure(agent_db, monkeypatch, panel_workflow())
    claude = planner_claude(
        plan(step("s1", review=True)),
        # The real failed sample retried before any panel member saw the first attempt.
        decide("retry", feedback="Fix left.txt and right.txt without a review"),
        decide("review"),
        decide("retry", feedback="Fix left.txt and right.txt per the blocking findings"),
        decide("review"),
        decide("accept"),
    )
    rounds = {"n": 0}

    def outcome(envelope):
        if envelope.message_type != MessageType.VERIFY_REQUEST:
            return WORK_OK
        verdict = BLOCK if len(claude.turns()) <= 4 else REVIEW_PASS
        rounds["n"] += 1
        return verdict

    h = drive(claude, outcome)
    assert h.final().payload["status"] == "completed"
    # Two members review each of the two attempts.
    assert len(h.reviews) == 4
    assert [e.payload["step_key"] for e in h.work_items].count("s1") == 2
    refusal_prompts = [t["text"] for t in claude.turns() if "retry is not allowed" in t["text"]]
    assert refusal_prompts and "review" in refusal_prompts[0]


# --- (B) verification loop --------------------------------------------------------------------------

def test_content_failed_verification_admits_only_replan_or_fail():
    context = DecisionContext("v1", ResultKind.WORK, False, False, 0,
                              verification_repair_required=True)
    assert Decision.RETRY not in context.allowed()
    assert Decision.ACCEPT not in context.allowed()
    assert Decision.REPLAN in context.allowed() and Decision.FAIL in context.allowed()
    view = PlanView(started={"v1": ()}, pending={})
    with pytest.raises(ProtocolError, match="retry is not allowed"):
        parse_decision(decide("retry", feedback="Run the same verification again"), context, view)
    with pytest.raises(ProtocolError, match="accept is not allowed"):
        parse_decision(decide("accept"), context, view)


def test_failed_verification_refuses_retry_until_the_repair_chain(
    planner_claude, agent_db, monkeypatch,
):
    configure(agent_db, monkeypatch, verification_workflow())
    repair = step("fix", "s1", review=True)
    verification = {**step("v2", "fix"), "role": VERIFY}
    claude = planner_claude(
        plan(step("s1"), {**step("v1", "s1"), "role": VERIFY}),
        decide("accept"),
        # The content failure cannot be retried away: the refusal's repair turn carries the repair-chain replan.
        decide("retry", feedback="Run the same verification again"),
        decide("replan", steps=[repair, verification], reason="Repair then verify separately"),
        decide("review"), decide("accept"), decide("accept"),
    )

    def outcome(envelope):
        if envelope.message_type == MessageType.VERIFY_REQUEST:
            return REVIEW_PASS
        if envelope.payload["step_key"] == "v1":
            return WORK_FAILED
        return WORK_OK

    h = drive(claude, outcome)
    assert h.final().payload["status"] == "completed"
    assert [e.payload["step_key"] for e in h.work_items] == ["s1", "v1", "fix", "v2"]
    assert [e.payload["step_key"] for e in h.reviews] == ["fix"]
    refusal_prompts = [t["text"] for t in claude.turns() if "retry is not allowed" in t["text"]]
    assert refusal_prompts and "replan" in refusal_prompts[0]


def test_task_cannot_complete_while_a_plain_verification_failure_is_unresolved(
    planner_claude, agent_db, monkeypatch,
):
    configure(agent_db, monkeypatch, verification_workflow())
    claude = planner_claude(
        plan(step("s1"), {**step("v1", "s1"), "role": VERIFY}), decide("accept"),
        decide("replan", steps=[step("fix", "s1", review=True)], reason="Only a repair, no new verification"))

    async def scenario(h):
        await h.start()
        await h.until(lambda: len(h.held) == 1)
        h.planner._skip(h.planner._plan.steps[-1])
        await h.planner._complete_plan(h.planner._plan)
        await h.finished()

    h = drive(claude, lambda e: None if e.payload["step_key"] == "fix" else
              (WORK_FAILED if e.payload["step_key"] == "v1" else WORK_OK), scenario)
    assert h.final().payload["status"] == "failed"
    assert not h.reviews


def test_unavailable_verification_stays_retryable_without_a_repair(planner_claude, agent_db, monkeypatch):
    configure(agent_db, monkeypatch, verification_workflow())
    verify = {**step("v1", "s1"), "role": VERIFY}
    claude = planner_claude(plan(step("s1"), verify), decide("accept"),
                            decide("retry", feedback="Retry the repository snapshot"), decide("accept"))

    def outcome(envelope):
        if envelope.message_type == MessageType.VERIFY_REQUEST:
            return REVIEW_PASS
        if envelope.payload.get("step_key") == "v1" and envelope.payload.get("attempt") == 1:
            return {**WORK_FAILED, "failure": "verification_unavailable"}
        return WORK_OK

    h = drive(claude, outcome)
    assert h.final().payload["status"] == "completed"
    assert [e.payload["step_key"] for e in h.work_items].count("v1") == 2


def test_stopped_verification_stays_retryable_without_a_repair(planner_claude, agent_db, monkeypatch):
    configure(agent_db, monkeypatch, verification_workflow())
    verify = {**step("v1", "s1"), "role": VERIFY}
    claude = planner_claude(plan(step("s1"), verify), decide("accept"),
                            decide("retry", feedback="Retry the stalled check"), decide("accept"))

    def outcome(envelope):
        if envelope.message_type == MessageType.VERIFY_REQUEST:
            return REVIEW_PASS
        if envelope.payload.get("step_key") == "v1" and envelope.payload.get("attempt") == 1:
            return None  # held so the scenario stops the run
        return WORK_OK

    async def scenario(h):
        await h.start()
        await h.until(lambda: len(h.held) == 1)
        await h.planner._kill_and_decide(h.planner._plan, h.planner._plan.steps[1], "Check stalled")
        await h.finished()

    h = drive(claude, outcome, scenario)
    assert h.final().payload["status"] == "completed"
    assert [e.payload["step_key"] for e in h.work_items].count("v1") == 2


def test_verification_that_cannot_start_stays_retryable_without_a_repair(
    planner_claude, agent_db, monkeypatch,
):
    configure(agent_db, monkeypatch, verification_workflow())
    rows = task_roles.current.return_value
    calls = {"n": 0}

    async def get_role(*args, **kwargs):
        calls["n"] += 1
        return None if calls["n"] == 1 else rows[1]

    monkeypatch.setattr(task_roles, "get", AsyncMock(side_effect=get_role))
    verify = {**step("v1", "s1"), "role": VERIFY}
    claude = planner_claude(plan(step("s1"), verify), decide("accept"),
                            decide("retry", feedback="Retry the launch"), decide("accept"))
    h = drive(claude, lambda e: REVIEW_PASS if e.message_type == MessageType.VERIFY_REQUEST else WORK_OK)
    assert h.final().payload["status"] == "completed"
    # The first attempt never dispatched (its role could not be read); its retry did.
    verify_step = next(s for s in h.planner._plan.steps if s.key == "v1")
    assert verify_step.retries == 1
    assert [e.payload["step_key"] for e in h.work_items].count("v1") == 1


# --- (C) escalate on exhaustion ---------------------------------------------------------------------

def test_fail_is_refused_while_retries_remain_only_with_the_escalation_workflow():
    context = DecisionContext("s1", ResultKind.WORK, False, False, 0, max_retries=2,
                              escalation_workflow=True)
    assert Decision.FAIL not in context.allowed()
    assert Decision.RETRY in context.allowed() and Decision.REPLAN in context.allowed()
    view = PlanView(started={"s1": ()}, pending={})
    with pytest.raises(ProtocolError, match="fail is not allowed"):
        parse_decision(decide("fail", reason="Out of our control"), context, view)
    # Without the workflow the same failure may still end the task.
    assert Decision.FAIL in replace(context, escalation_workflow=False).allowed()
    # At exhaustion a direct fail is refused too: the turn must replan and open the gate.
    exhausted = replace(context, retries=2, escalate=True)
    assert Decision.FAIL not in exhausted.allowed() and Decision.REPLAN in exhausted.allowed()


def test_escalation_workflow_replays_fail_with_retries_left_then_escalates(
    planner_claude, agent_db, monkeypatch,
):
    configure(agent_db, monkeypatch,
              {"key": "plain", "name": "Plain", "escalate_on_exhaustion": True,
               "max_step_retries": 2, "roles": []})
    claude = planner_claude(
        plan(step("s1")),
        decide("fail", reason="The 502s are out of our control"),
        decide("retry", feedback="Retry after the first 502"),
        decide("fail", reason="Still failing, give up"),
        decide("retry", feedback="Retry after the second 502"),
        decide("replan", steps=[GATE, step("s3", "g1")], reason="Hand the missing token to the user"),
    )

    async def scenario(h):
        await h.start()
        await h.until(lambda: h.planner._plan and h.planner._plan.waiting_gates())

    h = drive(claude, lambda e: WORK_FAILED, scenario)
    assert h.final() is None
    assert h.planner._plan.waiting_gates()
    escalations = [e for e in agent_db.store.journal["t1"] if e["kind"] == "escalation"]
    assert len(escalations) == 1
    refusal_prompts = [t["text"] for t in claude.turns() if "fail is not allowed" in t["text"]]
    assert len(refusal_prompts) == 2


def test_escalation_workflow_retries_when_the_decision_turn_fails_with_retries_left(
    planner_claude, agent_db, monkeypatch,
):
    # The real failed sample's shape: the model's decision turn itself errors while retries remain. The fallback
    # path must keep the step alive (an automatic retry), not let the worker's failed verdict end the task.
    configure(agent_db, monkeypatch,
              {"key": "plain", "name": "Plain", "escalate_on_exhaustion": True,
               "max_step_retries": 2, "roles": []})
    claude = planner_claude(
        plan(step("s1")),
        "<error>",
        decide("accept"),
    )

    h = drive(claude, lambda e: WORK_FAILED if e.payload.get("attempt") == 1 else WORK_OK)
    assert h.final().payload["status"] == "completed"
    assert [e.payload["step_key"] for e in h.work_items].count("s1") == 2
    target = next(s for s in h.planner._plan.steps if s.key == "s1")
    assert target.retries == 1
    assert any("This workflow keeps its retries" in line for line in
               [str(call.kwargs.get("summary")) for call in agent_db.insert_activity.await_args_list])


# --- Fix round: the guards below were still bypassable at d69d2b991 ---------------------------------


def _verification_entry(step, *, status, infra=None, attempt=1, repair_after_index=None):
    import json

    from looper.agents.tiers.journal import JournalEntry, JournalKind

    payload = {"role": VERIFY, "attempt": attempt, "status": status}
    if infra is not None:
        payload["infra"] = infra
    if repair_after_index is not None:
        payload["repair_after_index"] = repair_after_index
    return JournalEntry(step.step_id, step.label, json.dumps(payload), kind=JournalKind.VERIFICATION_ROUND)


def test_retry_commits_the_seat_attempt_with_the_target(planner_claude, agent_db, monkeypatch):
    """A plain retry writes the seat update and the target's new attempt in one save."""
    from looper.agents.tiers.journal import JournalKind

    configure(agent_db, monkeypatch, panel_workflow())
    claude = planner_claude(
        plan(step("s1", review=True)),
        decide("review"),
        decide("retry", feedback="Fix the findings"),
        decide("review"),
        decide("accept"),
    )
    seen = {"reviews": 0}

    def outcome(envelope):
        if envelope.message_type != MessageType.VERIFY_REQUEST:
            return WORK_OK
        seen["reviews"] += 1
        return BLOCK if seen["reviews"] <= len(MEMBERS) else REVIEW_PASS

    async def scenario(h):
        calls = []
        real = h.planner._save

        async def spy(plan, *steps, **kwargs):
            calls.append((steps, list(kwargs.get("entries") or [])))
            return await real(plan, *steps, **kwargs)

        h.planner._save = spy
        await h.start()
        await h.finished()
        retry_calls = [item for item in calls
                       if any(getattr(entry, "kind", None) is JournalKind.STEP_RETRY for entry in item[1])]
        assert len(retry_calls) == 1
        saved, _entries = retry_calls[0]
        target = next(item for item in saved if item.key == "s1")
        seats = [item for item in saved if item.reviews == target.step_id]
        assert seats and all(item.retries == target.retries for item in seats)

    h = drive(claude, outcome, scenario)
    assert h.final().payload["status"] == "completed"


def test_ladder_retry_commits_panel_seats_with_the_target(tmp_path, monkeypatch):
    """An escalation-ladder retry commits the panel seats and the target's new attempt in one save."""
    import asyncio
    from looper.agents import attempts, ladder
    from looper.agents.tiers.journal import JournalKind
    from looper.agents.tiers.planner import PlannerAgent, TaskPlan

    monkeypatch.setattr(attempts, "decide_attempt", AsyncMock())
    planner = PlannerAgent(task_id="t1", runtime_root=tmp_path)
    planner._attempt = AsyncMock(return_value=1)
    planner._dispatch_step = AsyncMock()
    planner._report_progress = AsyncMock()
    saved_calls = []

    async def fake_save(plan_obj, *steps, **kwargs):
        saved_calls.append((steps, list(kwargs.get("entries") or [])))
        return True

    planner._save = fake_save
    target = PlanStep("s1", 0, "work", key="s1", review=True, retries=0, status="deciding",
                      result={"status": "completed"})
    seats = [
        PlanStep(f"seat-{i}", i + 1, "review", key=f"s1/{member}", reviews="s1", role=member,
                 retries=0, status="verified", result={"passed": True, "findings": []})
        for i, member in enumerate(MEMBERS)
    ]
    target.accept_when = {"all_of": [{"step": seat.step_id, "on": "passed"} for seat in seats]}
    plan_obj = TaskPlan(plan_id="p1", goal_id="g1", requirement="work",
                        work_dir=str(tmp_path), steps=[target, *seats])
    context = DecisionContext("s1", ResultKind.WORK, True, True, 0, 3)

    asyncio.run(planner._ladder_retry(
        plan_obj, target, context,
        ladder.LadderTransition(ladder.LadderLevel.EVIDENCE_RETRY, "first_failure"),
        level=ladder.LadderLevel.EVIDENCE_RETRY,
    ))

    assert len(saved_calls) == 1
    saved_steps, entries = saved_calls[0]
    assert any(entry.kind is JournalKind.STEP_RETRY for entry in entries)
    assert target in saved_steps
    assert all(seat in saved_steps for seat in seats)
    assert target.retries == 1 and all(seat.retries == 1 and seat.status == "pending" for seat in seats)


def test_restart_repairs_seats_left_ahead_of_the_attempt(planner_claude, agent_db, monkeypatch):
    """A restart that loads seats already ahead of the target pulls them back before the next round."""
    from looper.agents.message import MessageEnvelope, RestartMode, TASK_ROUTER_ADDRESS
    from tests.test_planner_agent import chat

    configure(agent_db, monkeypatch, panel_workflow())
    claude = planner_claude(
        plan(step("s1", review=True)),
        decide("review"),
        decide("fail", reason="Try again later"),
        chat("Restarting"),
        decide("review"),
        decide("accept"),
    )
    seen = {"reviews": 0}

    def outcome(envelope):
        if envelope.message_type != MessageType.VERIFY_REQUEST:
            return WORK_OK
        seen["reviews"] += 1
        return BLOCK if seen["reviews"] == len(MEMBERS) else REVIEW_PASS

    async def scenario(h):
        await h.start()
        await h.finished()
        saved = h.planner._plan
        target = next(item for item in saved.steps if item.accept_when is not None)
        for seat in saved.steps:
            if seat.reviews == target.step_id:
                seat.retries = target.retries + 1

        async def load(*_args, **_kwargs):
            h.planner._plan = saved

        monkeypatch.setattr(h.planner, "_load_plan", load)
        h.statuses.clear()
        await h.bus.publish(MessageEnvelope.create(
            source=TASK_ROUTER_ADDRESS, target=h.planner.agent_address,
            message_type=MessageType.TASK_REQUEST,
            payload={"restart": RestartMode.CONTINUE, "ended": "failed"}))
        await h.until(lambda: len(h.reviews) >= len(MEMBERS) * 2)
        seats = [item for item in saved.steps if item.reviews == target.step_id]
        assert seats and all(item.retries == target.retries for item in seats)
        assert (await h.finished()).payload["status"] == "completed"

    drive(claude, outcome, scenario)


def test_invalidated_review_stays_bound_to_the_current_attempt(planner_claude, agent_db, monkeypatch):
    from looper.agents.acceptance_decisions import _invalidate_review

    configure(agent_db, monkeypatch, panel_workflow())

    async def scenario(h):
        await h.start()
        await h.until(lambda: h.planner._plan and h.planner._plan.steps)
        plan = h.planner._plan
        target = plan.steps[0]
        target.retries = 0
        seats = []
        for index, member in enumerate(MEMBERS):
            seat = PlanStep(f"seat-{index}", index + 1, "review", key=f"s1/{member}", reviews=target.step_id,
                            role=member, status="verified", retries=0, result={"passed": True, "findings": []})
            plan.steps.append(seat)
            seats.append(seat)
        target.accept_when = {"all_of": [{"step": seat.step_id, "on": "passed"} for seat in seats]}
        await _invalidate_review(h.planner, plan, target)
        assert all(seat.retries == target.retries for seat in seats)
        for seat in seats:
            seat.status = "verified"
            seat.result = {"passed": True, "findings": []}
        assert review_panel.state(plan, target) is review_panel.State.SATISFIED

    drive(planner_claude(plan(step("s1", review=True))), lambda envelope: None, scenario)


def test_seat_that_did_not_run_cannot_be_adjudicated_into_a_pass(planner_claude, agent_db, monkeypatch):
    from looper.agents.tiers.conditions import State, StepOutcome
    from looper.agents.tiers.review_adjudication import adjudicate

    configure(agent_db, monkeypatch, panel_workflow())

    async def scenario(h):
        await h.start()
        await h.until(lambda: h.planner._plan and h.planner._plan.steps)
        plan = h.planner._plan
        target = plan.steps[0]
        seat = PlanStep("seat-a", len(plan.steps), "review", key="s1/review_a", reviews=target.step_id,
                        role="review_a", status="pending", retries=target.retries)
        plan.steps.append(seat)
        target.accept_when = {"all_of": [{"step": seat.step_id, "on": "passed"}]}
        await h.planner._review_done(plan, seat, {"passed": False, "findings": [
            {"severity": "blocking", "where": "left.txt:1", "text": "Expected left."}]}, ran=False)
        assert seat.result["ran"] is False
        with pytest.raises(ProtocolError, match="ran|did not run|review that ran"):
            adjudicate(plan, target, [{
                "member": "review_a", "finding": 0, "level": "suggestion", "reason": "Not a real review"}])
        seat.result = {**seat.result, "passed": True, "status": "passed_by_adjudication"}
        assert StepOutcome.from_step(seat).passed is not State.SATISFIED
        assert review_panel.state(plan, target) is not review_panel.State.SATISFIED

    drive(planner_claude(plan(step("s1", review=True))), lambda envelope: None, scenario)


def test_unrelated_verification_success_cannot_clear_the_repair(planner_claude, agent_db, monkeypatch):
    from looper.agents.tiers.journal import JournalEntry, JournalKind

    configure(agent_db, monkeypatch, verification_workflow())

    async def scenario(h):
        await h.start()
        await h.until(lambda: h.planner._plan and any(item.key == "v1" for item in h.planner._plan.steps))
        plan = h.planner._plan
        source = next(item for item in plan.steps if item.key == "s1")
        failed = next(item for item in plan.steps if item.key == "v1")
        repair = PlanStep("step-fix", 5, "repair", key="fix", status="verified", review=True,
                          result={"verify_passed": True})
        parallel = PlanStep("step-par", 6, "other check", key="vpar", role=VERIFY, status="verified",
                            depends_on=[source.step_id])
        plan.steps.extend([repair, parallel])
        plan.journal.extend([
            _verification_entry(failed, status="failed", infra=False, repair_after_index=failed.index),
            _verification_entry(parallel, status="completed"),
            JournalEntry(repair.step_id, repair.label, "accepted", kind=JournalKind.STEP_ACCEPTED),
        ])
        # A success that landed before the repair was accepted does not clear the failure.
        assert h.planner._verification_repair_required(plan) is True
        plan.journal.append(_verification_entry(parallel, status="completed", attempt=2))
        # Nor does a later success that does not depend on the repair.
        assert h.planner._verification_repair_required(plan) is True
        failed.depends_on = [source.step_id]
        plan.journal.append(_verification_entry(failed, status="completed", attempt=2))
        # The same verification, without a dependency on the repair, does not clear it either.
        assert h.planner._verification_repair_required(plan) is True
        fresh = PlanStep("step-v2", 7, "verify again", key="v2", role=VERIFY, status="verified",
                         depends_on=[repair.step_id])
        plan.steps.append(fresh)
        plan.journal.append(_verification_entry(fresh, status="completed"))
        assert h.planner._verification_repair_required(plan) is False

    drive(planner_claude(plan(step("s1"), {**step("v1", "s1"), "role": VERIFY})), lambda envelope: None, scenario)


def test_parallel_verification_after_resume_cannot_clear_the_repair(planner_claude, agent_db, monkeypatch):
    import json

    from looper.agents.message import MessageEnvelope, TASK_ROUTER_ADDRESS
    from looper.agents.tiers.planner import PlannerAgent

    configure(agent_db, monkeypatch, verification_workflow())
    claude = planner_claude(
        plan(step("s1"), {**step("v1", "s1"), "role": VERIFY}),
        decide("accept"),
        decide("replan", steps=[step("fix", "s1", review=True)], reason="Repair without a new verification"),
    )

    def outcome(envelope):
        if envelope.payload.get("step_key") == "v1":
            return WORK_FAILED
        if envelope.payload.get("step_key") == "fix":
            return None
        return WORK_OK

    async def scenario(h):
        await h.start()
        await h.until(lambda: len(h.held) == 1)
        await h.planner.stop()
        stored = agent_db.store.steps["t1"]
        failed = next(row for row in stored.values() if row["key"] == "v1")
        repair = next(row for row in stored.values() if row["key"] == "fix")
        repair["status"] = "verified"
        repair["review"] = True
        repair["result"] = {"verify_passed": True, "status": "completed"}
        journal = agent_db.store.journal["t1"]
        journal.append({"id": 910001, "step_id": failed["id"], "kind": "verification_round", "learnings": [],
                        "delivered": True, "summary": json.dumps({
                            "role": VERIFY, "attempt": 2, "status": "completed"})})
        journal.append({"id": 910002, "step_id": repair["id"], "kind": "step_accepted", "learnings": [],
                        "delivered": True, "summary": "accepted"})
        journal.append({"id": 910003, "step_id": failed["id"], "kind": "verification_round", "learnings": [],
                        "delivered": True, "summary": json.dumps({
                            "role": VERIFY, "attempt": 3, "status": "completed"})})
        agent_db.store.tasks["t1"] = {"requirement": "build the calc package", "work_dir": str(h.work_dir), "run_no": 1}
        h.statuses.clear()
        h.planner = PlannerAgent(task_id="t1", runtime_root=h.work_dir.parent, claude_bin=claude.bin)
        await h.planner.start(h.bus, run_no=1)
        await h.bus.publish(MessageEnvelope.create(
            source=TASK_ROUTER_ADDRESS, target=h.planner.agent_address,
            message_type=MessageType.TASK_RESUME, payload={"task_id": "t1"}, correlation_id="corr-1"))
        final = await h.finished()
        assert final.payload["status"] == "failed"
        assert h.planner._verification_repair_required(h.planner._plan) is True

    drive(claude, outcome, scenario)


def test_missing_infra_is_unknown_and_blocks_completion_until_a_classified_round(
    planner_claude, agent_db, monkeypatch,
):
    configure(agent_db, monkeypatch, verification_workflow())

    async def scenario(h):
        await h.start()
        await h.until(lambda: h.planner._plan and any(item.key == "v1" for item in h.planner._plan.steps))
        plan = h.planner._plan
        failed = next(item for item in plan.steps if item.key == "v1")
        plan.journal.append(_verification_entry(failed, status="failed"))
        assert h.planner._verification_repair_required(plan) is False
        assert h.planner._verification_needs_fresh(plan) is True
        plan.journal.append(_verification_entry(failed, status="failed", infra=True, attempt=2))
        assert h.planner._verification_needs_fresh(plan) is False
        assert h.planner._verification_repair_required(plan) is False
        plan.journal.append(_verification_entry(failed, status="failed", infra=False, attempt=3,
                                                repair_after_index=failed.index))
        assert h.planner._verification_repair_required(plan) is True
        assert h.planner._verification_needs_fresh(plan) is False
        reasons = []

        async def fail(plan, *, reason="", **_kwargs):
            reasons.append(reason)
            plan.status = "failed"

        # A round that never recorded a classification still blocks completion, on its own reason.
        plan.journal[:] = [_verification_entry(failed, status="failed")]
        h.planner._fail_plan = fail
        await h.planner._complete_plan(plan)
        assert any("classification" in reason for reason in reasons)

    drive(planner_claude(plan(step("s1"), {**step("v1", "s1"), "role": VERIFY})), lambda envelope: None, scenario)


def test_content_failure_records_an_explicit_infra_false(planner_claude, agent_db, monkeypatch):
    import json

    configure(agent_db, monkeypatch, verification_workflow())
    claude = planner_claude(
        plan(step("s1"), {**step("v1", "s1"), "role": VERIFY}),
        decide("accept"),
        decide("fail", reason="Stop after the failed check"),
    )
    h = drive(claude, lambda envelope: WORK_FAILED if envelope.payload.get("step_key") == "v1" else WORK_OK)
    rounds = [json.loads(entry["summary"]) for entry in agent_db.store.journal["t1"]
              if entry["kind"] == "verification_round"]
    assert rounds and rounds[0]["infra"] is False
    assert h.final().payload["status"] == "failed"


@pytest.mark.parametrize("replacement_round", ["completed", "earlier_success", "classified_failure"])
def test_replanned_legacy_verification_requires_a_later_success(
    planner_claude, agent_db, monkeypatch, replacement_round,
):
    configure(agent_db, monkeypatch, verification_workflow())
    claude = planner_claude(plan(step("s1"), {**step("v1", "s1"), "role": VERIFY},
                                 step("fix", "v1"), {**step("v2", "fix"), "role": VERIFY}))

    async def scenario(h):
        await h.start()
        await h.until(lambda: h.planner._plan and len(h.planner._plan.steps) == 4)
        task = h.planner._plan
        work, legacy, repair, replacement = task.steps
        work.status = repair.status = replacement.status = "verified"
        legacy.status = "skipped"
        failure = _verification_entry(legacy, status="failed")
        success = _verification_entry(replacement, status="completed")
        if replacement_round == "earlier_success":
            task.journal.extend([success, failure])
        elif replacement_round == "classified_failure":
            task.journal.extend([failure, _verification_entry(replacement, status="failed", infra=True)])
        else:
            task.journal.extend([failure, success])
        await h.planner._complete_plan(task)
        assert task.status == ("completed" if replacement_round == "completed" else "failed")

    drive(claude, lambda _: None, scenario)


def test_fail_is_refused_on_every_escalation_branch():
    from looper.agents.acceptance_gate import Gate as EvidenceGate

    evidence = EvidenceGate(False, failed=("c1",))
    evidence_context = DecisionContext(
        "s1", ResultKind.WORK, True, False, 0, max_retries=2, escalation_workflow=True, evidence=evidence)
    assert Decision.FAIL not in evidence_context.allowed()
    assert Decision.REPLAN in evidence_context.allowed()
    repair_context = DecisionContext(
        "v1", ResultKind.WORK, False, False, 0, max_retries=2, escalation_workflow=True,
        verification_repair_required=True)
    assert Decision.FAIL not in repair_context.allowed()
    assert Decision.REPLAN in repair_context.allowed()
    exhausted = DecisionContext(
        "s1", ResultKind.WORK, False, False, 2, max_retries=2, escalation_workflow=True, escalate=True)
    assert Decision.FAIL not in exhausted.allowed()
    assert Decision.REPLAN in exhausted.allowed()


def test_failed_review_decision_reruns_while_retries_remain(planner_claude, agent_db, monkeypatch):
    configure(agent_db, monkeypatch, {
        "key": "plain", "name": "Plain", "escalate_on_exhaustion": True, "max_step_retries": 2,
        "review_all": True, "roles": []})
    claude = planner_claude(plan(step("s1")), decide("review"), "<error>", decide("review"), decide("accept"))
    seen = {"reviews": 0}

    def outcome(envelope):
        if envelope.message_type != MessageType.VERIFY_REQUEST:
            return WORK_OK
        seen["reviews"] += 1
        return BLOCK if seen["reviews"] == 1 else REVIEW_PASS

    h = drive(claude, outcome)
    assert h.final().payload["status"] == "completed"
    assert [item.payload["step_key"] for item in h.work_items].count("s1") == 2
    target = next(item for item in h.planner._plan.steps if item.key == "s1")
    assert target.retries == 1


def test_panel_verification_and_escalation_refuse_fail_until_the_repair(
    planner_claude, agent_db, monkeypatch,
):
    configure(agent_db, monkeypatch, panel_workflow(
        escalate_on_exhaustion=True, max_step_retries=2,
        verification={"role": VERIFY, "max_rounds": 4},
        roles=[{"key": "dev", "kind": "work", "role_prompt": "Write the requested files."},
               {"key": VERIFY, "kind": "work", "role_prompt": "Check the requested files."},
               *[{"key": member, "kind": "review", "role_prompt": "Review the work."} for member in MEMBERS]]))
    repair = step("fix", "s1", review=True)
    verification = {**step("v2", "fix"), "role": VERIFY}
    claude = planner_claude(
        plan(step("s1", review=True), {**step("v1", "s1"), "role": VERIFY}),
        decide("review"),
        decide("accept"),
        decide("fail", reason="Give up on the failed check"),
        decide("replan", steps=[repair, verification], reason="Repair and then verify"),
        decide("review"),
        decide("accept"),
        decide("accept"),
    )

    def outcome(envelope):
        if envelope.message_type == MessageType.VERIFY_REQUEST:
            return REVIEW_PASS
        if envelope.payload.get("step_key") == "v1":
            return WORK_FAILED
        return WORK_OK

    h = drive(claude, outcome)
    assert h.final().payload["status"] == "completed"
    assert any("fail is not allowed" in turn["text"] for turn in claude.turns())
    assert [item.payload["step_key"] for item in h.work_items] == ["s1", "v1", "fix", "v2"]


def test_resumed_decision_still_refuses_fail_while_retries_remain(planner_claude, agent_db, monkeypatch):
    """A restarted decision on an unresolved verification failure still refuses fail while retries remain."""
    from looper.agents.message import MessageEnvelope, TASK_ROUTER_ADDRESS

    configure(agent_db, monkeypatch, verification_workflow(escalate_on_exhaustion=True, max_step_retries=2))
    repair = step("fix", "s1", review=True)
    verification = {**step("v2", "fix"), "role": VERIFY}
    claude = planner_claude(
        plan(step("s1"), {**step("v1", "s1"), "role": VERIFY}),
        decide("fail", reason="Give up on the failed check"),
        decide("replan", steps=[repair, verification], reason="Repair and then verify"),
        decide("review"),
        decide("accept"),
        decide("accept"),
    )

    def outcome(envelope):
        if envelope.message_type == MessageType.VERIFY_REQUEST:
            return REVIEW_PASS
        if envelope.payload.get("step_key") == "v1":
            return WORK_FAILED
        return None if not getattr(outcome, "released", False) else WORK_OK

    async def scenario(h):
        await h.start()
        await h.until(lambda: len(h.held) == 1 and any(item.key == "v1" for item in h.planner._plan.steps))
        plan = h.planner._plan
        source = next(item for item in plan.steps if item.key == "s1")
        failed = next(item for item in plan.steps if item.key == "v1")
        source.status = "verified"
        failed.status = "deciding"
        failed.role = VERIFY
        failed.result = dict(WORK_FAILED)
        failed.retries = 0
        plan.journal.append(_verification_entry(failed, status="failed", infra=False,
                                                repair_after_index=failed.index))
        outcome.released = True
        await h.bus.publish(MessageEnvelope.create(
            source=TASK_ROUTER_ADDRESS, target=h.planner.agent_address,
            message_type=MessageType.TASK_RESUME, payload={"task_id": "t1"}))
        assert (await h.finished()).payload["status"] == "completed"
        assert any("fail is not allowed" in turn["text"] for turn in claude.turns())

    drive(claude, outcome, scenario)


def test_exhaustion_without_a_decision_opens_the_bound_gate(planner_claude, agent_db, monkeypatch):
    configure(agent_db, monkeypatch, {
        "key": "plain", "name": "Plain", "escalate_on_exhaustion": True, "max_step_retries": 0, "roles": []})
    claude = planner_claude(plan(step("s1")), "<error>")

    async def scenario(h):
        await h.start()
        await h.until(lambda: h.final() or (h.planner._plan and h.planner._plan.waiting_gates()))

    h = drive(claude, lambda envelope: WORK_FAILED, scenario)
    assert h.final() is None
    waiting = h.planner._plan.waiting_gates()
    assert len(waiting) == 1
    question = waiting[0].gate.agenda[0].question
    assert "Failing step: s1" in question and "tests fail" in question
    assert waiting[0].gate.purpose.value == "exhaustion"


def test_exhaustion_prompt_does_not_offer_fail_and_binds_the_gate_question(
    planner_claude, agent_db, monkeypatch,
):
    configure(agent_db, monkeypatch, {
        "key": "plain", "name": "Plain", "escalate_on_exhaustion": True, "max_step_retries": 0, "roles": []})
    gate = {"id": "g1", "kind": "gate", "topic": "how to proceed",
            "agenda": [{"question": "What should we do next?"}], "depends_on": []}
    claude = planner_claude(
        plan(step("s1")),
        decide("replan", steps=[gate, step("next", "g1")], reason="Ask the operator"),
    )

    async def scenario(h):
        await h.start()
        await h.until(lambda: h.final() or (h.planner._plan and h.planner._plan.waiting_gates()))

    h = drive(claude, lambda envelope: WORK_FAILED, scenario)
    allowed = [line for turn in claude.turns() for line in turn["text"].splitlines()
               if line.startswith("Allowed decisions now:")]
    assert allowed and all("fail" not in line for line in allowed)
    question = h.planner._plan.waiting_gates()[0].gate.agenda[0].question
    assert "What should we do next?" in question
    assert "Failing step: s1" in question and "tests fail" in question


@pytest.mark.parametrize("passed,decision", [(False, "fail"), (False, "replan"), (True, "accept")])
def test_required_acceptance_evidence_at_retry_exhaustion(
    planner_claude, agent_db, monkeypatch, passed, decision,
):
    from looper.agents import acceptance_decisions

    configure(agent_db, monkeypatch, {
        "key": "plain", "name": "Plain", "escalate_on_exhaustion": True, "max_step_retries": 0, "roles": []})
    agent_db.get_task_project.return_value["acceptance_checks"] = "local"
    monkeypatch.setattr(acceptance_decisions, "_collect", AsyncMock())
    monkeypatch.setattr(acceptance_decisions, "_head", AsyncMock(return_value=(None, None)))
    monkeypatch.setattr(acceptance_decisions.step_check_runs, "list_runs", AsyncMock(return_value=[{
        "step_id": "s1", "check_id": "c1", "attempt": 1, "run": 1, "state": "passed" if passed else "failed",
    }]))
    item = {**step("s1"), "checks": [{"id": "c1", "criterion": 1, "type": "command", "command": "exit 0"}]}
    if decision == "replan":
        reply = decide("replan", steps=[GATE], reason="Ask the operator")
    elif decision == "fail":
        reply = decide("fail", reason="Stop after the failed check")
    else:
        reply = decide("accept")
    claude = planner_claude(plan(item), reply, "<error>")

    async def scenario(h):
        await h.start()
        await h.until(lambda: h.final() or (h.planner._plan and h.planner._plan.waiting_gates()))

    h = drive(claude, lambda _: WORK_OK, scenario)
    waiting = h.planner._plan.waiting_gates()
    if passed:
        assert h.final().payload["status"] == "completed"
        assert not waiting
    else:
        if decision == "fail":
            assert any("fail is not allowed" in turn["text"] for turn in claude.turns())
        assert h.final() is None
        (gate,) = waiting
        assert gate.gate.purpose.value == "exhaustion"
        question = gate.gate.agenda[0].question
        assert "Failing step: s1" in question and "c1" in question


def test_exhaustion_gate_update_cannot_drop_the_failing_step():
    from looper.agents.user_gates import AgendaItem, GatePurpose, GateState, GateView
    from looper.agents.tiers.planner_protocol import _gate_changes

    question = "What should we do next? Failing step: s1. Error: tests fail"
    view = PlanView(started={"g1": ()}, pending={}, gates={
        "g1": GateView(GateState.OPEN, (AgendaItem("q1", question),), GatePurpose.EXHAUSTION)})
    with pytest.raises(ProtocolError, match="bound"):
        _gate_changes({"gates": [{"id": "g1", "action": "update", "topic": "how to proceed",
                                  "agenda": [{"id": "q1", "question": "What should we do next?", "status": "open"}],
                                  "note": "reworded"}]}, view)
