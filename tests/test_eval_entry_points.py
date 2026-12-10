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


@pytest.mark.parametrize(
    ("requested_model", "agent", "expect_claude_check"),
    [
        (None, None, True),
        ("custom-model", None, True),
        (None, "custom-agent", False),
    ],
    ids=["default-model-none", "explicit-custom-model", "custom-agent-skips-claude-check"],
)
def test_task_manager_run_suite_preserves_model_and_gates_claude_check(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    requested_model: str | None,
    agent: str | None,
    expect_claude_check: bool,
) -> None:
    from evals.prompt_regression import task_manager_cases as tm_cases

    out_dir = tmp_path / "out"
    ledger_path = tmp_path / "ledger.jsonl"
    selected = [next(c for c in tm_cases.CASES if c.model == tm_cases.SONNET)]

    monkeypatch.setattr(task_manager_eval, "private_tmpdir_missing", lambda: [])
    monkeypatch.setattr(task_manager_eval, "tool_names", lambda: {t.name for t in task_manager_eval.TOOLS})
    monkeypatch.setattr(tm_cases, "blocker", lambda case, tools: None)
    monkeypatch.setattr(task_manager_eval, "resolve_credential", lambda choice: ("ANTHROPIC_API_KEY", "sk-test"))
    monkeypatch.setattr(task_manager_eval.Ledger, "check_approval", lambda self: None)
    monkeypatch.setattr(task_manager_eval.Ledger, "approve", lambda self: None)
    monkeypatch.setattr(task_manager_eval.Ledger, "announce", lambda self: None)

    checked_claude: list[str | None] = []

    def fake_check_claude(path: str | None) -> str:
        checked_claude.append(path)
        return "/fake/claude"

    monkeypatch.setattr(task_manager_eval, "check_real_claude", fake_check_claude)

    seen_calls: list[dict[str, object]] = []

    def fake_run_case(case, rep, **kwargs):
        seen_calls.append(dict(kwargs))
        return {"case": case.id, "rep": rep, "model": kwargs.get("model") or case.model,
                "outcome": tm_cases.Outcome.PASS.value, "cost_usd": 0.0}

    monkeypatch.setattr(task_manager_eval, "run_case", fake_run_case)

    task_manager_eval.run_suite(
        mode="real",
        admin_url="postgresql://u@127.0.0.1:54331/d",
        out_dir=out_dir,
        selected=selected,
        reps=1,
        credential_choice="api-key",
        total_cap_usd=5.0,
        case_budget_usd=1.0,
        ledger_path=ledger_path,
        model=requested_model,
        agent=agent,
    )
    assert len(seen_calls) == 1
    assert seen_calls[0].get("model") == requested_model
    assert seen_calls[0].get("agent") == agent
    assert bool(checked_claude) is expect_claude_check


def test_select_agent_preserves_run_budget_usd_for_named_agent() -> None:
    from evals.prompt_regression import runner

    posts: list[tuple[str, dict]] = []

    class FakeApi:
        def post(self, path: str, body: dict):
            posts.append((path, body))
            if path == "/api/v1/registry/view":
                return {"result": {"profiles": [{"name": "custom-agent", "profile_id": "prof-1", "builtin": False}]}}
            return {"result": {"ok": True}}

    chosen = runner.select_agent(FakeApi(), agent="custom-agent", model=None, run_budget_usd=0.75)
    assert chosen["profile_id"] == "prof-1"
    assert posts[-1] == ("/api/v1/agent_settings/update_system", {"values": {"profile_id": "prof-1", "run_budget_usd": 0.75}})

    posts.clear()
    runner.select_agent(FakeApi(), agent="custom-agent", model=None, run_budget_usd=None)
    assert posts[-1] == ("/api/v1/agent_settings/update_system", {"values": {"profile_id": "prof-1"}})


def test_worker_interrupted_custom_agent_preserves_run_budget_usd(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from contextlib import contextmanager

    posts: list[tuple[str, dict]] = []

    class FakeApi:
        def post(self, path: str, body: dict):
            posts.append((path, body))
            if path == "/api/v1/registry/view":
                return {"result": {"profiles": [{"name": "custom-agent", "profile_id": "prof-w", "builtin": False}]}}
            return {"result": {"ok": True}}

    @contextmanager
    def fake_server(**kwargs):
        yield FakeApi()

    class _StopAfterSetup(RuntimeError):
        pass

    seen_seed_profile: list[bool] = []

    async def fake_seed(url, work, *, seed_profile=True, **kwargs):
        seen_seed_profile.append(seed_profile)
        raise _StopAfterSetup()

    monkeypatch.setattr(worker_interrupted, "running_server", fake_server)
    monkeypatch.setattr(worker_interrupted, "_seed", fake_seed)
    monkeypatch.setattr(worker_interrupted, "_prepare", lambda root, fixture, published=True: root / "work")

    with pytest.raises(_StopAfterSetup):
        worker_interrupted._arm(
            tmp_path,
            "postgresql://u@127.0.0.1:54331/d",
            mode="fake",
            enabled=True,
            model="sonnet",
            budget=0.45,
            claude=None,
            timeout=10,
            log=tmp_path / "server.log",
            events_path=tmp_path / "events.jsonl",
            fixture=worker_interrupted.Fixture.with_markers("a", "b"),
            agent="custom-agent",
        )
    assert seen_seed_profile == [False]
    assert posts[-1] == ("/api/v1/agent_settings/update_system", {"values": {"profile_id": "prof-w", "run_budget_usd": 0.45}})
