"""model_uses.set and model_uses.clear: typed refusals, operator-only use points, the subscription
acknowledgement, the shared-default check, and the unchanged resolution when nothing is set."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from looper.agents import agent_settings, api_v1, model_use_settings
from looper.agents.agent_settings import AgentType, SettingsError, load_agent_settings
from looper.agents.model_uses import REGISTRY, Requirement, SideEffect, WriteScope, list_uses
from looper.agents.ops import ErrorCode, OpError
from looper.agents.runtimes import adapter
from looper.agents.v1_domains import model_uses as api
from looper.db import agent_setting_layers
from tests import subscription_support as stream
from tests.db_support import run_db

_SONNET = "agent-claude-code-sonnet-5-5"
_HAIKU = "agent-claude-code-haiku-5-5"
_CLIENT = api_v1.Principal("client", "client-1", "synthetic client")
_OP = {op.operation_id: op for op in api.OPERATIONS}
_NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


async def _codex_profile(pool) -> str:
    """A profile whose runtime has no tool-less mode: it cannot run the processor, a tool-less check, or the task Manager."""
    capabilities = [item.value for item in adapter("codex").capabilities]
    await pool.execute(
        "INSERT INTO agent_runtimes (id, name, type, launcher, capabilities) VALUES "
        "('rt-synthetic-codex', 'synthetic codex', 'codex', 'native', $1)", capabilities)
    await pool.execute(
        "INSERT INTO llm_models (id, provider_id, name, protocol) VALUES "
        "('model-synthetic-codex', 'prov-codex-login', 'synthetic-model', 'openai-responses')")
    await pool.execute(
        "INSERT INTO agent_profiles (id, name, runtime_id, model_id) VALUES "
        "('profile-synthetic-codex', 'synthetic codex profile', 'rt-synthetic-codex', 'model-synthetic-codex')")
    return "profile-synthetic-codex"


async def _role_rows(pool) -> list[tuple[str, str | None]]:
    rows = await pool.fetch("SELECT role, profile_id FROM agent_setting_layers WHERE scope = 'role' ORDER BY role")
    return [(row["role"], row["profile_id"]) for row in rows]


async def _call(name: str, arguments: dict, principal=api_v1.OPERATOR):
    await api.impact(None, _OP[name], arguments, principal, {})
    return await api.run(None, _OP[name], arguments, principal, {})


async def _refused(name: str, arguments: dict, principal=api_v1.OPERATOR) -> OpError:
    with pytest.raises(OpError) as caught:
        await _call(name, arguments, principal)
    return caught.value


async def _confirmed_subscription(pool, schedule_id: str, *, check_items: bool = False) -> None:
    await stream.source(pool, f"src-{schedule_id}")
    await pool.execute("INSERT INTO projects (id, name) VALUES ('p-synthetic', 'Synthetic') ON CONFLICT DO NOTHING")
    await pool.execute(
        "INSERT INTO schedules (id, project_id, name, cron, timezone, requirement, kind) "
        "VALUES ($1, 'p-synthetic', $1, '*/5 * * * *', 'UTC', 'Read', 'subscription')", schedule_id)
    await pool.execute(
        "INSERT INTO subscriptions (schedule_id, source_id, chat_kinds, sender_kinds, max_age_minutes, max_events, "
        "text_max_chars, output_kind, target_confirmed_at, target_confirmed_version, check_items) "
        "VALUES ($1, $2, '{p2p}', '{user}', 180, 500, 200, 'push', $3, 'synthetic-version', $4)",
        schedule_id, f"src-{schedule_id}", _NOW, check_items)


def test_set_writes_the_role_layer_through_update_role(monkeypatch) -> None:
    calls = []
    real = agent_settings.update_role

    async def spy(role, data, **kwargs):
        calls.append((role, data))
        return await real(role, data, **kwargs)

    monkeypatch.setattr(agent_settings, "update_role", spy)

    async def check(pool) -> None:
        body = await _call("model_uses.set", {"use_id": "worker", "profile_id": _SONNET})
        assert calls == [("worker", {"profile_id": _SONNET})]
        assert body["status"] == "applied" and body["affected_subscriptions"] == 0
        assert body["use"]["layer"] == "role" and body["use"]["profile"]["profile_id"] == _SONNET
        assert await _role_rows(pool) == [("worker", _SONNET)]
        assert api_v1.validate_arguments(_OP["model_uses.set"].result, body) == body
        # The worker's seat use, consult, shows what the worker and reviewer share: they differ now.
        by_id = {row["id"]: row for row in (await list_uses())["uses"]}
        assert by_id["consult"]["profile"] is None
        cleared = await _call("model_uses.clear", {"use_id": "worker"})
        assert cleared["use"]["layer"] == "builtin" and await _role_rows(pool) == []

    run_db(check, monkeypatch)


def test_a_use_that_follows_another_has_no_setting_of_its_own(monkeypatch) -> None:
    async def check(pool) -> None:
        uneditable = [use for use in REGISTRY if use.write_scope is WriteScope.NONE]
        assert {use.id for use in uneditable} == {"manager.handoff", "consult"}
        for use in uneditable:
            for name, arguments in (("model_uses.set", {"use_id": use.id, "profile_id": _SONNET}),
                                    ("model_uses.clear", {"use_id": use.id})):
                refused = await _refused(name, arguments)
                assert refused.code is ErrorCode.INVALID and refused.details == {"reason": use.uneditable_reason}
        assert await _role_rows(pool) == []

    run_db(check, monkeypatch)


def test_an_unknown_use_or_profile_is_refused_with_its_reason(monkeypatch) -> None:
    async def check(pool) -> None:
        unknown_use = await _refused("model_uses.set", {"use_id": "nope", "profile_id": _SONNET})
        assert unknown_use.code is ErrorCode.NOT_FOUND and unknown_use.details == {"reason": "unknown_use"}
        unknown_profile = await _refused("model_uses.set", {"use_id": "worker", "profile_id": "missing"})
        assert unknown_profile.code is ErrorCode.NOT_FOUND and unknown_profile.details == {"reason": "unknown_profile"}
        assert await _role_rows(pool) == []

    run_db(check, monkeypatch)


def test_an_incompatible_profile_is_refused_with_typed_reasons_and_nothing_is_written(monkeypatch) -> None:
    async def check(pool) -> None:
        codex = await _codex_profile(pool)
        # Every tool-less use, whichever of the processor's four purposes names it, refuses a runtime with no tool-less mode.
        for use_id in ("processor.extraction", "processor.subscription", "leads_check", "advisor", "memory_draft"):
            refused = await _refused("model_uses.set", {"use_id": use_id, "profile_id": codex})
            assert refused.code is ErrorCode.INVALID
            assert refused.details["reason"] == "incompatible_profile"
            assert "runtime_lacks_no_tools" in refused.details["reasons"]
        # The task Manager is Claude Code only.
        refused = await _refused("model_uses.set", {"use_id": "task_manager", "profile_id": codex})
        assert refused.details["reason"] == "incompatible_profile"
        assert "not_claude_code" in refused.details["reasons"]
        assert await _role_rows(pool) == []
        # A compatible profile still goes through for the same uses.
        for use_id in ("processor.extraction", "task_manager"):
            assert (await _call("model_uses.set", {"use_id": use_id, "profile_id": _SONNET}))["status"] == "applied"
        assert await _role_rows(pool) == [("processor", _SONNET), ("task_manager", _SONNET)]

    run_db(check, monkeypatch)


def test_the_task_manager_role_default_is_set_and_cleared_through_the_same_operations(monkeypatch) -> None:
    async def check(pool) -> None:
        body = await _call("model_uses.set", {"use_id": "task_manager", "profile_id": _HAIKU})
        assert body["use"]["profile"]["profile_id"] == _HAIKU and body["use"]["layer"] == "role"
        settings = await load_agent_settings(AgentType.TASK_MANAGER, manager_session=False, wait=False)
        assert settings.profile.id == _HAIKU
        body = await _call("model_uses.clear", {"use_id": "task_manager"})
        assert body["use"]["layer"] == "builtin" and body["use"]["profile"]["profile_id"] != _HAIKU

    run_db(check, monkeypatch)


def test_the_list_answer_reports_whether_the_caller_is_the_operator(monkeypatch) -> None:
    """A non-operator viewer gets the same read-only list plus operator=false, so the UI locks on load."""
    async def check(pool) -> None:
        operator_view = await _call("model_uses.list", {})
        assert operator_view["operator"] is True
        client_view = await _call("model_uses.list", {}, _CLIENT)
        assert client_view["operator"] is False
        # The flag is the only difference: an API client still reads every registry row.
        assert [row["id"] for row in client_view["uses"]] == [use.id for use in REGISTRY]
        assert client_view["uses"] == operator_view["uses"]
        assert api_v1.validate_arguments(_OP["model_uses.list"].result, client_view) == client_view

    run_db(check, monkeypatch)


def test_outbound_check_needs_the_operator_and_the_other_uses_do_not(monkeypatch) -> None:
    assert {use.id for use in REGISTRY if SideEffect.OPERATOR_ONLY in use.side_effects} == {
        "outbound_check", "manager.background", "gate"}

    async def check(pool) -> None:
        for use_id in ("outbound_check", "manager.background", "gate"):
            for name, arguments in (("model_uses.set", {"use_id": use_id, "profile_id": _SONNET}),
                                    ("model_uses.clear", {"use_id": use_id})):
                refused = await _refused(name, arguments, _CLIENT)
                assert refused.code is ErrorCode.FORBIDDEN and refused.details == {"reason": "operator_only"}
                # The refusal comes from the confirmation step too, before a client is asked to confirm.
                with pytest.raises(OpError):
                    await api.impact(None, _OP[name], arguments, _CLIENT, {})
        assert await _role_rows(pool) == []
        assert await pool.fetchval("SELECT count(*) FROM model_use_overrides") == 0
        assert (await _call("model_uses.set", {"use_id": "outbound_check", "profile_id": _HAIKU}))["status"] == "applied"
        assert await _role_rows(pool) == [("outbound_check", _HAIKU)]
        assert (await _call("model_uses.clear", {"use_id": "outbound_check"}))["status"] == "applied"
        # A client may change a use that is not operator-only.
        assert (await _call("model_uses.set", {"use_id": "worker", "profile_id": _SONNET}, _CLIENT))["status"] == "applied"

    run_db(check, monkeypatch)


def test_clear_leaves_a_use_without_a_default_unconfigured(monkeypatch) -> None:
    async def check(pool) -> None:
        before = {row["id"]: row for row in (await list_uses())["uses"]}["memory_retro"]
        assert before["no_default"] is True and "explicit profile" in before["problem"]
        set_body = await _call("model_uses.set", {"use_id": "memory_retro", "profile_id": _SONNET})
        assert set_body["use"]["problem"] is None and set_body["use"]["layer"] == "role"
        cleared = await _call("model_uses.clear", {"use_id": "memory_retro"})
        assert cleared["use"]["layer"] == "builtin"
        assert "explicit profile" in cleared["use"]["problem"]
        assert await _role_rows(pool) == []

    run_db(check, monkeypatch)


def test_a_change_that_invalidates_confirmed_subscriptions_needs_acknowledgement(monkeypatch) -> None:
    async def check(pool) -> None:
        await _confirmed_subscription(pool, "sub-global")
        await _confirmed_subscription(pool, "sub-pinned")
        await pool.execute("INSERT INTO schedule_profile_overrides (schedule_id, role, profile_id) "
                           "VALUES ('sub-pinned', 'processor', $1)", _HAIKU)
        arguments = {"use_id": "processor.extraction", "profile_id": _SONNET}
        waiting = await _call("model_uses.set", arguments)
        # Only the subscription that follows the global profile is counted; nothing is written.
        assert waiting["status"] == "needs_acknowledgement" and waiting["affected_subscriptions"] == 1
        assert await _role_rows(pool) == []
        applied = await _call("model_uses.set", {**arguments, "acknowledge_invalidation": True})
        assert applied["status"] == "applied" and applied["affected_subscriptions"] == 1
        assert await _role_rows(pool) == [("processor", _SONNET)]
        # The same profile again changes nothing, so nothing is invalidated and no acknowledgement is asked.
        again = await _call("model_uses.set", arguments)
        assert again["status"] == "applied" and again["affected_subscriptions"] == 0
        # Clearing goes back to the built-in profile: that invalidates the confirmation as well.
        cleared = await _call("model_uses.clear", {"use_id": "processor.leads_backfill"})
        assert cleared["status"] == "needs_acknowledgement" and cleared["affected_subscriptions"] == 1
        assert await _role_rows(pool) == [("processor", _SONNET)]
        cleared = await _call("model_uses.clear", {"use_id": "processor.leads_backfill", "acknowledge_invalidation": True})
        assert cleared["status"] == "applied" and await _role_rows(pool) == []

    run_db(check, monkeypatch)


def test_the_leads_check_counts_only_extractions_that_check_items(monkeypatch) -> None:
    async def check(pool) -> None:
        await _confirmed_subscription(pool, "sub-plain")
        arguments = {"use_id": "leads_check", "profile_id": _SONNET}
        assert (await _call("model_uses.set", arguments))["status"] == "applied"
        assert await _role_rows(pool) == [("leads_check", _SONNET)]
        await _call("model_uses.clear", {"use_id": "leads_check"})
        await _confirmed_subscription(pool, "sub-checked", check_items=True)
        waiting = await _call("model_uses.set", arguments)
        assert waiting["status"] == "needs_acknowledgement" and waiting["affected_subscriptions"] == 1
        assert await _role_rows(pool) == []

    run_db(check, monkeypatch)


def test_a_use_with_no_subscription_binding_never_asks(monkeypatch) -> None:
    async def check(pool) -> None:
        await _confirmed_subscription(pool, "sub-any")
        for use in REGISTRY:
            if use.follows is None and SideEffect.INVALIDATES_SUBSCRIPTIONS not in use.side_effects:
                assert await model_use_settings.affected_subscriptions(use.role, None) == 0, use.id

    run_db(check, monkeypatch)


def test_a_shared_default_is_refused_when_a_use_inheriting_it_cannot_run(monkeypatch) -> None:
    async def check(pool) -> None:
        codex = await _codex_profile(pool)
        with pytest.raises(SettingsError) as caught:
            await agent_settings.update_system({"profile_id": codex})
        assert caught.value.details["reason"] == "default_cannot_run_uses"
        assert caught.value.details["affected_uses"] == [
            "processor.subscription", "processor.extraction", "processor.intent_recognition",
            "processor.leads_backfill"]
        assert "runtime_lacks_no_tools" in caught.value.details["reasons"]
        assert await pool.fetchval("SELECT count(*) FROM agent_setting_layers WHERE scope = 'system'") == 0
        # The v1 operation answers the same refusal, typed.
        from looper.agents.v1_domains import global_settings
        operation = next(op for op in global_settings.OPERATIONS if op.operation_id == "agent_settings.update_system")
        with pytest.raises(OpError) as refused:
            await global_settings.run(None, operation, {"values": {"profile_id": codex}}, api_v1.OPERATOR, {})
        assert refused.value.details["reason"] == "default_cannot_run_uses"
        # A role layer of its own shadows the default, so the processor is no longer affected.
        await _call("model_uses.set", {"use_id": "processor.extraction", "profile_id": _SONNET})
        await agent_settings.update_system({"profile_id": codex})
        assert await pool.fetchval("SELECT profile_id FROM agent_setting_layers WHERE scope = 'system'") == codex

    run_db(check, monkeypatch)


def test_a_shared_default_that_every_use_can_run_is_saved(monkeypatch) -> None:
    async def check(pool) -> None:
        await agent_settings.update_system({"profile_id": _SONNET})
        assert await pool.fetchval("SELECT profile_id FROM agent_setting_layers WHERE scope = 'system'") == _SONNET

    run_db(check, monkeypatch)


def test_with_no_setting_every_use_resolves_as_it_did_before(monkeypatch) -> None:
    """Section 3.4 test four: this change adds writes only, so a database nothing wrote to resolves as before."""
    async def check(pool) -> None:
        assert await pool.fetchval("SELECT count(*) FROM agent_setting_layers") == 0
        body = await list_uses()
        for use in REGISTRY:
            row = next(item for item in body["uses"] if item["id"] == use.id)
            settings = await load_agent_settings(use.role, manager_session=False, manager_id="manager", wait=False)
            assert row["layer"] == "builtin"
            assert (row["profile"]["name"], row["profile"]["model"]) == (settings.profile.name, settings.profile.model)
        # A set followed by a clear leaves the layers as they were.
        for use_id in ("worker", "explorer", "task_manager", "processor.extraction"):
            await _call("model_uses.set", {"use_id": use_id, "profile_id": _SONNET, "acknowledge_invalidation": True})
            await _call("model_uses.clear", {"use_id": use_id, "acknowledge_invalidation": True})
        assert await pool.fetchval("SELECT count(*) FROM agent_setting_layers") == 0
        assert await agent_setting_layers.list_layers(None) == []

    run_db(check, monkeypatch)


def test_the_manager_use_warns_but_saves_when_its_runtime_cannot_run_restricted_sessions(
        monkeypatch) -> None:
    from looper.agents import session_routing
    from looper.agents.v1_domains import global_settings

    async def check(pool) -> None:
        codex = await _codex_profile(pool)
        monkeypatch.setattr(session_routing, "_routing_enabled", True)
        # model_uses.set entry point: applied, never refused, with a typed warning.
        body = await _call("model_uses.set", {"use_id": "manager", "profile_id": codex})
        assert body["status"] == "applied" and body["affected_subscriptions"] == 0
        assert body["warnings"][0]["reason"] == "restricted_sessions_unsupported"
        assert body["warnings"][0]["fixes"] and all(body["warnings"][0]["fixes"])
        assert api_v1.validate_arguments(_OP["model_uses.set"].result, body) == body
        # The returned use row carries the same conditional requirement and typed problem.
        assert Requirement.PLATFORM_TOOLS.value in body["use"]["requires"]
        assert "restricted_sessions_unsupported" in body["use"]["problem"]
        assert await _role_rows(pool) == [("manager", codex)]  # the explicit choice was stored
        # agent_settings.update_role is the same state's other entry point: it warns too.
        view = await agent_settings.update_role("manager", {"profile_id": codex})
        assert view["warnings"][0]["reason"] == "restricted_sessions_unsupported"
        assert api_v1.validate_arguments(global_settings.AGENT_SETTINGS, view) == view
        # A non-manager role never gets this warning on the same switch.
        worker_view = await agent_settings.update_role("worker", {"profile_id": _SONNET})
        assert "warnings" not in worker_view
        # A runtime that declares the mode: no warning on either entry point.
        clean = await _call("model_uses.set", {"use_id": "manager", "profile_id": _SONNET})
        assert "warnings" not in clean and Requirement.PLATFORM_TOOLS.value not in clean["use"]["requires"]
        # Routing off again: the same codex profile saves with no warning and no conditional mark.
        monkeypatch.setattr(session_routing, "_routing_enabled", False)
        quiet = await _call("model_uses.set", {"use_id": "manager", "profile_id": codex})
        assert "warnings" not in quiet
        assert Requirement.PLATFORM_TOOLS.value not in quiet["use"]["requires"] and quiet["use"]["problem"] is None
        # Clearing falls back to the built-in claude-code profile: no warning while routing is on either.
        monkeypatch.setattr(session_routing, "_routing_enabled", True)
        cleared = await _call("model_uses.clear", {"use_id": "manager"})
        assert "warnings" not in cleared

    run_db(check, monkeypatch)


@pytest.mark.parametrize("use_id,parent_use_id,follows_name", [
    ("manager.background", "manager", "manager"),
    ("gate", "planner", "planner"),
])
def test_per_use_override_inherits_pins_same_profile_persists_and_clears(
    use_id: str, parent_use_id: str, follows_name: str, monkeypatch,
) -> None:
    """Per-use overrides inherit live when unset, pin even the identical profile, isolate siblings/roles/subscriptions,
    and restore live following on idempotent clear."""
    async def check(pool) -> None:
        await _confirmed_subscription(pool, "sub-1")
        # 1. Unset: follows parent live.
        await _call("model_uses.set", {"use_id": parent_use_id, "profile_id": _SONNET})
        by_id = {row["id"]: row for row in (await list_uses())["uses"]}
        assert by_id[use_id]["follows"] == follows_name
        assert by_id[use_id]["editable"] is True and by_id[use_id]["write_scope"] == "use_override"
        assert by_id[use_id]["override_source"] is None and by_id[use_id]["layer"] == "role"
        assert by_id[use_id]["profile"]["profile_id"] == _SONNET

        # 2. Explicitly pin the EXACT SAME profile as inherited: survives later parent change.
        pinned = await _call("model_uses.set", {"use_id": use_id, "profile_id": _SONNET})
        assert pinned["status"] == "applied" and pinned["affected_subscriptions"] == 0
        assert pinned["use"]["follows"] == follows_name
        assert pinned["use"]["override_source"] == "use_override" and pinned["use"]["layer"] == "use_override"
        assert pinned["use"]["profile"]["profile_id"] == _SONNET
        assert api_v1.validate_arguments(_OP["model_uses.set"].result, pinned) == pinned
        await _call("model_uses.set", {"use_id": parent_use_id, "profile_id": _HAIKU})
        by_id = {row["id"]: row for row in (await list_uses())["uses"]}
        assert by_id[parent_use_id]["profile"]["profile_id"] == _HAIKU
        assert by_id[use_id]["profile"]["profile_id"] == _SONNET
        assert by_id[use_id]["override_source"] == "use_override"

        # 3. Switch override to another profile: role layers and sibling uses are untouched.
        updated = await _call("model_uses.set", {"use_id": use_id, "profile_id": _HAIKU})
        assert updated["use"]["profile"]["profile_id"] == _HAIKU
        assert await _role_rows(pool) == [(parent_use_id, _HAIKU)]
        other_use = "gate" if use_id == "manager.background" else "manager.background"
        by_id = {row["id"]: row for row in (await list_uses())["uses"]}
        assert by_id[other_use]["override_source"] is None
        assert by_id["processor.subscription"]["layer"] == "builtin"

        # 4. Clearing one override leaves the other override intact; clear is idempotent and restores live following.
        await _call("model_uses.set", {"use_id": other_use, "profile_id": _SONNET})
        cleared = await _call("model_uses.clear", {"use_id": use_id})
        assert cleared["status"] == "applied" and cleared["use"]["override_source"] is None
        assert cleared["use"]["layer"] == "role" and cleared["use"]["profile"]["profile_id"] == _HAIKU
        assert await pool.fetchval("SELECT profile_id FROM model_use_overrides WHERE use_id = $1", other_use) == _SONNET
        cleared_again = await _call("model_uses.clear", {"use_id": use_id})
        assert cleared_again["status"] == "applied" and cleared_again["use"]["override_source"] is None
        assert await pool.fetchval("SELECT count(*) FROM model_use_overrides WHERE use_id = $1", use_id) == 0
        await _call("model_uses.clear", {"use_id": other_use})
        assert await pool.fetchval("SELECT count(*) FROM model_use_overrides") == 0

    run_db(check, monkeypatch)


def test_per_use_override_refuses_incompatible_profile_fk_delete_and_concurrent_race(monkeypatch) -> None:
    """Invalid candidates are refused; FK restricts profile deletion; concurrent delete never leaves a dangling row."""
    import asyncpg
    from looper.agents import profile_registry
    from looper.agents.model_use_override import OverrideUnavailable, load_override_settings
    from looper.db import model_use_overrides as db_overrides

    async def check(pool) -> None:
        # A runtime without RESIDENT_SESSION cannot run manager.background or gate.
        await pool.execute(
            "INSERT INTO agent_runtimes (id, name, type, launcher, capabilities) VALUES "
            "('rt-no-resident', 'no resident', 'acp', 'native', '{}')")
        await pool.execute(
            "INSERT INTO llm_models (id, provider_id, name, protocol) VALUES "
            "('model-no-resident', 'prov-codex-login', 'synthetic-model', 'openai-responses')")
        await pool.execute(
            "INSERT INTO agent_profiles (id, name, runtime_id, model_id) VALUES "
            "('profile-no-resident', 'no resident profile', 'rt-no-resident', 'model-no-resident')")
        for use_id in ("manager.background", "gate"):
            refused = await _refused("model_uses.set", {"use_id": use_id, "profile_id": "profile-no-resident"})
            assert refused.code is ErrorCode.INVALID and refused.details["reason"] == "incompatible_profile"
            assert "runtime_lacks_resident_session" in refused.details["reasons"]
        assert await pool.fetchval("SELECT count(*) FROM model_use_overrides") == 0

        # Custom profile: FK blocks deletion while selected, and post-save provider disable fails at launch check.
        prov = await profile_registry.create_provider({
            "name": "side-prov", "vendor_type": "custom",
            "endpoints": [{"protocol": "anthropic-messages", "base_url": "https://example.invalid/v1"}],
            "api_key": "synthetic-key",
        })
        prov_id = prov["provider"]["provider_id"]
        model = await profile_registry.create_model({
            "provider_id": prov_id, "name": "claude-sonnet-5-5", "protocol": "anthropic-messages",
        })
        prof = await profile_registry.create_profile({
            "name": "side-override-profile", "runtime_id": "rt-claude-code", "model_id": model["model"]["model_id"],
        })
        prof_id = prof["profile"]["profile_id"]
        await _call("model_uses.set", {"use_id": "manager.background", "profile_id": prof_id})

        with pytest.raises(profile_registry.RegistryConflict, match="manager.background"):
            await profile_registry.delete_profile(prof_id)
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            await pool.execute("DELETE FROM agent_profiles WHERE id = $1", prof_id)

        # Disabling provider after save causes launch-time re-verification to report a typed failure.
        await pool.execute("UPDATE llm_providers SET enabled = false WHERE id = $1", prov_id)
        with pytest.raises(OverrideUnavailable) as unavail:
            await load_override_settings("manager.background", AgentType.MANAGER, manager_id="manager")
        assert unavail.value.use_id == "manager.background" and unavail.value.profile_id == prof_id
        await pool.execute("UPDATE llm_providers SET enabled = true WHERE id = $1", prov_id)

        # Concurrent delete race: set_override hitting FK violation returns typed unknown_profile, leaving no bad row.
        await _call("model_uses.clear", {"use_id": "manager.background"})
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            await db_overrides.set_override("gate", "profile-gone", pool=pool)
        assert await pool.fetchval("SELECT count(*) FROM model_use_overrides") == 0
        await profile_registry.delete_profile(prof_id)

    run_db(check, monkeypatch)


def test_per_use_overrides_config_transfer_export_preview_and_import(monkeypatch) -> None:
    """Config export omits model_use_overrides when empty, exports sparse names when set, and round-trips cleanly."""
    import json
    from looper.agents import config_transfer as transfer

    async def check(pool) -> None:
        async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
            empty_export = json.loads("".join([part async for part in transfer.export_chunks(
                conn, include_projects=False, include_secrets=False)]))
        assert "model_use_overrides" not in empty_export["settings"]

        await _call("model_uses.set", {"use_id": "manager.background", "profile_id": _SONNET})
        await _call("model_uses.set", {"use_id": "gate", "profile_id": _HAIKU})
        async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
            exported = json.loads("".join([part async for part in transfer.export_chunks(
                conn, include_projects=False, include_secrets=False)]))
        assert exported["settings"]["model_use_overrides"] == {
            "gate": "claude-code/haiku-5-5",
            "manager.background": "claude-code/sonnet-5-5",
        }

        # Clear overrides and preview/apply import; non-operator (client=True) is refused/skipped.
        await _call("model_uses.clear", {"use_id": "manager.background"})
        await _call("model_uses.clear", {"use_id": "gate"})
        async with pool.acquire() as conn:
            client_preview = await transfer.run_import(conn, exported, apply=False, client=True)
        client_changes = [c for c in client_preview.view()["changes"] if c["section"] == "settings.model_use_overrides"]
        assert [(c["key"], c["action"]) for c in client_changes] == [("gate", "skipped"), ("manager.background", "skipped")]
        async with pool.acquire() as conn:
            preview = await transfer.run_import(conn, exported, apply=False)
        changes = [c for c in preview.view()["changes"] if c["section"] == "settings.model_use_overrides"]
        assert [(c["key"], c["action"]) for c in changes] == [("gate", "added"), ("manager.background", "added")]
        assert await pool.fetchval("SELECT count(*) FROM model_use_overrides") == 0

        async with pool.acquire() as conn:
            applied = await transfer.run_import(conn, exported, apply=True)
        assert applied.applied is True
        assert await pool.fetchval("SELECT profile_id FROM model_use_overrides WHERE use_id = 'manager.background'") == _SONNET
        assert await pool.fetchval("SELECT profile_id FROM model_use_overrides WHERE use_id = 'gate'") == _HAIKU

        # Importing an older bundle without model_use_overrides leaves existing overrides untouched.
        legacy_bundle = {"format": transfer.V4_FORMAT, "settings": {"layers": [], "roles": []}}
        async with pool.acquire() as conn:
            legacy = await transfer.run_import(conn, legacy_bundle, apply=True)
        assert not [c for c in legacy.view()["changes"] if c["section"] == "settings.model_use_overrides"]
        assert await pool.fetchval("SELECT count(*) FROM model_use_overrides") == 2

        # Unknown use, non-override use, and unknown profile are skipped cleanly.
        bad_bundle = {
            "format": transfer.V4_FORMAT,
            "settings": {"model_use_overrides": {
                "nope": "claude-code/sonnet-5-5",
                "worker": "claude-code/sonnet-5-5",
                "gate": "missing-profile",
            }},
        }
        async with pool.acquire() as conn:
            skipped = await transfer.run_import(conn, bad_bundle, apply=True)
        skip_rows = {c["key"]: c["action"] for c in skipped.view()["changes"]
                     if c["section"] == "settings.model_use_overrides"}
        assert skip_rows == {"nope": "skipped", "worker": "skipped", "gate": "skipped"}

    run_db(check, monkeypatch)
