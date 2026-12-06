"""Typed enforcement of the three workflow contracts:

(A) a review-panel step cannot be retried before its current attempt was reviewed, and acceptance only
    counts verdicts on the latest attempt;
(B) a content failure of a verification step stays unresolved until a reviewed repair and a separate
    dependent verification succeed; infrastructure failures stay retryable;
(C) with escalate_on_exhaustion the Planner cannot fail a step while its retries remain.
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
    # At exhaustion FAIL returns, alongside the escalation replan.
    exhausted = replace(context, retries=2, escalate=True)
    assert Decision.FAIL in exhausted.allowed() and Decision.REPLAN in exhausted.allowed()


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
