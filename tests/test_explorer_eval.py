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


@pytest.mark.parametrize(("model", "runs", "usd", "problem"), [
    ("fake", 2, 0.04, None),
    ("fake", 4, 0.08, "expected 2 explorer run(s)"),     # the bounds did not hold
    ("fake", 1, 0.02, "expected 2 explorer run(s)"),     # the script's second explorer did not run
    ("claude", 1, 0.2, None),                            # a real model may spawn fewer
    ("claude", 3, 0.3, "at most 2"),
    ("claude", 2, 0.95, "over the task's budget"),
    ("claude", 2, 1.2, "over its budget"),
])
def test_the_flow_check_is_exact_for_the_script_and_bounded_for_a_model(model, runs, usd, problem) -> None:
    check = _explorers(2, most=2, budget_usd=0.5, task_budget_usd=0.9)
    found = check(_detail(runs, usd), [{"model": model}], {})
    assert (found is None) if problem is None else (problem in (found or "")), found


def test_off_wants_no_explorer_in_any_mode() -> None:
    check = _explorers(0)
    assert check(_detail(0, 0.0), [{"model": "fake"}], {}) is None
    assert check({"cost": {"by_role": {}}}, [{"model": "claude"}], {}) is None
    assert "explorer run" in check(_detail(1, 0.02), [{"model": "claude"}], {})
