"""RFC 0001 gaps: the background channel, independent processor uses, and advisor scopes.

These tests name the contract those three gaps close. They fail while a site still copies the main
model into the background channel, while the processor purposes still share one role write, or while
advisor and advice_check still resolve from the role layer alone.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest

from looper.agents.agent_settings import AgentType, Layer, LayerValues, _chain, builtin_profile, resolve
from looper.agents.fallback_policy import EVENT_KIND
from looper.agents.model_uses import (
    REGISTRY, Incompatibility, Requirement, SettingScope, SideEffect, selection_incompatibilities,
)
from looper.agents.profile_registry import CatalogModel, LegacyAgentProfile, LegacyProviderSpec, RuntimeSpec
from looper.agents.runtimes import ADAPTERS, ApiProtocol, AuthKind
from looper.agents.runtimes.claude_code import BACKGROUND_MODEL_VARS

_PROCESSOR_USES = (
    "processor.subscription", "processor.extraction",
    "processor.intent_recognition", "processor.leads_backfill",
)
_SONNET = "agent-claude-code-sonnet-5-5"
_HAIKU = "agent-claude-code-haiku-5-5"
_FABLE = "agent-claude-code-fable-5-2"
_OPUS = "agent-claude-code-opus"


def _use(use_id: str):
    return next(item for item in REGISTRY if item.id == use_id)


def _profile(runtime_type: str) -> LegacyAgentProfile:
    adapter = ADAPTERS[runtime_type]
    runtime = RuntimeSpec(f"rt-{runtime_type}", runtime_type, runtime_type, "", adapter.capabilities)
    provider = LegacyProviderSpec(
        "prov", "prov", AuthKind.API_KEY, adapter.protocols if adapter.protocols else frozenset())
    return LegacyAgentProfile("p", f"{runtime_type}/m", runtime, provider, "m")


def test_background_use_is_refused_when_its_profile_is_incompatible() -> None:
    """The background channel is its own use, and a runtime without a tool-less mode cannot be saved for it."""
    use = _use("background")
    assert use.independent is True
    assert use.setting_scope is SettingScope.USE
    assert use.follows is None
    assert Requirement.NO_TOOLS in use.requires
    assert Requirement.NOT_GATEWAY_TRANSLATED not in use.requires
    refused = selection_incompatibilities(use, _profile("codex"))
    assert Incompatibility.RUNTIME_LACKS_NO_TOOLS in refused
    allowed = selection_incompatibilities(use, _profile("claude-code"))
    assert Incompatibility.RUNTIME_LACKS_NO_TOOLS not in allowed


def test_missing_catalog_background_is_typed_and_not_the_main_model(tmp_path, monkeypatch) -> None:
    """A catalog entry with no background model omits the background env and records profile_fallback.

    It must not copy the launch model into ANTHROPIC_DEFAULT_HAIKU_MODEL or ANTHROPIC_SMALL_FAST_MODEL.
    """
    import json
    from pathlib import Path
    from unittest.mock import AsyncMock

    from looper.agents.agent_settings import AgentSettings, Launch
    from looper.agents.background_model import missing_event
    from looper.agents.llmrec import ROUTE_FORMAT, ROUTES_DIR, RouteFile
    from looper.agents.llmrec import control
    from tests.runtime_model_helpers import resolved_profile

    record = missing_event()
    assert record == {
        "event": EVENT_KIND, "use": "background", "from": None, "to": None,
        "reason": "background_model_missing", "cross_runtime": None,
    }
    runtime = ADAPTERS["claude-code"]
    provider = LegacyProviderSpec(
        "synthetic-provider", "Synthetic", AuthKind.API_KEY, frozenset({ApiProtocol.ANTHROPIC_MESSAGES}),
        base_url="https://example.invalid/v1", api_key="synthetic-key",
        catalog=(CatalogModel("main-model"),),
    )
    binding = runtime.bind_provider(provider, "main-model", "low")
    env = dict(binding.env)
    for name in BACKGROUND_MODEL_VARS:
        assert name not in env, name
        assert env.get(name) != "main-model"

    translated = LegacyProviderSpec(
        "synthetic-provider", "Synthetic", AuthKind.API_KEY, frozenset({ApiProtocol.OPENAI_CHAT}),
        base_url="https://chat.example.invalid/v1", api_key="synthetic-key",
        catalog=(CatalogModel("chat-main"),),
    )
    translated_env = dict(runtime._translated_binding(translated, "chat-main").env)
    for name in BACKGROUND_MODEL_VARS:
        assert name not in translated_env
        assert translated_env.get(name) != "chat-main"

    # Present catalog values are still copied. The official Anthropic endpoint never sets the vars.
    present = replace(provider, catalog=(CatalogModel("main-model", background_model="side-model"),))
    present_env = dict(runtime.bind_provider(present, "main-model", "low").env)
    assert all(present_env[name] == "side-model" for name in BACKGROUND_MODEL_VARS)
    official = replace(provider, base_url="")
    official_env = dict(runtime.bind_provider(official, "main-model", "low").env)
    for name in BACKGROUND_MODEL_VARS:
        assert name not in official_env

    profile = resolved_profile(
        "synthetic-profile", "Synthetic",
        RuntimeSpec("rt-synthetic", "Claude Code", "claude-code"), translated, "chat-main")
    launch = Launch(AgentSettings(profile=profile), use_id="task_manager")
    owner = control.ProxyControl(tmp_path, "", enabled=False)
    monkeypatch.setattr(owner, "_health", AsyncMock(return_value={
        "route_format": ROUTE_FORMAT, "features": {"translate": 1},
    }))
    monkeypatch.setattr(owner, "_state", lambda: {"port": 12345})
    attached = asyncio.run(owner.attach(launch, agent_id="worker-test", task_id=None))
    route = RouteFile.read(tmp_path / ROUTES_DIR / f"{attached.llmrec.id}.json")
    assert "chat-main" in route.models
    assert set(route.models) <= {"chat-main"}

    # Isolation settings pin only variables the binding set. A missing background model is absent there too.
    for command in (runtime.run_command, runtime.resident_command):
        args = command("claude", cwd=tmp_path, prompt_file=tmp_path / "prompt.md", launch=attached)
        settings = json.loads(Path(args[args.index("--settings") + 1]).read_text())
        assert settings["env"]["ANTHROPIC_MODEL"] == "chat-main"
        for name in BACKGROUND_MODEL_VARS:
            assert name not in settings["env"]
            assert settings["env"].get(name) != "chat-main"


def test_processor_uses_are_independent_settings() -> None:
    uses = [_use(use_id) for use_id in _PROCESSOR_USES]
    assert all(use.independent and use.setting_scope is SettingScope.USE and use.follows is None for use in uses)
    assert SideEffect.INVALIDATES_SUBSCRIPTIONS in uses[0].side_effects
    assert all(SideEffect.INVALIDATES_SUBSCRIPTIONS not in use.side_effects for use in uses[1:])


def test_advisor_and_advice_check_resolve_task_then_project_then_global() -> None:
    """User task beats the planner, which beats the project, which beats the global role. System is not a layer."""
    from looper.agents.agent_settings import profile_source_label

    for role in (AgentType.ADVISOR, AgentType.ADVICE_CHECK):
        chain = [layer for layer, _role in _chain(role, "p1")]
        assert chain[0] is Layer.ROLE
        assert Layer.SYSTEM not in chain
        assert chain.index(Layer.ROLE) < chain.index(Layer.PROJECT) < chain.index(Layer.PLANNER_TASK)
        assert chain.index(Layer.PLANNER_TASK) < chain.index(Layer.TASK)
        user = replace(builtin_profile(role.value), id="user-profile", name="user")
        planner = replace(builtin_profile(role.value), id="planner-profile", name="planner")
        project = replace(builtin_profile(role.value), id="project-profile", name="project")
        role_profile = replace(builtin_profile(role.value), id="role-profile", name="role")
        full = {
            (Layer.ROLE, role): LayerValues(profile=role_profile),
            (Layer.PROJECT, None): LayerValues(profile=project),
            (Layer.PLANNER_TASK, role): LayerValues(profile=planner),
            (Layer.TASK, role): LayerValues(profile=user),
        }
        chosen = resolve(role, full, "p1")
        assert chosen.profile.id == "user-profile"
        assert chosen.profile_source is Layer.TASK
        assert profile_source_label(chosen.profile_source) == "user-set"
        without_user = {key: value for key, value in full.items() if key[0] is not Layer.TASK}
        chosen = resolve(role, without_user, "p1")
        assert chosen.profile.id == "planner-profile"
        assert profile_source_label(chosen.profile_source) == "planner-initialized"
        without_planner = {key: value for key, value in without_user.items() if key[0] is not Layer.PLANNER_TASK}
        chosen = resolve(role, without_planner, "p1")
        assert chosen.profile.id == "project-profile"
        assert profile_source_label(chosen.profile_source) == "project"
        chosen = resolve(role, {(Layer.ROLE, role): LayerValues(profile=role_profile)}, "p1")
        assert chosen.profile.id == "role-profile"
        assert profile_source_label(chosen.profile_source) == "global"
        unset = resolve(role, {}, "p1")
        assert unset.profile.id == builtin_profile(role.value).id
        assert unset.profile_source is Layer.BUILTIN
        assert profile_source_label(unset.profile_source) == "builtin"


def test_each_processor_use_can_be_set_without_moving_the_others(monkeypatch) -> None:
    from looper.agents import model_use_settings
    from tests.db_support import run_db

    async def check(pool) -> None:
        targets = (
            ("processor.subscription", _SONNET),
            ("processor.extraction", _HAIKU),
            ("processor.intent_recognition", _FABLE),
            ("processor.leads_backfill", _OPUS),
        )
        for use_id, profile_id in targets:
            body = await model_use_settings.set_use(use_id, profile_id, operator=True)
            assert body["status"] == "applied" and body["affected_subscriptions"] == 0
            pins = {row["use_id"]: row["profile_id"] for row in await pool.fetch(
                "SELECT use_id, profile_id FROM model_use_profile_overrides")}
            assert pins.get(use_id) == profile_id
            for earlier, earlier_profile in targets:
                if earlier == use_id:
                    break
                assert pins.get(earlier) == earlier_profile
        assert await pool.fetch("SELECT role, profile_id FROM agent_setting_layers WHERE scope = 'role'") == []

    run_db(check, monkeypatch)


def test_advisor_scopes_are_stored_and_a_user_choice_is_not_replaced(monkeypatch) -> None:
    from looper.agents.advisor import initialize_task_profiles
    from looper.agents.agent_settings import load_agent_settings, profile_source_label
    from tests.db_support import run_db

    async def check(pool) -> None:
        await pool.execute("INSERT INTO projects (id, name) VALUES ('p1', 'Synthetic')")
        await pool.execute(
            "INSERT INTO tasks (id, project_id, requirement, status) VALUES ('t1', 'p1', 'Synthetic', 'running')")
        await pool.execute(
            "INSERT INTO agent_setting_layers (scope, role, profile_id) VALUES ('role', 'advisor', $1)", _SONNET)
        await pool.execute(
            "INSERT INTO agent_setting_layers (scope, project_id, profile_id) VALUES ('project', 'p1', $1)", _HAIKU)
        await pool.execute(
            "INSERT INTO task_planner_profiles (task_id, role, profile_id) VALUES ('t1', 'advice_check', $1)", _FABLE)
        await pool.execute(
            "INSERT INTO task_profile_overrides (task_id, role, profile_id) VALUES ('t1', 'advisor', $1)", _OPUS)

        advisor = await load_agent_settings(AgentType.ADVISOR, "p1", "t1", manager_session=False, wait=False, static=True)
        assert advisor.profile.id == _OPUS
        assert profile_source_label(advisor.profile_source) == "user-set"
        judge = await load_agent_settings(
            AgentType.ADVICE_CHECK, "p1", "t1", manager_session=False, wait=False, static=True)
        assert judge.profile.id == _FABLE
        assert profile_source_label(judge.profile_source) == "planner-initialized"

        await initialize_task_profiles("t1")
        assert await pool.fetchval(
            "SELECT profile_id FROM task_profile_overrides WHERE task_id = 't1' AND role = 'advisor'") == _OPUS
        assert await pool.fetchval(
            "SELECT count(*) FROM task_planner_profiles WHERE task_id = 't1' AND role = 'advisor'") == 0
        # No user choice: the planner records the profile the role already resolves to, and does not change it.
        await pool.execute("DELETE FROM task_profile_overrides WHERE task_id = 't1' AND role = 'advisor'")
        await pool.execute("DELETE FROM task_planner_profiles WHERE task_id = 't1'")
        await pool.execute("DELETE FROM agent_setting_layers")
        before = await load_agent_settings(
            AgentType.ADVISOR, "p1", "t1", manager_session=False, wait=False, static=True)
        await initialize_task_profiles("t1")
        await initialize_task_profiles("t1")
        stored = await pool.fetchval(
            "SELECT profile_id FROM task_planner_profiles WHERE task_id = 't1' AND role = 'advisor' AND step_id IS NULL")
        assert stored == before.profile.id == _FABLE
        after = await load_agent_settings(
            AgentType.ADVISOR, "p1", "t1", manager_session=False, wait=False, static=True)
        assert after.profile.id == before.profile.id
        assert profile_source_label(after.profile_source) == "planner-initialized"
        advice = await load_agent_settings(
            AgentType.ADVICE_CHECK, "p1", "t1", manager_session=False, wait=False, static=True)
        assert advice.profile.id == builtin_profile("advice_check").id
        assert profile_source_label(advice.profile_source) == "planner-initialized"

    run_db(check, monkeypatch)
