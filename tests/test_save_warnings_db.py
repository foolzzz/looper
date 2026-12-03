"""Typed save warnings for an unpriced binding, and the operator-only ``declared_free`` declaration.

A profile whose model has no full provider price still saves: the answer carries a typed
``save_warnings`` entry naming the price-checked uses whose capped launch would refuse it, while a
priced (or explicitly free) model answers without one. Declaring a model self-hosted and free is an
explicit operator choice at every write entry point.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from looper.agents import agent_settings, api_v1, profile_registry
from looper.agents.model_uses import PRICE_CHECKED_USE_IDS
from looper.agents.ops import API_CHANNEL, Call, ErrorCode, OpError, Turn
from looper.agents.ops.config import _models
from looper.agents.v1_domains import global_settings, model_uses as model_uses_api
from looper.agents.v1_domains import models as models_api
from looper.agents.v1_domains import profiles as profiles_api
from tests import subscription_support as stream
from tests.db_support import run_db

_SONNET = "agent-claude-code-sonnet-5-5"
_CLIENT = api_v1.Principal("client", "client-1", "synthetic client")
_MODEL_USE_OP = {op.operation_id: op for op in model_uses_api.OPERATIONS}
_PROFILE_OP = {op.operation_id: op for op in profiles_api.OPERATIONS}
_NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)

_PROCESSOR_USES = sorted([
    "processor.extraction", "processor.intent_recognition",
    "processor.leads_backfill", "processor.subscription"])


def _wire(value):
    """The payload as it crosses the HTTP boundary: JSON encoding turns in-process enums (e.g. ModelPath) into the
    plain strings the transport schema validates, so domain DTOs are checked in their serialized form."""
    return json.loads(json.dumps(value))


async def _provider(pool, *, name: str = "unpriced account", key: str | None = "stored-key") -> str:
    provider = await profile_registry.create_provider({
        "name": name, "vendor_type": "custom",
        "endpoints": [{"protocol": "anthropic-messages", "base_url": "https://example.invalid/anthropic"}],
        "api_key": key,
    })
    return provider["provider"]["provider_id"]


async def _model(pool, provider_id: str, *, name: str = "self-hosted-unpriced",
                 declared_free: bool | None = None, operator: bool = False) -> str:
    body = {"provider_id": provider_id, "name": name, "protocol": "anthropic-messages"}
    if declared_free is not None:
        body["declared_free"] = declared_free
    model = await profile_registry.create_model(body, operator=operator)
    return model["model"]["model_id"]


async def _profile(pool, model_id: str, *, name: str = "unpriced profile") -> str:
    profile = await profile_registry.create_profile(
        {"name": name, "runtime_id": "rt-claude-code", "model_id": model_id})
    return profile["profile"]["profile_id"]


async def _unpriced_binding(pool) -> str:
    provider_id = await _provider(pool)
    model_id = await _model(pool, provider_id)
    return await _profile(pool, model_id)


async def _call(name: str, arguments: dict, principal=api_v1.OPERATOR):
    operation = _MODEL_USE_OP[name]
    await model_uses_api.impact(None, operation, arguments, principal, {})
    return await model_uses_api.run(None, operation, arguments, principal, {})


async def _confirmed_subscription(pool, schedule_id: str) -> None:
    await stream.source(pool, f"src-{schedule_id}")
    await pool.execute("INSERT INTO projects (id, name) VALUES ('p-synthetic', 'Synthetic') ON CONFLICT DO NOTHING")
    await pool.execute(
        "INSERT INTO schedules (id, project_id, name, cron, timezone, requirement, kind) "
        "VALUES ($1, 'p-synthetic', $1, '*/5 * * * *', 'UTC', 'Read', 'subscription')", schedule_id)
    await pool.execute(
        "INSERT INTO subscriptions (schedule_id, source_id, chat_kinds, sender_kinds, max_age_minutes, max_events, "
        "text_max_chars, output_kind, target_confirmed_at, target_confirmed_version, check_items) "
        "VALUES ($1, $2, '{p2p}', '{user}', 180, 500, 200, 'push', $3, 'synthetic-version', false)",
        schedule_id, f"src-{schedule_id}", _NOW)


def test_model_uses_set_saves_an_unpriced_binding_with_a_typed_warning(monkeypatch) -> None:
    async def check(pool) -> None:
        unpriced = await _unpriced_binding(pool)
        # A processor use: the warning names every settable use sharing the processor role layer.
        body = await _call("model_uses.set", {"use_id": "processor.extraction", "profile_id": unpriced})
        assert body["status"] == "applied"
        assert body["save_warnings"] == [{"reason": "price_blocks_cap", "use_ids": _PROCESSOR_USES}]
        assert api_v1.validate_arguments(_MODEL_USE_OP["model_uses.set"].result, body) == body
        # A single-purpose role names only its own use.
        explorer = await _call("model_uses.set", {"use_id": "explorer", "profile_id": unpriced})
        assert explorer["save_warnings"] == [{"reason": "price_blocks_cap", "use_ids": ["explorer"]}]
        # A role whose launch is never price-checked gets no warning at all.
        worker = await _call("model_uses.set", {"use_id": "worker", "profile_id": unpriced})
        assert "save_warnings" not in worker
        # Clearing writes nothing new, so it never warns.
        cleared = await _call("model_uses.clear", {"use_id": "explorer"})
        assert "save_warnings" not in cleared
        # A built-in priced profile saves without a warning, and the result schema still validates.
        priced = await _call("model_uses.set", {"use_id": "explorer", "profile_id": _SONNET})
        assert "save_warnings" not in priced
        assert api_v1.validate_arguments(_MODEL_USE_OP["model_uses.set"].result, priced) == priced

    run_db(check, monkeypatch)


def test_a_needs_acknowledgement_answer_carries_no_warning_then_the_applied_one_does(monkeypatch) -> None:
    async def check(pool) -> None:
        unpriced = await _unpriced_binding(pool)
        await _confirmed_subscription(pool, "sub-warning")
        arguments = {"use_id": "processor.extraction", "profile_id": unpriced}
        waiting = await _call("model_uses.set", arguments)
        # Nothing is written yet, so no save warning is promised.
        assert waiting["status"] == "needs_acknowledgement" and "save_warnings" not in waiting
        applied = await _call("model_uses.set", {**arguments, "acknowledge_invalidation": True})
        assert applied["status"] == "applied"
        assert applied["save_warnings"] == [{"reason": "price_blocks_cap", "use_ids": _PROCESSOR_USES}]

    run_db(check, monkeypatch)


def test_profile_create_and_update_answer_with_the_typed_warning(monkeypatch) -> None:
    async def check(pool) -> None:
        provider_id = await _provider(pool, name="warning account")
        unpriced_model = await _model(pool, provider_id, name="unpriced-warning")
        created = await profile_registry.create_profile(
            {"name": "warned profile", "runtime_id": "rt-claude-code", "model_id": unpriced_model})
        profile_id = created["profile"]["profile_id"]
        expected = [{"reason": "price_blocks_cap", "use_ids": sorted(PRICE_CHECKED_USE_IDS)}]
        assert created["save_warnings"] == expected
        schema = _PROFILE_OP["profiles.create"].result
        assert api_v1.validate_arguments(schema, _wire(created)) == _wire(created)
        updated = await profile_registry.update_profile(profile_id, {"name": "warned profile renamed"})
        assert updated["save_warnings"] == expected
        # A priced model leaves the answer without a warning (an empty list, still schema-valid).
        priced_model = await _model(pool, provider_id, name="claude-haiku-4-5-20251001")
        switched = await profile_registry.update_profile(profile_id, {"model_id": priced_model})
        assert switched["save_warnings"] == []
        assert api_v1.validate_arguments(schema, _wire(switched)) == _wire(switched)

    run_db(check, monkeypatch)


def test_update_role_answers_the_warning_only_for_price_checked_roles(monkeypatch) -> None:
    async def check(pool) -> None:
        unpriced = await _unpriced_binding(pool)
        view = await agent_settings.update_role("explorer", {"profile_id": unpriced})
        assert view["save_warnings"] == [{"reason": "price_blocks_cap", "use_ids": ["explorer"]}]
        operation = next(op for op in global_settings.OPERATIONS
                         if op.operation_id == "agent_settings.update_role")
        assert api_v1.validate_arguments(operation.result, view) == view
        worker_view = await agent_settings.update_role("worker", {"profile_id": unpriced})
        assert "save_warnings" not in worker_view
        assert api_v1.validate_arguments(operation.result, worker_view) == worker_view

    run_db(check, monkeypatch)


def test_declared_free_refusals_are_typed_per_principal_and_omission_is_untouched(monkeypatch) -> None:
    async def check(pool) -> None:
        provider_id = await _provider(pool, name="free account")
        # The registry refuses the flag unless the call proves it is the operator at the console.
        for call in (
            lambda: profile_registry.create_model(
                {"provider_id": provider_id, "name": "free-a", "protocol": "anthropic-messages",
                 "declared_free": True}),
            lambda: profile_registry.add_models(provider_id, [
                {"name": "free-b", "protocol": "anthropic-messages", "declared_free": True}]),
        ):
            with pytest.raises(profile_registry.RegistryError) as caught:
                await call()
            assert caught.value.field == "declared_free" and caught.value.code == "operator_only"
        # Omitting the flag is unaffected: a non-operator write stays byte-identical to before the feature.
        plain = await profile_registry.create_model(
            {"provider_id": provider_id, "name": "plain", "protocol": "anthropic-messages"})
        assert plain["model"]["declared_free"] is False
        await profile_registry.update_model(plain["model"]["model_id"], {"context_window": 128})
        # The same flag from the operator's own call is accepted and read back.
        free = await profile_registry.create_model(
            {"provider_id": provider_id, "name": "free-c", "protocol": "anthropic-messages",
             "declared_free": True}, operator=True)
        model_id = free["model"]["model_id"]
        assert free["model"]["declared_free"] is True
        await profile_registry.update_model(model_id, {"declared_free": False}, operator=True)
        # A non-operator update that names the flag is refused even when nothing else changes.
        with pytest.raises(profile_registry.RegistryError) as caught:
            await profile_registry.update_model(model_id, {"declared_free": True})
        assert caught.value.field == "declared_free" and caught.value.code == "operator_only"
        # The v1 bulk entry point maps its principal to the same operator flag.
        operation = next(op for op in models_api.OPERATIONS if op.operation_id == "models.add_many")
        arguments = {"provider_id": provider_id,
                     "models": [{"name": "free-d", "protocol": "anthropic-messages", "declared_free": True}]}
        with pytest.raises(OpError) as caught:
            await models_api.run(None, operation, arguments, _CLIENT, {})
        assert caught.value.code is ErrorCode.INVALID
        assert caught.value.details == {"reason": "operator_only"}
        answer = await models_api.run(None, operation, arguments, api_v1.OPERATOR, {})
        assert answer["models"][0]["declared_free"] is True

    run_db(check, monkeypatch)


def test_the_manager_tool_and_api_client_turns_cannot_set_declared_free(monkeypatch) -> None:
    async def check(pool) -> None:
        provider_id = await _provider(pool, name="turn account")
        arguments = {"action": "create", "provider": provider_id, "name": "turn-free",
                     "protocol": "anthropic-messages", "declared_free": True}
        # A model-driven Manager tool call runs on a chat channel.
        manager_turn = Turn(channel="lark", chat="oc_1", message_id="m1")
        with pytest.raises(OpError) as caught:
            await _models(Call(arguments, manager_turn, None))
        assert caught.value.code is ErrorCode.INVALID
        assert caught.value.field == "declared_free"
        assert caught.value.details == {"reason": "operator_only"}
        # An API client turn is on the api channel but carries a client id.
        client_turn = Turn(channel=API_CHANNEL, chat="client-session", client_id="client-1")
        with pytest.raises(OpError) as caught:
            await _models(Call(arguments, client_turn, None))
        assert caught.value.details == {"reason": "operator_only"}
        # The operator's console transport (api channel, no client) is the one allowed path.
        console_turn = Turn(channel=API_CHANNEL, chat=None, client_id=None)
        answer = await _models(Call(arguments, console_turn, None))
        assert answer["model"]["declared_free"] is True
        # The same console call without the flag would have worked anyway: the guard keys on presence.
        plain = {key: value for key, value in arguments.items() if key != "declared_free"}
        plain["name"] = "turn-plain"
        answer = await _models(Call(plain, manager_turn, None))
        assert answer["model"]["declared_free"] is False

    run_db(check, monkeypatch)


def test_declared_free_prices_zero_lifts_the_cap_and_removes_the_warning(monkeypatch) -> None:
    from looper.agents.llmrec.gateway import price_blocks_cap
    from looper.agents.model_uses import _parse_profile, price_cap_warning
    from looper.db import profile_registry as db

    async def check(pool) -> None:
        provider_id = await _provider(pool, name="zero account")
        model_id = await _model(pool, provider_id, name="self-hosted-zero",
                                declared_free=True, operator=True)
        view = await profile_registry.get_model(model_id)
        assert view["model"]["declared_free"] is True
        assert all(price == {"override": None, "effective": 0.0, "source": "declared_free"}
                   for price in view["model"]["prices"].values())
        assert not view["warnings"]
        profile_id = await _profile(pool, model_id, name="free profile")
        row = await db.get_profile(profile_id)
        profile = _parse_profile(row)
        assert price_blocks_cap(profile) is False
        assert price_cap_warning(profile, sorted(PRICE_CHECKED_USE_IDS)) == []
        answer = await profile_registry.update_profile(profile_id, {"name": "free profile renamed"})
        assert answer["save_warnings"] == []
        # Reverting the declaration brings the unpriced warning back.
        await profile_registry.update_model(model_id, {"declared_free": False}, operator=True)
        row = await db.get_profile(profile_id)
        assert price_blocks_cap(_parse_profile(row)) is True

    run_db(check, monkeypatch)
