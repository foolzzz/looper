"""A profile's fallback may start another runtime: visible chain, typed records, and an operator switch."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import agent_settings, api_v1, fallback_policy
from looper.agents.agent_settings import AgentSettings, AgentType
from looper.agents.fallback_policy import CrossRuntimeFallbackRefused, Mode
from looper.agents.model_uses import REGISTRY, assemble_use
from looper.agents.tiers import worker
from looper.agents.v1_domains import cross_runtime_fallback as switch_api, model_uses as model_uses_api
from test_worker_profile_fallback import run_primary  # noqa: F401  (fixture)
from test_worker_profile_fallback import _settings as _worker_settings

_BY_ID = {use.id: use for use in REGISTRY}


def _profile(profile_id: str, runtime: str, fallback: str | None = None):
    """A resolved profile on ``runtime`` (claude-code or codex) with just the id, name and fallback set."""
    base = _worker_settings(runtime, "/nonexistent").profile
    return replace(base, id=profile_id, name=profile_id.title(), fallback_profile_id=fallback)


def _catalog(*profiles):
    return tuple((p.id, p.name, p) for p in profiles)


def _settings_for(profile) -> dict:
    return {role: replace(agent_settings.resolve(role, {}), profile=profile) for role in AgentType}


# --- the chain a use shows -------------------------------------------------------------------------------

def test_a_chain_names_every_step_with_its_runtime_and_flags_a_crossing():
    primary = _profile("codex-a", "codex", fallback="codex-b")
    same = _profile("codex-b", "codex", fallback="claude-c")
    crossing = _profile("claude-c", "claude-code")
    view = fallback_policy.describe(primary, {p.id: p for p in (primary, same, crossing)})
    assert view == {
        "chain": [{"profile_id": "codex-b", "name": "Codex-B", "runtime": "codex",
                   "provider_id": same.provider.id, "provider": same.provider.name},
                  {"profile_id": "claude-c", "name": "Claude-C", "runtime": "claude-code",
                   "provider_id": crossing.provider.id, "provider": crossing.provider.name}],
        "cross_runtime": True, "code": "cross_runtime_fallback"}
    only_same = fallback_policy.describe(primary, {p.id: p for p in (primary, same)})
    assert only_same["cross_runtime"] is False and only_same["code"] is None
    assert fallback_policy.describe(crossing, {crossing.id: crossing}) == {
        "chain": [], "cross_runtime": False, "code": None}


def test_a_chain_stops_at_a_cycle_a_missing_target_and_three_hops():
    a, b = _profile("a", "codex", "b"), _profile("b", "codex", "a")
    assert [s["profile_id"] for s in fallback_policy.describe(a, {"a": a, "b": b})["chain"]] == ["b"]
    assert fallback_policy.describe(a, {"a": a})["chain"] == []
    chain = [_profile(name, "codex", nxt) for name, nxt in (("p0", "p1"), ("p1", "p2"), ("p2", "p3"),
                                                         ("p3", "p4"), ("p4", None))]
    assert len(fallback_policy.describe(chain[0], {p.id: p for p in chain})["chain"]) == fallback_policy.MAX_HOPS


def test_model_uses_list_shows_the_chain_for_launches_that_fall_back_and_null_for_the_rest():
    primary = _profile("codex-a", "codex", fallback="claude-c")
    target = _profile("claude-c", "claude-code")
    catalog = _catalog(primary, target)
    settings = _settings_for(primary)
    for use_id in ("planner", "worker", "reviewer", "gate"):
        view = assemble_use(_BY_ID[use_id], settings, catalog, ())["fallback"]
        assert view["code"] == "cross_runtime_fallback", use_id
        assert [s["runtime"] for s in view["chain"]] == ["claude-code"], use_id
    for use in REGISTRY:
        if use.id not in fallback_policy.FALLBACK_USES:
            assert assemble_use(use, settings, catalog, ())["fallback"] is None, use.id


def test_the_list_schema_accepts_the_chain_and_the_mode():
    operation = model_uses_api.OPERATIONS[0]
    primary = _profile("codex-a", "codex", fallback="claude-c")
    catalog = _catalog(primary, _profile("claude-c", "claude-code"))
    body = {"uses": [assemble_use(use, _settings_for(primary), catalog, ()) for use in REGISTRY],
            "operator": True, "cross_runtime_fallback": "refuse"}
    assert api_v1.validate_arguments(operation.result, body) == body


# --- the switch -------------------------------------------------------------------------------------------

def _stored(monkeypatch, value=None, *, error=None):
    async def get_settings(keys, pool=None):
        if error is not None:
            raise error
        return {} if value is None else {fallback_policy.KEY: value}

    monkeypatch.setattr(fallback_policy.system_settings, "get_settings", get_settings)


@pytest.mark.parametrize(("stored", "error", "expected"), [
    (None, None, Mode.ALLOW),          # no row: today's behaviour
    ("allow", None, Mode.ALLOW),
    ("refuse", None, Mode.REFUSE),
    ("Refuse ", None, Mode.REFUSE),    # an invalid value fails closed
    ("", None, Mode.REFUSE),
    (None, ConnectionError("down"), Mode.REFUSE),  # an unreadable store fails closed
])
def test_the_stored_mode_defaults_to_allow_and_fails_closed(monkeypatch, stored, error, expected):
    _stored(monkeypatch, stored, error=error)
    assert asyncio.run(fallback_policy.load()) is expected


@pytest.mark.parametrize("bad", ["deny", "", 1, True, ["refuse"]])
def test_only_allow_refuse_or_null_can_be_stored(bad):
    with pytest.raises(ValueError):
        fallback_policy.checked(bad)
    assert fallback_policy.checked(None) is None and fallback_policy.checked("refuse") == "refuse"


def test_the_switch_operations_are_operator_only_and_confirmed():
    get, update = switch_api.OPERATIONS
    assert get.operator_only and update.operator_only and update.confirms and update.risk == "high"
    assert all(0 < len(op.summary) <= 120 and op.description.startswith(op.summary) for op in (get, update))
    assert api_v1.validate_arguments(update.request, {"mode": None}) == {"mode": None}
    with pytest.raises(Exception):
        api_v1.validate_arguments(update.request, {"mode": "deny"})


# --- the launch -------------------------------------------------------------------------------------------

def _launch_settings(monkeypatch, source, target, mode):
    """``fallback_settings`` for ``source`` with ``target`` stored and the switch at ``mode`` (None: no row)."""
    from looper.db import profile_registry as db

    monkeypatch.setattr(db, "get_profile", AsyncMock(return_value={"id": target.id}))
    monkeypatch.setattr(agent_settings, "_stored_profile", lambda row: target)
    monkeypatch.setattr(agent_settings, "_check_profile_settings", AsyncMock(
        side_effect=lambda settings, role, **kw: settings))
    _stored(monkeypatch, mode)
    return replace(agent_settings.resolve(AgentType.WORKER, {}), profile=source)


def test_refuse_stops_a_launch_whose_fallback_would_cross_runtimes(monkeypatch):
    source, target = _profile("codex-a", "codex", "claude-c"), _profile("claude-c", "claude-code")
    settings = _launch_settings(monkeypatch, source, target, "refuse")
    with pytest.raises(CrossRuntimeFallbackRefused) as caught:
        asyncio.run(agent_settings.fallback_settings(settings, AgentType.WORKER))
    assert caught.value.code == "cross_runtime_fallback_refused"
    assert caught.value.from_profile["runtime"] == "codex" and caught.value.to_profile["runtime"] == "claude-code"


def test_refuse_still_allows_a_fallback_inside_one_runtime(monkeypatch):
    source, target = _profile("codex-a", "codex", "codex-b"), _profile("codex-b", "codex")
    settings = _launch_settings(monkeypatch, source, target, "refuse")
    followed = asyncio.run(agent_settings.fallback_settings(settings, AgentType.WORKER))
    assert followed.profile.id == "codex-b"


@pytest.mark.parametrize("stored", [None, "allow"])
def test_with_no_row_or_allow_the_crossing_fallback_launches_as_before(monkeypatch, stored):
    source, target = _profile("codex-a", "codex", "claude-c"), _profile("claude-c", "claude-code")
    settings = _launch_settings(monkeypatch, source, target, stored)
    followed = asyncio.run(agent_settings.fallback_settings(settings, AgentType.WORKER))
    assert followed.profile.id == "claude-c"


# --- a change of provider under one runtime type is a crossing too -------------------------------------------

def _on_provider(profile_id: str, runtime: str, vendor, fallback: str | None = None):
    """A resolved profile on ``runtime`` whose provider account is ``vendor`` (its id follows the profile id)."""
    from looper.agents.profile_registry import (
        Endpoint, ModelSpec, ProviderSpec, ResolvedAgentProfile, ResolvedModel, RuntimeSpec)
    from looper.agents.runtimes import ADAPTERS, ApiProtocol

    provider = ProviderSpec("prov-" + profile_id, profile_id, vendor, vendor.auth_kind, vendor.oauth_runtime_type)
    login = vendor.auth_kind.value == "oauth"
    protocol = vendor.login_protocol if login else ApiProtocol.ANTHROPIC_MESSAGES
    model = ModelSpec("model-" + profile_id, provider.id, "stand-in-model", protocol)
    return ResolvedAgentProfile(
        profile_id, profile_id.title(),
        RuntimeSpec("rt-" + runtime, runtime, runtime, "", ADAPTERS[runtime].capabilities), model.id,
        resolved_model=ResolvedModel(model, provider,
                                     Endpoint(provider.id, protocol, "" if login else "https://x.example")),
        fallback_profile_id=fallback)


def _provider_pairs():
    from looper.agents.runtimes import VendorType

    return [("dsh", VendorType.DEEPSEEK, VendorType.CUSTOM),
            ("claude-code", VendorType.DEEPSEEK, VendorType.CLAUDE_SUBSCRIPTION),
            ("claude-code", VendorType.CLAUDE_SUBSCRIPTION, VendorType.DEEPSEEK)]


@pytest.mark.parametrize(("runtime", "left", "right"), _provider_pairs(), ids=["dsh-vendor", "api-key-to-login", "login-to-api-key"])
def test_a_provider_change_under_one_runtime_type_crosses_in_every_surface(monkeypatch, runtime, left, right):
    source, target = _on_provider("src", runtime, left, "tgt"), _on_provider("tgt", runtime, right)
    profiles = {"src": source, "tgt": target}
    shown = fallback_policy.describe(source, profiles)
    assert shown["cross_runtime"] is True and shown["code"] == "cross_runtime_fallback"
    assert shown["chain"][0]["provider_id"] == "prov-tgt" and shown["chain"][0]["runtime"] == runtime
    assert fallback_policy.event("worker", source, target, "start_error")["cross_runtime"] is True
    assert [n["kind"] for n in fallback_policy.notices(source, profiles, Mode.REFUSE)] == ["cross_runtime_fallback"]
    assert list(fallback_policy.notices(source, profiles, Mode.ALLOW)) == []
    # The launch: refuse stops it, allow (and no row) keeps the earlier behaviour.
    settings = _launch_settings(monkeypatch, source, target, "refuse")
    with pytest.raises(CrossRuntimeFallbackRefused) as caught:
        asyncio.run(agent_settings.fallback_settings(settings, AgentType.WORKER))
    assert caught.value.to_profile["provider_id"] == "prov-tgt"
    allowed = _launch_settings(monkeypatch, source, target, "allow")
    assert asyncio.run(agent_settings.fallback_settings(allowed, AgentType.WORKER)).profile.id == "tgt"


def test_one_runtime_and_one_provider_does_not_cross_even_across_profiles():
    source, target = _profile("codex-a", "codex", "codex-b"), _profile("codex-b", "codex")
    assert source.provider.id == target.provider.id
    assert fallback_policy.describe(source, {"codex-a": source, "codex-b": target})["cross_runtime"] is False


def test_a_profile_with_no_resolvable_provider_counts_as_a_crossing_and_refuse_stops_it(monkeypatch):
    from looper.agents.profile_registry import AgentProfile
    from looper.agents.runtimes import VendorType

    resolved = _profile("codex-a", "codex", "unbound")
    unbound = AgentProfile.from_row({"id": "unbound", "name": "unbound", "runtime_id": "rt-codex",
                                     "runtime_name": "Codex", "runtime_type": "codex", "model_id": "missing-model"})
    assert fallback_policy.crosses(resolved, unbound) and fallback_policy.crosses(unbound, resolved)
    assert fallback_policy.step(unbound)["provider_id"] == ""
    # A resolved-shape profile whose runtime and provider do not pair raises on .provider: also unresolved.
    mispaired = _on_provider("mis", "codex", VendorType.CLAUDE_SUBSCRIPTION)
    assert fallback_policy.step(mispaired)["provider_id"] == "" and fallback_policy.crosses(resolved, mispaired)
    settings = _launch_settings(monkeypatch, resolved, unbound, "refuse")
    with pytest.raises(CrossRuntimeFallbackRefused):
        asyncio.run(agent_settings.fallback_settings(settings, AgentType.WORKER))


# --- the worker records it --------------------------------------------------------------------------------

def _events(agent_db):
    return [call.kwargs for call in agent_db.insert_activity.await_args_list
            if (call.kwargs.get("metadata") or {}).get("event", "").startswith("profile_fallback")]


def test_a_fallback_that_fires_is_recorded_with_use_profiles_runtimes_and_reason(run_primary, agent_db):
    result, records = run_primary("claude-code")
    assert result["status"] == "completed"
    (event,) = _events(agent_db)
    assert event["metadata"] == {
        "event": "profile_fallback", "use": "worker",
        "from": {"profile_id": "primary", "name": "Primary", "runtime": "claude-code", "provider_id": "provider", "provider": "Stand-in login"},
        "to": {"profile_id": "backup", "name": "Backup", "runtime": "claude-code", "provider_id": "provider", "provider": "Stand-in login"},
        "reason": event["metadata"]["reason"], "cross_runtime": False}


def test_a_refused_fallback_never_launches_the_other_runtime_and_is_recorded(run_primary, agent_db, monkeypatch):
    refusal = CrossRuntimeFallbackRefused(
        {"profile_id": "primary", "name": "Primary", "runtime": "claude-code", "provider_id": "provider", "provider": "Stand-in login"},
        {"profile_id": "backup", "name": "Backup", "runtime": "codex", "provider_id": "provider", "provider": "Stand-in login"})
    monkeypatch.setattr(worker, "fallback_settings", AsyncMock(side_effect=refusal))
    result, records = run_primary("claude-code")
    assert result["status"] == "failed"
    assert len(records) == 1  # the backup was never started
    # The run-end text carries the typed code, and the result reports the refusal for the Planner's journal.
    assert result["error"].endswith("[cross_runtime_fallback_refused]")
    assert result["fallback_refused"] == "cross_runtime_fallback_refused"
    (event,) = _events(agent_db)
    assert event["kind"] == "profile_fallback_refused"
    assert event["metadata"]["code"] == "cross_runtime_fallback_refused"
    assert event["metadata"]["use"] == "worker" and event["metadata"]["to"]["runtime"] == "codex"


def test_a_refused_fallback_at_a_profile_error_fails_with_the_typed_code(run_primary, agent_db, monkeypatch, tmp_path):
    refusal = CrossRuntimeFallbackRefused(
        {"profile_id": "primary", "name": "Primary", "runtime": "claude-code", "provider_id": "provider", "provider": "Stand-in login"},
        {"profile_id": "backup", "name": "Backup", "runtime": "codex", "provider_id": "provider", "provider": "Stand-in login"})
    monkeypatch.setattr(worker, "fallback_settings", AsyncMock(side_effect=refusal))
    broken = replace(_worker_settings("claude-code", "/nonexistent", fallback="backup"), profile_error="not signed in")
    monkeypatch.setattr(worker, "load_agent_settings", AsyncMock(return_value=broken))
    from test_agent_planner_worker import _step_envelope

    pool = worker.WorkerPool(config=worker.WorkerConfig(), runtime_root=tmp_path / "runtime")
    result = asyncio.run(pool._execute(_step_envelope(tmp_path / "work", verify=False), is_verify=False))
    assert result["status"] == "failed"
    assert result["error"] == "not signed in [cross_runtime_fallback_refused]"
    assert [e["kind"] for e in _events(agent_db)] == ["profile_fallback_refused"]
    assert json.dumps(pool._fallback_refused) == "{}"  # the note is consumed, not leaked


# --- the planner records it -------------------------------------------------------------------------------

def _planner_turn(agent_db, monkeypatch, tmp_path, fallback, *, original=None):
    """One planner turn whose profile errors; ``fallback`` is what ``fallback_settings`` does. Stops at the launch.
    ``original`` replaces the settings the turn loads."""
    from looper.agents.profile_registry import builtin_resolved_profile
    from looper.agents.tiers import planner

    attached = []

    async def run():
        agent = planner.PlannerAgent(task_id="fallback", runtime_root=tmp_path)
        agent._plan = planner.TaskPlan("plan", "goal", "Inspect", str(tmp_path))
        loaded = original or AgentSettings(profile=replace(builtin_resolved_profile(), id="primary"),
                                           profile_error="unavailable")
        monkeypatch.setattr(agent, "_load_agent_settings", AsyncMock(return_value=loaded))
        monkeypatch.setattr(planner, "fallback_settings", fallback)

        async def attach(launch, **kwargs):
            attached.append(launch)
            raise RuntimeError("launch reached")

        monkeypatch.setattr(planner.llmrec, "attach", attach)
        try:
            await agent._turn("Inspect")
        except Exception as exc:  # the assertions are in the callers
            return agent, exc

    agent, error = asyncio.run(run())
    return agent, error, attached


def test_a_planner_fallback_that_fires_is_recorded_as_a_typed_event(agent_db, monkeypatch, tmp_path):
    backup = AgentSettings(profile=replace(_profile("backup", "codex"), id="backup"))
    agent, error, attached = _planner_turn(agent_db, monkeypatch, tmp_path, AsyncMock(return_value=backup))
    assert "launch reached" in str(error) and [launch.profile.id for launch in attached] == ["backup"]
    (row,) = [call.kwargs for call in agent_db.insert_activity.await_args_list
              if (call.kwargs.get("metadata") or {}).get("event") == "profile_fallback"]
    assert row["kind"] == "profile_fallback"  # its own kind: the task Manager's brief leaves it out
    event = row["metadata"]
    assert event["use"] == "planner" and event["reason"] == "profile_error"
    assert event["from"]["profile_id"] == "primary" and event["from"]["runtime"] == "claude-code"
    assert event["to"] == {"profile_id": "backup", "name": "Backup", "runtime": "codex", "provider_id": "provider", "provider": "Stand-in login"}
    assert event["cross_runtime"] is True


def test_a_refused_planner_fallback_fails_with_the_typed_code_and_launches_nothing(agent_db, monkeypatch, tmp_path):
    from looper.agents.tiers import planner

    refusal = CrossRuntimeFallbackRefused(
        {"profile_id": "primary", "name": "Primary", "runtime": "claude-code", "provider_id": "provider", "provider": "Stand-in login"},
        {"profile_id": "backup", "name": "Backup", "runtime": "codex", "provider_id": "provider", "provider": "Stand-in login"})
    agent, error, attached = _planner_turn(agent_db, monkeypatch, tmp_path, AsyncMock(side_effect=refusal))
    assert isinstance(error, planner.PlannerTurnError)
    assert str(error) == "unavailable [cross_runtime_fallback_refused]"
    assert attached == []
    (entry,) = agent._plan.journal
    assert entry.kind.value == "profile_fallback"
    assert json.loads(entry.summary)["refused"] == "cross_runtime_fallback_refused"
    (event,) = [call.kwargs for call in agent_db.insert_activity.await_args_list
                if (call.kwargs.get("metadata") or {}).get("event") == "profile_fallback_refused"]
    assert event["metadata"]["use"] == "planner" and event["metadata"]["to"]["runtime"] == "codex"


def test_a_planner_journals_the_refusal_a_worker_result_reports():
    from looper.agents.tiers.planner import _fallback_changes

    assert _fallback_changes({}) == []
    assert _fallback_changes({"fallback": [{"from": "a", "to": "b"}]}) == [{"from": "a", "to": "b"}]
    assert _fallback_changes({"fallback_refused": "cross_runtime_fallback_refused"}) == [
        {"refused": "cross_runtime_fallback_refused"}]


# --- unreadable settings: the built-in default is not a profile the operator chose ---------------------------

_UNREADABLE = "cannot read the agent settings (ConnectionError)"


def _unreadable(runtime="claude-code"):
    base = _worker_settings(runtime, "/nonexistent")
    return replace(base, error=_UNREADABLE, profile_error=None)


def _worker_turn(agent_db, monkeypatch, tmp_path, settings):
    from test_agent_planner_worker import _step_envelope

    monkeypatch.setattr(worker, "load_agent_settings", AsyncMock(return_value=settings))
    pool = worker.WorkerPool(config=worker.WorkerConfig(), runtime_root=tmp_path / "runtime")
    result = asyncio.run(pool._execute(_step_envelope(tmp_path / "work", verify=False), is_verify=False))
    return pool, result


@pytest.mark.parametrize(("stored", "error"), [("refuse", None), ("junk", None), (None, ConnectionError("down"))],
                         ids=["refuse", "invalid-value", "switch-unreadable"])
def test_refuse_stops_a_worker_launch_whose_settings_cannot_be_read(agent_db, monkeypatch, tmp_path, stored, error):
    _stored(monkeypatch, stored, error=error)
    pool, result = _worker_turn(agent_db, monkeypatch, tmp_path, _unreadable())
    assert result["status"] == "failed"
    assert result["error"] == f"{_UNREADABLE} [unreadable_settings_refused]"
    agent_db.start_record.assert_not_called()  # nothing was started
    (event,) = _events(agent_db)
    assert event["kind"] == "profile_fallback_refused"
    assert event["metadata"]["code"] == "unreadable_settings_refused" and event["metadata"]["use"] == "worker"
    assert event["metadata"]["from"] is None and event["metadata"]["reason"] == "settings_unreadable"
    assert json.dumps(pool._fallback_refused) == "{}"


@pytest.mark.parametrize("stored", [None, "allow"])
def test_allow_keeps_launching_the_built_in_default_and_writes_the_typed_event(agent_db, monkeypatch, tmp_path, stored):
    _stored(monkeypatch, stored)
    _pool, result = _worker_turn(agent_db, monkeypatch, tmp_path, _unreadable())
    assert "unreadable_settings_refused" not in json.dumps(result)
    (event,) = _events(agent_db)
    assert event["kind"] == "profile_fallback" and event["metadata"]["event"] == "profile_fallback"
    assert event["metadata"]["reason"] == "settings_unreadable" and event["metadata"]["cross_runtime"] is None
    assert event["metadata"]["use"] == "worker"


def test_the_reviewer_takes_the_same_gate(agent_db, monkeypatch, tmp_path):
    from test_agent_planner_worker import _step_envelope

    _stored(monkeypatch, "refuse")
    monkeypatch.setattr(worker, "load_agent_settings", AsyncMock(return_value=_unreadable()))
    pool = worker.WorkerPool(config=worker.WorkerConfig(), runtime_root=tmp_path / "runtime")
    result = asyncio.run(pool._execute(_step_envelope(tmp_path / "work", verify=True), is_verify=True))
    assert result["passed"] is False and "[unreadable_settings_refused]" in result["summary"]
    (event,) = _events(agent_db)
    assert event["metadata"]["use"] == "reviewer" and event["metadata"]["code"] == "unreadable_settings_refused"


def test_refuse_stops_the_first_planner_turn_whose_settings_cannot_be_read(agent_db, monkeypatch, tmp_path):
    from looper.agents.profile_registry import builtin_resolved_profile
    from looper.agents.tiers import planner

    _stored(monkeypatch, "refuse")
    broken = AgentSettings(profile=builtin_resolved_profile(), error=_UNREADABLE)
    agent, error, attached = _planner_turn(agent_db, monkeypatch, tmp_path, AsyncMock(), original=broken)
    assert isinstance(error, planner.PlannerTurnError)
    assert str(error) == f"{_UNREADABLE} [unreadable_settings_refused]"
    assert attached == []
    (event,) = [call.kwargs for call in agent_db.insert_activity.await_args_list
                if (call.kwargs.get("metadata") or {}).get("event") == "profile_fallback_refused"]
    assert event["metadata"]["use"] == "planner" and event["metadata"]["code"] == "unreadable_settings_refused"


def test_allow_lets_the_first_planner_turn_start_the_built_in_default_and_writes_the_event(agent_db, monkeypatch, tmp_path):
    from looper.agents.profile_registry import builtin_resolved_profile

    _stored(monkeypatch, None)
    broken = AgentSettings(profile=builtin_resolved_profile(), error=_UNREADABLE)
    agent, error, attached = _planner_turn(agent_db, monkeypatch, tmp_path, AsyncMock(), original=broken)
    assert "launch reached" in str(error) and len(attached) == 1
    (row,) = [call.kwargs for call in agent_db.insert_activity.await_args_list
              if (call.kwargs.get("metadata") or {}).get("event") == "profile_fallback"]
    assert row["kind"] == "profile_fallback"
    event = row["metadata"]
    assert event["use"] == "planner" and event["reason"] == "settings_unreadable"


def test_every_new_record_kind_is_one_the_task_manager_brief_leaves_out():
    from looper.db import activity

    assert activity.PROFILE_FALLBACK_KIND == fallback_policy.EVENT_KIND
    assert fallback_policy.EVENT_KIND in activity.BRIEF_EXCLUDED_KINDS
