"""Retrospective evals reuse the production assembly, role and parser with a fake backend only."""

import asyncio
from argparse import Namespace
from unittest.mock import AsyncMock

import pytest

from evals.processor.memory_retro import CASES, evaluate_case


def test_fake_cli_runs_draft_and_retrospective_cases_together(monkeypatch, tmp_path):
    import json

    from evals.processor import __main__ as runner

    out = tmp_path / "run.json"
    monkeypatch.setattr("sys.argv", ["processor", "--mode", "fake", "--cases",
        "memory_draft_*,memory_retro_*", "--reps", "2", "--out", str(out)])
    assert runner.main() == 0
    result = json.loads(out.read_text())
    expected = set(runner.DRAFT_CASES) | set(CASES)
    assert {run["case"] for run in result["runs"]} == expected
    assert len(result["runs"]) == 2 * len(expected)
    assert all(run["passed"] and run["cost_usd"] == 0 for run in result["runs"])


def test_fake_retrospective_cases_cover_evidence_targets_and_negative_outcomes(tmp_path):
    async def run():
        return [await evaluate_case(key, rep, tmp_path / f"{key}-{rep}", mode="fake")
                for rep in (1, 2) for key in CASES]
    results = asyncio.run(run())
    assert len(results) == 16
    assert all(result["passed"] for result in results), results
    assert all(result["cost_usd"] == 0 and result["mode"] == "fake" for result in results)


def test_real_retro_eval_reserves_the_whole_case_before_starting(monkeypatch, tmp_path):
    from evals.processor import __main__ as runner, memory_retro
    from looper.agents import processor
    from looper.db import connection

    for name in ("init_pool", "ensure_schema", "close_pool"):
        monkeypatch.setattr(connection, name, AsyncMock())
    prepare = AsyncMock()
    monkeypatch.setattr(runner, "_prepare_drafts", prepare)
    monkeypatch.setattr(runner, "_prepare", AsyncMock(side_effect=AssertionError("wrong role")))
    monkeypatch.setattr(processor, "chosen_profile", AsyncMock(return_value={}))
    case = AsyncMock(return_value={"cost_usd": .06})
    monkeypatch.setattr(memory_retro, "evaluate_case", case)
    args = Namespace(cases=[next(iter(CASES))], cases_file=None, intents_file=None,
        budget_usd=.10, total_budget_usd=.10, reps=3, claude="unused", timeout=90,
        retro_expected_model=["reported-custom"])
    runs = asyncio.run(runner.evaluate(args, "unused", tmp_path))
    assert len(runs) == 1 and case.await_count == 1
    prepare.assert_awaited_once_with(args, role="memory_retro")
    assert case.await_args.kwargs["expected_models"] == ["reported-custom"]


@pytest.mark.parametrize(("reported", "expected", "passed"), [
    (("custom-retro",), ("custom-retro",), True),
    (("other-model",), ("custom-retro",), False),
    (None, ("custom-retro",), False),
    (("custom-retro", "other-model"), ("custom-retro", "other-model"), False),
    (("claude-haiku-5-5",), None, True),
    (("claude-sonnet-5-5",), None, True),
    (("custom-retro",), None, False),
])
def test_retro_eval_checks_the_reported_model_against_the_requested_set(
    monkeypatch, tmp_path, reported, expected, passed,
):
    from evals.processor import __main__ as runner, memory_retro

    async def run(input, **kwargs):
        from looper.agents import model_call
        from looper.agents.memory_retro import parse_reply

        output = '{"lessons": [], "note": "No reusable lesson."}'
        execution = model_call.Execution(output, cost_usd=0, models=reported)
        return model_call.CallOk(execution=execution, value=parse_reply(output, input))

    # Stub the role and record reader so the real-mode checks see reported model IDs without a runtime.
    monkeypatch.setattr(memory_retro.memory_retro_role, "run", run)
    monkeypatch.setattr(runner, "_record", AsyncMock(return_value={
        "init_tools": 0, "init_mcp_servers": 0, "tool_uses": 0, "text_kept": False,
    }))
    options = {"expected_models": expected} if expected is not None else {}
    result = asyncio.run(evaluate_case("memory_retro_environment", 1, tmp_path, mode="real", **options))
    assert result["checks"]["model_version"] is passed
    assert result["passed"] is passed
