"""The role's ``max_turns`` as the per-turn model-request limit of the DSH, Pi and API runtimes."""

import pytest

from looper.agents import agent_settings
from looper.agents.runtimes.api.adapter import ApiRuntime
from looper.agents.runtimes.dsh_runner import DshRunnerRuntime
from looper.agents.runtimes.pi_runner import PiRunnerRuntime
from looper.agents.runtimes.runner.session import Descriptor, RunnerSession
from looper.agents.turn_request_cap import (
    DEFAULT_REQUEST_CAP, MAX_TURNS_LIMIT, MaxTurnsError, check_max_turns, request_cap)
from looper.agents.v1_domains.global_settings import ROLE_CONFIG_PATCH


@pytest.mark.parametrize("max_turns,expected", [
    (0, 10_000), (None, 10_000), (1, 1), (30, 30), (50, 50), (100_000, 100_000),
    (-5, 10_000), (100_001, 10_000), ("abc", 10_000), (True, 10_000)])  # a stored value that is not valid: not set
def test_the_limit_is_max_turns_when_set_else_the_default(max_turns, expected):
    assert request_cap(max_turns) == expected
    assert DEFAULT_REQUEST_CAP == 10_000 and MAX_TURNS_LIMIT == 100_000


@pytest.mark.parametrize("value", [0, 1, 99, 100_000])
def test_valid_max_turns_is_accepted(value):
    assert check_max_turns(value) == value
    assert agent_settings.role_config_fields("planner", {"max_turns": value}) == {"max_turns": value}


@pytest.mark.parametrize("value", [-1, 100_001, "abc", "30", 1.5, True, None, [1]])
def test_invalid_max_turns_is_refused_at_every_entry(value):
    with pytest.raises(MaxTurnsError):
        check_max_turns(value)
    with pytest.raises(agent_settings.SettingsError, match="max_turns must be a whole number"):
        agent_settings.role_config_fields("planner", {"max_turns": value})


def test_the_api_schema_carries_the_same_bounds():
    schema = ROLE_CONFIG_PATCH["properties"]["max_turns"]
    assert (schema["minimum"], schema["maximum"]) == (0, MAX_TURNS_LIMIT)
    assert "10000" in ROLE_CONFIG_PATCH["description"]


def test_a_runner_session_stands_on_the_default_not_thirty():
    import inspect

    assert Descriptor.__dataclass_fields__["max_requests"].default == DEFAULT_REQUEST_CAP
    assert inspect.signature(RunnerSession.set_turn_budget).parameters["max_requests"].default == DEFAULT_REQUEST_CAP


def test_only_the_runtimes_that_apply_the_limit_say_so():
    assert (DshRunnerRuntime.caps_turn_requests, PiRunnerRuntime.caps_turn_requests,
            ApiRuntime.caps_turn_requests) == (True, True, True)
    from looper.agents.runtimes.claude_code import ClaudeCodeRuntime

    assert ClaudeCodeRuntime.caps_turn_requests is False  # its max_turns stays the CLI's --max-turns


# --- the operator-visible hint on a small max_turns (model-uses view) ---

def _settings_on(runtime_type: str):
    from dataclasses import replace

    from looper.agents.agent_settings import AgentType, resolve
    from looper.agents.profile_registry import LegacyAgentProfile, LegacyProviderSpec, RuntimeSpec
    from looper.agents.runtimes import ADAPTERS, AuthKind

    adapter = ADAPTERS[runtime_type]
    runtime = RuntimeSpec(f"rt-{runtime_type}", runtime_type, runtime_type, "", adapter.capabilities)
    provider = LegacyProviderSpec("prov", "prov", AuthKind.API_KEY, adapter.protocols)
    profile = LegacyAgentProfile("p", f"{runtime_type}/m", runtime, provider, "m")
    return {role: replace(resolve(role, {}), profile=profile) for role in AgentType}


def _notes(use_id: str, runtime_type: str, max_turns: int) -> list[str]:
    from looper.agents.agent_settings import AgentType
    from looper.agents.model_uses import REGISTRY, assemble_use

    use = next(item for item in REGISTRY if item.id == use_id)
    settings = _settings_on(runtime_type)
    return assemble_use(use, settings, (), (), max_turns={role: max_turns for role in AgentType})["notes"]


@pytest.mark.parametrize("max_turns,shown", [(1, True), (99, True), (100, False), (10_000, False), (0, False)])
@pytest.mark.parametrize("use_id", ["manager", "planner", "worker", "reviewer"])
def test_a_small_max_turns_on_a_request_limited_runtime_is_flagged(monkeypatch, use_id, max_turns, shown):
    from looper.agents.runtimes import ADAPTERS

    monkeypatch.setattr(ADAPTERS["dsh"], "caps_turn_requests", True, raising=False)  # the runner is enabled
    notes = _notes(use_id, "dsh", max_turns)
    assert bool(notes) is shown
    if shown:
        assert f"max_turns is {max_turns}" in notes[0] and "10000" in notes[0]


def test_the_hint_is_not_shown_where_max_turns_is_not_a_request_limit(monkeypatch):
    from looper.agents.runtimes import ADAPTERS

    assert _notes("planner", "claude-code", 99) == []  # Claude Code: the CLI's own turn limit, as before
    assert _notes("planner", "dsh", 99) == []  # the runner not enabled: DSH runs as its CLI
    monkeypatch.setattr(ADAPTERS["dsh"], "caps_turn_requests", True, raising=False)
    assert _notes("manager.background", "dsh", 99) == []  # follows the Manager: shown once, on the Manager's row
    assert _notes("explorer", "dsh", 99) == []  # a role that has no resident or one-shot request limit


def test_raising_max_turns_applies_to_the_next_turn_of_a_running_resident_session():
    """The session's descriptor is at the ceiling, so ``min`` with it never holds a raised value down."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    session = RunnerSession("manager", SimpleNamespace(), "dsh")
    session._descriptor = SimpleNamespace(max_requests=MAX_TURNS_LIMIT)  # what resident_command starts it with
    for value in (50, 20_000, 7):  # raised past the default, then lowered again, with no restart in between
        session.set_turn_budget(provider_id="p", model="m", price=None, limits=AsyncMock(), max_requests=value)
        assert session._budget["max_requests"] == value
