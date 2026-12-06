"""The advisor comparison's cost estimate (``evals/advisor_compare.py``): priced at the built-in prices, nothing run."""

from __future__ import annotations

import json

import pytest

from evals import advisor_compare
from evals.advisor_compare import Sizes, estimate, per_problem


def test_the_estimate_prices_each_group_from_its_token_sizes() -> None:
    sizes = Sizes(raw_in=100_000, abstract_in=2_000, advice_out=1_000, worker_cache_read=0, worker_cache_write=0,
                  worker_out=10_000, judge_in=1_000, judge_out=100)
    each = per_problem(sizes)
    # Fable 5.2: a 100k cache write at its one-hour rate, 16 USD/M (the writes' duration is not given, so the
    # dearer one), and 1k out at 40 USD/M; Sonnet 5.5: 10k out at 10 USD/M.
    assert each["raw"] == pytest.approx(1.6 + 0.04 + 0.1)
    # the judge (Sonnet 5.5): 1k in at 2 USD/M and 100 out at 10 USD/M
    assert each["abstract"] == pytest.approx(0.032 + 0.04 + 0.003 + 0.1, abs=1e-4)
    assert each["effort"] == pytest.approx(0.15)
    result = estimate(20, 3, sizes)
    assert result["groups_usd"]["raw"] == pytest.approx(104.4) and result["total_usd"] == pytest.approx(
        round(sum(result["groups_usd"].values()), 2))
    with pytest.raises(ValueError):
        estimate(0, 3)


def test_the_estimate_command_runs_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    assert advisor_compare.main(["estimate", "--problems", "2", "--reps", "1"]) == 0
    out = capsys.readouterr().out
    assert "| total |" in out and "Nothing ran" in out


def test_the_estimate_can_price_the_advisor_and_its_judge_on_other_models(capsys: pytest.CaptureFixture[str]) -> None:
    flash = per_problem(Sizes(advisor_model="deepseek-flash", judge_model="deepseek-flash"))
    default = per_problem(Sizes())
    # Only the consult changes: the retried Worker's cost, which the effort group shares, stays.
    assert flash["abstract"] < default["abstract"] and flash["effort"] == default["effort"]
    assert advisor_compare.main(["estimate", "--advisor-model", "deepseek-flash", "--judge-model", "deepseek-flash"]) == 0
    assert "| total |" in capsys.readouterr().out
    with pytest.raises(KeyError):
        per_problem(Sizes(advisor_model="no-such-model"))


def test_estimate_cli_prices_the_worker_on_the_requested_model(capsys: pytest.CaptureFixture[str]) -> None:
    assert advisor_compare.main(["estimate", "--worker-model", "deepseek-flash", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["sizes"]["worker_model"] == "deepseek-flash"
    assert result["per_run_usd"] == per_problem(Sizes(worker_model="deepseek-flash"))
