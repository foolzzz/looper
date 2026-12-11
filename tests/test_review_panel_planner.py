"""Review panels settle through dependency conditions on the Planner's bus path."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents.message import MessageType
from looper.db import task_roles
from looper.db.llm_records import start_record as _real_start_record, finish_record as _real_finish_record
from looper.db.plans import save as _real_save_plan
from tests.db_support import DSN, run_db
from tests.test_planner_agent import (FINAL_RESULT, REVIEW_PASS, WORK_OK, _project, chat, decide, drive, plan, step)

MEMBERS = ["review_a", "review_b", "review_c"]
PANEL = {"key": "panel", "name": "Review panel", "review_panel": {
    "members": MEMBERS, "accept_when": {"all_of": ["review_a", "review_b"]}},
    "distinct_reviewer_runtime": True,
    "roles": [{"key": member, "kind": "review", "role_prompt": "Review the work."} for member in MEMBERS]}
BLOCK = {"passed": False, "summary": "Needs a fix", "findings": [
    {"severity": "blocking", "where": "calc.py:4", "text": "Handle empty input"}]}
PASSED_PANEL_SUMMARY = (
    "## Process record\n\n"
    "- Roles: 未记录\n"
    "- Reviews: s1 第 1 轮 / s1/review_c: 通过, 0 blocking; "
    "s1 第 1 轮 / s1/review_b: 通过, 0 blocking; "
    "s1 第 1 轮 / s1/review_a: 通过, 0 blocking\n"
    "- Verification: 未记录\n"
    "- Escalations: 未记录\n\n"
    "Full record: task page / looper_tasks get"
)


def configure(agent_db: Any, monkeypatch: pytest.MonkeyPatch, **changes: Any) -> None:
    workflow = {**PANEL, **changes}
    agent_db.get_task_project.return_value = {**_project(), "task_workflow": workflow}
    rows = [{"task_id": "t1", "role_key": member, "version": 1, "kind": "review", "via": "workflow",
             "role_prompt": "Review the work.", "harness": None, "profile_id": None,
             "reason": "workflow", "profile_name": None, "profile_allowed": False} for member in MEMBERS]
    monkeypatch.setattr(task_roles, "current", AsyncMock(return_value=rows))
    monkeypatch.setattr(task_roles, "get", AsyncMock(side_effect=lambda _, key, *args, **kw: next(
        row for row in rows if row["role_key"] == key)))


def held_reviews(envelope):
    return None if envelope.message_type == MessageType.VERIFY_REQUEST else WORK_OK


@pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
def test_panel_seats_merge_into_the_real_attempt_and_link_the_deciding_turn(
    planner_claude, agent_db, monkeypatch, tmp_path,
):
    from looper.db import llm_records, plans
    from fake_claude import fake_claude
    from looper.agents.tiers import worker as worker_module
    from looper.agents.tiers.worker import WorkerConfig, WorkerPool
    from tests.runtime_model_helpers import builtin_launch
    from tests.test_planner_agent import Harness
    from dataclasses import replace

    configure(agent_db, monkeypatch, review_panel={"members": MEMBERS, "accept_when": {"all_of": MEMBERS}})
    monkeypatch.setattr(plans, "save", _real_save_plan)
    monkeypatch.setattr(llm_records, "start_record", _real_start_record)
    monkeypatch.setattr(llm_records, "finish_record", _real_finish_record)
    settings = builtin_launch().settings

    async def runtime_settings(role, *args, **kwargs):
        return replace(settings, profile=replace(settings.profile,
            runtime=replace(settings.profile.runtime, id='synthetic-' + role.value)))

    monkeypatch.setattr(worker_module, 'load_agent_settings', runtime_settings)
    claude = planner_claude(plan(step("s1", review=True)), decide("review"), decide("fail", reason="Fix findings"))

    async def scenario(pool):
        await pool.execute("INSERT INTO projects(id,name) VALUES ('proj-1','Synthetic project')")
        await pool.execute("INSERT INTO tasks(id,requirement,project_id) VALUES ('t1','Synthetic task','proj-1')")
        h = Harness(tmp_path, claude, lambda envelope: None)
        reviews = 0
        try:
            await h.start()
            while h.final() is None:
                await h.until(lambda: bool(h.held) or h.final() is not None)
                if not h.held:
                    break
                envelope = h.held[0]
                review = envelope.message_type == MessageType.VERIFY_REQUEST
                reviews += int(review)
                report = (BLOCK if reviews == 1 else REVIEW_PASS) if review else {
                    'status': 'completed', 'summary': 'Synthetic work ready', 'changed_files': {}}
                event = {'type': 'result', 'subtype': 'success', 'result': json.dumps(report)}
                executable = fake_claude(tmp_path / 'attempt-runtime',
                    'import sys\nsys.stdin.readline()\n' + f'print({json.dumps(event)!r}, flush=True)\n')
                workers = WorkerPool(config=WorkerConfig(claude_bin=executable), runtime_root=tmp_path / 'workers')
                result = await workers._execute(envelope, is_verify=review)
                assert result.get('passed') == report['passed'] if review else result['status'] == 'completed', result
                await h.release(result)
            assert (await h.finished()).payload["status"] == "failed"
            rows = await pool.fetch("SELECT id,decision,review_runs,review_outcome,blocking_findings,failure_kind "
                                    "FROM step_attempts WHERE task_id='t1'")
            assert len(rows) == 1
            row = rows[0]
            assert (row['decision'], row['review_runs'], row['review_outcome'], row['blocking_findings'],
                    row['failure_kind']) == ('fail', 3, 'not_passed', 1, 'review_rejected')
            assert all(message.payload['attempt_id'] == row['id'] for message in h.dispatched)
            assert await pool.fetchval("SELECT count(*) FROM llm_records WHERE task_id='t1' "
                                       "AND attempt_id=$1 AND run_kind='planner'", row['id']) == 1
            assert await pool.fetchval("SELECT count(*) FROM llm_records WHERE task_id='t1' "
                                       "AND attempt_id=$1 AND run_kind='reviewer'", row['id']) == 3
            assert await pool.fetchval("SELECT count(*) FROM llm_records WHERE task_id='t1' "
                                       "AND attempt_id=$1 AND run_kind='worker'", row['id']) == 1
            assert await pool.fetchval("SELECT count(*) FROM step_attempts WHERE decision IS NULL") == 0
        finally:
            await h.planner.stop()
            await h.bus.shutdown()

    run_db(scenario, monkeypatch, timeout=30)


def test_decision_prompt_lists_compact_readable_review_rounds_once(planner_claude, agent_db, monkeypatch):
    configure(agent_db, monkeypatch, review_panel={'members': MEMBERS, 'accept_when': {'all_of': MEMBERS}})
    claude = planner_claude(plan(step('s1', review=True)), decide('review'), decide('accept'))

    async def scenario(h):
        await h.start()
        await h.until(lambda: len(h.reviews) == 3)
        for _ in MEMBERS:
            await h.release({**REVIEW_PASS, 'summary': '边界检查通过 ' + '说明' * 300,
                             'findings': [{'severity': 'suggestion', 'where': 'calc.py:4', 'text': '检查中文边界'}]})
        await h.finished()
        prompt = claude.turns()[-1]['text']
        section = prompt.split('Review rounds:', 1)[1].split('\n\n', 1)[0]
        for member in MEMBERS:
            assert section.count(f'round 1 · s1/{member} · passed · 0 blocking: 边界检查通过') == 1
        stored = [entry['summary'] for entry in agent_db.store.journal['t1'] if entry['kind'] == 'review_round']
        assert stored and all('检查中文边界' in text and '边界检查通过' in text and '\\u' not in text for text in stored)
        assert 'round 0' not in section and '"round"' not in section and r'\u' not in section
        assert '…' in section and len(section) < 1200

    drive(claude, held_reviews, scenario)


@pytest.mark.parametrize("action", ["nudge", "kill"])
def test_supervision_accepts_the_running_work_and_review_steps_it_lists(
    planner_claude, agent_db, monkeypatch, action,
):
    from looper.agents.tiers import planner as planner_module
    from tests.test_planner_agent import reply

    accepted = []
    parse_supervise = planner_module.parse_supervise

    def parse(text, running):
        accepted.append(running)
        return parse_supervise(text, running)

    monkeypatch.setattr(planner_module, "parse_supervise", parse)
    configure(agent_db, monkeypatch, review_panel={"members": ["review_a"], "accept_when": "review_a"})
    fields = {"text": "Report your progress"} if action == "nudge" else {"reason": "Review is stalled"}
    supervision = reply({"reviews": [{"step": "s1/review_a", "action": action, **fields}]})
    claude = planner_claude(plan(step("s1", review=True), step("s2")), decide("review"), supervision,
                           decide("fail", reason="Review did not finish"))

    def outcome(envelope):
        return WORK_OK if envelope.message_type == MessageType.WORK_ITEM and envelope.payload["step_key"] == "s1" else None

    async def scenario(h):
        await h.start()
        await h.until(lambda: len(h.reviews) == 1 and len(h.work_items) == 2)
        await h.planner._supervise()
        message = claude.turns()[2]["text"]
        reports = message.split("Workers running now and what they have done lately:\n", 1)[1].split("\n\n", 1)[0]
        listed = frozenset(line.split()[1] for line in reports.splitlines() if line.startswith("Step "))
        assert listed == {"s2", "s1/review_a"}
        assert accepted == [listed]
        if action == "nudge":
            assert len(claude.turns()) == 3  # no contract-repair turn
            assert h.forwarded[0].target == h.reviews[0].target
            assert not h.killed
        else:
            assert len(claude.turns()) == 4
            assert "Step s1 (step 1) has its Reviewer's result" in claude.turns()[3]["text"]
            assert h.planner._plan.steps[0].result["verify_passed"] is False
            assert h.final().payload["status"] == "failed"

    drive(claude, outcome, scenario)


def test_required_reviews_release_accept_before_advisory_but_delivery_waits(
    planner_claude, agent_db, monkeypatch,
):
    configure(agent_db, monkeypatch)
    claude = planner_claude(plan(step("s1", review=True)), decide("review"), decide("accept"))

    def outcome(envelope):
        return None if envelope.message_type == MessageType.VERIFY_REQUEST else {
            **WORK_OK, "runtime_id": "runtime-from-worker-run"}

    async def scenario(h):
        await h.start()
        await h.until(lambda: len(h.reviews) == 3)
        assert len(h.held) == 3
        assert all(e.payload["severity"] for e in h.reviews)
        assert all(e.payload["worker_runtime_id"] == "runtime-from-worker-run" for e in h.reviews)
        assert all(e.payload["worker_id"] == h.planner._plan.steps[0].worker_id for e in h.reviews)
        await h.release(REVIEW_PASS)
        await h.release(REVIEW_PASS)
        await h.until(lambda: h.planner._plan.steps[0].status == "verified")
        assert h.final() is None
        assert h.planner._plan.progress_summary() == "1/1 完成"
        await h.release(REVIEW_PASS)
        final = await h.finished()
        assert final.payload["status"] == "completed"
        assert final.payload["summary"] == FINAL_RESULT + "\n\n" + PASSED_PANEL_SUMMARY
        assert final.payload["process_record"]["delivery_summary"] == PASSED_PANEL_SUMMARY
        assert final.payload["process_record"]["sections"]["Reviews"]
    drive(claude, outcome, scenario)


def test_failed_required_seat_waits_for_all_required_and_merges_locations(planner_claude, agent_db, monkeypatch):
    configure(agent_db, monkeypatch)
    claude = planner_claude(plan(step("s1", review=True)), decide("review"), decide("fail", reason="Fix both"))

    async def scenario(h):
        await h.start()
        await h.until(lambda: len(h.reviews) == 3)
        await h.release(BLOCK)
        await h.until(lambda: h.planner._plan.steps[1].status == "verified")
        assert len(claude.turns()) == 2
        await h.release({**BLOCK, "findings": [{**BLOCK["findings"][0], "where": "calc.py:9"}]})
        await h.finished()
        report = claude.turns()[-1]["text"]
        assert all(text in report for text in ("calc.py:4", "calc.py:9", "review_a", "review_b"))
        findings = h.planner._plan.steps[0].result["verify_findings"]
        assert [(f["member"], f["severity"], f["where"], f["text"]) for f in findings] == [
            ("review_a", "blocking", "calc.py:4", "Handle empty input"),
            ("review_b", "blocking", "calc.py:9", "Handle empty input")]
    drive(claude, held_reviews, scenario)


def test_k_of_releases_after_two_passes_and_keeps_last_review_running(planner_claude, agent_db, monkeypatch):
    configure(agent_db, monkeypatch, review_panel={"members": MEMBERS, "accept_when": {"k_of": 2, "of": MEMBERS}})
    claude = planner_claude(plan(step("s1", review=True)), decide("review"), decide("accept"))

    async def scenario(h):
        await h.start()
        await h.until(lambda: len(h.reviews) == 3)
        await h.release(REVIEW_PASS)
        await h.release(REVIEW_PASS)
        await h.until(lambda: h.planner._plan.steps[0].status == "verified")
        assert len(h.held) == 1 and h.final() is None
        await h.release(REVIEW_PASS)
        await h.finished()
    drive(claude, held_reviews, scenario)


@pytest.mark.parametrize("condition", [
    {"all_of": MEMBERS[:2]},
    {"k_of": 2, "of": MEMBERS},
    {"any_of": [{"all_of": MEMBERS[:2]}, MEMBERS[2]]},
])
def test_late_blocking_gets_a_decision_that_can_retry(condition, planner_claude, agent_db, monkeypatch):
    configure(agent_db, monkeypatch, review_panel={"members": MEMBERS, "accept_when": condition})
    claude = planner_claude(plan(step("s1", review=True)), decide("review"), decide("accept"),
                            decide("retry", feedback="Handle the late empty-input finding"),
                            decide("review"), decide("accept"))

    async def scenario(h):
        await h.start()
        await h.until(lambda: len(h.reviews) == 3)
        await h.release(REVIEW_PASS)
        await h.release(REVIEW_PASS)
        await h.until(lambda: h.planner._plan.steps[0].status == "verified")
        await h.release(BLOCK)
        await h.until(lambda: len(h.reviews) == 6)
        message = claude.turns()[3]["text"]
        assert "[DECISION]" in message
        assert all(text in message for text in ("review_c", "calc.py:4", "Handle empty input", "blocking"))
        assert any(entry.kind.value == "late_review" for entry in h.planner._plan.journal)
        assert len(h.work_items) == 2
        assert h.work_items[-1].payload["feedback"] == ["Handle the late empty-input finding"]
        for _ in MEMBERS:
            await h.release(REVIEW_PASS)
        assert (await h.finished()).payload["status"] == "completed"
    drive(claude, held_reviews, scenario)


@pytest.mark.parametrize("condition", [{"all_of": MEMBERS[:2]}, {"k_of": 2, "of": MEMBERS}])
@pytest.mark.parametrize("removed", [False, True], ids=["retained-worktree", "removed-worktree"])
def test_late_blocker_retries_merged_work_in_a_fresh_workspace(
    condition, removed, planner_claude, agent_db, monkeypatch,
):
    from looper.agents.step_workspaces import StepWorkspaceState

    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    configure(agent_db, monkeypatch, review_panel={"members": MEMBERS, "accept_when": condition})
    agent_db.get_task_project.return_value["step_workspaces"] = "worktree"
    claude = planner_claude(plan(step("s1", review=True), step("s2")),
        decide("review"), decide("accept"), decide("retry", feedback="Fix the late blocker"),
        decide("review"), decide("accept"), decide("accept"))
    attempts = []

    def git(where, *args):
        return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgSign=false", *args],
            cwd=where, check=True, capture_output=True, text=True, timeout=10).stdout.strip()

    def outcome(envelope):
        if envelope.message_type == MessageType.VERIFY_REQUEST or envelope.payload["step_key"] == "s2":
            return None
        context = envelope.payload["context"]
        directory = Path(context["work_dir"])
        attempts.append({"context": context, "head": git(directory, "rev-parse", "HEAD"),
                         "other": (directory / "other.txt").exists()})
        (directory / "output.txt").write_text(f"attempt {len(attempts)}\n")
        return WORK_OK

    async def scenario(h):
        h.work_dir.mkdir()
        git(h.work_dir, "init", "-q", "-b", "main")
        git(h.work_dir, "config", "user.name", "Example")
        git(h.work_dir, "config", "user.email", "dev@example.org")
        git(h.work_dir, "commit", "--allow-empty", "-qm", "Initial")
        await h.start()
        await h.until(lambda: len(h.reviews) == 3)
        # Keep the parallel worker running while the panel accepts the first attempt.
        parallel = next(e for e in h.held if e.message_type == MessageType.WORK_ITEM)
        h.held.remove(parallel)
        await h.release(REVIEW_PASS)
        await h.release(REVIEW_PASS)
        target = h.planner._plan.steps[0]
        await h.until(lambda: target.status == "verified")
        old = target.workspace
        assert old.state is StepWorkspaceState.MERGED and Path(old.path).exists()
        assert (h.work_dir / "output.txt").read_text() == "attempt 1\n"
        if removed:
            target.workspace = await h.planner._remove_workspace(old)
        # The retry must include work that landed after the first attempt was merged.
        (h.work_dir / "other.txt").write_text("later work\n")
        git(h.work_dir, "add", "other.txt")
        git(h.work_dir, "commit", "-qm", "Later work")
        latest = git(h.work_dir, "rev-parse", "HEAD")
        await h.release(BLOCK)
        await h.until(lambda: len(h.reviews) == 6)
        fresh = target.workspace
        assert fresh.id != old.id and fresh.state is StepWorkspaceState.ACTIVE
        assert fresh.base_commit == attempts[1]["head"] == latest
        assert attempts[1]["other"] and not Path(old.path).exists()
        assert fresh.result_commit != old.result_commit
        for review in h.reviews[3:]:
            assert review.payload["head"] == fresh.result_commit
            assert git(review.payload["context"]["work_dir"], "show", "HEAD:output.txt") == "attempt 2"
        for _ in MEMBERS:
            await h.release(REVIEW_PASS)
        await h.until(lambda: target.status == "verified")
        assert (h.work_dir / "output.txt").read_text() == "attempt 2\n"
        assert git(h.work_dir, "show", "HEAD:output.txt") == "attempt 2"
        await h.answer(parallel, WORK_OK)
        assert (await h.finished()).payload["status"] == "completed"

    # Two real git/review/merge rounds plus removal can exceed the ordinary scenario budget.
    drive(claude, outcome, scenario, timeout=90)


def test_suggestions_are_merged_shown_and_recorded_without_losing_delivery(planner_claude, agent_db, monkeypatch):
    configure(agent_db, monkeypatch)
    suggestion = {"severity": "suggestion", "where": "calc.py:7", "text": "Clarify the parameter name"}
    choice = "Decline review_a finding 0: the public API keeps its existing parameter name"
    claude = planner_claude(plan(step("s1", review=True)), decide("review"), decide("accept", summary=choice))

    async def scenario(h):
        await h.start()
        await h.until(lambda: len(h.reviews) == 3)
        await h.release({**REVIEW_PASS, "findings": [suggestion]})
        await h.release(REVIEW_PASS)
        await h.until(lambda: h.planner._plan.steps[0].status == "verified")
        message = claude.turns()[-1]["text"]
        assert all(text in message for text in ("suggestion", "review_a", suggestion["where"], suggestion["text"]))
        assert "take or decline" in message
        late = {**suggestion, "where": "calc.py:9", "text": "Add a usage example"}
        await h.release({**REVIEW_PASS, "findings": [late]})
        final = await h.finished()
        assert final.payload["status"] == "completed"
        assert final.payload["summary"] == FINAL_RESULT + "\n\n" + PASSED_PANEL_SUMMARY
        assert final.payload["process_record"]["delivery_summary"] == PASSED_PANEL_SUMMARY
        assert final.payload["process_record"]["sections"]["Reviews"]
        assert len(claude.turns()) == 3  # a late suggestion records advice without another decision
        stored = await agent_db.load_plan("t1")
        result = stored["steps"][0]["result"]
        assert result["verify_passed"] is True
        assert result["verify_findings"] == [{"member": "review_a", **suggestion}, {"member": "review_c", **late}]
        assert any(choice in entry.summary for entry in h.planner._plan.journal)
        assert any(entry.kind.value == "late_review" and late["text"] in entry.summary
                   for entry in h.planner._plan.journal)
    drive(claude, held_reviews, scenario)


def test_retry_stops_old_reviews_and_resets_the_round(planner_claude, agent_db, monkeypatch):
    configure(agent_db, monkeypatch)
    claude = planner_claude(plan(step("s1", review=True)), decide("review"),
                            decide("retry", feedback="Handle empty input"), decide("review"), decide("accept"))

    async def scenario(h):
        await h.start()
        await h.until(lambda: len(h.reviews) == 3)
        await h.release(BLOCK)
        await h.release(REVIEW_PASS)
        await h.until(lambda: len(h.reviews) == 6)
        assert len(h.killed) == 1
        assert all(s.retries == 1 for s in h.planner._plan.steps if s.reviews)
        for _ in MEMBERS:
            await h.release(REVIEW_PASS)
        await h.finished()
    drive(claude, held_reviews, scenario)


@pytest.mark.parametrize("invalid", ["bare", "empty-reason"])
def test_adjudication_repairs_invalid_accept_then_rechecks_acceptance(planner_claude, agent_db, monkeypatch, invalid):
    configure(agent_db, monkeypatch, adjudication=True)
    judgment = {"member": "review_a", "finding": 0, "level": "suggestion", "reason": "Already covered by validation"}
    claude = planner_claude(plan(step("s1", review=True)), decide("review"),
                            decide("accept") if invalid == "bare" else
                            decide("accept", adjudications=[{**judgment, "reason": " "}]),
                            decide("accept", adjudications=[judgment]))

    async def scenario(h):
        await h.start()
        await h.until(lambda: len(h.reviews) == 3)
        await h.release(BLOCK)
        await h.release(REVIEW_PASS)
        await h.until(lambda: h.planner._plan.steps[0].status == "verified")
        prompt = claude.turns()[2]["text"]
        assert "Allowed decisions now: accept (downgrade named blocking findings to suggestions with a reason each, then accept)" in prompt
        assert '"decision": "accept", "adjudications": [' in claude.prompts()[-1]
        assert h.planner._plan.steps[1].result["status"] == "passed_by_adjudication"
        assert h.planner._plan.steps[0].result["verify_findings"][0]["severity"] == "suggestion"
        assert h.planner._plan.steps[0].result["verify_passed"] is True
        stored = await agent_db.load_plan("t1")
        assert [json.loads(e["summary"]) for e in stored["journal"]
                if e["kind"] == "review_adjudicated"] == [judgment]
        assert "reason" in claude.turns()[-1]["text"]
        if invalid == "bare":
            from looper.agents.tiers.planner_protocol import ADJUDICATED_ACCEPT
            assert ADJUDICATED_ACCEPT in claude.turns()[-1]["text"]
            assert "review_a finding 0" in claude.turns()[-1]["text"]
        await h.release(REVIEW_PASS)
        await h.finished()
    drive(claude, held_reviews, scenario)


@pytest.mark.parametrize("adjudication", [False, True])
def test_failed_panel_cannot_be_accepted_without_adjudication(planner_claude, agent_db, monkeypatch, adjudication):
    configure(agent_db, monkeypatch, adjudication=adjudication)
    claude = planner_claude(plan(step("s1", review=True)), decide("review"), decide("accept"),
                            decide("fail", reason="Required review failed"))

    async def scenario(h):
        await h.start()
        await h.until(lambda: len(h.reviews) == 3)
        await h.release(BLOCK)
        await h.release(REVIEW_PASS)
        assert (await h.finished()).payload["status"] == "failed"
        assert "accept is not allowed" in claude.turns()[-1]["text"]
        if not adjudication:
            assert "Allowed decisions now: retry (2 left), replan, fail." in claude.turns()[2]["text"]
    drive(claude, held_reviews, scenario)


@pytest.mark.parametrize("case", ["blocking", "multiple", "advisory", "off", "pending", "refused", "failure",
                                  "no-findings", "escalate", "verification-repair", "work"])
def test_decision_offers_adjudicated_accept_only_when_downgrades_can_pass(tmp_path, case):
    from copy import deepcopy
    from dataclasses import replace
    from looper.agents.tiers.planner import PlannerAgent, PlanStep, TaskPlan
    from looper.agents.tiers.planner_protocol import DecisionContext, ProtocolError, ResultKind

    agent = PlannerAgent(task_id="example", runtime_root=tmp_path)
    agent._workflow = {"adjudication": case != "off"}
    target = PlanStep("work", 0, "Work", accept_when={"all_of": [
        {"step": "seat_a", "on": "passed"}, {"step": "seat_b", "on": "passed"}]})
    seats = [PlanStep("seat_a", 1, "Review", reviews="work", role="review_a", status="verified", result=deepcopy(BLOCK)),
             PlanStep("seat_b", 2, "Review", reviews="work", role="review_b", status="verified", result=deepcopy(REVIEW_PASS))]
    if case == "multiple":
        seats[1].result = deepcopy(BLOCK)
    elif case == "advisory":
        seats.append(PlanStep("seat_c", 3, "Review", reviews="work", role="review_c", status="verified", result=deepcopy(BLOCK)))
    elif case == "pending":
        seats[1].status, seats[1].result = "dispatched", None
    elif case in {"refused", "failure"}:
        seats[0].result[case] = True
    elif case == "no-findings":
        seats[0].result["findings"] = []
    task = TaskPlan("plan", "goal", "Work", "", steps=[target, *seats])
    context = DecisionContext(target.label, ResultKind.REVIEW, False, True, 0)
    if case == "escalate":
        context = replace(context, escalate=True)
    elif case == "verification-repair":
        context = replace(context, verification_repair_required=True)
    elif case == "work":
        context = replace(context, result=ResultKind.WORK)
    before = deepcopy([seat.result for seat in seats])
    prompt = agent._decision_message(task, target, context, [])
    choices = prompt.split("Allowed decisions now: ", 1)[1].split("\n", 1)[0]
    assert ("accept (downgrade named blocking findings" in choices) == (case in {"blocking", "multiple", "advisory"})
    from looper.agents.tiers.planner_protocol import ADJUDICATED_ACCEPT, ADJUDICATION_RULES, reply_contract
    offered = case in {"blocking", "multiple", "advisory"}
    expected = [d.value if d.value != "retry" else "retry (2 left)" for d in context.allowed()]
    if offered:
        expected.insert(0, ADJUDICATED_ACCEPT)
    assert choices.removesuffix(".").split("; " if offered else ", ") == expected
    assert ADJUDICATION_RULES not in prompt
    assert reply_contract(review_panel=True, adjudication=True).count(ADJUDICATION_RULES) == 1
    assert [seat.result for seat in seats] == before
    with pytest.raises(ProtocolError, match="accept is not allowed") as refused:
        agent._panel_decision(decide("accept"), task, target, context, task.view())
    if offered:
        assert f"allowed now: {ADJUDICATED_ACCEPT}; retry; replan; fail" in str(refused.value)
        assert "review_a finding 0" in str(refused.value)
        assert "reason" in str(refused.value)
        assert ("review_b finding 0" in str(refused.value)) == (case == "multiple")
        assert "review_c finding 0" not in str(refused.value)
    else:
        from looper.agents.tiers.planner_protocol import parse_decision
        with pytest.raises(ProtocolError) as original:
            parse_decision(decide("accept"), context, task.view())
        assert str(refused.value) == str(original.value)
    if offered:
        judgments = [{"member": seat.role, "finding": 0, "level": "suggestion", "reason": "Outside the requested scope"}
                     for seat in seats[:2] if seat.result.get("findings")]
        parsed = agent._panel_decision(decide("accept", adjudications=judgments), task, target, context, task.view())
        assert parsed.decision.value == "accept" and parsed.adjudications == tuple(judgments)
        if case != "multiple":
            from looper.agents.tiers.planner_protocol import ADJUDICATION_RULES
            from tests.test_planner_agent import reply
            example = json.JSONDecoder().raw_decode(ADJUDICATION_RULES.split(": ", 1)[1])[0]
            assert agent._panel_decision(reply(example), task, target, context, task.view()).decision.value == "accept"
        else:
            with pytest.raises(ProtocolError, match="accept is not allowed") as incomplete:
                agent._panel_decision(decide("accept", adjudications=judgments[:1]), task, target, context, task.view())
            assert ADJUDICATED_ACCEPT in str(incomplete.value)
            assert "review_b finding 0" in str(incomplete.value)
            assert "review_a finding 0" in str(incomplete.value)
            assert [seat.result for seat in seats] == before


def test_partial_adjudication_repair_requires_a_complete_replacement_reply(tmp_path):
    from copy import deepcopy
    from looper.agents.tiers.planner import PlannerAgent, PlanStep, TaskPlan
    from looper.agents.tiers.planner_protocol import DecisionContext, ProtocolError, ResultKind

    agent = PlannerAgent(task_id="example", runtime_root=tmp_path)
    agent._workflow = {"adjudication": True}
    target = PlanStep("work", 0, "Work", accept_when={"step": "seat", "on": "passed"})
    result = {**BLOCK, "findings": [BLOCK["findings"][0], {**BLOCK["findings"][0], "where": "calc.py:9"}]}
    seat = PlanStep("seat", 1, "Review", reviews="work", role="review_a", status="verified", result=result)
    task = TaskPlan("plan", "goal", "Work", "", steps=[target, seat])
    context = DecisionContext(target.label, ResultKind.REVIEW, False, True, 0)
    before = deepcopy(seat.result)
    judgments = [{"member": "review_a", "finding": i, "level": "suggestion", "reason": "Outside scope"}
                 for i in range(2)]
    refusals = []
    for partial in (judgments[:1], judgments[1:]):
        with pytest.raises(ProtocolError, match="accept is not allowed") as refused:
            agent._panel_decision(decide("accept", adjudications=partial), task, target, context, task.view())
        refusals.append(str(refused.value))
        assert seat.result == before
    for refusal in refusals:
        assert all(f"review_a finding {i}" in refusal for i in range(2))
        assert "include again" in refusal
    parsed = agent._panel_decision(decide("accept", adjudications=judgments), task, target, context, task.view())
    assert parsed.decision.value == "accept" and parsed.adjudications == tuple(judgments)


@pytest.mark.parametrize("rule,counts,selected", [
    ({"any_of": ["a", "b"]}, [1, 3], ["a"]),
    ({"k_of": 2, "of": ["a", "b", "c"]}, [3, 1, 2], ["b", "c"]),
    ({"all_of": ["a", "b"]}, [1, 3], ["a", "b"]),
    ({"any_of": ["a", "b"]}, [1, 1], ["a"]),
    ({"k_of": 2, "of": ["a", "b", "c"]}, [0, 3, 1], ["c"]),
    ({"all_of": [{"any_of": ["a", "b"]}, "c"]}, [3, 1, 2], ["b", "c"]),
])
def test_adjudicated_accept_names_only_findings_needed_by_the_rule(tmp_path, rule, counts, selected):
    from looper.agents.tiers.planner import PlannerAgent, PlanStep, TaskPlan
    from looper.agents.tiers.planner_protocol import ADJUDICATED_ACCEPT, DecisionContext, ProtocolError, ResultKind
    from looper.agents.tiers.review_panel import acceptance
    from looper.agents.tiers.conditions import parse

    agent = PlannerAgent(task_id="example", runtime_root=tmp_path)
    agent._workflow = {"adjudication": True}
    names = list("abc"[:len(counts)])
    target = PlanStep("work", 0, "Work", accept_when=acceptance(parse(rule, "accept_when"), {n: n for n in names}))
    seats = [PlanStep(name, i + 1, "Review", reviews="work", role=name, status="verified",
                      result={**BLOCK, "passed": count == 0, "findings": [BLOCK["findings"][0]] * count})
             for i, (name, count) in enumerate(zip(names, counts))]
    task = TaskPlan("plan", "goal", "Work", "", steps=[target, *seats])
    context = DecisionContext(target.label, ResultKind.REVIEW, False, True, 0)
    prompt = agent._decision_message(task, target, context, [])
    assert ADJUDICATED_ACCEPT in prompt
    with pytest.raises(ProtocolError, match="accept is not allowed") as refused:
        agent._panel_decision(decide("accept"), task, target, context, task.view())
    for text in (str(refused.value), prompt):
        for seat in seats:
            for index in range(len(seat.result["findings"])):
                assert (f"{seat.role} finding {index}" in text) == (seat.role in selected)
        assert "suffices" in text
    judgments = [{"member": seat.role, "finding": index, "level": "suggestion", "reason": "Outside scope"}
                 for seat in seats if seat.role in selected for index in range(len(seat.result["findings"]))]
    assert agent._panel_decision(decide("accept", adjudications=judgments), task, target, context,
                                task.view()).decision.value == "accept"


@pytest.mark.parametrize("review_roles", [[], ["review_a"]])
def test_planner_cannot_override_fixed_panel(review_roles):
    from looper.agents.task_roles import RoleKind
    from looper.agents.tiers.planner_protocol import ProtocolError, parse_plan
    spec = {**step("s1", review=True), "review_roles": review_roles}
    with pytest.raises(ProtocolError, match="the workflow fixes the review panel"):
        parse_plan(plan(spec), {"review_a": RoleKind.REVIEW}, review_panel=True)


def test_replan_drops_target_and_its_running_advisory(planner_claude, agent_db, monkeypatch):
    configure(agent_db, monkeypatch)
    claude = planner_claude(plan(step("s1", review=True)), decide("review"),
                            decide("replan", steps=[step("s2")]), decide("accept"))

    async def scenario(h):
        await h.start()
        await h.until(lambda: len(h.reviews) == 3)
        await h.release(BLOCK)
        await h.release(REVIEW_PASS)
        await h.finished()
        assert len(h.killed) == 1
        assert all(s.status == "skipped" for s in h.planner._plan.steps if s.reviews)
    drive(claude, held_reviews, scenario)


def test_restart_redispatches_reviews_and_ignores_old_run_results(planner_claude, agent_db, monkeypatch):
    from looper.agents.message import MessageEnvelope, TASK_ROUTER_ADDRESS
    configure(agent_db, monkeypatch)
    claude = planner_claude(plan(step("s1", review=True)), decide("review"), decide("accept"))

    async def scenario(h):
        await h.start()
        await h.until(lambda: len(h.reviews) == 3)
        await h.bus.publish(MessageEnvelope.create(source=TASK_ROUTER_ADDRESS, target=h.planner.agent_address,
                                                   message_type=MessageType.TASK_RESUME, payload={}))
        await h.until(lambda: len(h.reviews) == 6)
        for _ in MEMBERS:
            await h.release(BLOCK)  # messages from the old processes cannot settle the new seats
        for _ in MEMBERS:
            await h.release(REVIEW_PASS)
        assert (await h.finished()).payload["status"] == "completed"
        assert all(s.retries == 0 for s in h.planner._plan.steps)
    drive(claude, held_reviews, scenario)


def test_panel_contract_is_opt_in_and_exposes_adjudication_only_when_enabled():
    from looper.agents.tiers.planner_protocol import REPLY_CONTRACT, reply_contract
    from tests.prompt_sections import assert_frozen
    assert reply_contract() == REPLY_CONTRACT
    assert "adjudications" not in reply_contract(review_panel=True)
    assert "adjudications" in reply_contract(review_panel=True, adjudication=True)
    panel = reply_contract(workflow_roles=True, review_panel=True)
    assert 'fixed workflow work role' in panel and 'review_roles", fixed workflow' not in panel
    assert_frozen("reply_contract", reply_contract())


def test_invalid_work_decision_cannot_bypass_panel(planner_claude, agent_db, monkeypatch):
    configure(agent_db, monkeypatch)
    claude = planner_claude(plan(step("s1", review=True)), "invalid", "still invalid", decide("accept"))

    async def scenario(h):
        await h.start()
        await h.until(lambda: len(h.reviews) == 3)
        assert h.planner._plan.steps[0].status == "completed"
        for _ in MEMBERS:
            await h.release(REVIEW_PASS)
        assert (await h.finished()).payload["status"] == "completed"
    drive(claude, held_reviews, scenario)


def test_user_restart_discards_old_passes_when_work_runs_again(planner_claude, agent_db, monkeypatch):
    from looper.agents.message import MessageEnvelope, TASK_ROUTER_ADDRESS
    from looper.agents.message import RestartMode
    configure(agent_db, monkeypatch)
    claude = planner_claude(plan(step("s1", review=True)), decide("review"),
                            decide("fail", reason="Try again later"), chat("Restarting"),
                            decide("review"), decide("accept"))

    async def scenario(h):
        await h.start()
        await h.until(lambda: len(h.reviews) == 3)
        await h.release(REVIEW_PASS)
        await h.release(BLOCK)
        await h.finished()
        saved = h.planner._plan

        async def load(*args):
            h.planner._plan = saved
        monkeypatch.setattr(h.planner, "_load_plan", load)
        h.statuses.clear()
        await h.bus.publish(MessageEnvelope.create(source=TASK_ROUTER_ADDRESS, target=h.planner.agent_address,
            message_type=MessageType.TASK_REQUEST, payload={"restart": RestartMode.CONTINUE, "ended": "failed"}))
        await h.until(lambda: len(h.reviews) == 6)
        # A restart re-runs the same attempt without spending a retry: the seats stay bound to the target's
        # attempt number, their old verdicts discarded.
        target = next(s for s in saved.steps if s.accept_when is not None)
        assert all(s.retries == target.retries for s in saved.steps if s.reviews)
        assert all(s.result is None for s in saved.steps if s.reviews)
        for _ in MEMBERS:
            await h.release(REVIEW_PASS)
        assert (await h.finished()).payload["status"] == "completed"
    drive(claude, held_reviews, scenario)


def test_isolated_review_keeps_its_workspace_without_blocking_accepted_downstream(
    planner_claude, agent_db, monkeypatch,
):
    from pathlib import Path
    from tests.test_planner_workspaces import git, init_repo
    configure(agent_db, monkeypatch)
    agent_db.get_task_project.return_value["step_workspaces"] = "worktree"
    claude = planner_claude(plan(step("s1", review=True), step("s2"), step("s3", "s1")),
                            decide("review"), decide("accept"), decide("accept"), decide("accept"))

    def outcome(envelope):
        if envelope.message_type == MessageType.VERIFY_REQUEST:
            return None
        directory = Path(envelope.payload["context"]["work_dir"])
        if envelope.payload["step_key"] == "s1":
            (directory / "result.txt").write_text("review this output\n")
            return {**WORK_OK, "head": git(directory, "rev-parse", "HEAD")}
        return WORK_OK

    async def scenario(h):
        init_repo(h.work_dir)
        await h.start()
        await h.until(lambda: len(h.reviews) == 3)
        reviewed = Path(h.reviews[0].payload["context"]["work_dir"])
        frozen = h.reviews[0].payload["head"]
        assert frozen == git(reviewed, "rev-parse", "HEAD")
        assert reviewed != h.work_dir
        await h.release(REVIEW_PASS)
        await h.release(REVIEW_PASS)
        await h.until(lambda: any(e.payload["step_key"] == "s3" for e in h.work_items))
        assert reviewed.is_dir() and git(reviewed, "rev-parse", "HEAD") == frozen
        assert (h.work_dir / "result.txt").read_text() == "review this output\n"
        await h.release(REVIEW_PASS)
        await h.finished()
    drive(claude, outcome, scenario)


@pytest.mark.parametrize("mode,commit_output", [("shared", True), ("shared", False), ("worktree", False)])
def test_panel_reviews_use_independent_commits_while_another_step_commits(
    planner_claude, agent_db, monkeypatch, tmp_path, mode, commit_output,
):
    from pathlib import Path
    from fake_claude import fake_claude
    from looper.agents.tiers.worker import WorkerConfig, WorkerPool
    from tests.test_review_panel_workspaces import git
    from tests.test_planner_workspaces import init_repo

    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    configure(agent_db, monkeypatch)
    agent_db.get_task_project.return_value["step_workspaces"] = mode
    claude = planner_claude(plan(step("s1", review=True), step("s2")),
                            decide("review"), decide("accept"), decide("accept"))

    def outcome(envelope):
        if envelope.message_type == MessageType.WORK_ITEM and envelope.payload["step_key"] == "s1":
            directory = Path(envelope.payload["context"]["work_dir"])
            (directory / "result.txt").write_text("reviewed output\n")
            if commit_output:
                git(directory, "add", "result.txt")
                git(directory, "commit", "-qm", "Deliver result")
            return {**WORK_OK, "head": git(directory, "rev-parse", "HEAD"), "runtime_id": "runtime-test-worker"}
        return None

    async def scenario(h):
        init_repo(h.work_dir)
        await h.start()
        await h.until(lambda: len(h.reviews) == 3)
        if mode == "shared" and not commit_output:
            assert "result.txt" in git(h.work_dir, "status", "--porcelain")
            assert git(h.work_dir, "diff", "--cached") == ""
            assert git(h.work_dir, "rev-parse", "HEAD") != h.reviews[0].payload["head"]
        other = next(e for e in h.work_items if e.payload["step_key"] == "s2")
        other_dir = other.payload["context"]["work_dir"]
        # The reviewer runs a real check; an independent worker commits during that run.
        executable = fake_claude(tmp_path / "review", "import json, subprocess\nfrom pathlib import Path\n"
            "before = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()\n"
            "assert Path('result.txt').read_text() == 'reviewed output\\n'\n"
            "assert not Path('review-output.txt').exists()\n"
            "Path('review-output.txt').write_text('test output')\n"
            f"subprocess.run(['git', '-C', {other_dir!r}, '-c', 'user.name=Example', "
            "'-c', 'user.email=dev@example.org', 'commit', '--allow-empty', '-qm', 'Other step'], check=True)\n"
            "after = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()\n"
            "print(json.dumps({'type': 'result', 'subtype': 'success', 'result': json.dumps("
            "{'passed': before == after, 'findings': []})}), flush=True)\n")
        pool = WorkerPool(config=WorkerConfig(claude_bin=executable), runtime_root=tmp_path / "runtime")
        directories = [Path(e.payload["context"]["work_dir"]) for e in h.reviews]
        for envelope in h.reviews:
            result = await pool._execute(envelope, is_verify=True)
            assert result["passed"] is True, result
            assert "failure" not in result
            assert git(envelope.payload["context"]["work_dir"], "rev-parse", "HEAD") == envelope.payload["head"]
            h.held.remove(envelope)
            await h.answer(envelope, result)
        assert len(set(directories)) == 3
        assert all(d != h.work_dir and str(d) != other_dir for d in directories)
        assert not (h.work_dir / "review-output.txt").exists()
        h.held.remove(other)
        await h.answer(other, WORK_OK)
        assert (await h.finished()).payload["status"] == "completed"
        assert all(s.status == "verified" for s in h.planner._plan.steps)
        assert all(not directory.exists() for directory in directories)
    drive(claude, outcome, scenario)


@pytest.mark.parametrize("staged_path,add_flags", [
    ("staged.txt", ()), ("cache/staged\t[output]\n.txt", ("-f",)),
])
def test_shared_panel_reviews_missing_staged_output_without_a_checkout_gate(
    planner_claude, agent_db, monkeypatch, staged_path, add_flags,
):
    from tests.test_planner_workspaces import init_repo
    from tests.test_review_panel_workspaces import git

    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    configure(agent_db, monkeypatch)
    agent_db.get_task_project.return_value["step_workspaces"] = "shared"
    claude = planner_claude(plan(step("s1", review=True)), decide("review"), decide("accept"))

    def outcome(envelope):
        if envelope.message_type == MessageType.VERIFY_REQUEST:
            return None
        directory = Path(envelope.payload["context"]["work_dir"])
        (directory / "result.txt").write_text("worker output\n")
        (directory / "shared.txt").unlink()
        return WORK_OK

    async def scenario(h):
        head = init_repo(h.work_dir)
        (h.work_dir / ".gitignore").write_text("cache/\n")
        staged = h.work_dir / staged_path
        staged.parent.mkdir(parents=True, exist_ok=True)
        staged.write_text("staged output\n")
        git(h.work_dir, "add", *add_flags, "--", staged_path)
        staged.unlink()  # An AD entry left in the shared index before this worker starts.
        index = (h.work_dir / ".git" / "index").read_bytes()
        await h.start()
        await h.until(lambda: len(h.reviews) == 3 or (h.planner._plan and h.planner._plan.waiting_gates()))
        assert len(h.reviews) == 3
        assert not h.planner._plan.waiting_gates()
        for envelope in h.reviews:
            directory = Path(envelope.payload["context"]["work_dir"])
            assert git(directory, "rev-parse", "HEAD") == envelope.payload["head"]
            assert (directory / staged_path).read_text() == "staged output\n"
            assert (directory / "result.txt").read_text() == "worker output\n"
            assert not (directory / "shared.txt").exists()
        for _ in MEMBERS:
            await h.release(REVIEW_PASS)
        assert (await h.finished()).payload["status"] == "completed"
        assert git(h.work_dir, "rev-parse", "HEAD") == head
        assert (h.work_dir / ".git" / "index").read_bytes() == index
        assert not staged.exists()
        assert (h.work_dir / "result.txt").read_text() == "worker output\n"

    drive(claude, outcome, scenario)


def test_panel_retry_discards_old_snapshots_and_reviews_the_new_output(planner_claude, agent_db, monkeypatch):
    from pathlib import Path
    from tests.test_review_panel_workspaces import git
    from tests.test_planner_workspaces import init_repo

    configure(agent_db, monkeypatch)
    claude = planner_claude(plan(step("s1", review=True)), decide("review"),
                            decide("retry", feedback="Fix the output"), decide("review"), decide("accept"))

    def outcome(envelope):
        if envelope.message_type == MessageType.WORK_ITEM:
            directory = Path(envelope.payload["context"]["work_dir"])
            (directory / "output.txt").write_text(str(envelope.payload["attempt"]))
            return {**WORK_OK, "head": git(directory, "rev-parse", "HEAD")}
        return None

    async def scenario(h):
        init_repo(h.work_dir)
        await h.start()
        await h.until(lambda: len(h.reviews) == 3)
        old = [Path(e.payload["context"]["work_dir"]) for e in h.reviews]
        old_head = h.reviews[0].payload["head"]
        await h.release(BLOCK)
        await h.release(REVIEW_PASS)
        await h.until(lambda: len(h.reviews) == 6)
        assert all(not directory.exists() for directory in old)
        for envelope in h.reviews[3:]:
            directory = Path(envelope.payload["context"]["work_dir"])
            assert directory not in old
            assert (directory / "output.txt").read_text() == "2"
            assert envelope.payload["head"] == git(directory, "rev-parse", "HEAD") != old_head
        for _ in MEMBERS:
            await h.release(REVIEW_PASS)
        assert (await h.finished()).payload["status"] == "completed"
    drive(claude, outcome, scenario)


@pytest.mark.parametrize("passed_seats", [0, 1])
def test_continue_at_cap_keeps_the_original_panel_snapshot(
    planner_claude, agent_db, monkeypatch, passed_seats,
):
    from looper.agents.message import MessageEnvelope, TASK_ROUTER_ADDRESS
    from looper.agents.tiers.planner import PlannerAgent
    from looper.db import llm_records
    from tests.test_planner_workspaces import init_repo
    from tests.test_review_panel_workspaces import git

    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    configure(agent_db, monkeypatch)
    project = agent_db.get_task_project.return_value
    project["task_budget_usd"] = 1
    spent = {"cost_usd": 0}
    monkeypatch.setattr(llm_records, "task_costs", AsyncMock(side_effect=lambda *a: {"t1": spent}))
    claude = planner_claude(plan(step("s1", review=True)), decide("review"), decide("accept"))

    def outcome(envelope):
        if envelope.message_type == MessageType.VERIFY_REQUEST:
            return None
        directory = Path(envelope.payload["context"]["work_dir"])
        (directory / "output.txt").write_text("reviewed output\n")
        return {**WORK_OK, "head": git(directory, "rev-parse", "HEAD")}

    async def scenario(h):
        init_repo(h.work_dir)
        await h.start()
        await h.until(lambda: len(h.reviews) == 3)
        original = h.reviews[0].payload["head"]
        worker_head = h.planner._plan.steps[0].result["worker_head"]
        for _ in range(passed_seats):
            await h.release(REVIEW_PASS)
        await h.until(lambda: sum(s.status == "verified" for s in h.planner._plan.steps) == passed_seats)
        # An independent step commits before the cap interrupts the remaining reviewers.
        (h.work_dir / "other.txt").write_text("independent output\n")
        git(h.work_dir, "add", "other.txt")
        git(h.work_dir, "commit", "-qm", "Independent work")
        spent["cost_usd"] = 1
        await h.bus.publish(MessageEnvelope.create(source=TASK_ROUTER_ADDRESS,
            target=h.planner.agent_address, message_type=MessageType.SYSTEM_EVENT, payload={"type": "supervise"}))
        assert (await h.finished()).payload["fail_kind"] == "task_budget"
        await h.planner.stop()
        project["task_budget_usd"] = 2
        agent_db.store.tasks["t1"] = {"requirement": "build", "work_dir": str(h.work_dir), "run_no": 1}
        h.statuses.clear()
        h.planner = PlannerAgent(task_id="t1", runtime_root=h.work_dir.parent, claude_bin=claude.bin)
        await h.planner.start(h.bus, run_no=1)
        await h.bus.publish(MessageEnvelope.create(source=TASK_ROUTER_ADDRESS,
            target=h.planner.agent_address, message_type=MessageType.TASK_REQUEST,
            payload={"restart": "at_cap", "project_id": "proj-1"}))
        await h.until(lambda: len(h.reviews) == 6 - passed_seats)
        assert h.planner._plan.steps[0].result["worker_head"] == worker_head
        for envelope in h.reviews[3:]:
            directory = Path(envelope.payload["context"]["work_dir"])
            assert envelope.payload["head"] == git(directory, "rev-parse", "HEAD") == original
            assert (directory / "output.txt").read_text() == "reviewed output\n"
            assert not (directory / "other.txt").exists()
        for _ in range(3 - passed_seats):
            await h.release(REVIEW_PASS)
        assert (await h.finished()).payload["status"] == "completed"
        assert len(h.work_items) == 1

    drive(claude, outcome, scenario)


@pytest.mark.parametrize("problem,stage", [
    ("detached", "freeze"), ("merge", "freeze"), ("size", "freeze"), ("git-error", "freeze"),
    ("detached", "dispatch"), ("git-error", "dispatch"),
    ("detached", "resume"),
])
def test_shared_panel_git_problems_wait_for_the_operator_then_review_saved_work(
    planner_claude, agent_db, monkeypatch, problem, stage,
):
    from looper.agents import step_workspaces as ws
    from looper.agents.message import MessageEnvelope, TASK_ROUTER_ADDRESS
    from tests.test_planner_agent import reply
    from tests.test_planner_workspaces import init_repo
    from tests.test_review_panel_workspaces import git

    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    configure(agent_db, monkeypatch)
    close_gate = reply({"reply": "The checkout is ready; continue review.", "gate": "close", "agenda": [
            {"id": "q1", "question": "Restore the checkout for review?", "status": "resolved", "answer": "Ready"}],
            "summary": {"decisions": ["Resume review"], "assumptions": [], "open": []}, "action": "none"})
    claude = planner_claude(plan(step("s1", review=True)), decide("review"), close_gate, close_gate, decide("accept"))
    snapshot, inspect = ws.snapshot_review, ws.inspect

    def break_checkout(directory):
        if problem == "detached":
            git(directory, "checkout", "-q", "--detach")
        elif problem == "merge":
            (directory / ".git" / "MERGE_HEAD").write_text(git(directory, "rev-parse", "HEAD") + "\n")
        elif problem == "size":
            monkeypatch.setattr(ws, "CHECKOUT_LIMIT_BYTES", 1)
        elif stage == "dispatch":
            monkeypatch.setattr(ws, "inspect", AsyncMock(side_effect=ws.GitError("snapshot unavailable")))
        else:
            monkeypatch.setattr(ws, "snapshot_review", AsyncMock(side_effect=ws.GitError("snapshot unavailable")))

    def outcome(envelope):
        if envelope.message_type == MessageType.VERIFY_REQUEST:
            return None
        directory = Path(envelope.payload["context"]["work_dir"])
        (directory / "output.txt").write_text("saved worker output\n")
        if stage == "freeze":
            break_checkout(directory)
        elif stage == "dispatch":
            async def freeze_then_break(*args, **kwargs):
                head = await snapshot(*args, **kwargs)
                break_checkout(directory)
                return head
            monkeypatch.setattr(ws, "snapshot_review", freeze_then_break)
        return {**WORK_OK, "head": git(directory, "rev-parse", "HEAD")}

    async def resume(h, gate):
        _, added = await agent_db.store.add_gate_message("t1", gate.label,
            {"kind": "message", "text": "Checkout restored; resume review", "via": "dashboard"})
        assert added is not None
        await h.bus.publish(MessageEnvelope.create(source=TASK_ROUTER_ADDRESS,
            target=h.planner.agent_address, message_type=MessageType.GATE_MESSAGE, payload={"gate": gate.label}))

    async def scenario(h):
        init_repo(h.work_dir)
        await h.start()
        old_reviews = []
        if stage == "resume":
            await h.until(lambda: len(h.reviews) == 3)
            old_reviews = list(h.reviews)
            break_checkout(h.work_dir)
            await h.bus.publish(MessageEnvelope.create(source=TASK_ROUTER_ADDRESS,
                target=h.planner.agent_address, message_type=MessageType.TASK_RESUME, payload={}))
        await h.until(lambda: h.planner._plan is not None and h.planner._plan.steps and (h.planner._plan.waiting_gates()
            or (h.planner._plan.steps[0].result or {}).get("status") == "failed" or h.final()))
        assert h.final() is None
        target = h.planner._plan.steps[0]
        assert target.status == "completed" and target.result["status"] == "completed"
        assert target.retries == 0 and len(h.work_items) == 1 and h.reviews == old_reviews
        for envelope in old_reviews:
            h.held.remove(envelope)
            await h.answer(envelope, BLOCK)  # interrupted reviewers cannot settle the restored round
        gate, = h.planner._plan.waiting_gates()
        expected = {"detached": "detached", "merge": "merge", "size": "limit", "git-error": "snapshot unavailable"}
        assert expected[problem] in gate.gate.findings
        # Unrelated events cannot bypass the gate and dispatch unfrozen reviews.
        await h.bus.publish(MessageEnvelope.create(source=TASK_ROUTER_ADDRESS,
            target=h.planner.agent_address, message_type=MessageType.SYSTEM_EVENT, payload={"type": "supervise"}))
        await h.until(lambda: h.bus.pending_count(h.planner.agent_id) == 0 and not h.planner._handling_message)
        assert h.reviews == old_reviews
        # Closing the gate without repairing Git must open another gate, never bypass the check.
        await resume(h, gate)
        await h.until(lambda: any(s is not gate for s in h.planner._plan.waiting_gates()))
        gate, = h.planner._plan.waiting_gates()
        assert h.reviews == old_reviews and len(h.work_items) == 1
        if problem == "detached":
            git(h.work_dir, "switch", "-q", "main")
        elif problem == "merge":
            (h.work_dir / ".git" / "MERGE_HEAD").unlink()
        elif problem == "size":
            monkeypatch.setattr(ws, "CHECKOUT_LIMIT_BYTES", 1 << 30)
        else:
            monkeypatch.setattr(ws, "inspect", inspect)
        monkeypatch.setattr(ws, "snapshot_review", snapshot)
        await resume(h, gate)
        await h.until(lambda: len(h.reviews) == len(old_reviews) + 3)
        for envelope in h.reviews[len(old_reviews):]:
            directory = Path(envelope.payload["context"]["work_dir"])
            assert (directory / "output.txt").read_text() == "saved worker output\n"
            assert git(directory, "rev-parse", "HEAD") == envelope.payload["head"]
            await h.release(REVIEW_PASS)
        assert (await h.finished()).payload["status"] == "completed"
        assert len(h.work_items) == 1 and target.retries == 0

    drive(claude, outcome, scenario)


def test_review_chosen_after_work_still_uses_the_fixed_panel(planner_claude, agent_db, monkeypatch):
    configure(agent_db, monkeypatch)
    claude = planner_claude(plan(step("s1")), decide("review"), decide("accept"))

    async def scenario(h):
        await h.start()
        await h.until(lambda: len(h.reviews) == 3)
        assert {e.payload["task_role"]["id"] for e in h.reviews} == set(MEMBERS)
        for _ in MEMBERS:
            await h.release(REVIEW_PASS)
        await h.finished()
    drive(claude, held_reviews, scenario)


@pytest.mark.parametrize("change", [
    {"member": "missing"}, {"finding": 1}, {"level": "blocking"}, {"reason": "a" * 501},
])
def test_adjudication_must_address_current_blocking_with_a_bounded_reason(tmp_path, change):
    from looper.agents.tiers.planner import PlannerAgent, PlanStep, TaskPlan
    from looper.agents.tiers.planner_protocol import DecisionContext, ProtocolError, ResultKind
    agent = PlannerAgent(task_id="example", runtime_root=tmp_path)
    agent._workflow = {"adjudication": True}
    target = PlanStep("work", 0, "Work", accept_when={"step": "seat", "on": "passed"})
    seat = PlanStep("seat", 1, "Review", reviews="work", role="review_a", status="verified", result=BLOCK)
    task = TaskPlan("plan", "goal", "Work", "", steps=[target, seat])
    context = DecisionContext(target.label, ResultKind.REVIEW, False, True, 0)
    proposal = {"member": "review_a", "finding": 0, "level": "suggestion", "reason": "Already handled", **change}
    with pytest.raises(ProtocolError):
        agent._panel_decision(decide("accept", adjudications=[proposal]), task, target, context, task.view())
    assert seat.result == BLOCK  # invalid proposals never partially change live verdicts


@pytest.mark.parametrize("panel", [False, True], ids=["without-panel", "with-panel"])
@pytest.mark.parametrize("review_all", [False, True], ids=["explicit-review", "review-all"])
def test_verification_review_policy_with_and_without_a_panel(planner_claude, agent_db, monkeypatch, panel, review_all):
    from dataclasses import replace

    configure(agent_db, monkeypatch, review_all=review_all,
              review_panel=PANEL["review_panel"] if panel else None,
              verification={"role": "verify_staging", "max_rounds": 2},
              roles=[*PANEL["roles"], {"key": "verify_staging", "kind": "work", "role_prompt": "Verify the change."}])
    rows = task_roles.current.return_value
    rows.append({**rows[0], "role_key": "verify_staging", "kind": "work", "role_prompt": "Verify the change."})
    monkeypatch.setattr(task_roles, "get", AsyncMock(side_effect=lambda _, key, *args: next(
        row for row in rows if row["role_key"] == key)))
    needs_review = not panel and not review_all
    decisions = [decide("review"), decide("accept")]
    decisions.extend(([decide("review")] if needs_review else []) + [decide("accept")])
    claude = planner_claude(plan(step("work", review=not review_all),
                                {**step("s1", "work", review=not review_all), "role": "verify_staging"}),
                            *decisions)
    def outcome(envelope):
        if envelope.message_type == MessageType.VERIFY_REQUEST:
            return REVIEW_PASS
        return None if envelope.payload["step_key"] == "work" else WORK_OK

    async def scenario(h):
        await h.start()
        await h.until(lambda: len(h.held) == 1)
        verification = h.planner._plan.steps[1]
        assert verification.review is needs_review
        # Restored steps may predate review_all and still have review=False.
        assert h.planner._needs_review(replace(verification, review=False)) is False
        assert h.planner._needs_review(replace(verification, review=True)) is (not panel)
        await h.release(WORK_OK)
        await h.finished()

    h = drive(claude, outcome, scenario)
    assert h.final().payload["status"] == "completed"
    work, verification = h.planner._plan.steps[:2]
    assert len(h.reviews) == (len(MEMBERS) if panel else 1 + needs_review)
    assert {envelope.payload["step_key"] for envelope in h.reviews} == (
        {work.label, verification.label} if needs_review else {work.label})
    assert verification.review is needs_review
    assert verification.accept_when is None
    assert h.work_items[-1].payload["verification"] is True


@pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
def test_unavailable_panel_roles_fail_without_counting_review_runs(
    planner_claude, agent_db, monkeypatch, tmp_path,
):
    from looper.db import plans
    from tests.test_planner_agent import Harness

    configure(agent_db, monkeypatch)
    monkeypatch.setattr(plans, "save", _real_save_plan)
    claude = planner_claude(plan(step("s1", review=True)), decide("review"),
                            decide("fail", reason="Review unavailable"))

    async def scenario(pool):
        await pool.execute("INSERT INTO projects(id,name) VALUES ('proj-1','Synthetic project')")
        await pool.execute("INSERT INTO tasks(id,requirement,project_id) VALUES ('t1','Synthetic task','proj-1')")

        def outcome(envelope):
            assert envelope.message_type == MessageType.WORK_ITEM
            monkeypatch.setattr(task_roles, "get", AsyncMock(return_value=None))
            return WORK_OK

        h = Harness(tmp_path, claude, outcome)
        try:
            await h.start()
            assert (await h.finished()).payload["status"] == "failed"
            row = await pool.fetchrow("SELECT review_runs,review_outcome FROM step_attempts WHERE task_id='t1'")
            assert tuple(row) == (0, "not_passed")
            assert not h.reviews
        finally:
            await h.planner.stop()
            await h.bus.shutdown()

    run_db(scenario, monkeypatch, timeout=30)
