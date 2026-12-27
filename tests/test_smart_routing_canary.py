"""Unit tests for M3 Track B: RFC 0001-compliant smart_routing canary rollout, phase lock & boundary guards."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import (
    agent_settings,
    api_v1,
    fallback_policy,
    mobile_auth,
    smart_routing,
    smart_routing_engine,
)
from looper.agents.action_levels import ActionLevel
from looper.agents.ops import ErrorCode, PublicOpError
from looper.agents.v1_domains import smart_routing_and_eval as domain
from looper.db import agent_setting_layers, profile_registry as db_profiles, smart_routing_circuit as db_circuit
from looper.db import system_settings

PROF_FAST = "prof-fast-tier"
PROF_STD = "prof-std-tier"
PROF_DEEP = "prof-deep-tier"
PROF_BASE = "prof-baseline-strong"
PROF_PROJ_FAST = "prof-proj-fast"


def _fake_profile(profile_id: str, *, runtime_type: str = "claude-code", provider_id: str = "prov-a"):
    return SimpleNamespace(
        id=profile_id,
        name=profile_id,
        runtime=SimpleNamespace(type=runtime_type, name=runtime_type),
        provider=SimpleNamespace(id=provider_id, name=provider_id),
    )


def test_smart_routing_config_legacy_4_field_json_compatibility() -> None:
    legacy_json = json.dumps(
        {
            "enabled": True,
            "fast_profile_id": PROF_FAST,
            "standard_profile_id": PROF_STD,
            "deep_profile_id": PROF_DEEP,
        }
    )
    decoded = smart_routing._decode_config(legacy_json)
    assert decoded.enabled is True
    assert decoded.rollout_percent == 0
    assert decoded.fast_profile_id == PROF_FAST
    assert decoded.standard_profile_id == PROF_STD
    assert decoded.deep_profile_id == PROF_DEEP
    assert dict(decoded.project_opt_in) == {}
    assert decoded.phase_policy == smart_routing.PhasePolicy()
    assert decoded.circuit_breaker == smart_routing.CircuitBreakerConfig()


def test_smart_routing_config_validation_rejects_invalid_ranges_and_phase_overlap() -> None:
    with pytest.raises(smart_routing.SmartRoutingError):
        smart_routing.SmartRoutingConfig.from_mapping({"rollout_percent": 101})
    with pytest.raises(smart_routing.SmartRoutingError):
        smart_routing.SmartRoutingConfig.from_mapping({"rollout_percent": -1})
    with pytest.raises(smart_routing.SmartRoutingError):
        smart_routing.SmartRoutingConfig.from_mapping(
            {
                "phase_policy": {
                    "allow_fast_phases": ["read_code", "diagnosis"],
                    "lock_deep_phases": ["diagnosis"],
                }
            }
        )
    with pytest.raises(smart_routing.SmartRoutingError):
        smart_routing.SmartRoutingConfig.from_mapping(
            {"circuit_breaker": {"max_cost_inversion_ratio": 0.9}}
        )


def test_update_config_enforces_rfc0001_compatibility_check(monkeypatch: pytest.MonkeyPatch) -> None:
    store: dict[str, str] = {}

    async def fake_get_settings(keys, *, pool=None):
        return {k: store[k] for k in keys if k in store}

    async def fake_put_settings(values, *, pool=None):
        store.update(values)

    monkeypatch.setattr(system_settings, "get_settings", fake_get_settings)
    monkeypatch.setattr(system_settings, "put_settings", fake_put_settings)
    monkeypatch.setattr(
        db_profiles,
        "list_profiles",
        AsyncMock(
            return_value=[
                {"id": PROF_FAST, "runtime_id": "rt-bad", "provider": "p", "model": "m"},
            ]
        ),
    )
    monkeypatch.setattr(db_profiles, "api_keys_set", AsyncMock(return_value=set()))

    from looper.agents import model_uses

    monkeypatch.setattr(model_uses, "_parse_profile", lambda row: None)

    async def scenario() -> None:
        with pytest.raises(smart_routing.IncompatibleProfileError) as exc:
            await smart_routing.update_config(enabled=True, rollout_percent=20, fast_profile_id=PROF_FAST)
        assert exc.value.profile_id == PROF_FAST
        assert "binding_invalid" in exc.value.reasons
        assert smart_routing.SETTING_KEY not in store

    asyncio.run(scenario())


def test_canary_sticky_bucket_and_project_opt_in_precedence() -> None:
    b1 = smart_routing_engine.compute_canary_bucket("proj-a", "task-123", "worker")
    b2 = smart_routing_engine.compute_canary_bucket("proj-a", "task-123", "worker")
    assert 0 <= b1 < 100
    assert b1 == b2

    # Find one task_id inside 25% bucket and one outside 25% bucket.
    hit_task = next(
        f"task-{i}" for i in range(500)
        if smart_routing_engine.compute_canary_bucket("proj-a", f"task-{i}", "worker") < 25
    )
    miss_task = next(
        f"task-{i}" for i in range(500)
        if smart_routing_engine.compute_canary_bucket("proj-a", f"task-{i}", "worker") >= 25
    )

    cfg = smart_routing.SmartRoutingConfig(
        enabled=False,
        rollout_percent=0,
        fast_profile_id=PROF_FAST,
        deep_profile_id=PROF_DEEP,
        project_opt_in={
            "proj-a": smart_routing.ProjectRoutingOptIn(
                enabled=True,
                rollout_percent=25,
                fast_profile_id=PROF_PROJ_FAST,
            )
        },
    )

    # Non-opted-in project stays disabled.
    out_other = smart_routing_engine.evaluate_routing_sync(
        cfg,
        smart_routing_engine.RoutingContext(
            use_id="worker",
            text="show status",
            project_id="proj-b",
            task_id=hit_task,
            phase="read_code",
            is_readonly_query=True,
            fallback_profile_id=PROF_BASE,
        ),
    )
    assert out_other.routed is False
    assert out_other.reason == "disabled"
    assert out_other.profile_id == PROF_BASE

    # Opted-in project: bucket < 25 hits fast profile override.
    out_hit = smart_routing_engine.evaluate_routing_sync(
        cfg,
        smart_routing_engine.RoutingContext(
            use_id="worker",
            text="show status",
            project_id="proj-a",
            task_id=hit_task,
            phase="read_code",
            is_readonly_query=True,
            fallback_profile_id=PROF_BASE,
        ),
    )
    assert out_hit.routed is True
    assert out_hit.tier == "fast"
    assert out_hit.profile_id == PROF_PROJ_FAST
    assert out_hit.reason == "tier_match:fast"
    assert out_hit.bucket is not None and out_hit.bucket < 25

    # Opted-in project: bucket >= 25 stays on baseline as canary_holdout.
    out_miss = smart_routing_engine.evaluate_routing_sync(
        cfg,
        smart_routing_engine.RoutingContext(
            use_id="worker",
            text="show status",
            project_id="proj-a",
            task_id=miss_task,
            phase="read_code",
            is_readonly_query=True,
            fallback_profile_id=PROF_BASE,
        ),
    )
    assert out_miss.routed is False
    assert out_miss.reason == "canary_holdout"
    assert out_miss.profile_id == PROF_BASE


@pytest.mark.parametrize(
    "kwargs",
    [
        {"use_id": "planner", "phase": "read_code"},
        {"use_id": "reviewer", "phase": "read_code"},
        {"use_id": "gate", "phase": "read_code"},
        {"use_id": "advisor", "phase": "read_code"},
        {"use_id": "worker", "phase": "plan_decompose"},
        {"use_id": "worker", "phase": "diagnosis"},
        {"use_id": "worker", "phase": "final_review"},
        {"use_id": "worker", "phase": "security_or_migration"},
        {"use_id": "worker", "phase": "read_code", "prior_failures": 1},
        {"use_id": "worker", "phase": "read_code", "has_stack_trace": True},
    ],
)
def test_hard_deep_phase_lock_never_downgrades_to_fast(kwargs: dict) -> None:
    cfg = smart_routing.SmartRoutingConfig(
        enabled=True,
        rollout_percent=100,
        fast_profile_id=PROF_FAST,
        standard_profile_id=PROF_STD,
        deep_profile_id=PROF_DEEP,
    )
    outcome = smart_routing_engine.evaluate_routing_sync(
        cfg,
        smart_routing_engine.RoutingContext(
            text="show status",
            project_id="proj-lock",
            task_id="task-1",
            is_readonly_query=True,
            fallback_profile_id=PROF_BASE,
            **kwargs,
        ),
    )
    assert outcome.tier == "deep"
    assert outcome.reason == "phase_locked_deep"
    assert outcome.profile_id == PROF_DEEP
    assert outcome.profile_id != PROF_FAST


def test_non_fast_phase_does_not_downgrade_to_fast() -> None:
    cfg = smart_routing.SmartRoutingConfig(
        enabled=True,
        rollout_percent=100,
        fast_profile_id=PROF_FAST,
        standard_profile_id=PROF_STD,
        deep_profile_id=PROF_DEEP,
    )
    outcome = smart_routing_engine.evaluate_routing_sync(
        cfg,
        smart_routing_engine.RoutingContext(
            use_id="worker",
            text="show status",
            project_id="proj-1",
            task_id="task-1",
            phase="core_implementation",
            is_readonly_query=True,
            fallback_profile_id=PROF_BASE,
        ),
    )
    assert outcome.reason == "phase_not_fast_eligible"
    assert outcome.profile_id == PROF_STD
    assert outcome.profile_id != PROF_FAST


def test_resolve_smart_route_enforces_cross_runtime_fallback_refuse_and_emits_typed_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = smart_routing.SmartRoutingConfig(
        enabled=True,
        rollout_percent=100,
        fast_profile_id=PROF_FAST,
        deep_profile_id=PROF_DEEP,
    )
    base_profile = _fake_profile(PROF_BASE, runtime_type="claude-code", provider_id="prov-a")
    fast_same = _fake_profile(PROF_FAST, runtime_type="claude-code", provider_id="prov-a")
    fast_cross = _fake_profile(PROF_FAST, runtime_type="dsh", provider_id="prov-b")

    monkeypatch.setattr(db_circuit, "get_active_circuit", AsyncMock(return_value=None))
    monkeypatch.setattr(db_profiles, "get_profile", AsyncMock(return_value={"id": PROF_FAST}))
    monkeypatch.setattr(db_profiles, "api_keys_set", AsyncMock(return_value=set()))

    from looper.agents import model_uses

    monkeypatch.setattr(model_uses, "selection_incompatibilities", lambda *a, **kw: [])

    async def scenario() -> None:
        # 1. Cross-runtime refused when model_uses.cross_runtime_fallback == refuse.
        monkeypatch.setattr(model_uses, "_parse_profile", lambda row: fast_cross)
        monkeypatch.setattr(fallback_policy, "load", AsyncMock(return_value=fallback_policy.Mode.REFUSE))

        refused = await smart_routing_engine.resolve_smart_route(
            smart_routing_engine.RoutingContext(
                use_id="worker",
                text="show status",
                project_id="proj-1",
                task_id="task-1",
                phase="read_code",
                is_readonly_query=True,
                fallback_profile_id=PROF_BASE,
            ),
            config=cfg,
            baseline_profile=base_profile,
        )
        assert refused.routed is False
        assert refused.profile_id == PROF_BASE
        assert refused.reason == "cross_runtime_refused"
        assert refused.fallback_event is not None
        assert refused.fallback_event["event"] == fallback_policy.REFUSED_EVENT_KIND
        assert refused.fallback_event["code"] == fallback_policy.REFUSED
        assert refused.fallback_event["cross_runtime"] is True

        # 2. Same runtime & provider succeeds and emits explicit typed fallback_policy.event().
        monkeypatch.setattr(model_uses, "_parse_profile", lambda row: fast_same)
        allowed = await smart_routing_engine.resolve_smart_route(
            smart_routing_engine.RoutingContext(
                use_id="worker",
                text="show status",
                project_id="proj-1",
                task_id="task-1",
                phase="read_code",
                is_readonly_query=True,
                fallback_profile_id=PROF_BASE,
            ),
            config=cfg,
            baseline_profile=base_profile,
        )
        assert allowed.routed is True
        assert allowed.profile_id == PROF_FAST
        assert allowed.fallback_event is not None
        assert allowed.fallback_event["event"] == fallback_policy.EVENT_KIND
        assert allowed.fallback_event["cross_runtime"] is False
        assert allowed.fallback_event["from"]["profile_id"] == PROF_BASE
        assert allowed.fallback_event["to"]["profile_id"] == PROF_FAST

    asyncio.run(scenario())


def test_load_agent_settings_default_off_zero_regression(monkeypatch: pytest.MonkeyPatch) -> None:
    """When smart_routing is disabled (default), load_agent_settings keeps baseline profile untouched."""
    monkeypatch.setattr(agent_setting_layers, "list_layers", AsyncMock(return_value=[]))
    monkeypatch.setattr(db_profiles, "get_profile", AsyncMock(return_value=None))
    monkeypatch.setattr(system_settings, "get_settings", AsyncMock(return_value={}))
    monkeypatch.setattr(
        agent_settings,
        "_check_profile_settings",
        AsyncMock(side_effect=lambda s, role, **kw: s),
    )

    async def scenario() -> None:
        res = await agent_settings.load_agent_settings(
            agent_settings.AgentType.WORKER,
            project_id="proj-1",
            task_id="task-1",
            routing_phase="read_code",
            routing_text="show status",
            routing_is_readonly=True,
        )
        assert res.profile.id == agent_settings.BUILTIN_PROFILE.id
        assert res.profile_chosen_by is None

    asyncio.run(scenario())


def test_v1_track_b_operations_registered_and_mobile_auth_enforced() -> None:
    expected = {
        "smart_routing.circuits_list": "read",
        "smart_routing.circuit_reset": "write",
        "smart_routing.evaluate_circuits": "write",
    }
    op_by_id = {op.operation_id: op for op in api_v1.operations() if op.operation_id in expected}
    assert set(op_by_id) == set(expected)
    for op_id, expected_risk in expected.items():
        op = op_by_id[op_id]
        assert op.operator_only is True
        assert op.level is ActionLevel.INSIDE
        assert op.risk == expected_risk
        assert mobile_auth.is_read_only_allowed(op) is (expected_risk == "read")


def test_v1_preview_supports_canary_and_phase_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    store: dict[str, str] = {}

    async def fake_get_settings(keys, *, pool=None):
        return {k: store[k] for k in keys if k in store}

    async def fake_put_settings(values, *, pool=None):
        store.update(values)

    monkeypatch.setattr(system_settings, "get_settings", fake_get_settings)
    monkeypatch.setattr(system_settings, "put_settings", fake_put_settings)
    monkeypatch.setattr(
        db_profiles,
        "list_profiles",
        AsyncMock(return_value=[{"id": PROF_FAST}, {"id": PROF_STD}, {"id": PROF_DEEP}]),
    )
    monkeypatch.setattr(db_circuit, "get_active_circuit", AsyncMock(return_value=None))

    op_by_id = {op.operation_id: op for op in api_v1.operations()}
    fake_server = SimpleNamespace()

    async def scenario() -> None:
        updated = await domain.run(
            fake_server,
            op_by_id["smart_routing.update"],
            {
                "enabled": True,
                "rollout_percent": 100,
                "fast_profile_id": PROF_FAST,
                "standard_profile_id": PROF_STD,
                "deep_profile_id": PROF_DEEP,
            },
            api_v1.OPERATOR,
            {},
        )
        assert updated["rollout_percent"] == 100
        api_v1.validate_arguments(op_by_id["smart_routing.update"].result, updated)

        preview_fast = await domain.run(
            fake_server,
            op_by_id["smart_routing.preview"],
            {
                "text": "show status",
                "is_readonly_query": True,
                "project_id": "proj-1",
                "task_id": "task-1",
                "use_id": "worker",
                "phase": "read_code",
                "fallback_profile_id": PROF_BASE,
            },
            api_v1.OPERATOR,
            {},
        )
        assert preview_fast["resolution"]["routed"] is True
        assert preview_fast["resolution"]["profile_id"] == PROF_FAST
        assert preview_fast["resolution"]["circuit_state"] == "closed"
        api_v1.validate_arguments(op_by_id["smart_routing.preview"].result, preview_fast)

        preview_locked = await domain.run(
            fake_server,
            op_by_id["smart_routing.preview"],
            {
                "text": "show status",
                "is_readonly_query": True,
                "project_id": "proj-1",
                "task_id": "task-1",
                "use_id": "worker",
                "phase": "diagnosis",
                "fallback_profile_id": PROF_BASE,
            },
            api_v1.OPERATOR,
            {},
        )
        assert preview_locked["resolution"]["reason"] == "phase_locked_deep"
        assert preview_locked["resolution"]["profile_id"] == PROF_DEEP
        api_v1.validate_arguments(op_by_id["smart_routing.preview"].result, preview_locked)

        # Reject invalid reset target state via API.
        with pytest.raises(PublicOpError) as bad_reset:
            await domain.run(
                fake_server,
                op_by_id["smart_routing.circuit_reset"],
                {"break_id": "rcb_0123456789ab", "target_state": "open"},
                api_v1.OPERATOR,
                {},
            )
        assert bad_reset.value.code is ErrorCode.INVALID

    asyncio.run(scenario())
