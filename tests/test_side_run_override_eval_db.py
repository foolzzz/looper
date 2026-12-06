"""Tests for the paired side-run override eval (gate and manager.background)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from evals.prompt_regression import side_run_override
from evals.prompt_regression.runner import EvalError


def test_real_mode_guards_budget_total_cap_and_out_dir(tmp_path: Path) -> None:
    admin = "postgresql://postgres:pw@127.0.0.1:5432/postgres"
    with pytest.raises(EvalError, match="total cap"):
        side_run_override.run(mode="real", admin_url=admin, out_dir=tmp_path, case_budget_usd=1.0)
    with pytest.raises(EvalError, match="case budget"):
        side_run_override.run(mode="real", admin_url=admin, out_dir=tmp_path, total_cap_usd=5.0)
    with pytest.raises(EvalError, match="reserve case budget"):
        side_run_override.run(
            mode="real", admin_url=admin, out_dir=tmp_path, scenario="all", reps=1,
            case_budget_usd=1.5, total_cap_usd=5.0,
        )
    with pytest.raises(EvalError, match="outside the repository"):
        side_run_override.run(
            mode="real", admin_url=admin, out_dir=side_run_override.REPO_ROOT / "evals" / "runs" / "x",
            scenario="gate", reps=1, case_budget_usd=1.0, total_cap_usd=5.0, claude_bin="/bin/sh",
        )


@pytest.mark.skipif(not os.environ.get("LOOPER_TEST_DATABASE_URL"), reason="disposable PostgreSQL unavailable")
def test_side_run_override_eval_passes_gate_and_background_in_fake_mode(tmp_path: Path) -> None:
    result, out_path = side_run_override.run(
        mode="fake",
        admin_url=os.environ["LOOPER_TEST_DATABASE_URL"],
        out_dir=tmp_path,
        scenario="all",
        reps=1,
        timeout=60.0,
    )
    assert out_path.exists()
    assert result["outcome"] == "pass", result["runs"]
    assert len(result["runs"]) == 4
    by_key = {(r["scenario"], r["arm"]): r for r in result["runs"]}
    assert by_key[("gate", "baseline")]["side_records"] == 0
    assert by_key[("gate", "treatment")]["side_records"] == 1
    assert by_key[("background", "baseline")]["side_records"] == 0
    assert by_key[("background", "treatment")]["side_records"] == 1
