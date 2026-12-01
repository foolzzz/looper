"""The model-use registry: every agent type is listed, layers follow resolution, defaults stay put."""

from __future__ import annotations

from dataclasses import replace

import pytest

from looper.agents import api_v1
from looper.agents.agent_settings import AgentType, Layer, LayerValues, _chain, resolve
from looper.agents.model_uses import (
    DOES_NOT_CALL_MODEL,
    REGISTRY,
    Follows,
    Group,
    Incompatibility,
    Requirement,
    SideEffect,
    StoredOverride,
    assemble_use,
    chain_layers,
    counted_roles,
    incompatibilities,
    profile_override_layers,
)
from looper.agents.profile_registry import (
    LegacyAgentProfile,
    LegacyProviderSpec,
    RuntimeSpec,
    builtin_profile,
)
from looper.agents.runtimes import ADAPTERS, ApiProtocol, AuthKind
from looper.agents.v1_domains import model_uses as model_uses_api
from looper.loopercli import build_parser, generated_operations, render

# What an installation with no setting rows resolves to today. Pinned here so a default change fails this test.
_OPUS = ("claude-code/opus", "claude-code", "opus", None)
_SONNET = ("claude-code/sonnet-5-5", "claude-code", "claude-sonnet-5-5", None)
_FABLE = ("claude-code/fable-5-2", "claude-code", "claude-fable-5-2", "high")
_HAIKU = ("claude-code/haiku-5-5", "claude-code", "claude-haiku-5-5", None)
_BUILTIN = {
    "manager": _OPUS, "manager.background": _OPUS, "manager.handoff": _OPUS,
    "planner": _OPUS, "worker": _OPUS, "reviewer": _OPUS, "consult": _OPUS, "gate": _OPUS,
    "processor.subscription": _OPUS, "processor.extraction": _OPUS,
    "processor.intent_recognition": _OPUS, "processor.leads_backfill": _OPUS,
    "explorer": _SONNET, "task_manager": _SONNET, "advice_check": _SONNET,
    "memory_draft": _SONNET, "outbound_check": _SONNET,
    "advisor": _FABLE, "leads_check": _HAIKU, "memory_retro": _OPUS,
}
_NO_TOOLS = frozenset({Requirement.NO_TOOLS, Requirement.NOT_GATEWAY_TRANSLATED})
_REQUIRES = {
    "manager": frozenset({Requirement.RESIDENT_SESSION}),
    "manager.background": frozenset({Requirement.RESIDENT_SESSION}),
    "manager.handoff": frozenset({Requirement.RESIDENT_SESSION}),
    "planner": frozenset({Requirement.RESIDENT_SESSION}),
    "worker": frozenset(), "reviewer": frozenset(),
    "consult": frozenset({Requirement.READ_ONLY_ENFORCED, Requirement.NOT_GATEWAY_TRANSLATED}),
    "explorer": frozenset({Requirement.READ_ONLY_ENFORCED, Requirement.NOT_GATEWAY_TRANSLATED}),
    "task_manager": frozenset({Requirement.CLAUDE_CODE_SANDBOX}),
    "processor.subscription": _NO_TOOLS, "processor.extraction": _NO_TOOLS,
    "processor.intent_recognition": _NO_TOOLS, "processor.leads_backfill": _NO_TOOLS,
    "leads_check": _NO_TOOLS, "advisor": _NO_TOOLS, "advice_check": _NO_TOOLS,
    "outbound_check": _NO_TOOLS, "memory_draft": _NO_TOOLS, "memory_retro": _NO_TOOLS,
    "gate": frozenset({Requirement.RESIDENT_SESSION}),
}
_GROUPS = {
    "manager": Group.CONVERSATION, "manager.background": Group.CONVERSATION,
    "manager.handoff": Group.CONVERSATION,
    "planner": Group.TASK_EXECUTION, "worker": Group.TASK_EXECUTION, "reviewer": Group.TASK_EXECUTION,
    "consult": Group.TASK_EXECUTION, "explorer": Group.TASK_EXECUTION, "task_manager": Group.TASK_EXECUTION,
    "gate": Group.TASK_EXECUTION,
    "processor.subscription": Group.MESSAGE_PROCESSING, "processor.extraction": Group.MESSAGE_PROCESSING,
    "processor.intent_recognition": Group.MESSAGE_PROCESSING, "processor.leads_backfill": Group.MESSAGE_PROCESSING,
    "leads_check": Group.MESSAGE_PROCESSING,
    "advisor": Group.REVIEW_ADVICE, "advice_check": Group.REVIEW_ADVICE, "outbound_check": Group.REVIEW_ADVICE,
    "memory_draft": Group.MEMORY, "memory_retro": Group.MEMORY,
}
_FOLLOWS = {
    "manager.background": Follows.MANAGER,
    "manager.handoff": Follows.PREVIOUS_SESSION,
    "consult": Follows.SEAT,
    "gate": Follows.PLANNER,
}
_SIDE_EFFECTS = {
    "worker": frozenset({SideEffect.RUNNING_STEPS_KEEP_OLD}),
    "reviewer": frozenset({SideEffect.RUNNING_STEPS_KEEP_OLD}),
    "processor.subscription": frozenset({SideEffect.INVALIDATES_SUBSCRIPTIONS}),
    "processor.extraction": frozenset({SideEffect.INVALIDATES_SUBSCRIPTIONS}),
    "processor.intent_recognition": frozenset({SideEffect.INVALIDATES_SUBSCRIPTIONS}),
    "processor.leads_backfill": frozenset({SideEffect.INVALIDATES_SUBSCRIPTIONS}),
    "leads_check": frozenset({SideEffect.INVALIDATES_SUBSCRIPTIONS}),
    "outbound_check": frozenset({SideEffect.OPERATOR_ONLY}),
}

_BY_ID = {use.id: use for use in REGISTRY}


def _identity(use_id: str) -> tuple:
    settings = resolve(_BY_ID[use_id].role, {})
    profile = settings.profile
    return (profile.name, profile.runtime.name, profile.model, profile.effort)


def _settings() -> dict:
    return {role: resolve(role, {}) for role in AgentType}


def _legacy(runtime_type: str, protocols: frozenset | None = None,
            capabilities: frozenset | None = None) -> LegacyAgentProfile:
    adapter = ADAPTERS[runtime_type]
    runtime = RuntimeSpec(f"rt-{runtime_type}", runtime_type, runtime_type, "",
                          adapter.capabilities if capabilities is None else capabilities)
    provider = LegacyProviderSpec(
        "prov", "prov", AuthKind.API_KEY,
        adapter.protocols if protocols is None else protocols)
    return LegacyAgentProfile("p", f"{runtime_type}/m", runtime, provider, "m")


def test_every_agent_type_is_registered_or_listed_as_not_calling_a_model() -> None:
    assert set(DOES_NOT_CALL_MODEL) == set(AgentType) - {use.role for use in REGISTRY}
    assert all(reason.strip() for reason in DOES_NOT_CALL_MODEL.values())
    assert len({use.id for use in REGISTRY}) == len(REGISTRY) == 20
    assert {use.id for use in REGISTRY} == set(_BUILTIN)
    assert [use.id for use in REGISTRY] == [
        "manager", "manager.background", "manager.handoff", "planner", "worker", "reviewer", "consult",
        "explorer", "task_manager", "processor.subscription", "processor.extraction",
        "processor.intent_recognition", "processor.leads_backfill", "leads_check", "advisor",
        "advice_check", "outbound_check", "memory_draft", "memory_retro", "gate"]


def test_layers_are_the_chain_for_the_role() -> None:
    for use in REGISTRY:
        assert use.layers == tuple(layer for layer, _role in _chain(use.role, "project"))
        assert use.layers == chain_layers(use.role)


def test_an_unset_installation_keeps_todays_builtin_profile() -> None:
    for use in REGISTRY:
        assert _identity(use.id) == _BUILTIN[use.id]
        assert use.requires == _REQUIRES[use.id]
        assert use.group is _GROUPS[use.id]
        assert use.follows is _FOLLOWS.get(use.id)
        assert use.side_effects == _SIDE_EFFECTS.get(use.id, frozenset())
        assert use.no_default is (use.id == "memory_retro")
    processors = [use for use in REGISTRY if use.id.startswith("processor.")]
    assert len(processors) == 4
    assert len({use.role for use in processors}) == 1
    assert len({use.layers for use in processors}) == 1


def test_override_layers_are_the_profile_layers_resolve_applies() -> None:
    for role in AgentType:
        sentinel = replace(builtin_profile(role.value), id="sentinel-profile", name="sentinel")
        changed = set()
        for layer, layer_role in _chain(role, "project"):
            chosen = resolve(role, {(layer, layer_role): LayerValues(profile=sentinel)}, "project")
            if chosen.profile.id == sentinel.id:
                changed.add(layer)
        assert profile_override_layers(role) == changed - {Layer.SYSTEM, Layer.ROLE}
    assert profile_override_layers(AgentType.EXPLORER) == frozenset({Layer.ROLE_PROJECT, Layer.TASK})
    assert profile_override_layers(AgentType.TASK_MANAGER) == frozenset({Layer.TASK})
    assert profile_override_layers(AgentType.MANAGER) == frozenset({Layer.MANAGER, Layer.SESSION})
    assert profile_override_layers(AgentType.ADVISOR) == frozenset()
    assert profile_override_layers(AgentType.WORKER) == frozenset({
        Layer.PROJECT, Layer.ROLE_PROJECT, Layer.PLANNER_TASK, Layer.PLANNER_STEP, Layer.TASK_ROLE, Layer.TASK})
    assert Layer.SCHEDULE in profile_override_layers(AgentType.PROCESSOR)
    assert Layer.PROJECT in profile_override_layers(AgentType.PLANNER)
    assert Layer.PROJECT not in profile_override_layers(AgentType.EXPLORER)


def test_override_counts_are_distinct_places_resolve_would_apply() -> None:
    rows = (
        StoredOverride(Layer.PROJECT, None, "p1"),
        StoredOverride(Layer.ROLE_PROJECT, "worker", "p1"),
        StoredOverride(Layer.ROLE_PROJECT, "planner", "p2"),
        StoredOverride(Layer.ROLE_PROJECT, "explorer", "p3"),
        StoredOverride(Layer.TASK, "worker", "t1"),
        StoredOverride(Layer.PLANNER_TASK, "reviewer", "t2"),
        StoredOverride(Layer.TASK, "task_manager", "t3"),
        StoredOverride(Layer.SCHEDULE, "processor", "s1"),
        StoredOverride(Layer.SCHEDULE, "planner", "s2"),
        StoredOverride(Layer.MANAGER, "manager", "m1"),
        StoredOverride(Layer.SESSION, "manager", "sess"),
    )
    zeros = {"project": 0, "task": 0, "schedule": 0, "manager": 0, "conversation": 0}
    assert assemble_use(_BY_ID["worker"], _settings(), (), rows)["overrides"] == {
        **zeros, "project": 1, "task": 1}
    assert assemble_use(_BY_ID["planner"], _settings(), (), rows)["overrides"]["project"] == 2
    assert assemble_use(_BY_ID["explorer"], _settings(), (), rows)["overrides"] == {**zeros, "project": 1}
    assert assemble_use(_BY_ID["task_manager"], _settings(), (), rows)["overrides"] == {**zeros, "task": 1}
    assert assemble_use(_BY_ID["processor.subscription"], _settings(), (), rows)["overrides"] == {
        **zeros, "project": 1, "schedule": 1}
    assert assemble_use(_BY_ID["manager"], _settings(), (), rows)["overrides"] == {
        **zeros, "manager": 1, "conversation": 1}
    assert assemble_use(_BY_ID["manager.background"], _settings(), (), rows)["overrides"] == (
        assemble_use(_BY_ID["manager"], _settings(), (), rows)["overrides"])
    assert assemble_use(_BY_ID["gate"], _settings(), (), rows)["overrides"] == (
        assemble_use(_BY_ID["planner"], _settings(), (), rows)["overrides"])
    assert assemble_use(_BY_ID["advisor"], _settings(), (), rows)["overrides"] == zeros
    # The seat counts the union: t1 (worker) and t2 (reviewer) are two tasks; p1 is one project.
    assert assemble_use(_BY_ID["consult"], _settings(), (), rows)["overrides"] == {
        **zeros, "project": 1, "task": 2}
    assert counted_roles(_BY_ID["consult"]) == (AgentType.WORKER, AgentType.REVIEWER)


def test_a_seat_hides_the_profile_when_the_two_seats_differ() -> None:
    settings = _settings()
    reviewer = settings[AgentType.REVIEWER]
    settings[AgentType.REVIEWER] = replace(
        reviewer, profile=replace(reviewer.profile, id="other", name="other/name", model="other-model"))
    view = assemble_use(_BY_ID["consult"], settings, (), ())
    assert view["profile"] is None and view["layer"] is None and view["runnable"] is None
    matched = assemble_use(_BY_ID["consult"], _settings(), (), ())
    assert (matched["profile"]["name"], matched["profile"]["model"], matched["layer"], matched["runnable"]) == (
        "claude-code/opus", "opus", "builtin", True)


def test_a_profile_error_makes_the_use_not_runnable() -> None:
    settings = _settings()
    message = "memory_retro requires an explicit profile in Settings → Roles"
    settings[AgentType.MEMORY_RETRO] = replace(settings[AgentType.MEMORY_RETRO], profile_error=message)
    view = assemble_use(_BY_ID["memory_retro"], settings, (), ())
    assert view["no_default"] is True and view["runnable"] is False and view["problem"] == message
    assert (view["profile"]["name"], view["profile"]["model"], view["profile"]["effort"]) == (
        "claude-code/opus", "opus", None)


def test_incompatibility_reasons_are_typed() -> None:
    processor = _BY_ID["processor.subscription"]
    codex = _legacy("codex")
    assert incompatibilities(processor, codex) == (Incompatibility.RUNTIME_LACKS_NO_TOOLS,)
    translated = _legacy("claude-code", frozenset({ApiProtocol.OPENAI_CHAT}))
    assert incompatibilities(processor, translated) == (Incompatibility.GATEWAY_TRANSLATED,)
    assert incompatibilities(_BY_ID["task_manager"], codex) == (Incompatibility.NOT_CLAUDE_CODE,)
    assert incompatibilities(_BY_ID["explorer"], _legacy("cursor-agent")) == (
        Incompatibility.READ_ONLY_NOT_ENFORCED,)
    unknown = LegacyAgentProfile(
        "p", "missing/m", RuntimeSpec("rt-x", "x", "not-a-runtime", "", frozenset()),
        LegacyProviderSpec("prov", "prov", AuthKind.API_KEY, frozenset()), "m")
    assert Incompatibility.RUNTIME_UNKNOWN in incompatibilities(_BY_ID["manager"], unknown)
    assert Incompatibility.RUNTIME_LACKS_RESIDENT_SESSION in incompatibilities(_BY_ID["manager"], unknown)
    claude = _legacy("claude-code")
    assert incompatibilities(_BY_ID["manager"], claude) == ()
    assert incompatibilities(_BY_ID["worker"], claude) == ()


def test_consult_reports_the_worker_reasons_only_when_both_seats_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    profile = _legacy("codex")
    consult = _BY_ID["consult"]
    monkeypatch.setattr(ADAPTERS["codex"], "roles", frozenset({"worker"}))
    assert Incompatibility.RUNTIME_EXCLUDES_ROLE not in incompatibilities(consult, profile)
    monkeypatch.setattr(ADAPTERS["codex"], "roles", frozenset())
    assert incompatibilities(consult, profile) == (Incompatibility.RUNTIME_EXCLUDES_ROLE,)
    empty = _legacy("claude-code", capabilities=frozenset())
    assert incompatibilities(consult, empty) == (Incompatibility.RUNTIME_LACKS_ROLE_CAPABILITIES,)


def test_the_list_shape_matches_the_operation_schema() -> None:
    operation = model_uses_api.OPERATIONS[0]
    assert operation.operation_id == "model_uses.list"
    assert (operation.method, operation.path, operation.risk, operation.level.value) == (
        "POST", "/api/v1/model_uses/list", "read", "inside")
    assert operation.operator_only is False
    assert 0 < len(operation.summary) <= 120 and operation.description.startswith(operation.summary)
    catalog = ((_legacy("claude-code").id, "claude-code/opus", _legacy("claude-code")),)
    body = {"uses": [assemble_use(use, _settings(), catalog, ()) for use in REGISTRY]}
    assert api_v1.validate_arguments(operation.result, body) == body
    assert api_v1.validate_arguments(operation.request, {}) == {}
    broken = _legacy("codex")
    refused = assemble_use(_BY_ID["processor.subscription"], _settings(),
                           (("p", "codex/m", broken), ("", "", None)), ())
    assert refused["compatible_profiles"][0]["reasons"] == [Incompatibility.BINDING_INVALID.value]
    assert refused["compatible_profiles"][1]["compatible"] is False


def test_model_uses_list_is_a_generated_command() -> None:
    document = api_v1.document()
    names = {(head, tail) for head, tail, *_rest in generated_operations(document)}
    assert ("model-uses", "list") in names
    args = build_parser(document).parse_args(["model-uses", "list"])
    assert (args._generated.method, args._generated.path) == ("POST", "/api/v1/model_uses/list")


def test_the_cli_prints_the_uses(capsys: pytest.CaptureFixture[str]) -> None:
    view = assemble_use(_BY_ID["manager"], _settings(), (), ())
    render({"status": "ok", "result": {"uses": [view]}})
    out = capsys.readouterr().out
    assert "id" in out and "manager" in out and "resident session" in out
