"""Project sub-agent eval cases: the stand-in explorer, its contracts, and the cases' flow check."""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from evals.prompt_regression import fake_claude, runner
from evals.prompt_regression.tasks import TASKS, _explorers


def test_the_subagents_task_set_is_the_three_cases() -> None:
    assert [t.id for t in runner.select_tasks(["subagents"])] == ["explorer_survey", "explorer_bounds", "explorer_off"]
    by_id = {t.id: t for t in TASKS}
    assert by_id["explorer_survey"].project_fields["subagents"] == "on"
    assert by_id["explorer_bounds"].project_fields["subagents_per_run"] == 2
    assert by_id["explorer_off"].project_fields == {}  # off is the unset default, not an explicit "off"


def _explorer(tmp_path, monkeypatch, args, script):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(fake_claude, "_answer", lambda _session, text, cost: answers.append((text, cost)))
    answers: list = []
    fake_claude._explorer(script, args, SimpleNamespace(readline=lambda timeout=None: "start"))
    return answers


def test_the_stand_in_explorer_needs_the_reading_tools_only_and_its_evidence(tmp_path, monkeypatch) -> None:
    (tmp_path / "a.py").write_text("x = 1\n")
    script = {"explorer": {"summary": "s", "findings": [{"claim": "c", "path": "a.py"}]}}
    (text, cost), = _explorer(tmp_path, monkeypatch, ["--tools", "Read,Glob,Grep"], script)
    assert '"confidence": "high"' in text and '"path": "a.py"' in text and cost == fake_claude.EXPLORER_COST
    with pytest.raises(RuntimeError, match="launched with tools"):
        _explorer(tmp_path, monkeypatch, ["--tools", "Read,Glob,Grep,Bash"], script)
    with pytest.raises(RuntimeError, match="launched with tools"):
        _explorer(tmp_path, monkeypatch, [], script)
    with pytest.raises(RuntimeError, match="not in its checkout"):
        _explorer(tmp_path, monkeypatch, ["--tools", "Read,Glob,Grep"],
                  {"explorer": {"findings": [{"claim": "c", "path": "missing.py"}]}})


def test_tool_and_prompt_contracts_fail_on_a_mismatch() -> None:
    rpc = lambda method, params: {"result": {"tools": [{"name": "looper_agent_spawn"}]}}  # noqa: E731
    fake_claude._check_tools({"tool_contract": {"worker": {"present": ["looper_agent_spawn"]}}}, "worker", rpc)
    with pytest.raises(RuntimeError, match="looper_agent_spawn is listed"):
        fake_claude._check_tools({"tool_contract": {"worker": {"absent": ["looper_agent_spawn"]}}}, "worker", rpc)
    with pytest.raises(RuntimeError, match="looper_agent_wait is not listed"):
        fake_claude._check_tools({"tool_contract": {"worker": {"present": ["looper_agent_wait"]}}}, "worker", rpc)
    fake_claude._check_prompt({"prompt_contract": {"planner": {"excluded": ["Explorers"]}}}, "planner", "plain")
    with pytest.raises(RuntimeError, match="excluded: Explorers"):
        fake_claude._check_prompt({"prompt_contract": {"planner": {"excluded": ["Explorers"]}}}, "planner", "## Explorers")
    with pytest.raises(RuntimeError, match="missing: Explorers"):
        fake_claude._check_prompt({"prompt_contract": {"planner": {"contains": ["Explorers"]}}}, "planner", "plain")


def _detail(runs: int, usd: float) -> dict:
    return {"cost": {"by_role": {"explorer": {"runs": runs, "cost_usd": usd}}}}


def _explorer_runs(*costs: float, model: str = "fake") -> list[dict]:
    return [{"agent_id": f"explorer-{i}", "model": model, "cost_usd": cost} for i, cost in enumerate(costs)]


@pytest.mark.parametrize(("model", "costs", "problem"), [
    ("fake", (0.02, 0.02), None),
    ("fake", (0.02,) * 4, "expected 2 explorer run(s)"),     # the bounds did not hold
    ("fake", (0.02,), "expected 2 explorer run(s)"),         # the script's second explorer did not run
    ("claude", (0.2,), None),                                # a real model may spawn fewer
    ("claude", (0.1, 0.1, 0.1), "at most 2"),
    ("claude", (0.45, 0.5), "over the task's budget"),
    ("claude", (0.9, 0.0), "more than its own budget"),      # one overspending explorer is not averaged away
])
def test_the_flow_check_is_exact_for_the_script_and_bounded_for_a_model(model, costs, problem) -> None:
    check = _explorers(2, most=2, budget_usd=0.5, task_budget_usd=0.9)
    runs = _explorer_runs(*costs, model=model)
    found = check(_detail(len(costs), sum(costs)), runs, {})
    assert (found is None) if problem is None else (problem in (found or "")), found


def _spawn_events(count: int) -> dict:
    block = {"type": "tool_use", "name": "mcp__looper__looper_agent_spawn", "input": {}}
    return {1: [{"event": {"type": "assistant", "message": {"content": [block]}}} for _ in range(count)]}


@pytest.mark.parametrize(("model", "refusals", "spawns", "problem"), [
    ("fake", ["budget", "limit_run"], 4, None),
    ("fake", ["limit_run", "limit_run"], 4, "refused spawns' reasons"),   # the task budget refused nothing
    ("fake", ["budget"], 4, "refused spawns' reasons"),                   # the run limit refused nothing
    ("fake", ["budget", "limit_run"], 3, "made 3 spawn call(s)"),
    ("claude", ["budget"], 4, None),                                      # a real model may meet fewer bounds
    ("claude", [], 2, None),
    ("claude", ["profile"], 3, "not for a bound this case sets"),
])
def test_the_bounds_flow_check_reads_why_each_spawn_was_refused(model, refusals, spawns, problem) -> None:
    check = _explorers(2, most=2, budget_usd=0.5, task_budget_usd=0.55, refusals=["budget", "limit_run"], spawn_calls=4)
    detail = {**_detail(2, 0.04), "subagent_refusals": refusals}
    found = check(detail, _explorer_runs(0.02, 0.02, model=model), _spawn_events(spawns))
    assert (found is None) if problem is None else (problem in (found or "")), found


def test_the_bounds_case_leaves_less_than_the_minimum_run_budget_after_one_reservation() -> None:
    from looper.agents.spawn import MIN_RUN_USD

    fields = {t.id: t for t in TASKS}["explorer_bounds"].project_fields
    left = fields["subagent_task_budget_usd"] - fields["subagent_budget_usd"]
    assert left < MIN_RUN_USD - 1e-9, "the second spawn would still be admitted with the minimum budget"
    assert fields["subagent_task_budget_usd"] - fake_claude.EXPLORER_COST >= MIN_RUN_USD, "once (only its spend counts) the first explorer ends the third spawn must fit"


def _tools(role: str, mutate=None) -> list[dict]:
    """The listing of the existing tools the default-off family froze for ``role``, from the code itself."""
    from looper.agents.ops import planner, room, service, vault
    from looper.agents.room import MemberKind

    tools = {"planner": (*planner.TOOLS, *planner.ROLE_TOOLS),
             "worker": (*room.tools_for(MemberKind.WORK), *vault.TOOLS), "manager": service.MANAGER_TOOLS}[role]
    listing = [tool.listing() for tool in tools]
    return mutate(listing) if mutate else listing


@pytest.mark.parametrize("role", ["planner", "worker"])
def test_the_frozen_listing_contract_accepts_the_real_listing_and_catches_a_changed_byte(role) -> None:
    assert fake_claude._frozen_listing_problems(role, _tools(role)) == []

    def edit(listing):
        return [{**item, "description": item["description"] + " "} if i == 0 else item for i, item in enumerate(listing)]

    assert "differs from the frozen bytes" in " ".join(fake_claude._frozen_listing_problems(role, _tools(role, edit)))
    assert "frozen order" in " ".join(fake_claude._frozen_listing_problems(role, _tools(role, lambda l: l[::-1])))
    assert "would be empty" in " ".join(fake_claude._frozen_listing_problems(role, [{"name": "looper_agent_spawn"}]))


def test_off_wants_no_explorer_in_any_mode() -> None:
    check = _explorers(0)
    assert check(_detail(0, 0.0), [{"model": "fake"}], {}) is None
    assert check({"cost": {"by_role": {}}}, [{"model": "claude"}], {}) is None
    assert "explorer run" in check(_detail(1, 0.02), [{"model": "claude"}], {})
