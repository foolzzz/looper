"""Tests for M3 Track B anti-cost-inversion circuit breaker (pure logic, mock DB, and optional PG integration)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import api_v1, smart_routing, smart_routing_circuit, smart_routing_engine
from looper.agents.ops import ErrorCode, PublicOpError
from looper.agents.v1_domains import smart_routing_and_eval as domain
from looper.db import profile_registry as db_profiles
from looper.db import smart_routing_circuit as db_circuit
from looper.db import system_settings

PROF_FAST = "prof-fast"
PROF_DEEP = "prof-deep"
PROF_BASE = "prof-base"


# ---------------------------------------------------------------------------
# 1. Pure signal evaluation: retry regression, first-pass drop, cost inversion
# ---------------------------------------------------------------------------


def test_circuit_breaker_sample_gate_blocks_premature_trip() -> None:
    policy = smart_routing.CircuitBreakerConfig(min_samples=10)
    routed = smart_routing_circuit.GroupMetrics(
        sample_size=5,
        retry_rate=0.90,
        first_pass_rate=0.10,
        mean_cost_usd=2.0,
        cost_status="known",
        top_rework_task_ids=("task-1",),
    )
    baseline = smart_routing_circuit.GroupMetrics(
        sample_size=12,
        retry_rate=0.05,
        first_pass_rate=0.95,
        mean_cost_usd=0.5,
        cost_status="known",
    )
    verdict = smart_routing_circuit.evaluate_circuit_signals(routed, baseline, policy)
    assert verdict.should_trip is False
    assert "insufficient_samples" in verdict.detail


def test_circuit_breaker_trips_on_cost_inversion_and_captures_top3_leads() -> None:
    policy = smart_routing.CircuitBreakerConfig(
        min_samples=10,
        max_cost_inversion_ratio=1.05,
        max_retry_rate_delta=0.10,
    )
    routed = smart_routing_circuit.GroupMetrics(
        sample_size=15,
        retry_rate=0.18,
        first_pass_rate=0.82,
        mean_cost_usd=1.10,
        cost_status="known",
        top_rework_task_ids=("task-r1", "task-r2", "task-r3", "task-r4"),
    )
    baseline = smart_routing_circuit.GroupMetrics(
        sample_size=15,
        retry_rate=0.12,
        first_pass_rate=0.88,
        mean_cost_usd=1.00,
        cost_status="known",
    )
    verdict = smart_routing_circuit.evaluate_circuit_signals(routed, baseline, policy)
    assert verdict.should_trip is True
    assert verdict.trigger_reason == "cost_inversion"
    assert verdict.cost_ratio == pytest.approx(1.10)
    assert verdict.sample_task_ids == ("task-r1", "task-r2", "task-r3")


def test_circuit_breaker_never_treats_unknown_cost_as_zero() -> None:
    policy = smart_routing.CircuitBreakerConfig(
        min_samples=10,
        max_retry_rate_delta=0.10,
        max_first_pass_drop=0.10,
        max_cost_inversion_ratio=1.05,
    )
    routed = smart_routing_circuit.GroupMetrics(
        sample_size=12,
        retry_rate=0.10,
        first_pass_rate=0.90,
        mean_cost_usd=None,
        cost_status="unknown",
    )
    baseline = smart_routing_circuit.GroupMetrics(
        sample_size=12,
        retry_rate=0.10,
        first_pass_rate=0.90,
        mean_cost_usd=1.00,
        cost_status="known",
    )
    verdict = smart_routing_circuit.evaluate_circuit_signals(routed, baseline, policy)
    assert verdict.should_trip is False
    assert verdict.cost_ratio is None
    assert verdict.detail == "healthy"


def test_circuit_breaker_trips_on_retry_rate_regression_and_first_pass_drop() -> None:
    policy = smart_routing.CircuitBreakerConfig(
        min_samples=10,
        max_retry_rate_delta=0.10,
        max_first_pass_drop=0.10,
    )
    # Retry rate +12% -> trips retry_rate_regression.
    verdict_retry = smart_routing_circuit.evaluate_circuit_signals(
        smart_routing_circuit.GroupMetrics(
            sample_size=20,
            retry_rate=0.22,
            first_pass_rate=0.82,
            mean_cost_usd=0.60,
            cost_status="known",
            top_rework_task_ids=("t-retry-1", "t-retry-2"),
        ),
        smart_routing_circuit.GroupMetrics(
            sample_size=20,
            retry_rate=0.10,
            first_pass_rate=0.88,
            mean_cost_usd=1.00,
            cost_status="known",
        ),
        policy,
    )
    assert verdict_retry.should_trip is True
    assert verdict_retry.trigger_reason == "retry_rate_regression"
    assert verdict_retry.sample_task_ids == ("t-retry-1", "t-retry-2")

    # First-pass drop 15% (with retry delta within limit) -> trips first_pass_drop.
    verdict_fp = smart_routing_circuit.evaluate_circuit_signals(
        smart_routing_circuit.GroupMetrics(
            sample_size=20,
            retry_rate=0.15,
            first_pass_rate=0.70,
            mean_cost_usd=0.60,
            cost_status="known",
            top_rework_task_ids=("t-fp-1",),
        ),
        smart_routing_circuit.GroupMetrics(
            sample_size=20,
            retry_rate=0.10,
            first_pass_rate=0.85,
            mean_cost_usd=1.00,
            cost_status="known",
        ),
        policy,
    )
    assert verdict_fp.should_trip is True
    assert verdict_fp.trigger_reason == "first_pass_drop"


# ---------------------------------------------------------------------------
# 2. Enforcement: open blocks even after cooldown; half_open probes at 5%
# ---------------------------------------------------------------------------


def test_open_circuit_blocks_even_after_cooldown_and_half_open_caps_at_5_percent() -> None:
    past = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    open_rec = {"state": "open", "cooldown_until": past}
    status_open = smart_routing_circuit.circuit_runtime_status(open_rec)
    assert status_open["blocking"] is True
    assert status_open["cooldown_elapsed"] is True

    cfg = smart_routing.SmartRoutingConfig(
        enabled=True,
        rollout_percent=100,
        fast_profile_id=PROF_FAST,
        deep_profile_id=PROF_DEEP,
    )
    blocked = smart_routing_engine.evaluate_routing_sync(
        cfg,
        smart_routing_engine.RoutingContext(
            use_id="worker",
            text="show status",
            project_id="proj-1",
            task_id="task-1",
            phase="read_code",
            is_readonly_query=True,
            fallback_profile_id=PROF_BASE,
        ),
        active_circuit=open_rec,
    )
    assert blocked.routed is False
    assert blocked.tier == "deep"
    assert blocked.profile_id == PROF_DEEP
    assert blocked.reason == "circuit_breaker_open"

    # half_open caps effective rollout to 5%.
    half_open_rec = {"state": "half_open", "cooldown_until": past}
    probe_hit_task = next(
        f"task-{i}" for i in range(500)
        if smart_routing_engine.compute_canary_bucket("proj-1", f"task-{i}", "worker") < 5
    )
    probe_miss_task = next(
        f"task-{i}" for i in range(500)
        if 5 <= smart_routing_engine.compute_canary_bucket("proj-1", f"task-{i}", "worker") < 50
    )

    hit_out = smart_routing_engine.evaluate_routing_sync(
        cfg,
        smart_routing_engine.RoutingContext(
            use_id="worker",
            text="show status",
            project_id="proj-1",
            task_id=probe_hit_task,
            phase="read_code",
            is_readonly_query=True,
            fallback_profile_id=PROF_BASE,
        ),
        active_circuit=half_open_rec,
    )
    assert hit_out.routed is True
    assert hit_out.profile_id == PROF_FAST
    assert hit_out.effective_rollout_percent == 5
    assert hit_out.circuit_state == "half_open"

    miss_out = smart_routing_engine.evaluate_routing_sync(
        cfg,
        smart_routing_engine.RoutingContext(
            use_id="worker",
            text="show status",
            project_id="proj-1",
            task_id=probe_miss_task,
            phase="read_code",
            is_readonly_query=True,
            fallback_profile_id=PROF_BASE,
        ),
        active_circuit=half_open_rec,
    )
    assert miss_out.routed is False
    assert miss_out.reason == "canary_holdout"
    assert miss_out.effective_rollout_percent == 5


# ---------------------------------------------------------------------------
# 3. End-to-end v1 API trip -> list -> half_open -> closed reset (Mock DB)
# ---------------------------------------------------------------------------


def test_v1_circuit_lifecycle_trip_list_half_open_and_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    store: dict[str, str] = {}
    circuits_store: dict[str, dict] = {}

    async def fake_get_settings(keys, *, pool=None):
        return {k: store[k] for k in keys if k in store}

    async def fake_put_settings(values, *, pool=None):
        store.update(values)

    async def fake_open_circuit(**kwargs):
        now = datetime.now(timezone.utc)
        rec = {
            "break_id": "rcb_aabbccddeeff",
            "project_id": db_circuit.normalize_project_scope(kwargs.get("project_id")),
            "use_id": kwargs["use_id"],
            "state": "open",
            "from_profile_id": kwargs["from_profile_id"],
            "fallback_profile_id": kwargs["fallback_profile_id"],
            "trigger_reason": kwargs["trigger_reason"],
            "window_days": kwargs["window_days"],
            "sample_size": kwargs["sample_size"],
            "routed_retry_rate": kwargs.get("routed_retry_rate"),
            "baseline_retry_rate": kwargs.get("baseline_retry_rate"),
            "routed_mean_cost_usd": kwargs.get("routed_mean_cost_usd"),
            "baseline_mean_cost_usd": kwargs.get("baseline_mean_cost_usd"),
            "sample_task_ids": list(kwargs.get("sample_task_ids") or ()),
            "eval_lead_status": "pending",
            "opened_at": now.isoformat(),
            "cooldown_until": (now + timedelta(hours=kwargs.get("cooldown_hours", 24))).isoformat(),
            "reset_at": None,
            "reset_by": None,
            "reset_reason": "",
            "updated_at": now.isoformat(),
        }
        circuits_store[rec["break_id"]] = rec
        return dict(rec)

    async def fake_list_circuits(**kwargs):
        items = list(circuits_store.values())
        if kwargs.get("state"):
            items = [i for i in items if i["state"] == kwargs["state"]]
        return [dict(i) for i in items]

    async def fake_reset_circuit(break_id, *, target_state="closed", reset_by="operator", reset_reason="", pool=None):
        rec = circuits_store.get(break_id)
        if rec is None:
            return None
        now = datetime.now(timezone.utc).isoformat()
        rec["state"] = target_state
        rec["reset_at"] = now if target_state == "closed" else None
        rec["reset_by"] = reset_by
        rec["reset_reason"] = reset_reason
        rec["updated_at"] = now
        return dict(rec)

    monkeypatch.setattr(system_settings, "get_settings", fake_get_settings)
    monkeypatch.setattr(system_settings, "put_settings", fake_put_settings)
    monkeypatch.setattr(
        db_profiles,
        "list_profiles",
        AsyncMock(return_value=[{"id": PROF_FAST}, {"id": PROF_DEEP}]),
    )
    monkeypatch.setattr(db_profiles, "get_profile", AsyncMock(return_value=None))
    monkeypatch.setattr(db_circuit, "open_circuit", fake_open_circuit)
    monkeypatch.setattr(db_circuit, "list_circuits", fake_list_circuits)
    monkeypatch.setattr(db_circuit, "reset_circuit", fake_reset_circuit)

    op_by_id = {op.operation_id: op for op in api_v1.operations()}
    fake_server = SimpleNamespace()

    async def scenario() -> None:
        await domain.run(
            fake_server,
            op_by_id["smart_routing.update"],
            {
                "enabled": True,
                "rollout_percent": 50,
                "fast_profile_id": PROF_FAST,
                "deep_profile_id": PROF_DEEP,
            },
            api_v1.OPERATOR,
            {},
        )

        # Trip via evaluate_circuits with cost inversion signals.
        eval_res = await domain.run(
            fake_server,
            op_by_id["smart_routing.evaluate_circuits"],
            {
                "project_id": "proj-1",
                "use_id": "worker",
                "dry_run": False,
                "routed_signals": {
                    "sample_size": 12,
                    "retry_rate": 0.25,
                    "first_pass_rate": 0.75,
                    "mean_cost_usd": 1.20,
                    "cost_status": "known",
                    "top_rework_task_ids": ["task-bad-1", "task-bad-2"],
                },
                "baseline_signals": {
                    "sample_size": 12,
                    "retry_rate": 0.10,
                    "first_pass_rate": 0.90,
                    "mean_cost_usd": 1.00,
                    "cost_status": "known",
                },
            },
            api_v1.OPERATOR,
            {},
        )
        assert eval_res["evaluation"]["should_trip"] is True
        assert eval_res["evaluation"]["trigger_reason"] == "cost_inversion"
        assert eval_res["circuit"] is not None
        assert eval_res["circuit"]["state"] == "open"
        assert eval_res["circuit"]["sample_task_ids"] == ["task-bad-1", "task-bad-2"]
        api_v1.validate_arguments(op_by_id["smart_routing.evaluate_circuits"].result, eval_res)

        # List open circuits.
        listed = await domain.run(
            fake_server,
            op_by_id["smart_routing.circuits_list"],
            {"state": "open"},
            api_v1.OPERATOR,
            {},
        )
        assert listed["total"] == 1
        api_v1.validate_arguments(op_by_id["smart_routing.circuits_list"].result, listed)

        # Move to half_open (5% probe).
        half = await domain.run(
            fake_server,
            op_by_id["smart_routing.circuit_reset"],
            {"break_id": "rcb_aabbccddeeff", "target_state": "half_open", "reason": "probe after prompt fix"},
            api_v1.OPERATOR,
            {},
        )
        assert half["circuit"]["state"] == "half_open"
        assert half["circuit"]["reset_at"] is None
        api_v1.validate_arguments(op_by_id["smart_routing.circuit_reset"].result, half)

        # Reset to closed.
        closed = await domain.run(
            fake_server,
            op_by_id["smart_routing.circuit_reset"],
            {"break_id": "rcb_aabbccddeeff", "target_state": "closed", "reason": "verified healthy"},
            api_v1.OPERATOR,
            {},
        )
        assert closed["circuit"]["state"] == "closed"
        assert closed["circuit"]["reset_at"] is not None
        api_v1.validate_arguments(op_by_id["smart_routing.circuit_reset"].result, closed)

        # Unknown break_id -> NOT_FOUND.
        with pytest.raises(PublicOpError) as not_found:
            await domain.run(
                fake_server,
                op_by_id["smart_routing.circuit_reset"],
                {"break_id": "rcb_missing00000", "target_state": "closed"},
                api_v1.OPERATOR,
                {},
            )
        assert not_found.value.code is ErrorCode.NOT_FOUND

    asyncio.run(scenario())


def test_missing_table_graceful_degradation_before_migration_2890(monkeypatch: pytest.MonkeyPatch) -> None:
    """Before Track A Migration 2890 lands, reads degrade cleanly to empty and writes return UNAVAILABLE."""
    monkeypatch.setattr(db_circuit, "get_pool", lambda: SimpleNamespace())
    monkeypatch.setattr(db_circuit, "table_exists", AsyncMock(return_value=False))
    op_by_id = {op.operation_id: op for op in api_v1.operations()}
    fake_server = SimpleNamespace()

    async def scenario() -> None:
        assert await db_circuit.get_active_circuit("proj-1", "worker", pool=SimpleNamespace()) is None
        assert await db_circuit.list_circuits(pool=SimpleNamespace()) == []

        with pytest.raises(PublicOpError) as unavailable:
            await domain.run(
                fake_server,
                op_by_id["smart_routing.circuit_reset"],
                {"break_id": "rcb_0123456789ab", "target_state": "closed"},
                api_v1.OPERATOR,
                {},
            )
        assert unavailable.value.code is ErrorCode.UNAVAILABLE

    asyncio.run(scenario())
