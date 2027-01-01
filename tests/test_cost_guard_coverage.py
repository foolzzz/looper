"""Typed coverage for finished records whose runtime never reported a cost.

A NULL-cost record is one of four things: estimable from tokens and a known price, a subscription run without
a per-token price, a genuine price gap on a priced account, or a run that ended before any model call (costless).
Only a record with no model and no token evidence can be a verified $0: a run that has a model but whose tokens
were never recorded stays unknown, since unknown dollars are never a free run. Read-side estimation never writes
back to the record.
"""
import asyncio
from datetime import datetime, timedelta, timezone
from types import MappingProxyType
from unittest.mock import AsyncMock

import pytest

from looper.agents import cost_guard as cg
from looper.agents.cost_guard_settings import Config, Mode
from looper.agents.run_usage import CostStatus, Usage, worst_cost_status
from looper.agents.runtimes.pricing import BUILTIN_PRICES, PriceSnapshot

NOW = datetime(2026, 11, 22, 18, tzinfo=timezone.utc)


def row(**patch):
    base = dict(id=1, run_kind="worker", task_id=None, schedule_id=None, created_at=NOW,
                model="claude-sonnet-5-5", status="completed", cost_usd=None,
                input_tokens=None, output_tokens=None, cache_read_tokens=None, cache_creation_tokens=None,
                currency=cg.Currency.PROVIDER.value, metadata={})
    base.update(patch)
    return base


def oauth_profile(runtime_type="grok"):
    return {"profile": {"provider": {"auth": "oauth"}, "runtime": {"type": runtime_type}}}


def catalog_pricing(price_per_mtok):
    return {"pricing": {"exact": {"claude-sonnet-5-5": {
        "input_usd_per_mtok": price_per_mtok, "output_usd_per_mtok": price_per_mtok,
        "cache_read_usd_per_mtok": 0.2, "cache_write_usd_per_mtok": 2.5}}}}


def test_worst_cost_status_orders_coverage_states():
    assert worst_cost_status(CostStatus.KNOWN) is CostStatus.KNOWN
    assert worst_cost_status(CostStatus.KNOWN, CostStatus.ESTIMATED) is CostStatus.ESTIMATED
    assert worst_cost_status(CostStatus.ESTIMATED, CostStatus.SUBSCRIPTION_UNPRICED) is CostStatus.SUBSCRIPTION_UNPRICED
    assert worst_cost_status(CostStatus.SUBSCRIPTION_UNPRICED, CostStatus.UNKNOWN) is CostStatus.UNKNOWN


@pytest.mark.parametrize("case", [
    pytest.param(
        dict(row=row(input_tokens=1_000_000), subscription=False,
             expected=CostStatus.ESTIMATED, usd=BUILTIN_PRICES["claude-sonnet-5-5"].input_usd_per_mtok, gaps=()),
        id="interrupted-claude-tokens-estimated-at-builtin",
    ),
    pytest.param(
        dict(row=row(input_tokens=1_000_000, metadata=catalog_pricing(3.0)), subscription=False,
             expected=CostStatus.ESTIMATED, usd=3.0, gaps=()),
        id="catalog-price-wins-over-builtin",
    ),
    pytest.param(
        dict(row=row(input_tokens=0), subscription=False,
             expected=CostStatus.ESTIMATED, usd=0, gaps=(), costless=False),
        id="model-with-zero-tokens-is-estimated-not-costless",
    ),
    pytest.param(
        dict(row=row(), subscription=False,
             expected=CostStatus.UNKNOWN, usd=0, gaps=("claude-sonnet-5-5",), costless=True),
        id="model-with-unrecorded-tokens-stays-unknown-not-costless",
    ),
    pytest.param(
        dict(row=row(model=None), subscription=False,
             expected=CostStatus.KNOWN, usd=0, gaps=(), costless=True),
        id="no-model-unrecorded-tokens-costs-nothing",
    ),
    pytest.param(
        dict(row=row(model=None, input_tokens=0, output_tokens=0), subscription=False,
             expected=CostStatus.KNOWN, usd=0, gaps=(), costless=True),
        id="no-model-zero-token-failed-record-costs-nothing",
    ),
    pytest.param(
        dict(row=row(model="grok-4"), subscription=True,
             expected=CostStatus.SUBSCRIPTION_UNPRICED, usd=0, gaps=(), costless=False),
        id="subscription-model-without-tokens-stays-unpriced-not-costless",
    ),
    pytest.param(
        dict(row=row(model="grok-4", input_tokens=1_000, metadata=oauth_profile()), subscription=True,
             expected=CostStatus.SUBSCRIPTION_UNPRICED, usd=0, gaps=()),
        id="grok-oauth-subscription-unpriced-not-dollars",
    ),
    pytest.param(
        dict(row=row(model="grok-4", input_tokens=1_000,
                     metadata={"unknown_price_models": ["grok-4"], **oauth_profile()}),
             subscription=True, expected=CostStatus.SUBSCRIPTION_UNPRICED, usd=0, gaps=()),
        id="grok-oauth-explicit-gap-stays-subscription",
    ),
    pytest.param(
        dict(row=row(model="grok-4", input_tokens=1_000), subscription=False,
             expected=CostStatus.UNKNOWN, usd=0, gaps=("grok-4",)),
        id="grok-api-key-no-price-is-unknown-gap",
    ),
    pytest.param(
        dict(row=row(input_tokens=0, metadata={"unknown_price_models": ["gpt-6-sol"]}), subscription=False,
             expected=CostStatus.UNKNOWN, usd=0, gaps=("gpt-6-sol",)),
        id="explicit-gap-wins-over-zero-tokens",
    ),
])
def test_classify_unpriced_row_is_typed(case):
    coverage, gap_models = cg.classify_unpriced_row(case["row"], subscription=case["subscription"])
    assert coverage.status is case["expected"]
    assert coverage.estimated_usd == pytest.approx(case["usd"])
    assert gap_models == case["gaps"]
    assert coverage.costless is case.get("costless", False)


def test_guard_rebuild_estimates_interrupted_records_and_types_the_scope(monkeypatch):
    async def check():
        rows = [
            row(id=1, input_tokens=1_000_000),
            row(id=2, model="grok-4", input_tokens=5_000, currency=cg.Currency.EQUIVALENT.value,
                metadata=oauth_profile()),
            row(id=3, model="grok-4", input_tokens=5_000,
                metadata={"unknown_price_models": ["grok-4"]}),
            row(id=4, model=None, input_tokens=0),
            row(id=5),
        ]
        g = cg.Guard(Config(mode=Mode.OBSERVE), clock=lambda: NOW)
        monkeypatch.setattr(cg.store, "history", AsyncMock(return_value=rows))
        monkeypatch.setattr(cg.store, "limits", AsyncMock(return_value={}))
        await g.rebuild()
        counters = {c["currency"]: c for c in g.snapshot()["counters"]
                    if c["scope"] == "global_day" and c["scope_ref"] == "global"}
        provider = counters[cg.Currency.PROVIDER.value]
        assert provider["cost_status"] == "unknown"
        assert provider["spent_usd"] == pytest.approx(2.0)
        # id 4 never called a model (verified $0); id 5 has a model but no recorded tokens and stays unknown.
        assert provider["estimated_runs"] == 1 and provider["costless_runs"] == 2
        assert provider["unpriced_models"] == {"claude-sonnet-5-5": 1, "grok-4": 1}
        equivalent = counters[cg.Currency.EQUIVALENT.value]
        assert equivalent["cost_status"] == "subscription_unpriced"
        assert equivalent["spent_usd"] == 0
        assert equivalent["subscription_unpriced_runs"] == 1
        problem = g.snapshot()["problem"]
        assert ("缺少价格：claude-sonnet-5-5（1 次）、grok-4（1 次）：请在该供应商的模型目录中设置价格"
                in problem)
        assert "3 次中断或失败的运行未上报费用；其中 1 次已按 token 估算" in problem
        assert "1 次订阅运行不计入美元金额" in problem
    asyncio.run(check())


def test_a_month_old_estimable_record_no_longer_pins_a_task_to_unknown(monkeypatch):
    async def check():
        old = row(id=1, task_id="task-a", input_tokens=1_000_000,
                  created_at=NOW - timedelta(days=31))
        g = cg.Guard(Config(mode=Mode.OBSERVE), clock=lambda: NOW)
        monkeypatch.setattr(cg.store, "history", AsyncMock(return_value=[old]))
        monkeypatch.setattr(cg.store, "limits", AsyncMock(return_value={}))
        await g.rebuild()
        task = next(c for c in g.snapshot()["counters"] if c["scope"] == "task")
        assert task["cost_status"] == "estimated"
        assert task["estimated_runs"] == 1
        assert task["spent_usd"] == pytest.approx(2.0)
        assert not task["unpriced_models"]
        # The global day only counts today's spend, so the old record leaves its global counter at zero.
        global_day = next(c for c in g.snapshot()["counters"] if c["scope"] == "global_day")
        assert global_day["cost_status"] == "known" and global_day["spent_usd"] == 0
    asyncio.run(check())


def test_estimated_dollars_enforce_a_cap_like_known_spend(monkeypatch):
    async def check():
        g = cg.Guard(Config(mode=Mode.ENFORCE, daily_usd=1), clock=lambda: NOW)
        monkeypatch.setattr(cg.store, "history", AsyncMock(return_value=[]))
        monkeypatch.setattr(cg.store, "limits", AsyncMock(return_value={}))
        monkeypatch.setattr(cg.store, "context", AsyncMock(return_value={"tasks": {}, "schedules": {}}))
        await g.rebuild()
        scope = cg.Scope(cg.BudgetScope.GLOBAL_DAY, "global", 1)
        # An interrupted run estimated at $2 already exceeds the $1 cap.
        g._spent[(*scope.key, cg.Currency.PROVIDER)] = 2.0
        coverage = g._coverage.setdefault((*scope.key, cg.Currency.PROVIDER), cg.ScopeCoverage())
        coverage.add(cg.RecordCoverage(CostStatus.ESTIMATED, estimated_usd=2.0))
        admission = g._admit(cg.RunKind.WORKER, (scope,), cg.Currency.PROVIDER, .1,
                             cg.EstimateSource.RUN_CAP, True, None)
        assert admission.decision is cg.Decision.ASK and admission.scope == scope
    asyncio.run(check())


def test_settlement_with_tokens_is_estimated_and_without_evidence_keeps_the_gap(monkeypatch):
    async def check():
        g = cg.Guard(Config(mode=Mode.OBSERVE), clock=lambda: NOW)
        monkeypatch.setattr(cg.store, "history", AsyncMock(return_value=[]))
        monkeypatch.setattr(cg.store, "limits", AsyncMock(return_value={}))
        await g.rebuild()
        scope = cg.Scope(cg.BudgetScope.GLOBAL_DAY, "global", None)

        def reserve():
            return g._admit(cg.RunKind.WORKER, (scope,), cg.Currency.PROVIDER, .1,
                            cg.EstimateSource.RUN_CAP, True, None).reservation

        priced = PriceSnapshot(MappingProxyType({}), MappingProxyType({}),
                               MappingProxyType(dict(BUILTIN_PRICES)), MappingProxyType({}))
        reservation = reserve()
        g.bind(reservation, 1)
        g.finish(1, None, model="claude-sonnet-5-5",
                 usage=Usage(input_tokens=1_000_000), price=priced, subscription=False)
        counter = g.snapshot()["counters"][0]
        assert counter["cost_status"] == "estimated"
        assert counter["spent_usd"] == pytest.approx(2.0) and counter["estimated_runs"] == 1

        reservation = reserve()
        g.bind(reservation, 2)
        # A settlement without token evidence retains the old visible-gap behaviour and joins the no-cost count.
        g.finish(2, None, model="new-unpriced-model")
        counter = g.snapshot()["counters"][0]
        assert counter["cost_status"] == "unknown"
        assert counter["unpriced_models"] == {"new-unpriced-model": 1}
        assert counter["costless_runs"] == 1
    asyncio.run(check())


# The same classification rule must answer identically on the rebuild (snapshot) and settlement paths.
CLASSIFICATION_CASES = [
    dict(id="model-unrecorded-tokens-unknown", model="claude-sonnet-5-5", tokens={},
         subscription=False, expected=CostStatus.UNKNOWN, usd=0, costless=True,
         gaps=("claude-sonnet-5-5",)),
    dict(id="model-zero-int-tokens-estimated-zero", model="claude-sonnet-5-5",
         tokens={name: 0 for name in cg._TOKEN_COLUMNS}, subscription=False,
         expected=CostStatus.ESTIMATED, usd=0, costless=False, gaps=()),
    dict(id="no-model-unrecorded-tokens-costless", model=None, tokens={},
         subscription=False, expected=CostStatus.KNOWN, usd=0, costless=True, gaps=()),
    dict(id="no-model-zero-int-tokens-costless", model=None,
         tokens={name: 0 for name in cg._TOKEN_COLUMNS}, subscription=False,
         expected=CostStatus.KNOWN, usd=0, costless=True, gaps=()),
    dict(id="model-tokens-estimated", model="claude-sonnet-5-5", tokens={"input_tokens": 1_000_000},
         subscription=False, expected=CostStatus.ESTIMATED, usd=2.0, costless=False, gaps=()),
    dict(id="unpriced-model-tokens-unknown-gap", model="grok-4", tokens={"input_tokens": 1_000},
         subscription=False, expected=CostStatus.UNKNOWN, usd=0, costless=False, gaps=("grok-4",)),
    dict(id="explicit-gap-without-tokens-stays-unknown", model="claude-sonnet-5-5", tokens={},
         unknown=("gpt-6-sol",), subscription=False,
         expected=CostStatus.UNKNOWN, usd=0, costless=False, gaps=("gpt-6-sol",)),
    dict(id="subscription-model-unrecorded-tokens-unpriced", model="grok-4", tokens={},
         subscription=True, expected=CostStatus.SUBSCRIPTION_UNPRICED, usd=0, costless=False, gaps=()),
]


@pytest.mark.parametrize("case", CLASSIFICATION_CASES, ids=lambda case: case["id"])
def test_snapshot_and_settlement_classify_every_case_identically(case):
    tokens = {name: case["tokens"].get(name) for name in cg._TOKEN_COLUMNS}
    metadata = {"unknown_price_models": list(case["unknown"])} if case.get("unknown") else {}
    snapshot_row = row(model=case["model"], metadata=metadata, **tokens)
    snap, snap_gaps = cg.classify_unpriced_row(snapshot_row, subscription=case["subscription"])

    g = cg.Guard(Config(mode=Mode.OBSERVE), clock=lambda: NOW)
    scope = cg.Scope(cg.BudgetScope.GLOBAL_DAY, "global", None)
    reservation = cg.Reservation(.1, cg.Currency.PROVIDER, (scope,), {}, NOW)
    settled, settled_gaps = g._classify_settlement(
        Usage(**tokens), None, case["model"], tuple(case.get("unknown", ())), reservation,
        case["subscription"])
    expected = (case["expected"], case["usd"], case["costless"], case["gaps"])
    assert (snap.status, snap.estimated_usd, snap.costless, snap_gaps) == expected
    assert (settled.status, settled.estimated_usd, settled.costless, settled_gaps) == expected


def test_settlement_without_usage_uses_the_same_unknown_rule():
    g = cg.Guard(Config(mode=Mode.OBSERVE), clock=lambda: NOW)
    scope = cg.Scope(cg.BudgetScope.GLOBAL_DAY, "global", None)
    reservation = cg.Reservation(.1, cg.Currency.PROVIDER, (scope,), {}, NOW)
    coverage, gap_models = g._classify_settlement(
        None, None, "claude-sonnet-5-5", (), reservation, False)
    assert coverage.status is CostStatus.UNKNOWN and coverage.costless
    assert gap_models == ("claude-sonnet-5-5",)


def test_model_run_without_token_evidence_stays_unknown_in_scope_on_both_paths(monkeypatch):
    async def check():
        g = cg.Guard(Config(mode=Mode.OBSERVE), clock=lambda: NOW)
        monkeypatch.setattr(cg.store, "history", AsyncMock(return_value=[row(id=1)]))
        monkeypatch.setattr(cg.store, "limits", AsyncMock(return_value={}))
        await g.rebuild()
        counter = next(c for c in g.snapshot()["counters"] if c["scope"] == "global_day")
        assert counter["cost_status"] == "unknown"
        assert counter["costless_runs"] == 1 and counter["estimated_runs"] == 0
        assert counter["unpriced_models"] == {"claude-sonnet-5-5": 1}
        assert counter["spent_usd"] == 0

        # The settlement path: a killed run with a model but no recorded usage settles to the same counter.
        g2 = cg.Guard(Config(mode=Mode.OBSERVE), clock=lambda: NOW)
        monkeypatch.setattr(cg.store, "history", AsyncMock(return_value=[]))
        await g2.rebuild()
        scope = cg.Scope(cg.BudgetScope.GLOBAL_DAY, "global", None)
        reservation = g2._admit(cg.RunKind.WORKER, (scope,), cg.Currency.PROVIDER, .1,
                                cg.EstimateSource.RUN_CAP, True, None).reservation
        g2.bind(reservation, 2)
        g2.finish(2, None, model="claude-sonnet-5-5", usage=Usage())
        counter = g2.snapshot()["counters"][0]
        assert counter["cost_status"] == "unknown"
        assert counter["costless_runs"] == 1 and counter["estimated_runs"] == 0
        assert counter["unpriced_models"] == {"claude-sonnet-5-5": 1}
        assert counter["spent_usd"] == 0
    asyncio.run(check())


def test_settlement_prices_subscription_runs_outside_dollars(monkeypatch):
    async def check():
        g = cg.Guard(Config(mode=Mode.OBSERVE), clock=lambda: NOW)
        monkeypatch.setattr(cg.store, "history", AsyncMock(return_value=[]))
        monkeypatch.setattr(cg.store, "limits", AsyncMock(return_value={}))
        await g.rebuild()
        scope = cg.Scope(cg.BudgetScope.GLOBAL_DAY, "global", None)
        reservation = g._admit(cg.RunKind.WORKER, (scope,), cg.Currency.EQUIVALENT, .1,
                               cg.EstimateSource.RUN_CAP, True, None).reservation
        g.bind(reservation, 1)
        g.finish(1, None, model="grok-4", usage=Usage(input_tokens=1_000), price=None, subscription=True)
        counter = g.snapshot()["counters"][0]
        assert counter["cost_status"] == "subscription_unpriced"
        assert counter["spent_usd"] == 0 and counter["subscription_unpriced_runs"] == 1
        assert not counter["unpriced_models"]
    asyncio.run(check())


@pytest.mark.parametrize(("model_name", "expected_usd"), [
    ("deepseek-v4.1-flash-1214", 0.30 + 1.20 + 0.006),
    ("deepseek-v4-flash-vision-exp", 0.30 + 1.20 + 0.006),
    ("deepseek-v4-pro-0813", 1.32 + 3.96 + 0.044),
])
def test_cost_guard_estimates_deepseek_dated_and_legacy_models(model_name, expected_usd):
    coverage, gap_models = cg.classify_unpriced_row(
        row(model=model_name, input_tokens=1_000_000, output_tokens=1_000_000, cache_read_tokens=1_000_000),
        subscription=False,
    )
    assert coverage.status is CostStatus.ESTIMATED
    assert coverage.estimated_usd == pytest.approx(expected_usd)
    assert gap_models == ()
