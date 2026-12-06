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
    WriteScope,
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
from looper.agents.runtimes import ADAPTERS, ApiProtocol, AuthKind, ResultShape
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
    "consult": frozenset({Requirement.READ_ONLY_ENFORCED}),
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
    "manager.background": frozenset({SideEffect.OPERATOR_ONLY}),
    "gate": frozenset({SideEffect.OPERATOR_ONLY}),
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


def _list_result(uses: list[dict], *, operator: bool = True) -> dict:
    """The model_uses.list result shape: the domain always adds the caller's operator flag."""
    return {"uses": uses, "operator": operator, "cross_runtime_fallback": "allow"}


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
    planner_overrides = assemble_use(_BY_ID["planner"], _settings(), (), rows)["overrides"]
    assert planner_overrides["project"] == 2 and planner_overrides["schedule"] == 1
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
    assert view["profile"] is None and view["layer"] is None and view["problem"] is None
    assert "runnable" not in view
    matched = assemble_use(_BY_ID["consult"], _settings(), (), ())
    assert (matched["profile"]["name"], matched["profile"]["model"], matched["layer"], matched["problem"]) == (
        "claude-code/opus", "opus", "builtin", None)


def test_a_profile_error_is_the_problem() -> None:
    settings = _settings()
    message = "memory_retro requires an explicit profile in Settings → Roles"
    settings[AgentType.MEMORY_RETRO] = replace(settings[AgentType.MEMORY_RETRO], profile_error=message)
    view = assemble_use(_BY_ID["memory_retro"], settings, (), ())
    assert view["no_default"] is True and "runnable" not in view and view["problem"] == message
    assert (view["profile"]["name"], view["profile"]["model"], view["profile"]["effort"]) == (
        "claude-code/opus", "opus", None)


def test_incompatibility_reasons_are_typed() -> None:
    processor = _BY_ID["processor.subscription"]
    codex = _legacy("codex")
    assert incompatibilities(processor, codex) == (
        Incompatibility.RUNTIME_LACKS_NO_TOOLS, Incompatibility.PRICE_BLOCKS_CAP)
    translated = _legacy("claude-code", frozenset({ApiProtocol.OPENAI_CHAT}))
    assert incompatibilities(processor, translated) == (Incompatibility.GATEWAY_TRANSLATED,)
    assert incompatibilities(_BY_ID["task_manager"], codex) == (Incompatibility.NOT_CLAUDE_CODE,)
    assert incompatibilities(_BY_ID["explorer"], _legacy("cursor-agent")) == (
        Incompatibility.READ_ONLY_NOT_ENFORCED, Incompatibility.PRICE_BLOCKS_CAP)
    unknown = LegacyAgentProfile(
        "p", "missing/m", RuntimeSpec("rt-x", "x", "not-a-runtime", "", frozenset()),
        LegacyProviderSpec("prov", "prov", AuthKind.API_KEY, frozenset()), "m")
    assert Incompatibility.RUNTIME_UNKNOWN in incompatibilities(_BY_ID["manager"], unknown)
    assert Incompatibility.RUNTIME_LACKS_RESIDENT_SESSION in incompatibilities(_BY_ID["manager"], unknown)
    claude = _legacy("claude-code")
    assert incompatibilities(_BY_ID["manager"], claude) == ()
    assert incompatibilities(_BY_ID["worker"], claude) == ()
    # The task Manager is settable on Claude Code and refused, with the typed reason, on every other runtime.
    assert incompatibilities(_BY_ID["task_manager"], claude) == ()
    listed = assemble_use(_BY_ID["task_manager"], _settings(), (
        ("claude", "claude", claude), ("codex", "codex", codex)), ())
    by_name = {row["name"]: row for row in listed["compatible_profiles"]}
    assert by_name["claude"] == {"profile_id": "claude", "name": "claude", "compatible": True, "reasons": []}
    assert by_name["codex"]["compatible"] is False
    assert by_name["codex"]["reasons"] == [Incompatibility.NOT_CLAUDE_CODE.value]
    for runtime_type in ADAPTERS:
        if runtime_type == "claude-code":
            continue
        assert Incompatibility.NOT_CLAUDE_CODE in incompatibilities(
            _BY_ID["task_manager"], _legacy(runtime_type)), runtime_type


def test_consult_reports_the_worker_reasons_only_when_both_seats_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    profile = _legacy("codex")
    consult = _BY_ID["consult"]
    monkeypatch.setattr(ADAPTERS["codex"], "result_shapes", frozenset({ResultShape.WORK_RUN}))
    assert Incompatibility.RUNTIME_EXCLUDES_ROLE not in incompatibilities(consult, profile)
    monkeypatch.setattr(ADAPTERS["codex"], "result_shapes", frozenset())
    assert incompatibilities(consult, profile) == (
        Incompatibility.RUNTIME_EXCLUDES_ROLE, Incompatibility.PRICE_BLOCKS_CAP)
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
    body = _list_result([assemble_use(use, _settings(), catalog, ()) for use in REGISTRY])
    assert api_v1.validate_arguments(operation.result, body) == body
    assert api_v1.validate_arguments(
        operation.result, _list_result(body["uses"], operator=False))["operator"] is False
    assert api_v1.validate_arguments(operation.request, {}) == {}
    broken = _legacy("codex")
    refused = assemble_use(_BY_ID["processor.subscription"], _settings(),
                           (("p", "codex/m", broken), ("", "", None)), ())
    assert refused["compatible_profiles"][0]["reasons"] == [Incompatibility.BINDING_INVALID.value]
    assert refused["compatible_profiles"][1]["compatible"] is False


def _resolved(protocol: ApiProtocol, model_name: str, *, enabled: bool = True):
    """A Claude Code profile whose pairing checks pass and whose key stays unset."""
    from looper.agents.profile_registry import Endpoint, ModelSpec, ProviderSpec, ResolvedAgentProfile, ResolvedModel
    from looper.agents.runtimes import VendorType, adapter

    runtime = adapter("claude-code")
    provider = ProviderSpec("provider", "gateway", VendorType.CUSTOM, AuthKind.API_KEY, api_key=None,
                            enabled=enabled)
    model = ModelSpec("model-test", provider.id, model_name, protocol)
    resolved = ResolvedModel(model, provider, Endpoint(provider.id, protocol, "https://example.invalid/v1"))
    return ResolvedAgentProfile(
        "profile", "gateway-profile",
        RuntimeSpec("runtime", "test", "claude-code", capabilities=runtime.capabilities),
        model.id, resolved_model=resolved)


def _installed(profile, *roles: AgentType) -> dict:
    settings = _settings()
    for role in roles:
        settings[role] = replace(settings[role], profile=profile)
    return settings


def test_schedule_overrides_count_where_a_schedule_stores_them() -> None:
    rows = (
        StoredOverride(Layer.SCHEDULE, "planner", "s-planner"),
        StoredOverride(Layer.SCHEDULE, "worker", "s-worker"),
        StoredOverride(Layer.SCHEDULE, "reviewer", "s-reviewer"),
        StoredOverride(Layer.SCHEDULE, "processor", "s-processor"),
    )
    assert assemble_use(_BY_ID["planner"], _settings(), (), rows)["overrides"]["schedule"] == 1
    assert assemble_use(_BY_ID["worker"], _settings(), (), rows)["overrides"]["schedule"] == 1
    assert assemble_use(_BY_ID["reviewer"], _settings(), (), rows)["overrides"]["schedule"] == 1
    assert assemble_use(_BY_ID["gate"], _settings(), (), rows)["overrides"]["schedule"] == 1
    assert assemble_use(_BY_ID["processor.subscription"], _settings(), (), rows)["overrides"]["schedule"] == 1
    assert Layer.SCHEDULE not in profile_override_layers(AgentType.PLANNER)
    assert Layer.SCHEDULE not in profile_override_layers(AgentType.WORKER)
    assert Layer.SCHEDULE not in profile_override_layers(AgentType.REVIEWER)


def test_handoff_is_the_turn_the_current_session_writes_before_a_switch() -> None:
    handoff = _BY_ID["manager.handoff"]
    assert handoff.purpose == "The turn the current manager session writes before it switches to another profile."
    assert handoff.follows is Follows.PREVIOUS_SESSION


def test_a_gateway_profile_is_refused_where_the_launch_refuses_it_and_consult_can_run_it() -> None:
    from looper.agents.agent_settings import Launch, profile_problem
    from looper.agents.llmrec.gateway import unrecorded_run_problem
    from looper.agents.processor import _named

    profile = _resolved(ApiProtocol.OPENAI_CHAT, "glm-5")
    catalog = ((profile.id, profile.name, profile),)
    assert profile_problem(profile, AgentType.PROCESSOR) is None
    assert profile_problem(profile, AgentType.ADVISOR) is None
    assert Incompatibility.GATEWAY_TRANSLATED not in incompatibilities(_BY_ID["consult"], profile)
    assert incompatibilities(_BY_ID["processor.subscription"], profile) == (Incompatibility.GATEWAY_TRANSLATED,)
    cases = (
        ("processor.subscription", AgentType.PROCESSOR, _named(AgentType.PROCESSOR), "the run's cap cannot hold"),
        ("leads_check", AgentType.LEADS_CHECK, _named(AgentType.LEADS_CHECK), "the run's cap cannot hold"),
        ("advisor", AgentType.ADVISOR, "a spawned run", "no spend cap can hold"),
    )
    for use_id, role, subject, cap_clause in cases:
        settings = _installed(profile, role)
        view = assemble_use(_BY_ID[use_id], settings, catalog, ())
        expected = unrecorded_run_problem(
            Launch(settings[role], role=role), subject=subject, cap_clause=cap_clause)
        assert expected and "runnable" not in view and view["problem"] == expected
        assert view["compatible_profiles"][0]["compatible"] is False
        assert Incompatibility.GATEWAY_TRANSLATED.value in view["compatible_profiles"][0]["reasons"]
    seat = _installed(profile, AgentType.WORKER, AgentType.REVIEWER)
    consult = assemble_use(_BY_ID["consult"], seat, catalog, ())
    assert "runnable" not in consult and consult["problem"] is None
    assert consult["compatible_profiles"][0]["compatible"] is True
    assert consult["compatible_profiles"][0]["reasons"] == []


def test_a_model_with_no_full_price_is_a_problem_where_the_launch_refuses_it() -> None:
    from looper.agents.agent_settings import Launch, profile_problem
    from looper.agents.llmrec.gateway import price_blocks_cap, unrecorded_run_problem
    from looper.agents.processor import _named

    profile = _resolved(ApiProtocol.ANTHROPIC_MESSAGES, "claude-haiku-5-5")
    catalog = ((profile.id, profile.name, profile),)
    assert price_blocks_cap(profile) is True
    assert profile_problem(profile, AgentType.PROCESSOR) is None
    assert profile_problem(profile, AgentType.ADVISOR) is None
    assert profile_problem(profile, AgentType.EXPLORER) is None
    processor = _installed(profile, AgentType.PROCESSOR)
    processor_view = assemble_use(_BY_ID["processor.subscription"], processor, catalog, ())
    assert processor_view["problem"] == unrecorded_run_problem(
        Launch(processor[AgentType.PROCESSOR], role=AgentType.PROCESSOR),
        subject=_named(AgentType.PROCESSOR), cap_clause="the run's cap cannot hold")
    assert "runnable" not in processor_view and "no full price" in processor_view["problem"]
    assert processor_view["compatible_profiles"][0]["compatible"] is False
    assert Incompatibility.PRICE_BLOCKS_CAP.value in processor_view["compatible_profiles"][0]["reasons"]
    advisor = _installed(profile, AgentType.ADVISOR)
    advisor_view = assemble_use(_BY_ID["advisor"], advisor, catalog, ())
    assert advisor_view["problem"] == unrecorded_run_problem(
        Launch(advisor[AgentType.ADVISOR], role=AgentType.ADVISOR),
        subject="a spawned run", cap_clause="no spend cap can hold")
    assert advisor_view["compatible_profiles"][0]["compatible"] is False
    explorer = _installed(profile, AgentType.EXPLORER)
    explorer_view = assemble_use(_BY_ID["explorer"], explorer, catalog, ())
    assert explorer_view["problem"] == unrecorded_run_problem(
        Launch(explorer[AgentType.EXPLORER], role=AgentType.EXPLORER),
        subject="a spawned run", cap_clause="no spend cap can hold")
    assert "no full price" in explorer_view["problem"]
    assert explorer_view["compatible_profiles"][0]["compatible"] is False
    assert Incompatibility.PRICE_BLOCKS_CAP.value in explorer_view["compatible_profiles"][0]["reasons"]
    seat = _installed(profile, AgentType.WORKER, AgentType.REVIEWER)
    consult = assemble_use(_BY_ID["consult"], seat, catalog, ())
    assert consult["problem"] == ("its model has no full price with its provider, so "
                                  "room_consult_budget_usd cannot hold")
    assert consult["compatible_profiles"][0]["compatible"] is False
    assert Incompatibility.PRICE_BLOCKS_CAP.value in consult["compatible_profiles"][0]["reasons"]


def test_a_disabled_provider_is_incompatible_and_not_runnable() -> None:
    from looper.agents.agent_settings import profile_problem

    profile = _resolved(ApiProtocol.ANTHROPIC_MESSAGES, "glm-5", enabled=False)
    message = profile_problem(profile, AgentType.PROCESSOR)
    assert message and "disabled" in message
    assert Incompatibility.PROVIDER_DISABLED in incompatibilities(_BY_ID["processor.subscription"], profile)
    settings = _installed(profile, AgentType.PROCESSOR)
    settings[AgentType.PROCESSOR] = replace(settings[AgentType.PROCESSOR], profile_error=message)
    view = assemble_use(_BY_ID["processor.subscription"], settings,
                        ((profile.id, profile.name, profile),), ())
    assert "runnable" not in view and view["problem"] == message
    assert view["compatible_profiles"][0]["compatible"] is False
    assert Incompatibility.PROVIDER_DISABLED.value in view["compatible_profiles"][0]["reasons"]


def test_model_uses_list_set_and_clear_are_generated_commands() -> None:
    document = api_v1.document()
    names = {(head, tail) for head, tail, *_rest in generated_operations(document)}
    assert {("model-uses", "list"), ("model-uses", "set"), ("model-uses", "clear")} <= names
    args = build_parser(document).parse_args(["model-uses", "list"])
    assert (args._generated.method, args._generated.path) == ("POST", "/api/v1/model_uses/list")
    set_args = build_parser(document).parse_args(
        ["model-uses", "set", "--use-id", "worker", "--profile-id", "stub-profile",
         "--acknowledge-invalidation"])
    assert (set_args._generated.method, set_args._generated.path) == ("POST", "/api/v1/model_uses/set")
    assert set_args.use_id == "worker" and set_args.profile_id == "stub-profile"
    assert set_args.acknowledge_invalidation is True
    clear_args = build_parser(document).parse_args(["model-uses", "clear", "--use-id", "worker"])
    assert (clear_args._generated.method, clear_args._generated.path) == (
        "POST", "/api/v1/model_uses/clear")
    assert clear_args.use_id == "worker" and not hasattr(clear_args, "profile_id")


def test_the_cli_prints_the_uses(capsys: pytest.CaptureFixture[str]) -> None:
    view = assemble_use(_BY_ID["manager"], _settings(), (), ())
    render({"status": "ok", "result": {"uses": [view]}})
    out = capsys.readouterr().out
    assert "id" in out and "manager" in out and "resident session" in out
    assert "runnable" not in out


def test_the_cli_prints_a_restricted_session_warning_table(capsys: pytest.CaptureFixture[str]) -> None:
    from looper.agents import model_uses

    warning = {
        "reason": Incompatibility.RESTRICTED_SESSIONS_UNSUPPORTED.value,
        "message": model_uses._WARNING_MESSAGE, "fixes": [*model_uses._WARNING_FIXES]}
    render({"status": "ok", "result": {"session_routing_enabled": True, "warnings": [warning]}})
    out = capsys.readouterr().out
    assert "warnings" in out and Incompatibility.RESTRICTED_SESSIONS_UNSUPPORTED.value in out


def test_price_and_key_checks_call_the_launch_functions(monkeypatch: pytest.MonkeyPatch) -> None:
    """Copying a check and changing one condition leaves the patched function's answer unused."""
    from looper.agents import agent_settings
    from looper.agents.llmrec import gateway

    profile = _resolved(ApiProtocol.ANTHROPIC_MESSAGES, "claude-haiku-5-5")
    catalog = ((profile.id, profile.name, profile),)
    assert gateway.price_blocks_cap(profile) is True
    monkeypatch.setattr(gateway, "price_blocks_cap", lambda _profile: False)
    explorer = assemble_use(_BY_ID["explorer"], _installed(profile, AgentType.EXPLORER), catalog, ())
    assert explorer["problem"] is None
    assert Incompatibility.PRICE_BLOCKS_CAP.value not in explorer["compatible_profiles"][0]["reasons"]
    monkeypatch.setattr(agent_settings, "api_key_missing", lambda _profile, _present: True)
    worker = assemble_use(
        _BY_ID["worker"], _installed(profile, AgentType.WORKER), catalog, (),
        present=frozenset({profile.provider.id}))
    assert worker["problem"] == Incompatibility.API_KEY_MISSING.value
    assert Incompatibility.API_KEY_MISSING.value in worker["compatible_profiles"][0]["reasons"]


def test_a_missing_key_is_reported_without_reading_a_value() -> None:
    profile = _resolved(ApiProtocol.ANTHROPIC_MESSAGES, "claude-sonnet-5-5")
    catalog = ((profile.id, profile.name, profile),)
    present = frozenset({profile.provider.id})
    held = assemble_use(
        _BY_ID["worker"], _installed(profile, AgentType.WORKER), catalog, (), present=present)
    assert held["problem"] is None
    missing = assemble_use(
        _BY_ID["worker"], _installed(profile, AgentType.WORKER), catalog, (), present=frozenset())
    assert missing["problem"] == "api_key_missing"
    assert missing["compatible_profiles"][0]["compatible"] is False
    unpriced = _resolved(ApiProtocol.ANTHROPIC_MESSAGES, "claude-haiku-5-5")
    seat = _installed(unpriced, AgentType.WORKER, AgentType.REVIEWER)
    consult = assemble_use(
        _BY_ID["consult"], seat, ((unpriced.id, unpriced.name, unpriced),), (), present=frozenset())
    assert consult["problem"] == "api_key_missing"
    assert "no full price" not in consult["problem"]


def test_the_presence_query_does_not_select_a_key() -> None:
    import inspect

    from looper.db import profile_registry as db

    source = inspect.getsource(db.api_keys_set)
    assert "get_api_key" not in source
    selected = source.split("SELECT", 1)[1].split("FROM", 1)[0]
    assert "api_key" not in selected


def test_coco_consult_and_a_turned_off_role_are_listed_as_not_evaluated() -> None:
    import io
    from contextlib import redirect_stdout

    operation = model_uses_api.OPERATIONS[0]
    text = operation.description
    assert text.startswith(operation.summary) and len(operation.summary) <= 120
    for phrase in (
        "profile_problem", "api_key_missing", "unrecorded_run_problem", "price_blocks_cap",
        "signed in", "available on this machine", "turned off", "consult_command",
        "does not mean a launch will succeed", "Not evaluated",
    ):
        assert phrase in text
    field = operation.result["properties"]["uses"]["items"]["properties"]["problem"]["description"]
    assert "Not evaluated" in field and "signed in" in field and "consult_command" in field
    assert "runnable" not in operation.result["properties"]["uses"]["items"]["properties"]
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        with pytest.raises(SystemExit):
            build_parser(api_v1.document()).parse_args(["model-uses", "list", "--help"])
    assert "consult_command" in buffer.getvalue() and "turned off" in buffer.getvalue()
    profile = _legacy("coco")
    view = assemble_use(
        _BY_ID["consult"], _installed(profile, AgentType.WORKER, AgentType.REVIEWER),
        ((profile.id, profile.name, profile),), ())
    assert "consulted" not in (view["problem"] or "")
    assert "runnable" not in view


def test_profile_view_includes_dsh_engine_options_and_off_effort_only_when_present() -> None:
    from looper.agents.engine_options import EngineOptions, PluginRef
    from looper.agents.profile_registry import Endpoint, ModelSpec, ProviderSpec, ResolvedAgentProfile, ResolvedModel
    from looper.agents.runtimes import VendorType, adapter

    operation = model_uses_api.OPERATIONS[0]
    default_view = assemble_use(_BY_ID["worker"], _settings(), (), ())
    assert "engine_options" not in default_view["profile"]

    dsh = adapter("dsh")
    provider = ProviderSpec("prov-dsh", "dsh-provider", VendorType.CUSTOM, AuthKind.API_KEY, api_key=None)
    model = ModelSpec("model-dsh", provider.id, "synthetic-dsh-model", ApiProtocol.OPENAI_CHAT)
    resolved = ResolvedModel(model, provider, Endpoint(provider.id, ApiProtocol.OPENAI_CHAT, "https://example.invalid/v1"))
    plugin = PluginRef(
        id="lint-plugin", name="@example/lint", version="1.2.3",
        fingerprint="a" * 64, config={"secret_token": "never-leaked"},
    )
    with_plugins = ResolvedAgentProfile(
        "prof-dsh", "dsh/worker-off",
        RuntimeSpec("rt-dsh", "dsh", "dsh", capabilities=dsh.capabilities),
        model.id, effort="off", engine_options=EngineOptions(dsh_plugins=(plugin,)), resolved_model=resolved,
    )
    view = assemble_use(_BY_ID["worker"], _installed(with_plugins, AgentType.WORKER), (), ())
    assert view["profile"]["effort"] == "off"
    assert view["profile"]["engine_options"] == {
        "dsh_plugins": [{
            "id": "lint-plugin",
            "name": "@example/lint",
            "version": "1.2.3",
            "fingerprint": "a" * 12,
            "config_sha256": plugin.config_sha256[:12],
        }],
    }
    assert "never-leaked" not in str(view)
    assert api_v1.validate_arguments(operation.result, _list_result([view])) == _list_result([view])

    unreadable = ResolvedAgentProfile(
        "prof-dsh-bad", "dsh/worker-bad",
        RuntimeSpec("rt-dsh", "dsh", "dsh", capabilities=dsh.capabilities),
        model.id, engine_options=EngineOptions(unreadable="raw-damaged-detail:secret-value"),
        resolved_model=resolved,
    )
    bad_view = assemble_use(_BY_ID["worker"], _installed(unreadable, AgentType.WORKER), (), ())
    assert bad_view["profile"]["engine_options"] == {
        "dsh_plugins": [],
        "unreadable": "the stored engine options cannot be read",
    }
    assert "raw-damaged-detail" not in str(bad_view)
    assert "secret-value" not in str(bad_view)
    assert api_v1.validate_arguments(operation.result, _list_result([bad_view])) == _list_result([bad_view])


def test_platform_tools_is_a_typed_requirement_and_reason_but_never_a_static_requirement() -> None:
    # The enum values exist and are typed; the conditional requirement is never part of a use's static requires.
    assert Requirement.PLATFORM_TOOLS.value == "PLATFORM_TOOLS"
    assert Incompatibility.RESTRICTED_SESSIONS_UNSUPPORTED.value == "restricted_sessions_unsupported"
    assert all(Requirement.PLATFORM_TOOLS not in use.requires for use in REGISTRY)


def test_the_manager_use_marks_restricted_sessions_only_while_they_can_occur(
        monkeypatch: pytest.MonkeyPatch) -> None:
    from looper.agents import session_routing

    monkeypatch.setattr(session_routing, "_routing_enabled", False)
    monkeypatch.setattr(session_routing, "_profile_isolation", False)
    monkeypatch.setattr(session_routing, "_main_holds_profile", False)
    codex = _legacy("codex")  # FULL only: no platform-tools launch mode
    settings = _installed(codex, AgentType.MANAGER)

    # Default off: the row stays byte-identical to today even though the runtime lacks the mode.
    off = assemble_use(_BY_ID["manager"], settings, (), ())
    assert Requirement.PLATFORM_TOOLS.value not in off["requires"]
    assert off["problem"] is None

    for flag in ("_routing_enabled", "_profile_isolation", "_main_holds_profile"):
        monkeypatch.setattr(session_routing, "_routing_enabled", False)
        monkeypatch.setattr(session_routing, "_profile_isolation", False)
        monkeypatch.setattr(session_routing, "_main_holds_profile", False)
        monkeypatch.setattr(session_routing, flag, True)
        view = assemble_use(_BY_ID["manager"], settings, (), ())
        assert Requirement.PLATFORM_TOOLS.value in view["requires"]
        assert Incompatibility.RESTRICTED_SESSIONS_UNSUPPORTED.value in view["problem"]
        # The typed mark stays out of the refusal path and the catalog: saving is warned, not refused.
        assert incompatibilities(_BY_ID["manager"], codex) == ()
        assert all(Incompatibility.RESTRICTED_SESSIONS_UNSUPPORTED not in row["reasons"]
                   for row in view["compatible_profiles"])

    # A runtime that declares the mode needs no mark while the same sessions can occur.
    monkeypatch.setattr(session_routing, "_routing_enabled", True)
    supported = assemble_use(_BY_ID["manager"], _installed(_legacy("claude-code"), AgentType.MANAGER), (), ())
    assert Requirement.PLATFORM_TOOLS.value not in supported["requires"]
    assert supported["problem"] is None
    # Only the Manager entry is conditional: a Worker row with the same codex profile never carries the mark.
    worker = assemble_use(_BY_ID["worker"], _installed(codex, AgentType.WORKER), (), ())
    assert Requirement.PLATFORM_TOOLS.value not in worker["requires"] and worker["problem"] is None


def test_the_marked_manager_row_validates_against_the_operation_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    from looper.agents import session_routing

    monkeypatch.setattr(session_routing, "_routing_enabled", True)
    operation = model_uses_api.OPERATIONS[0]
    view = assemble_use(_BY_ID["manager"], _installed(_legacy("codex"), AgentType.MANAGER), (), ())
    assert api_v1.validate_arguments(operation.result, _list_result([view])) == _list_result([view])


def test_the_restricted_session_warning_is_typed_and_never_on_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    from looper.agents import model_uses, session_routing

    monkeypatch.setattr(session_routing, "_routing_enabled", False)
    monkeypatch.setattr(session_routing, "_profile_isolation", False)
    monkeypatch.setattr(session_routing, "_main_holds_profile", False)
    codex = _legacy("codex")
    assert model_uses.restricted_session_warning(codex) is None  # nothing restricted can occur

    monkeypatch.setattr(session_routing, "_routing_enabled", True)
    assert model_uses.restricted_session_warning(_legacy("claude-code")) is None  # mode declared: no warning
    warning = model_uses.restricted_session_warning(codex)
    assert warning == {
        "reason": Incompatibility.RESTRICTED_SESSIONS_UNSUPPORTED.value,
        "message": model_uses._WARNING_MESSAGE,
        "fixes": [*model_uses._WARNING_FIXES],
    }
    assert warning["fixes"] and all(warning["fixes"])  # every fix names an actionable remedy


def test_manager_restricted_session_warning_loads_the_default_managers_profile(
        monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    from unittest.mock import AsyncMock

    from looper.agents import agent_settings, model_uses, session_routing

    monkeypatch.setattr(session_routing, "_routing_enabled", True)
    codex_settings = _installed(_legacy("codex"), AgentType.MANAGER)[AgentType.MANAGER]
    monkeypatch.setattr(agent_settings, "load_agent_settings", AsyncMock(return_value=codex_settings))

    async def check():
        warning = await model_uses.manager_restricted_session_warning()
        assert warning is not None
        assert warning["reason"] == Incompatibility.RESTRICTED_SESSIONS_UNSUPPORTED.value

    asyncio.run(check())


def test_every_switchable_use_round_trips_set_list_clear_on_a_stub_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every follows-free use is switchable: set writes its role layer, the answer readback carries the refreshed
    row, and clear removes the choice. Derived uses and unknown ids are refused without a database here; the
    database round-trips live in test_model_uses_set_db.py. The round trip acts as the operator: the stub store has
    no connection pool, and only the operator skips the task Manager choice precheck that reads the profile table;
    the non-operator's typed refusal is pinned separately below."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from looper.agents import agent_settings, model_use_settings, model_uses
    from looper.agents.ops import ErrorCode, OpError
    from looper.db import model_use_overrides as db_overrides

    stub_profile = SimpleNamespace(id="stub-profile", runtime=SimpleNamespace(type="claude-code"))
    monkeypatch.setattr(model_use_settings, "_check_compatible", AsyncMock(return_value=stub_profile))
    monkeypatch.setattr(model_use_settings, "affected_subscriptions", AsyncMock(return_value=0))
    monkeypatch.setattr(model_use_settings, "_role_profile_id", AsyncMock(return_value=None))
    monkeypatch.setattr(model_uses, "manager_restricted_session_warning", AsyncMock(return_value=None))

    saved: list[tuple[str, dict]] = []
    saved_overrides: dict[str, str] = {}

    async def fake_update_role(role, data, **kwargs):
        saved.append((role, data))
        return {}

    async def fake_get_override(use_id, **kwargs):
        return saved_overrides.get(use_id)

    async def fake_set_override(use_id, profile_id, **kwargs):
        saved_overrides[use_id] = profile_id

    async def fake_clear_override(use_id, **kwargs):
        return saved_overrides.pop(use_id, None) is not None

    monkeypatch.setattr(agent_settings, "update_role", fake_update_role)
    monkeypatch.setattr(db_overrides, "get_override", fake_get_override)
    monkeypatch.setattr(db_overrides, "set_override", fake_set_override)
    monkeypatch.setattr(db_overrides, "clear_override", fake_clear_override)

    async def fake_list_uses():
        return {"uses": [
            {"id": use.id,
             "layer": "use_override" if use.write_scope is WriteScope.USE_OVERRIDE else "role",
             "profile": {"profile_id": "stub-profile"}}
            for use in REGISTRY if use.editable]}

    monkeypatch.setattr(model_use_settings, "list_uses", AsyncMock(side_effect=fake_list_uses))

    async def check() -> None:
        role_uses = [use for use in REGISTRY if use.write_scope is WriteScope.ROLE_LAYER]
        assert len(role_uses) == 16
        for use in role_uses:
            saved.clear()
            # The operator path: a non-operator's task Manager choice runs a profile-table precheck this stub store
            # cannot serve; its typed refusal has its own case below.
            chosen = await model_use_settings.set_use(use.id, "stub-profile", operator=True)
            assert chosen["status"] == "applied" and chosen["affected_subscriptions"] == 0
            assert chosen["use"]["id"] == use.id and chosen["use"]["profile"]["profile_id"] == "stub-profile"
            assert saved == [(use.role.value, {"profile_id": "stub-profile"})]
            cleared = await model_use_settings.clear_use(use.id)
            assert cleared["status"] == "applied" and cleared["use"]["id"] == use.id
            assert saved[-1] == (use.role.value, {"profile_id": None})

        override_uses = [use for use in REGISTRY if use.write_scope is WriteScope.USE_OVERRIDE]
        assert {use.id for use in override_uses} == {"manager.background", "gate"}
        for use in override_uses:
            saved.clear()
            saved_overrides.clear()
            chosen = await model_use_settings.set_use(use.id, "stub-profile", operator=True)
            assert chosen["status"] == "applied" and chosen["affected_subscriptions"] == 0
            assert chosen["use"]["id"] == use.id and chosen["use"]["layer"] == "use_override"
            assert saved == [] and saved_overrides == {use.id: "stub-profile"}
            cleared = await model_use_settings.clear_use(use.id, operator=True)
            assert cleared["status"] == "applied" and saved == [] and saved_overrides == {}

        # A change that invalidates confirmed subscriptions writes nothing until acknowledged. Only the
        # processor uses and the leads check bind confirmations; a plain role such as worker never asks.
        monkeypatch.setattr(model_use_settings, "affected_subscriptions", AsyncMock(return_value=2))
        saved.clear()
        waiting = await model_use_settings.set_use("processor.subscription", "stub-profile")
        assert waiting["status"] == "needs_acknowledgement" and waiting["affected_subscriptions"] == 2
        assert saved == []
        acknowledged = await model_use_settings.set_use(
            "processor.subscription", "stub-profile", acknowledge=True)
        assert acknowledged["status"] == "applied" and saved == [
            ("processor", {"profile_id": "stub-profile"})]
        monkeypatch.setattr(model_use_settings, "affected_subscriptions", AsyncMock(return_value=0))

        uneditable = [use for use in REGISTRY if use.write_scope is WriteScope.NONE]
        assert {use.id for use in uneditable} == {"manager.handoff", "consult"}
        for use in uneditable:
            for write in (lambda: model_use_settings.set_use(use.id, "stub-profile"),
                          lambda: model_use_settings.clear_use(use.id)):
                with pytest.raises(OpError) as caught:
                    await write()
                assert caught.value.code is ErrorCode.INVALID
                assert caught.value.details == {"reason": use.uneditable_reason}

        with pytest.raises(OpError) as unknown:
            await model_use_settings.set_use("not-a-use", "stub-profile")
        assert unknown.value.code is ErrorCode.NOT_FOUND
        assert unknown.value.details == {"reason": "unknown_use"}

        # A non-operator choosing the task Manager's profile is refused before any write. The stub store has no pool,
        # so the choice check stands in for the real one with the same typed operator_only refusal it raises.
        monkeypatch.setattr(agent_settings, "check_task_manager_choice", AsyncMock(side_effect=OpError(
            ErrorCode.FORBIDDEN, "choosing it for the task Manager needs the operator",
            details={"reason": "operator_only"})))
        saved.clear()
        with pytest.raises(OpError) as refused:
            await model_use_settings.set_use("task_manager", "stub-profile")  # operator=False is the default
        assert refused.value.code is ErrorCode.FORBIDDEN
        assert refused.value.details == {"reason": "operator_only"}
        assert saved == []

    asyncio.run(check())


def test_every_use_is_either_derived_or_reports_typed_incompatibility() -> None:
    """No use may lack both a follows target and a typed reason an unusable profile cannot run it."""
    unknown_runtime = LegacyAgentProfile(
        "p", "missing/m", RuntimeSpec("rt-x", "x", "not-a-runtime", "", frozenset()),
        LegacyProviderSpec("prov", "prov", AuthKind.API_KEY, frozenset()), "m")
    for use in REGISTRY:
        if use.follows is not None:
            assert isinstance(use.follows, Follows)
            continue
        reasons = incompatibilities(use, unknown_runtime)
        assert reasons, use.id
        assert all(isinstance(reason, Incompatibility) for reason in reasons), use.id


def test_the_real_registry_partitions_into_switchable_and_derived_uses() -> None:
    """Every registry use has an explicit write_scope: 16 role_layer, 2 use_override, 2 none."""
    from looper.agents import model_use_settings
    from looper.agents.ops import OpError

    role_layer = tuple(use for use in REGISTRY if use.write_scope is WriteScope.ROLE_LAYER)
    use_override = tuple(use for use in REGISTRY if use.write_scope is WriteScope.USE_OVERRIDE)
    uneditable = tuple(use for use in REGISTRY if use.write_scope is WriteScope.NONE)
    assert len(role_layer) == 16
    assert {use.id for use in use_override} == {"manager.background", "gate"}
    assert {use.id for use in uneditable} == {"manager.handoff", "consult"}
    assert len(role_layer) + len(use_override) + len(uneditable) == len(REGISTRY) == 20
    for use in (*role_layer, *use_override):
        assert use.editable is True and use.uneditable_reason is None
        assert model_use_settings._settable(use.id) is use
        assert model_use_settings._checked_uses(use), use.id
    for use in use_override:
        assert model_use_settings._checked_uses(use) == (use,)
    for use in uneditable:
        assert use.editable is False and use.uneditable_reason is not None
        with pytest.raises(OpError) as caught:
            model_use_settings._settable(use.id)
        assert caught.value.details == {"reason": use.uneditable_reason}


def test_per_use_override_preserves_follows_and_distinguishes_same_profile_pin() -> None:
    """Unset follows its target; setting an override (even to the identical profile) marks override_source."""
    settings = _settings()
    inherited_profile = settings[AgentType.MANAGER].profile
    alt = _legacy("claude-code")
    catalog = ((inherited_profile.id, inherited_profile.name, inherited_profile), (alt.id, alt.name, alt))
    bg = _BY_ID["manager.background"]
    unset = assemble_use(bg, settings, catalog, ())
    assert unset["follows"] == "manager" and unset["editable"] is True
    assert unset["write_scope"] == "use_override" and unset["override_source"] is None
    assert unset["layer"] == "builtin" and unset["profile"]["profile_id"] == inherited_profile.id

    pinned_same = assemble_use(bg, settings, catalog, (), use_overrides={"manager.background": inherited_profile.id})
    assert pinned_same["follows"] == "manager" and pinned_same["override_source"] == "use_override"
    assert pinned_same["layer"] == "use_override" and pinned_same["profile"]["profile_id"] == inherited_profile.id

    pinned_alt = assemble_use(bg, settings, catalog, (), use_overrides={"manager.background": alt.id})
    assert pinned_alt["follows"] == "manager" and pinned_alt["override_source"] == "use_override"
    assert pinned_alt["layer"] == "use_override" and pinned_alt["profile"]["profile_id"] == alt.id
    operation = model_uses_api.OPERATIONS[0]
    assert api_v1.validate_arguments(operation.result, _list_result([unset, pinned_same, pinned_alt]))


def test_the_generated_web_fixture_matches_the_real_registry() -> None:
    """The web structural test's snapshot is generated from REGISTRY; a registry change fails until regenerated."""
    import importlib.util
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    script = root / "scripts" / "generate_model_uses_web_fixture.py"
    spec = importlib.util.spec_from_file_location("model_uses_fixture_generator", script)
    generator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(generator)
    fixture = root / "web/src/components/model-uses.registry.generated.ts"
    rendered = generator.render_fixture()
    assert fixture.read_text(encoding="utf-8") == rendered
    switchable = [use for use in REGISTRY if use.follows is None]
    # Every switchable id is pinned with its role/group and a null follows target, one line each.
    for use in switchable:
        line = (f'{{ id: "{use.id}", role: "{use.role.value}", group: "{use.group.value}", '
                f"follows: null }},")
        assert line in rendered
    assert rendered.count("follows: null") == len(switchable)
    # Every derived use keeps its typed follows target.
    for use in REGISTRY:
        if use.follows is not None:
            line = (f'{{ id: "{use.id}", role: "{use.role.value}", group: "{use.group.value}", '
                    f'follows: "{use.follows.value}" }},')
            assert line in rendered
    # The snapshot carries one line per registry row in registry order.
    assert rendered.count("{ id: ") == len(REGISTRY)
