"""Eval entry points accept profile/model parameters without hardcoding model names."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from evals import assistant_experience, dsh_density, lark_group
from evals.processor import memory_retro
from evals.prompt_regression import task_manager_eval, triage_eval, worker_interrupted


def test_dsh_density_accepts_arbitrary_model_names_and_rejects_blank() -> None:
    parsed = dsh_density.parse_args(["--model", "custom-provider-model-1"])
    assert parsed.model == "custom-provider-model-1"
    with pytest.raises(SystemExit):
        dsh_density.parse_args(["--model", "   "])


def test_memory_retro_real_mode_accepts_any_reported_model(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from evals.processor import __main__ as proc_main
    from looper.agents import memory_retro_role, model_call
    from looper.db import connection

    fake_execution = SimpleNamespace(
        models=("custom-eval-model",),
        output=json.dumps({"lessons": []}),
        record_id=None,
        cost_usd=0.01,
    )
    fake_done = model_call.CallOk(
        value=SimpleNamespace(lessons=(), counts={}),
        execution=fake_execution,
        latency_ms=10,
        model="custom-eval-model",
    )
    monkeypatch.setattr(memory_retro_role, "run", AsyncMock(return_value=fake_done))
    monkeypatch.setattr(
        proc_main,
        "_record",
        AsyncMock(return_value={"init_tools": 0, "init_mcp_servers": 0, "tool_uses": 0, "text_kept": False}),
    )
    monkeypatch.setattr(connection, "get_pool", lambda: SimpleNamespace(fetchrow=AsyncMock(return_value=None)))

    key = next(name for name, spec in memory_retro.CASES.items() if spec["scenario"] == "environment")
    row = asyncio.run(memory_retro.evaluate_case(key, 1, tmp_path, mode="real"))
    assert row["checks"]["model_version"] is True
    assert row["passed"] is True


@pytest.mark.parametrize(
    ("module", "extra"),
    [
        (lark_group, []),
        (assistant_experience, []),
        (triage_eval, []),
        (task_manager_eval, []),
        (worker_interrupted, ["--pg-url", "postgresql://u@127.0.0.1:54331/d"]),
    ],
    ids=["lark_group", "assistant_experience", "triage_eval", "task_manager_eval", "worker_interrupted"],
)
def test_eval_parsers_accept_model_agent_and_register_agent(module, extra: list[str], tmp_path: Path) -> None:
    spec = tmp_path / "agent.json"
    spec.write_text(json.dumps({"agent": {"name": "custom-agent"}}), encoding="utf-8")
    parser = module.build_parser()

    by_model = parser.parse_args([*extra, "--model", "custom-model"])
    assert by_model.model == "custom-model"
    assert by_model.agent is None
    assert by_model.register_agent is None

    by_agent = parser.parse_args([*extra, "--agent", "custom-agent"])
    assert by_agent.agent == "custom-agent"

    by_spec = parser.parse_args([*extra, "--register-agent", str(spec)])
    assert by_spec.register_agent == spec


@pytest.mark.parametrize(
    ("module", "extra"),
    [
        (lark_group, []),
        (assistant_experience, []),
        (triage_eval, []),
        (task_manager_eval, []),
        (worker_interrupted, ["--pg-url", "postgresql://u@127.0.0.1:54331/d"]),
    ],
    ids=["lark_group", "assistant_experience", "triage_eval", "task_manager_eval", "worker_interrupted"],
)
def test_eval_entry_points_reject_agent_and_register_agent_together(module, extra: list[str], tmp_path: Path) -> None:
    spec = tmp_path / "agent.json"
    spec.write_text(json.dumps({"agent": {"name": "custom-agent"}}), encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        module.main([*extra, "--agent", "custom-agent", "--register-agent", str(spec)])
    assert exc.value.code == 2
