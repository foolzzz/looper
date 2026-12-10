"""A project's execution settings (the task spend cap, the supervision interval and the review policy), and
its agent settings' model and per-run cap as its agents launch with them.

Each setting is read where its agent starts a run or a turn; a project that
sets none runs its agents as before. Claude is a stand-in throughout: the
Planner's (``planner_claude``) and the Workers' (a script) report costs like
Claude Code does.
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent_fixtures import profile_json

from looper.agents.message import TASK_ROUTER_ADDRESS, MessageEnvelope, MessageType
from looper.agents.project_execution import ProjectExecution
from looper.agents.tiers.planner import PlannerAgent
from looper.agents.tiers.task import TaskRouter
from looper.agents.tiers.worker import WorkerConfig, WorkerPool
from looper.db import llm_records as db_llm_records
from tests.test_agent_planner_worker import _fake_claude, _flag, _run_step, _step_envelope, _worker_row
from tests.test_planner_agent import (
    FINAL_RESULT,
    REVIEW_PASS,
    WORK_OK,
    Harness,
    activity,
    always,
    decide,
    drive,
    hold_first,
    plan,
    reply,
    step,
)
from tests.test_projects_api import _call, _server, _Store, store  # noqa: F401  (the store fixture)

UNSET = {"task_budget_usd": None, "task_budget_action": None,
         "supervise_interval_seconds": None, "review_policy": None}


def _project(**settings: Any) -> dict[str, Any]:
    """A project row as the database returns it: every execution column, NULL unless given."""
    return {"id": "proj-1", "name": "calc", "background": "", **UNSET, **settings}


@pytest.mark.parametrize("raw, mode", [(True, "write"), (False, "off")])
def test_stored_boolean_lessons_keep_their_execution_mode(raw: bool, mode: str) -> None:
    execution = ProjectExecution.from_row(_project(distill_lessons=raw))
    assert execution.distill_lessons.value == mode
    assert execution.lessons_on is raw


@pytest.mark.parametrize("settings, expected", [
    ({}, 0.50),
    ({"room_consult_budget_usd": None}, 0.50),
    ({"room_consult_budget_usd": 0.20}, 0.20),
])
def test_consult_budget_inherits_the_default_unless_explicitly_set(
    settings: dict[str, Any], expected: float,
) -> None:
    assert ProjectExecution.from_row(_project(**settings)).room_limits.consult_budget_usd == expected


def _layers(agent_db: Any, *rows: dict[str, Any]) -> None:
    """The agent setting layers' rows the agents read."""
    agent_db.list_layers.return_value = list(rows)


def _in_project(**values: Any) -> dict[str, Any]:
    return {"scope": "project", "project_id": "proj-1", **values}


def _spend_from_records(monkeypatch: pytest.MonkeyPatch, agent_db: Any) -> None:
    """The task's cost, as ``task_costs`` sums it: what the finished runs recorded."""

    async def task_costs(task_ids: list[str], **_: Any) -> dict[str, dict[str, Any]]:
        spent = sum(call.kwargs.get("cost_usd") or 0 for call in agent_db.finish_record.await_args_list)
        return {task_id: {"cost_usd": spent} for task_id in task_ids}

    monkeypatch.setattr(db_llm_records, "task_costs", task_costs)


# --- The API ---


class TestProjectApi:
    def test_dependency_conditions_can_be_enabled_and_cleared(self, store: _Store) -> None:
        store.add_project("proj-a", "calc")
        assert not ProjectExecution.from_row(store.projects["proj-a"]).conditions_on
        status, body = _call("POST", "/api/v1/project_admin/update", {
            "project_id": "proj-a", "fields": {"dependency_conditions": "on"}})
        assert status == 200 and body["dependency_conditions"] == "on"
        assert ProjectExecution.from_row(store.projects["proj-a"]).conditions_on
        status, body = _call("POST", "/api/v1/project_admin/update", {
            "project_id": "proj-a", "fields": {"dependency_conditions": None}})
        assert status == 200 and body["dependency_conditions"] is None
        assert not ProjectExecution.from_row(store.projects["proj-a"]).conditions_on

    @pytest.mark.parametrize(("value", "enabled"), [("off", False), ("on", True), (None, False)])
    def test_wait_commands_are_off_unless_the_project_turns_them_on(
        self, store: _Store, value: str | None, enabled: bool,
    ) -> None:
        store.add_project("proj-a", "calc")
        assert not ProjectExecution.from_row(store.projects["proj-a"]).wait_commands_on
        store.projects["proj-a"]["wait_commands"] = "on" if value is None else None
        status, body = _call("POST", "/api/v1/project_admin/update", {"project_id": 'proj-a', "fields": {"wait_commands": value}})
        assert status == 200 and body["wait_commands"] == value
        assert ProjectExecution.from_row(store.projects["proj-a"]).wait_commands_on is enabled

    @pytest.mark.parametrize(("value", "enabled"), [("off", False), ("on", True), (None, False)])
    def test_vault_is_off_unless_the_project_turns_it_on(
        self, store: _Store, tmp_path: Path, value: str | None, enabled: bool,
    ) -> None:
        store.add_project("proj-a", "calc")
        assert not ProjectExecution.from_row(store.projects["proj-a"]).vault_on
        store.projects["proj-a"]["vault"] = "on" if value is None else None
        status, body = _call("POST", "/api/v1/project_admin/update", {"project_id": 'proj-a', "fields": {"vault": value}}, server=_server(TaskRouter(runtime_root=tmp_path)))
        assert status == 200 and body["vault"] == value
        assert ProjectExecution.from_row(store.projects["proj-a"]).vault_on is enabled

    def test_task_cap_can_wait_for_the_operator_without_changing_the_default(self, store: _Store) -> None:
        store.add_project("proj-a", "calc")
        assert ProjectExecution.from_row(store.projects["proj-a"]).on_task_budget.value == "fail"
        status, body = _call("POST", "/api/v1/project_admin/update", {
            "project_id": "proj-a", "fields": {"task_budget_action": "ask"}})
        assert status == 200 and body["task_budget_action"] == "ask"
        assert ProjectExecution.from_row(store.projects["proj-a"]).on_task_budget.value == "ask"

    def test_settings_are_stored_read_back_and_cleared(self, store: _Store) -> None:
        store.add_project("proj-a", "calc")
        assert {k: v for k, v in _call("POST", "/api/v1/project_admin/list", {})[1]["projects"][0].items() if k in UNSET} == UNSET

        settings = {"task_budget_usd": 2,
                    "task_budget_action": "wrap_up", "supervise_interval_seconds": 0, "review_policy": "all"}
        status, body = _call("POST", "/api/v1/project_admin/update", {"project_id": 'proj-a', "fields": settings})
        assert status == 200
        assert {k: body[k] for k in UNSET} == {**settings, "task_budget_usd": 2.0}

        status, body = _call("POST", "/api/v1/project_admin/update", {"project_id": 'proj-a', "fields": {"task_budget_usd": None, "task_budget_action": ""}})
        assert status == 200 and (body["task_budget_usd"], body["task_budget_action"]) == (None, None)
        assert body["review_policy"] == "all"  # a field left out keeps its value

    @pytest.mark.parametrize("field, value, says", [
        ("task_budget_usd", 0, "more than 0"),
        ("task_budget_usd", -1, "more than 0"),
        ("task_budget_usd", 0.00001, "4 decimals"),
        ("task_budget_usd", 100_001, "at most 100000"),
        ("task_budget_usd", True, "declared schema"),
        ("task_budget_action", "pause", "declared schema"),
        ("review_policy", "some", "declared schema"),
        ("vault", "sometimes", "declared schema"),
        ("vault", True, "declared schema"),
        ("wait_commands", "sometimes", "declared schema"),
        ("wait_commands", True, "declared schema"),
        ("supervise_interval_seconds", -5, "from 0"),
        ("supervise_interval_seconds", 1.5, "declared schema"),
        ("supervise_interval_seconds", 86_401, "86400"),
        ("distill_lessons", "sometimes", "declared schema"),
        ("distill_lessons", 1, "declared schema"),
        ("distill_lessons", 0, "declared schema"),
        ("step_workspaces", "per-step", "declared schema"),
        ("workspace_links", ".venv", "declared schema"),
        ("workspace_links", [".venv", 3], "declared schema"),
        ("workspace_links", [f"d{i}" for i in range(21)], "at most 20 paths, not 21"),
        ("workspace_links", ["/srv/calc/.venv"], "'/srv/calc/.venv' must be relative to the task directory"),
        ("workspace_links", ["../shared/.venv"], "'../shared/.venv' must not have empty, . or .. parts"),
        ("workspace_links", ["a//b"], "'a//b' must not have empty, . or .. parts"),
        ("workspace_links", ["./.env"], "must not have empty, . or .. parts"),
        ("workspace_links", [".git/info"], "'.git/info' must not be or be in .git"),
        ("workspace_links", ["sub/.git"], "must not be or be in .git"),
        ("workspace_links", [".env", ".env"], "'.env' is listed twice"),
        ("workspace_links", ["web", "web/node_modules"], "'web/node_modules' overlaps 'web'"),
        ("workspace_links", ["web/node_modules", "web"], "'web' overlaps 'web/node_modules'"),
        ("workspace_links", [""], "must be 1 to 255 characters"),
        ("workspace_links", ["x" * 256], "must be 1 to 255 characters"),
        ("workspace_links", ["a\\b"], "without line breaks or backslashes"),
        ("workspace_links", ["a\nb"], "without line breaks or backslashes"),
        ("verification_paths", ".env", "declared schema"),
        ("verification_paths", ["../.env"], "must not have empty, . or .. parts"),
        ("verification_paths", [".git"], "must not be or be in .git"),
        ("verification_paths", ["staging", "staging/.env"], "overlaps"),
        ("max_step_retries", -1, "from 0 to 20"),
        ("max_step_retries", 21, "from 0 to 20"),
        ("max_step_retries", "3", "declared schema"),
        ("max_step_retries", True, "declared schema"),
    ])
    def test_an_invalid_setting_is_refused(self, store: _Store, field: str, value: Any, says: str) -> None:
        store.add_project("proj-a", "calc")
        status, body = _call("POST", "/api/v1/project_admin/update", {"project_id": 'proj-a', "fields": {field: value}})
        assert status == 400 and says in body["error"]
        assert store.projects["proj-a"].get(field) is None

    @pytest.mark.parametrize("value, mode", [
        ("draft", "draft"), ("write", "write"), ("off", "off"), (None, "off"), ("", "off"),
        (True, "write"), (False, "off"),
    ])
    def test_distill_lessons_is_one_of_three_modes(self, store: _Store, value: Any, mode: str) -> None:
        store.add_project("proj-a", "calc")
        store.projects["proj-a"]["distill_lessons"] = "write" if mode == "off" else "off"
        status, body = _call("POST", "/api/v1/project_admin/update", {"project_id": 'proj-a', "fields": {"distill_lessons": value}})
        assert status == 200 and body["distill_lessons"] == mode == store.projects["proj-a"]["distill_lessons"]

    @pytest.mark.parametrize(("value", "retries"), [(None, 2), (0, 0), (5, 5), (20, 20)])
    def test_retries_per_step_are_two_unless_a_project_sets_them(
        self, store: _Store, value: int | None, retries: int,
    ) -> None:
        store.add_project("proj-a", "calc")
        store.projects["proj-a"]["max_step_retries"] = 3
        status, body = _call("POST", "/api/v1/project_admin/update", {"project_id": 'proj-a', "fields": {"max_step_retries": value}})
        assert status == 200 and body["max_step_retries"] == value
        assert ProjectExecution.from_row(store.projects["proj-a"]).step_retries == retries

    @pytest.mark.parametrize(("value", "stored", "links"), [
        ([".venv", " .env ", "web/node_modules"], [".venv", ".env", "web/node_modules"],
         (".venv", ".env", "web/node_modules")),
        ([".venv", ".venv-tools"], [".venv", ".venv-tools"], (".venv", ".venv-tools")),  # a prefix is not inside
        ([], None, ()),
        (None, None, ()),
    ])
    def test_a_project_lists_the_paths_its_step_worktrees_link(
        self, store: _Store, value: Any, stored: Any, links: tuple[str, ...],
    ) -> None:
        store.add_project("proj-a", "calc")
        store.projects["proj-a"]["workspace_links"] = ["old"]
        status, body = _call("POST", "/api/v1/project_admin/update", {"project_id": 'proj-a', "fields": {"workspace_links": value}})
        assert status == 200 and body["workspace_links"] == stored == store.projects["proj-a"].get(
            "workspace_links")
        assert ProjectExecution.from_row(store.projects["proj-a"]).link_paths == links

    @pytest.mark.parametrize("paths, expected", [([" .env ", "staging/config"], [".env", "staging/config"]),
                                                ([], None), (None, None)])
    def test_verification_paths_round_trip_through_project_settings(self, store: _Store, paths, expected) -> None:
        store.add_project("proj-a", "calc")
        store.projects["proj-a"]["verification_paths"] = ["old"]
        status, body = _call("POST", "/api/v1/project_admin/update", {
            "project_id": "proj-a", "fields": {"verification_paths": paths}})
        assert status == 200 and body["verification_paths"] == expected
        assert ProjectExecution.from_row(store.projects["proj-a"]).view()["verification_paths"] == expected
        assert _call("POST", "/api/v1/project_admin/list", {})[1]["projects"][0]["verification_paths"] == expected

    def test_step_workspaces_are_off_until_a_project_turns_them_on(self, store: _Store) -> None:
        store.add_project("proj-a", "calc")
        assert _call("POST", "/api/v1/project_admin/list", {})[1]["projects"][0]["step_workspaces"] is None
        assert not ProjectExecution.from_row(store.projects["proj-a"]).isolate_steps
        status, body = _call("POST", "/api/v1/project_admin/update", {"project_id": 'proj-a', "fields": {"step_workspaces": "worktree"}})
        assert status == 200 and body["step_workspaces"] == "worktree"
        assert ProjectExecution.from_row(store.projects["proj-a"]).isolate_steps
        status, body = _call("POST", "/api/v1/project_admin/update", {"project_id": 'proj-a', "fields": {"step_workspaces": "shared"}})
        assert status == 200 and not ProjectExecution.from_row(store.projects["proj-a"]).isolate_steps
        status, body = _call("POST", "/api/v1/project_admin/update", {"project_id": 'proj-a', "fields": {"step_workspaces": None}})
        assert status == 200 and body["step_workspaces"] is None


# --- Workers and Reviewers ---


@pytest.mark.usefixtures("agent_db")
class TestWorkerRuns:
    def test_the_project_model_and_run_cap_reach_worker_and_reviewer(
        self, agent_db: Any, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _worker_row(monkeypatch, {"system_prompt": "ROLE", "timeout_seconds": 0, "max_turns": 0})
        _layers(agent_db, {"scope": "role", "role": "worker", "profile": profile_json("haiku")},
                _in_project(profile=profile_json("sonnet"), run_budget_usd=0.25))
        agent_db.get_task_project.return_value = _project()
        for verify in (False, True):
            _, seen = _run_step(verify=verify)
            assert (_flag(seen["argv"], "--model"), _flag(seen["argv"], "--max-budget-usd")) == ("sonnet", "0.25")
            metadata = agent_db.start_record.await_args.kwargs["metadata"]
            assert metadata["model_choice"]["source"] == "project"
            assert metadata["max_budget_usd"] == 0.25
            assert metadata["settings_sources"]["run_budget_usd"] == "project"

    def test_a_run_stopped_at_its_cap_fails_with_the_reason(self, agent_db: Any) -> None:
        _layers(agent_db, _in_project(run_budget_usd=0.01))
        agent_db.get_task_project.return_value = _project()
        # What Claude Code 2.1.285 writes at the cap, then it exits 1 when its input ends.
        body = (
            "sys.stdin.readline()\n"
            "print(json.dumps({'type': 'result', 'subtype': 'error_max_budget_usd', 'is_error': True, "
            "'total_cost_usd': 0.0103, 'errors': ['Reached maximum budget ($0.01)']}), flush=True)\n"
            "sys.stdin.read()\nsys.exit(1)"
        )

        async def _run() -> dict[str, Any]:
            with tempfile.TemporaryDirectory() as tmp:
                pool = WorkerPool(config=WorkerConfig(claude_bin=_fake_claude(Path(tmp), body)), runtime_root=Path(tmp))
                return await pool._execute(_step_envelope(Path(tmp), verify=False))

        result = asyncio.run(_run())
        assert result["status"] == "failed"
        assert result["error"] == ("Claude Code stopped at its per-run spend cap (--max-budget-usd): "
                                   "Reached maximum budget ($0.01)")


# --- The Planner ---


@pytest.mark.usefixtures("agent_db")
class TestPlanner:
    def test_the_project_model_and_run_cap_reach_the_planner(self, planner_claude: Any, agent_db: Any) -> None:
        _layers(agent_db, _in_project(profile=profile_json("sonnet"), run_budget_usd=1.5))
        agent_db.get_task_project.return_value = _project()
        claude = planner_claude(plan(step("s1")), decide("accept"))
        drive(claude, always(WORK_OK))
        (argv,) = claude.argvs()
        assert (_flag(argv, "--model"), _flag(argv, "--max-budget-usd")) == ("sonnet", "1.5")

    def test_a_role_in_project_model_reaches_only_that_roles_argv(
        self, planner_claude: Any, agent_db: Any, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _layers(agent_db, {"scope": "system", "profile": profile_json("sonnet")},
                {"scope": "role_project", "role": "worker", "project_id": "proj-1", "profile": profile_json("haiku")},
                {"scope": "role_project", "role": "worker", "project_id": "proj-other", "profile": profile_json("opus")})
        agent_db.get_task_project.return_value = _project()
        claude = planner_claude(plan(step("s1")), decide("accept"))
        drive(claude, always(WORK_OK))
        (planner_argv,) = claude.argvs()
        _worker_row(monkeypatch, {"system_prompt": "ROLE", "timeout_seconds": 0, "max_turns": 0})
        worker_argv, reviewer_argv = (_run_step(verify=verify)[1]["argv"] for verify in (False, True))
        assert [_flag(argv, "--model") for argv in (planner_argv, worker_argv, reviewer_argv)] == [
            "sonnet", "haiku", "sonnet"]
        # Outside the project, the Worker has the system's.
        agent_db.get_task_project.return_value = {**_project(), "id": "proj-2"}
        assert _flag(_run_step()[1]["argv"], "--model") == "sonnet"

    def test_a_turn_at_the_run_cap_fails_and_the_next_turn_gets_a_new_process(
        self, planner_claude: Any, agent_db: Any,
    ) -> None:
        _layers(agent_db, _in_project(run_budget_usd=0.1))
        agent_db.get_task_project.return_value = _project()
        claude = planner_claude(plan(step("s1"), step("s2", "s1")), "<budget>", decide("accept", summary="done"))
        h = drive(claude, always(WORK_OK))

        final = h.final()
        assert final is not None and final.payload["status"] == "completed"
        # s1's decision hit the cap, so its Worker's own verdict decided; s2's ran in a resumed process.
        turns = claude.turns()
        assert len(turns) == 3 and turns[1]["pid"] != turns[2]["pid"]
        assert "--resume" in claude.argvs()[-1]
        assert any("per-run spend cap (--max-budget-usd): Reached maximum budget" in line for line in activity(agent_db))

    def test_review_policy_all_sends_every_step_to_the_reviewer(self, planner_claude: Any, agent_db: Any) -> None:
        agent_db.get_task_project.return_value = _project(review_policy="all")
        claude = planner_claude(
            plan(step("s1"), step("s2", "s1")),  # the Planner asks for no review
            decide("review"), decide("accept"),
            "<error>",  # s2's decision fails: its Worker's success still goes to a Reviewer
            decide("accept", summary="done"),
        )
        h = drive(claude, always(WORK_OK, REVIEW_PASS))

        final = h.final()
        assert final is not None and final.payload["status"] == "completed"
        assert [r.payload["step_key"] for r in h.reviews] == ["s1", "s2"]
        decision = claude.turns()[1]["text"]
        assert "needs a passing review" in decision and "Allowed decisions now: review," in decision

    def test_the_project_supervise_interval_beats_the_planner_config(
        self, planner_claude: Any, agent_db: Any,
    ) -> None:
        agent_db.get_task_project.return_value = _project(supervise_interval_seconds=1)  # the config says 300
        claude = planner_claude(plan(step("s1")), reply({"reviews": []}))

        async def scenario(h: Harness) -> None:
            await h.start()
            await h.until(lambda: len(h.held) == 1)
            await h.until(lambda: any(t["text"].startswith("[SUPERVISE]") for t in claude.turns()), timeout=8.0)

        drive(claude, lambda _: None, scenario)

    @pytest.mark.parametrize("action, turns, wrap_up", [
        (None, 2, ""),  # unset: fail at once
        ("fail", 2, ""),
        ("wrap_up", 3, ". Planner's wrap-up: s1 is done; s2 remains"),
    ])
    def test_the_task_stops_at_its_cap_with_the_reason(
        self, planner_claude: Any, agent_db: Any, monkeypatch: pytest.MonkeyPatch,
        action: str | None, turns: int, wrap_up: str,
    ) -> None:
        # Each Planner turn costs $0.25: the plan stays under the $0.4 cap, its first decision crosses it.
        agent_db.get_task_project.return_value = _project(task_budget_usd=0.4, task_budget_action=action)
        _spend_from_records(monkeypatch, agent_db)
        claude = planner_claude(
            plan(step("s1"), step("s2", "s1")), decide("accept"),
            decide("fail", reason="s1 is done; s2 remains"),
        )
        h = drive(claude, always(WORK_OK))

        final = h.final()
        assert final is not None and final.payload["status"] == "failed"
        reason = "Task spend cap reached: $0.5 spent of the $0.4 cap (task_budget_usd)"
        # The closing note: why the task ended, what its steps delivered and what is not done.
        assert final.payload["summary"] == (f"## Why it ended\n{reason}{wrap_up}\n\n## Done\n- s1: did it\n\n"
                                            "## Not done\n- s2 (not started)")
        assert final.payload["fail_kind"] == "task_budget"
        assert [w.payload["step_key"] for w in h.work_items] == ["s1"]  # s2 never started
        assert len(claude.turns()) == turns
        if wrap_up:
            assert claude.turns()[-1]["text"].startswith(f"[DECISION] {reason}. No more steps run")


    def test_a_task_continued_at_a_higher_cap_resumes_its_plan_and_session(
        self, planner_claude: Any, agent_db: Any, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """No new plan: the step the cap cut short runs again, finished steps stay, and Claude resumes."""
        agent_db.get_task_project.return_value = _project(task_budget_usd=0.4)
        _spend_from_records(monkeypatch, agent_db)
        claude = planner_claude(plan(step("s1"), step("s2")), decide("accept"), decide("accept", summary="done"))
        starts: list[Any] = []

        def s1() -> dict[str, Any]:
            return next(row for row in agent_db.store.steps["t1"].values() if row["key"] == "s1")

        async def scenario(h: Harness) -> None:
            await h.start()
            await h.until(lambda: len(h.work_items) == 2)  # s1 is held, s2 is answered and accepted ($0.5)
            interrupted = h.work_items[0]
            await h.until(lambda: len(claude.turns()) == 2)
            # Settling s2 checks the cap immediately, cancelling s1 before it can report a result.
            assert (await h.finished()).payload["fail_kind"] == "task_budget"
            assert [kill.target for kill in h.killed] == [interrupted.target]
            assert h.held == []
            # Even a result already in transit from the cancelled Worker must be ignored.
            await h.answer(interrupted, WORK_OK)
            await h.until(lambda: h.bus.pending_count(h.planner.agent_id) == 0 and not h.planner._handling_message)
            assert s1()["result"] is None
            await h.planner.stop()
            starts.append(s1()["started_at"])

            agent_db.get_task_project.return_value = _project(task_budget_usd=2)
            agent_db.store.tasks["t1"] = {"requirement": "build the calc package", "work_dir": str(h.work_dir), "run_no": 1}
            h.statuses.clear()
            h.planner = PlannerAgent(task_id="t1", runtime_root=h.work_dir.parent, claude_bin=claude.bin)
            await h.planner.start(h.bus, run_no=1)
            await h.bus.publish(MessageEnvelope.create(
                source=TASK_ROUTER_ADDRESS, target=h.planner.agent_address, message_type=MessageType.TASK_REQUEST,
                payload={"requirement": "build the calc package", "work_dir": str(h.work_dir),
                         "project_id": "proj-1", "restart": "at_cap"},
            ))
            final = await h.finished()
            assert final.payload["status"] == "completed" and final.payload["summary"] == FINAL_RESULT
            starts.append(s1()["started_at"])

        h = drive(claude, hold_first(), scenario)
        # s1 ran again from not started: a new start, so the time the task stood failed does not count.
        assert starts[0] is not None and starts[1] > starts[0]
        assert [w.payload["step_key"] for w in h.work_items] == ["s1", "s2", "s1"]
        assert h.work_items[0].payload["task_id"] == h.work_items[2].payload["task_id"]  # the same step
        turns = claude.turns()
        assert len(turns) == 3 and turns[2]["text"].startswith("[DECISION]")  # never planned again
        assert _flag(claude.argvs()[-1], "--resume") == "sess-p"
        assert any(line.startswith("Task continued from its plan with a $2 spend cap: 1 step(s) run again")
                   for line in activity(agent_db))


    def test_a_step_the_cap_kept_from_review_goes_to_a_reviewer_with_its_saved_result(
        self, planner_claude: Any, agent_db: Any, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        agent_db.get_task_project.return_value = _project(task_budget_usd=0.4)
        _spend_from_records(monkeypatch, agent_db)
        claude = planner_claude(plan(step("s1")), decide("review"), decide("accept", summary="done"))

        async def scenario(h: Harness) -> None:
            await h.start()
            await h.finished()  # the review decision crossed the cap: no Reviewer started
            await h.planner.stop()
            assert h.reviews == []

            agent_db.get_task_project.return_value = _project(task_budget_usd=2)
            agent_db.store.tasks["t1"] = {"requirement": "build the calc package", "work_dir": str(h.work_dir), "run_no": 1}
            h.statuses.clear()
            h.planner = PlannerAgent(task_id="t1", runtime_root=h.work_dir.parent, claude_bin=claude.bin)
            await h.planner.start(h.bus, run_no=1)
            await h.bus.publish(MessageEnvelope.create(
                source=TASK_ROUTER_ADDRESS, target=h.planner.agent_address, message_type=MessageType.TASK_REQUEST,
                payload={"requirement": "build the calc package", "work_dir": str(h.work_dir),
                         "project_id": "proj-1", "restart": "at_cap"},
            ))
            assert (await h.finished()).payload["status"] == "completed"

        h = drive(claude, always(WORK_OK, REVIEW_PASS), scenario)
        assert len(h.work_items) == 1
        (review,) = h.reviews
        assert review.payload["work_result"]["summary"] == "did it"  # the Worker's result, saved with its step
        assert len(claude.turns()) == 3


# --- Feature-off parity ---


def _normalized(argv: list[str], prompt: str, root: str) -> tuple[list[str], str]:
    """The argv and the system prompt without the temporary directory (the prompt file is named by its hash)."""
    argv = [arg.replace(root, "<root>") for arg in argv]
    argv[argv.index(next(f for f in ("--append-system-prompt-file", "--system-prompt-file") if f in argv)) + 1] = "<prompt file>"
    return argv, prompt.replace(root, "<root>")


@pytest.mark.usefixtures("agent_db")
def test_a_project_without_settings_runs_as_before(
    planner_claude: Any, agent_db: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """NULL settings give the argv a project row from before M5 (without the columns) gives, and the
    Planner, Workers and Reviewers behave as before: no cap, the default model, no forced review, and the
    task's cost is never read."""
    task_costs = AsyncMock()
    monkeypatch.setattr(db_llm_records, "task_costs", task_costs)
    before = {k: v for k, v in _project().items() if k not in UNSET}

    planner_argvs, worker_argvs = [], []
    for row in (before, _project()):
        agent_db.get_task_project.return_value = row
        claude = planner_claude(plan(step("s1")), decide("accept", summary="done"))
        h = drive(claude, always(WORK_OK))  # no Reviewer: one would fail ``always``
        assert h.final() is not None and h.final().payload["status"] == "completed"
        planner_argvs.append(_normalized(claude.argvs()[0], claude.prompts()[0], str(h.work_dir.parent)))
        for verify in (False, True):
            _, seen = _run_step(verify=verify)
            worker_argvs.append(_normalized(seen["argv"], seen["prompt"], seen["work_dir"]))

    assert planner_argvs[0] == planner_argvs[1] and worker_argvs[:2] == worker_argvs[2:]
    for argv, _ in planner_argvs + worker_argvs:
        assert "--max-budget-usd" not in argv and _flag(argv, "--model") == "opus"
    task_costs.assert_not_awaited()
    metadata = agent_db.start_record.await_args.kwargs["metadata"]
    assert metadata["model_choice"]["source"] == "builtin" and "max_budget_usd" not in metadata


@pytest.mark.parametrize("stored,expected", [(None, "in_place"), ("worktree", "worktree"), ("in_place", "in_place")])
def test_task_workspace_defaults_preserve_null_in_place(stored, expected):
    assert ProjectExecution.from_row({"task_workspaces": stored}).task_mode.value == expected
    assert ProjectExecution.from_row({}).task_mode.value == "in_place"
    assert ProjectExecution.from_row({}).view()["task_workspaces"] is None


def test_the_advisor_has_no_count_or_budget_limit_unless_set_and_takes_its_internal_domains() -> None:
    from looper.agents.project_execution import AdvisorLimits, execution_fields

    assert ProjectExecution().advisor_limits == AdvisorLimits(1.0, None, None, None)
    limited = ProjectExecution.from_row(execution_fields({"advisor_consults_per_step": 2, "advisor_budget_usd": 5}))
    assert (limited.advisor_limits.consults_per_step, limited.advisor_limits.budget_usd) == (2, 5.0)
    stored = execution_fields({"advisor_internal_domains": [" Corp.Example. ", "corp.example", "build.internal"],
                               "advisor_fallback_profile": " claude-code/opus "})
    assert stored == {"advisor_internal_domains": ["corp.example", "build.internal"],
                      "advisor_fallback_profile": "claude-code/opus"}
    for bad in (["not a domain"], ["localhost"], ["a.example"] * 21, "corp.example"):
        with pytest.raises(ValueError, match="advisor_internal_domains"):
            execution_fields({"advisor_internal_domains": bad})
    with pytest.raises(ValueError, match="null for no limit"):
        execution_fields({"advisor_consults_per_step": 11})
