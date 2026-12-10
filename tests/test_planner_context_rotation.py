"""Focused unit tests for task Planner context-overflow and context-bound session rotation (#2204)."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import session_switch
from looper.agents.claude_cli import ResidentTurn
from looper.agents.failures import FailureCause
from looper.agents.run_usage import Usage
from looper.agents.tiers import planner
from tests.runtime_model_helpers import builtin_launch


class _FakeResident:
    def __init__(self, turns: list[tuple[dict | None, list[dict]]]) -> None:
        self.label = "planner-t1"
        self.pid = 12345
        self.started = False
        self.totals = Usage(cost_usd=0)
        self._signature = None
        self._turns = list(turns)
        self.starts: list[list[str]] = []
        self.prompts: list[str] = []
        self.stops = 0

    def stale(self, signature) -> bool:
        return self.started and signature != self._signature

    async def start(self, command, *, cwd, signature, env=None, totals=None, autonomous=None, price=None) -> None:
        self.started = True
        self._signature = signature
        self.starts.append(list(command))

    async def stop(self) -> None:
        self.started = False
        self.stops += 1

    async def run_turn(self, text, on_event, **kwargs) -> ResidentTurn:
        self.prompts.append(text)
        result_event, events = self._turns.pop(0)
        for event in events:
            await on_event(event)
        return ResidentTurn(result_event=result_event, exit_code=0, stderr="", session_started=True,
                            usage=Usage(cost_usd=0.01), prompt_sent=True)


def _setup_planner(monkeypatch, tmp_path, *, context_window: int | None = 131_072,
                   session_id: str | None = "sess-old", fake_turns: list[tuple[dict | None, list[dict]]],
                   runtime_override=None, recorder_failure=None):
    launch = builtin_launch()
    if context_window is not None:
        model = replace(launch.settings.profile.resolved_model.model, context_window=context_window)
        resolved = replace(launch.settings.profile.resolved_model, model=model)
        profile = replace(launch.settings.profile, resolved_model=resolved)
        launch = replace(launch, settings=replace(launch.settings, profile=profile))
    if runtime_override is not None:
        monkeypatch.setattr(type(launch), "runtime", property(lambda self: runtime_override))

    fake = _FakeResident(fake_turns)
    agent = planner.PlannerAgent(task_id="t1", runtime_root=tmp_path)
    step = planner.PlanStep("s1", 0, "Do work", key="s1", status="completed",
                            result={"status": "completed", "summary": "Done"})
    plan = agent._plan = planner.TaskPlan(
        plan_id="p1", goal_id="g1", requirement="Finish task", work_dir=str(tmp_path),
        steps=[step], status="executing",
        session_id=session_id,
        session_runtime=launch.runtime.type,
        session_profile=launch.profile.id,
        session_provider=launch.profile.provider.id,
    )
    agent._claude = fake
    agent._claude_runtime = launch.runtime
    agent._process = planner._Process(
        ["claude", "--resume", session_id] if session_id else ["claude"],
        None,
        SimpleNamespace(sha256="prompt-sha"),
        launch,
    )

    monkeypatch.setattr(agent, "_load_knowledge", AsyncMock(return_value=launch.knowledge))
    monkeypatch.setattr(agent, "_load_installed", AsyncMock(return_value=launch.library))
    monkeypatch.setattr(agent, "_load_agent_settings", AsyncMock(return_value=launch.settings))
    monkeypatch.setattr(planner, "load_settings", AsyncMock(return_value=planner.PlannerSettings("Plan", 60, 0, 0)))
    monkeypatch.setattr(planner.llmrec, "attach", AsyncMock(side_effect=lambda l, **kw: l))
    monkeypatch.setattr(agent, "_claude_command", lambda *a, **kw: ["claude"])
    monkeypatch.setattr(agent, "_save", AsyncMock())
    monkeypatch.setattr(agent, "_save_session", AsyncMock())
    monkeypatch.setattr(agent, "_activity", AsyncMock())
    monkeypatch.setattr(agent, "_gate_threads", AsyncMock(return_value={}))
    monkeypatch.setattr(agent, "_watch_files", AsyncMock(return_value=None))
    monkeypatch.setattr(agent, "_changed_files", AsyncMock(return_value=(None, None)))
    monkeypatch.setattr(agent, "_report_read_only", AsyncMock())
    monkeypatch.setattr(agent, "_lesson_prompt", AsyncMock(side_effect=lambda p, t: (t, None, None)))
    monkeypatch.setattr(agent, "_save_session_measurements", AsyncMock())
    monkeypatch.setattr(planner.untrusted, "enabled", AsyncMock(return_value=False))
    monkeypatch.setattr(planner.failures, "typing_mode", AsyncMock(return_value=planner.failures.FailureTyping.OFF))
    from looper.agents import network_pause_settings
    monkeypatch.setattr(network_pause_settings, "load",
                        AsyncMock(return_value=SimpleNamespace(enabled=False)))

    class _Recorder:
        record_id = 1
        cap_stop = None
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def record(self, event): pass
        async def annotate(self, data): pass
        async def finish(self, **kw): pass
        def failure_signal(self): return recorder_failure
        def network_unavailable(self): return False

    monkeypatch.setattr(agent, "_recorder", lambda *a, **kw: _Recorder())
    return agent, plan, fake


def _non_compacting_runtime(*, reports_request_context: bool = True):
    from looper.agents.runtimes import Capability, adapter

    base = adapter("claude-code")

    class _Runtime(type(base)):
        capabilities = base.capabilities - {Capability.COMPACTION_EVENTS, Capability.HEADLESS_COMPACTION}

    _Runtime.reports_request_context = reports_request_context
    return _Runtime()


@pytest.mark.parametrize("error_result", [
    {"type": "result", "subtype": "error_during_execution", "is_error": True,
     "errors": ["request exceeded context"], "runner": {"outcome": "failed", "error_kind": "CONTEXT_OVERFLOW"}},
    {"type": "result", "subtype": "error_during_execution", "is_error": True,
     "errors": ["request (661331 tokens) exceeds the available context size (655360 tokens)"]},
])
def test_normal_task_planner_rotates_and_retries_once_on_context_overflow(monkeypatch, tmp_path, error_result):
    turns = [
        (error_result, []),
        ({"type": "result", "subtype": "success", "is_error": False, "result": '{"decision": "accept"}'},
         [{"type": "system", "subtype": "init", "session_id": "sess-fresh"}]),
    ]
    agent, plan, fake = _setup_planner(monkeypatch, tmp_path, fake_turns=turns)
    reply = asyncio.run(agent._run_turn("Decide on step s1"))
    assert reply == '{"decision": "accept"}'
    assert plan.session_id == "sess-fresh"
    # First start resumed sess-old; after overflow the retry started without resuming sess-old.
    assert len(fake.starts) == 2
    assert "sess-old" in fake.starts[0]
    assert "sess-old" not in fake.starts[1]
    assert "Decide on step s1" in fake.prompts[1]
    assert "context full" in fake.prompts[1]


def test_context_overflow_does_not_loop_if_fresh_session_also_overflows(monkeypatch, tmp_path):
    overflow = {"type": "result", "subtype": "error_during_execution", "is_error": True,
                "errors": ["request exceeds context"], "runner": {"outcome": "failed", "error_kind": "CONTEXT_OVERFLOW"}}
    turns = [
        (overflow, []),
        (overflow, [{"type": "system", "subtype": "init", "session_id": "sess-fresh"}]),
    ]
    agent, plan, fake = _setup_planner(monkeypatch, tmp_path, fake_turns=turns)
    with pytest.raises(planner.PlannerTurnError) as exc:
        asyncio.run(agent._run_turn("Decide on step s1"))
    assert exc.value.failure is not None and exc.value.failure.cause is FailureCause.CONTEXT
    assert plan.session_id is None
    assert len(fake.starts) == 2


def test_normal_task_planner_rotates_before_resuming_session_over_context_window(monkeypatch, tmp_path):
    turns = [
        ({"type": "result", "subtype": "success", "is_error": False, "result": "ok"},
         [{"type": "system", "subtype": "init", "session_id": "sess-fresh"},
          {"type": "usage", "request_kind": "turn", "model": "deepseek-flash",
           "usage": {"input_tokens": 1000, "output_tokens": 50, "cache_read_tokens": 4000, "cache_creation_tokens": 0}}]),
    ]
    agent, plan, fake = _setup_planner(
        monkeypatch, tmp_path, context_window=100_000, fake_turns=turns,
        runtime_override=_non_compacting_runtime(reports_request_context=True),
    )
    # Previous turn measured 90k tokens (> 85% of 100k window) on a non-self-compacting runtime.
    agent._last_context_tokens = 90_000
    reply = asyncio.run(agent._run_turn("Continue"))
    assert reply == "ok"
    assert plan.session_id == "sess-fresh"
    # Never attempted to resume sess-old.
    assert len(fake.starts) == 1 and "sess-old" not in fake.starts[0]
    assert agent._last_context_tokens == 5000
    assert any(
        call.args[0] == "phase" and "Rotating Planner session proactively" in call.args[1]
        for call in agent._activity.call_args_list
    )


def test_proactive_rotation_attempts_handoff_when_session_is_live(monkeypatch, tmp_path):
    turns = [
        # First turn is the HANDOFF turn on the still-live old session.
        ({"type": "result", "subtype": "success", "is_error": False,
          "result": '```json\n{"handoff": "Carry on with step s2"}\n```'}, []),
        # Second turn runs on the rotated fresh session.
        ({"type": "result", "subtype": "success", "is_error": False, "result": "ok"},
         [{"type": "system", "subtype": "init", "session_id": "sess-fresh"}]),
    ]
    agent, plan, fake = _setup_planner(
        monkeypatch, tmp_path, context_window=100_000, fake_turns=turns,
        runtime_override=_non_compacting_runtime(reports_request_context=True),
    )
    fake.started = True
    fake._signature = agent._process.signature
    agent._last_context_tokens = 90_000
    reply = asyncio.run(agent._run_turn("Continue"))
    assert reply == "ok"
    assert plan.session_id == "sess-fresh"
    assert len(fake.prompts) == 2
    assert "[HANDOFF]" in fake.prompts[0]
    assert "Carry on with step s2" in fake.prompts[1]


def test_self_compacting_runtime_skips_proactive_85_percent_rotation(monkeypatch, tmp_path):
    turns = [
        ({"type": "result", "subtype": "success", "is_error": False, "result": "ok"},
         [{"type": "system", "subtype": "init", "session_id": "sess-old"}]),
    ]
    # Builtin launch uses Claude Code, which reports COMPACTION_EVENTS (self-compacting).
    agent, plan, fake = _setup_planner(monkeypatch, tmp_path, context_window=100_000, fake_turns=turns)
    agent._last_context_tokens = 90_000
    reply = asyncio.run(agent._run_turn("Continue"))
    assert reply == "ok"
    assert plan.session_id == "sess-old"
    assert len(fake.starts) == 1 and "sess-old" in fake.starts[0]


def test_normal_task_planner_rotates_unmeasured_session_at_turn_threshold(monkeypatch, tmp_path):
    turns = [
        ({"type": "result", "subtype": "success", "is_error": False, "result": "ok"},
         [{"type": "system", "subtype": "init", "session_id": "sess-fresh"}]),
    ]
    agent, plan, fake = _setup_planner(
        monkeypatch, tmp_path, context_window=131_072, fake_turns=turns,
        runtime_override=_non_compacting_runtime(reports_request_context=True),
    )
    agent._last_context_tokens = None
    agent._unmeasured_turns = planner.PLANNER_UNMEASURED_ROTATE_TURNS
    reply = asyncio.run(agent._run_turn("Continue"))
    assert reply == "ok"
    assert plan.session_id == "sess-fresh"
    assert len(fake.starts) == 1 and "sess-old" not in fake.starts[0]
    assert agent._unmeasured_turns == 1


def test_runtime_without_request_context_is_not_rotated_after_25_turns(monkeypatch, tmp_path):
    turns = [
        ({"type": "result", "subtype": "success", "is_error": False, "result": "ok"},
         [{"type": "system", "subtype": "init", "session_id": "sess-old"}]),
    ]
    agent, plan, fake = _setup_planner(
        monkeypatch, tmp_path, context_window=131_072, fake_turns=turns,
        runtime_override=_non_compacting_runtime(reports_request_context=False),
    )
    agent._last_context_tokens = None
    agent._unmeasured_turns = planner.PLANNER_UNMEASURED_ROTATE_TURNS + 5
    reply = asyncio.run(agent._run_turn("Continue"))
    assert reply == "ok"
    assert plan.session_id == "sess-old"
    assert len(fake.starts) == 1 and "sess-old" in fake.starts[0]
    # Unmeasured turns do not accumulate for runtimes that never report request context.
    assert agent._unmeasured_turns == planner.PLANNER_UNMEASURED_ROTATE_TURNS + 5


def test_context_overflow_never_matches_model_output_text(monkeypatch, tmp_path):
    # A failed turn whose reply prose mentions overflow phrases is NOT a context overflow.
    non_overflow = {
        "type": "result", "subtype": "error_during_execution", "is_error": True,
        "result": "The user hit 'prompt is too long' and 'maximum context length' earlier.",
        "errors": ["upstream 502 bad gateway"],
    }
    agent, plan, fake = _setup_planner(monkeypatch, tmp_path, fake_turns=[(non_overflow, [])])
    with pytest.raises(planner.PlannerTurnError):
        asyncio.run(agent._run_turn("Decide on step s1"))
    assert plan.session_id == "sess-old"
    assert len(fake.starts) == 1


def test_transient_error_at_high_context_full_does_not_drop_session(monkeypatch, tmp_path):
    from looper.agents.failures import Failure

    rate_limit = {
        "type": "result", "subtype": "error_during_execution", "is_error": True,
        "error_kind": "rate_limited",
        "errors": ["rate limit exceeded"],
    }
    agent, plan, fake = _setup_planner(
        monkeypatch, tmp_path, fake_turns=[(rate_limit, [])],
        recorder_failure=Failure(FailureCause.RATE_LIMIT),
    )
    # Simulate a ReportsContext resident whose context_full is already True from earlier turns.
    fake.context_tokens = 150_000
    fake.context_limit = 140_000
    fake.context_full = True
    with pytest.raises(planner.PlannerTurnError):
        asyncio.run(agent._run_turn("Decide on step s1"))
    assert plan.session_id == "sess-old"
    assert len(fake.starts) == 1
    assert agent._is_context_overflow(rate_limit, SimpleNamespace(failure_signal=lambda: Failure(FailureCause.RATE_LIMIT))) is False


def test_switch_session_handoff_context_overflow_is_caught_cleanly(monkeypatch, tmp_path):
    overflow = {"type": "result", "subtype": "error_during_execution", "is_error": True,
                "errors": ["request exceeds context"], "runner": {"outcome": "failed", "error_kind": "CONTEXT_OVERFLOW"}}
    agent, plan, fake = _setup_planner(monkeypatch, tmp_path, fake_turns=[(overflow, [])])
    fake.started = True
    fake._signature = agent._process.signature
    switch = session_switch.SessionSwitch(
        session_switch.SwitchReason.PROFILE_CHANGED, "switching profiles",
        old_runtime="dsh", new_runtime="claude-code", old_profile="p-old", new_profile="p-new",
    )
    asyncio.run(agent._switch_session(plan, switch, 60))
    assert plan.session_id is None
    assert fake.stops == 1
    assert any("wrote no handoff" in call.args[1] for call in agent._activity.call_args_list)
