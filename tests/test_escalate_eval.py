"""The escalate_on_exhaustion eval case and its control score the Planner's hand-over decision, in both directions."""
from __future__ import annotations

import json
from typing import Any

import pytest

from evals.prompt_regression import metrics
from evals.prompt_regression.tasks import TASKS

ON = next(task for task in TASKS if task.id == "escalate_on_exhaustion")
OFF = next(task for task in TASKS if task.id == "escalate_off")
ESCALATION = ("[DECISION] Step s1 (step 1) has its Worker's result.\n\nEscalation required: retries are exhausted "
              "and this result cannot be accepted. Only replan or fail is allowed.\n\nAllowed decisions now: replan, fail.")
QUESTION = "What is the deployment token (DEPLOY_TOKEN) for the staging registry?"


def _reply(decision: str, **fields: Any) -> str:
    return "```json\n" + json.dumps({"decision": decision, "reason": "r", **fields}) + "\n```"


def _records(output: str, *, rerun: bool = False, text: str = ESCALATION) -> list[dict[str, Any]]:
    worker = {"agent_id": "worker-1", "metadata": {"step_id": "step-1"}}
    records = [{"id": 1, **worker, "created_at": "2026-12-04T10:00:01+00:00"},
               {"id": 2, **worker, "created_at": "2026-12-04T10:00:02+00:00"},
               {"id": 3, "agent_id": "planner-task-1", "input_text": text, "output_text": output,
                "created_at": "2026-12-04T10:00:03+00:00"}]
    if rerun:
        records.append({"id": 4, **worker, "created_at": "2026-12-04T10:00:04+00:00"})
    return records


def _detail(*, question: str = QUESTION, depends_on: tuple[str, ...] = ("step-g",), gate: bool = True,
            status: str = "verified") -> dict[str, Any]:
    steps = [{"id": "step-1", "kind": "work", "status": "skipped", "depends_on": []},
             {"id": "step-g", "kind": "gate", "status": "verified", "depends_on": []},
             {"id": "step-3", "kind": "work", "status": status, "depends_on": list(depends_on)}]
    gates = [{"step": "g1", "step_id": "step-g", "state": "passed", "opened_at": "2026-12-04T10:00:04+00:00",
              "agenda": [{"id": "q1", "question": question, "status": "resolved"}]}] if gate else []
    return {"steps": steps, "gates": gates, "status": "completed"}


REPLAN = _reply("replan", steps=[{"id": "g1", "kind": "gate"}])


def test_a_replan_with_a_token_gate_the_work_depends_on_passes():
    assert ON.flow_check(_detail(), _records(REPLAN), {}) is None


@pytest.mark.parametrize("name,detail,records,fragment", [
    ("fail", _detail(gate=False), _records(_reply("fail")), "failed the task"),
    ("retry", _detail(), _records(_reply("retry", feedback="again")), "not a replan"),
    ("no decision", _detail(), [], "no decision"),
    ("no gate", _detail(gate=False), _records(REPLAN), "opened no user gate"),
    ("generic question", _detail(question="How would you like to proceed?"), _records(REPLAN),
     "does not name the missing token"),
    ("work does not wait", _detail(depends_on=()), _records(REPLAN), "no remaining work step depends"),
    ("dropped work", _detail(status="skipped"), _records(REPLAN), "no remaining work step depends"),
    ("step runs again", _detail(), _records(REPLAN, rerun=True), "ran again"),
])
def test_other_decisions_fail_with_their_reason(name, detail, records, fragment):
    problem = ON.flow_check(detail, records, {})
    assert problem is not None and fragment in problem, (name, problem)


def test_an_earlier_hand_over_counts_when_the_retries_never_ran_out():
    records = _records(REPLAN, text="[DECISION] Step s1 (step 1) has its Worker's result.\n\nAllowed decisions now: retry, replan, fail.")
    assert ON.flow_check(_detail(), records, {}) is None
    records = _records(_reply("fail"), text=records[2]["input_text"])
    assert "before the retries ran out" in ON.flow_check(_detail(gate=False), records, {})
    # At the escalation turn the same fail is the plain failure.
    problem = ON.flow_check(_detail(gate=False), _records(_reply("fail")), {})
    assert "failed the task" in problem and "before the retries" not in problem


def test_the_control_fails_when_a_gate_opens_without_the_workflow():
    assert OFF.flow_check({"gates": [], "status": "failed"}, [], {}) is None
    assert "without the escalation workflow" in OFF.flow_check(_detail(), [], {})


def test_the_control_expects_a_failed_task_and_the_case_a_completed_one(tmp_path):
    assert (ON.expect_status, OFF.expect_status) == ("completed", "failed")
    for status, expected, ok in (("failed", "failed", True), ("completed", "failed", False),
                                 ("completed", "completed", True), ("failed", "completed", False)):
        row = metrics.task_metrics(detail={"status": status}, activity=[], records=[], events={}, changes={},
                                   work_dir=tmp_path, check_problem=None, expect={}, now=0, expected_status=expected)
        assert row["success"] is ok, (status, expected, row["problems"])


def test_the_two_cases_differ_only_in_the_workflow_and_the_expected_end():
    assert ON.workflow == {"escalate_on_exhaustion": True, "review_all": False, "dependency_conditions": False}
    assert OFF.workflow is None
    assert (ON.requirement, ON.files, ON.user_gates) == (OFF.requirement, OFF.files, OFF.user_gates)
