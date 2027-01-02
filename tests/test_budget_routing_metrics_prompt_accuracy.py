"""Regression tests for budget reservation cleanup, live cache pricing, smart routing, unpriced metrics, and prompt snapshots."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import (
    api_v1,
    claude_cli,
    cost_guard,
    intelligence_loop_metrics as il_metrics,
    live_workers,
    session_prompts,
    smart_routing,
    smart_routing_circuit,
    smart_routing_engine,
)
from looper.agents.run_usage import Usage, request_tokens
from looper.agents.runtimes.acp_resident import AcpResidentSession
from looper.agents.runtimes.live_session import (
    AcpLiveSession,
    LiveTurnResult,
    _extract_usage_metrics,
    _merge_usage,
    _new_usage_acc,
)
from looper.agents.runtimes.pricing import BUILTIN_PRICES
from looper.agents.v1_domains import smart_routing_and_eval as sr_domain
from looper.db import (
    cost_guard as db_cost_guard,
    intelligence_loop as db_il,
    llm_records,
    profile_registry as db_profiles,
    session_prompts as db_session_prompts,
    smart_routing_circuit as db_circuit,
)


# ---------------------------------------------------------------------------
# 1. Cost guard: cancellation during bind & rebuild ownership handoff
# ---------------------------------------------------------------------------


def test_cost_guard_cancel_during_bind_releases_pending_and_closes_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        guard = cost_guard.Guard(
            config=cost_guard.settings.Config(mode=cost_guard.settings.Mode.ENFORCE),
        )
        monkeypatch.setattr(cost_guard, "current", lambda: guard)

        scope = cost_guard.Scope(cost_guard.BudgetScope.GLOBAL_DAY, "global", 10.0)
        res = cost_guard.Reservation(
            usd=1.25,
            currency=cost_guard.Currency("provider_priced_usd"),
            scopes=(scope,),
            observation={"decision": "admit"},
            created_at=datetime.now(timezone.utc),
        )
        guard._pending[res.token] = res
        guard._reserved[(*scope.key, res.currency)] = 1.25

        monkeypatch.setattr(cost_guard, "before_run", AsyncMock(return_value=res))
        monkeypatch.setattr(llm_records, "start_record", AsyncMock(return_value=77))

        closed_records: list[int] = []

        async def fake_end_left_open(self, exc: BaseException | None) -> None:
            if self._record_id is not None:
                closed_records.append(self._record_id)

        monkeypatch.setattr(claude_cli.ClaudeRunRecorder, "end_left_open", fake_end_left_open)

        bind_entered = asyncio.Event()

        async def cancelling_bind(reservation: Any, record_id: int) -> None:
            bind_entered.set()
            raise asyncio.CancelledError()

        monkeypatch.setattr(cost_guard, "bind", cancelling_bind)

        recorder = claude_cli.ClaudeRunRecorder(
            agent_id="worker-1",
            task_id="task-1",
            input_text="run task",
            command=["claude"],
            cwd="/tmp",
        )

        with pytest.raises(asyncio.CancelledError):
            async with recorder:
                pass

        assert bind_entered.is_set()
        assert closed_records == [77]
        assert res.token not in guard._pending
        assert guard._reserved[(*scope.key, res.currency)] == 0.0

    asyncio.run(_run())


def test_cost_guard_rebuild_transfers_pending_ownership_across_completion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
        guard = cost_guard.Guard(
            config=cost_guard.settings.Config(mode=cost_guard.settings.Mode.ENFORCE),
            clock=lambda: now,
        )
        scope = cost_guard.Scope(cost_guard.BudgetScope.GLOBAL_DAY, "global", 10.0)
        res = cost_guard.Reservation(
            usd=2.0,
            currency=cost_guard.Currency("provider_priced_usd"),
            scopes=(scope,),
            observation={"decision": "admit"},
            created_at=now,
        )
        guard._pending[res.token] = res
        guard._reserved[(*scope.key, res.currency)] = 2.0

        # Rebuild 1: DB row is running with this reservation token -> ownership transfers to _records
        running_rows = [
            {
                "id": 91,
                "run_kind": "worker",
                "task_id": "t-1",
                "schedule_id": None,
                "created_at": now,
                "status": "running",
                "cost_usd": None,
                "input_tokens": None,
                "output_tokens": None,
                "cache_read_tokens": None,
                "cache_creation_tokens": None,
                "model": "claude-sonnet-5-5",
                "currency": "provider_priced_usd",
                "metadata": res.metadata(),
            }
        ]
        monkeypatch.setattr(db_cost_guard, "history", AsyncMock(return_value=running_rows))
        monkeypatch.setattr(db_cost_guard, "limits", AsyncMock(return_value={"tasks": {}, "schedules": {}}))

        await guard.rebuild()

        assert res.token not in guard._pending
        assert 91 in guard._records
        assert guard._reserved[(*scope.key, res.currency)] == 2.0

        # Rebuild 2 (next day, record completed): reservation must not reappear in _reserved
        next_day = now + timedelta(days=1)
        guard.clock = lambda: next_day
        finished_rows = [
            {
                **running_rows[0],
                "status": "completed",
                "cost_usd": 0.5,
                "metadata": {"reservation_token": res.token},
            }
        ]
        monkeypatch.setattr(db_cost_guard, "history", AsyncMock(return_value=finished_rows))
        await guard.rebuild()

        assert res.token not in guard._pending
        assert 91 not in guard._records
        assert guard._reserved.get((*scope.key, res.currency), 0.0) == 0.0

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2. Live cache creation 5-minute vs 1-hour split pricing
# ---------------------------------------------------------------------------


def test_live_session_preserves_cache_creation_1h_split_for_pricing() -> None:
    price = BUILTIN_PRICES["claude-sonnet-5-5"]

    # Case A: all 5-minute writes (explicit ephemeral_1h_input_tokens = 0)
    ev_5m = {
        "type": "result",
        "usage": {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 1_000_000,
            "cache_creation": {
                "ephemeral_5m_input_tokens": 1_000_000,
                "ephemeral_1h_input_tokens": 0,
            },
        },
    }
    acc_5m = _new_usage_acc()
    _merge_usage(acc_5m, _extract_usage_metrics(ev_5m))
    assert acc_5m["cache_creation_tokens"] == 1_000_000
    assert acc_5m["cache_creation_1h_tokens"] == 0
    live_usage_5m = Usage(
        input_tokens=acc_5m["input_tokens"],
        output_tokens=acc_5m["output_tokens"],
        cache_read_tokens=acc_5m["cached_input_tokens"],
        cache_creation_tokens=acc_5m["cache_creation_tokens"],
        cache_creation_1h_tokens=acc_5m["cache_creation_1h_tokens"],
    )
    assert price.cost(live_usage_5m) == 2.5
    assert price.cost(live_usage_5m) == price.cost(request_tokens(ev_5m["usage"]))

    # Case B: partial 1-hour writes (600k 5m + 400k 1h => 0.6*2.5 + 0.4*4.0 = 3.1)
    ev_mix = {
        "type": "result",
        "usage": {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 1_000_000,
            "cache_creation": {
                "ephemeral_5m_input_tokens": 600_000,
                "ephemeral_1h_input_tokens": 400_000,
            },
        },
    }
    acc_mix = _new_usage_acc()
    _merge_usage(acc_mix, _extract_usage_metrics(ev_mix))
    assert acc_mix["cache_creation_1h_tokens"] == 400_000
    live_usage_mix = Usage(
        input_tokens=acc_mix["input_tokens"],
        output_tokens=acc_mix["output_tokens"],
        cache_read_tokens=acc_mix["cached_input_tokens"],
        cache_creation_tokens=acc_mix["cache_creation_tokens"],
        cache_creation_1h_tokens=acc_mix["cache_creation_1h_tokens"],
    )
    assert price.cost(live_usage_mix) == 3.1
    assert price.cost(live_usage_mix) == price.cost(request_tokens(ev_mix["usage"]))

    # Case C: missing split -> conservative 1-hour pricing ($4.00)
    ev_unknown = {
        "type": "result",
        "usage": {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 1_000_000,
        },
    }
    acc_unk = _new_usage_acc()
    _merge_usage(acc_unk, _extract_usage_metrics(ev_unknown))
    assert acc_unk["cache_creation_1h_tokens"] is None
    live_usage_unk = Usage(
        input_tokens=acc_unk["input_tokens"],
        output_tokens=acc_unk["output_tokens"],
        cache_read_tokens=acc_unk["cached_input_tokens"],
        cache_creation_tokens=acc_unk["cache_creation_tokens"],
        cache_creation_1h_tokens=acc_unk["cache_creation_1h_tokens"],
    )
    assert price.cost(live_usage_unk) == 4.0
    assert price.cost(live_usage_unk) == price.cost(request_tokens(ev_unknown["usage"]))


# ---------------------------------------------------------------------------
# 3. Worker rebuild preserves explicit profile smart routing opt-in
# ---------------------------------------------------------------------------


def test_worker_session_spec_rebuild_preserves_allow_smart_routing(tmp_path: Path) -> None:
    spec = live_workers.WorkerSessionSpec(
        dispatch_id="disp-1",
        task_id="task-1",
        seat_key="backend",
        role_kind="implement",
        role_key="worker",
        work_dir=str(tmp_path),
        prompt_file=tmp_path / "prompt.md",
        prompt_signature="sig-1",
        profile_id="prof-explicit",
        project_id="proj-1",
        resume_session_id="sess-old",
        routing_text="check status",
        routing_phase="read_code",
        routing_is_readonly=True,
        allow_smart_routing=True,
    )
    first_hints = live_workers._infer_live_worker_routing(spec)
    assert first_hints == ("check status", "read_code", True)

    rebuilt = replace(spec, resume_session_id=None)
    assert rebuilt.allow_smart_routing is True
    assert rebuilt.resume_session_id is None
    assert live_workers._infer_live_worker_routing(rebuilt) == first_hints


# ---------------------------------------------------------------------------
# 4. Text-detected stack trace triggers Stage-2 deep-tier lock
# ---------------------------------------------------------------------------


def test_text_stack_trace_triggers_stage2_deep_lock_outside_canary() -> None:
    cfg = smart_routing.SmartRoutingConfig(
        enabled=True,
        rollout_percent=1,
        allow_upgrade=True,
        fast_profile_id="prof-fast",
        standard_profile_id="prof-std",
        deep_profile_id="prof-deep",
    )
    # No project/task -> deterministic bucket is outside 1% rollout
    bucket = smart_routing_engine.compute_canary_bucket(None, None, "worker")
    assert bucket >= 1

    # Crash text with external has_stack_trace=False must still lock deep
    crash_ctx = smart_routing_engine.RoutingContext(
        use_id="worker",
        text="Traceback (most recent call last):\n  File \"app.py\", line 12, in main\nRuntimeError: boom",
        has_stack_trace=False,
        fallback_profile_id="prof-fast",
    )
    crash_out = smart_routing_engine.evaluate_routing_sync(cfg, crash_ctx)
    assert crash_out.decision.has_stack_trace_signal is True
    assert crash_out.reason == "phase_locked_deep"
    assert crash_out.profile_id == "prof-deep"
    assert crash_out.routed is True

    # Normal multi-file request outside canary stays in canary_holdout
    normal_ctx = smart_routing_engine.RoutingContext(
        use_id="worker",
        text="Update helper functions across modules",
        file_count=5,
        has_stack_trace=False,
        fallback_profile_id="prof-fast",
    )
    normal_out = smart_routing_engine.evaluate_routing_sync(cfg, normal_ctx)
    assert normal_out.decision.tier == "deep"
    assert normal_out.decision.has_stack_trace_signal is False
    assert normal_out.reason == "canary_holdout"
    assert normal_out.profile_id == "prof-fast"

    # Explicit allow_upgrade=False blocks upgrading from fast baseline even on crash text
    no_upgrade_cfg = replace(cfg, allow_upgrade=False)
    blocked_out = smart_routing_engine.evaluate_routing_sync(no_upgrade_cfg, crash_ctx)
    assert blocked_out.reason == "upgrade_disallowed"
    assert blocked_out.profile_id == "prof-fast"
    assert blocked_out.routed is False


# ---------------------------------------------------------------------------
# 5. Circuit breaker window query isolates use_id & mutually exclusive task cohorts
# ---------------------------------------------------------------------------


def test_circuit_window_query_isolates_use_id_and_excludes_mixed_task_costs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        captured_calls: list[tuple[str, tuple[Any, ...]]] = []

        class FakePool:
            async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
                captured_calls.append((sql, args))
                if "task_cohorts" in sql:
                    return [
                        {
                            "cohort": "routed",
                            "sample_size": 10,
                            "retry_rate": 0.3,
                            "first_pass_rate": 0.7,
                            "outcome_count": 0,
                            "unpriced_runs": 0,
                            "mean_cost_usd": None,
                            "mixed_task_runs": 2,
                        },
                        {
                            "cohort": "baseline",
                            "sample_size": 10,
                            "retry_rate": 0.1,
                            "first_pass_rate": 0.9,
                            "outcome_count": 0,
                            "unpriced_runs": 0,
                            "mean_cost_usd": None,
                            "mixed_task_runs": 2,
                        },
                    ]
                return []

        signals = await db_circuit.query_window_signals(
            "proj-1",
            fast_profile_id="prof-fast",
            use_id="reviewer",
            window_days=7,
            pool=FakePool(),  # type: ignore[arg-type]
        )
        assert len(captured_calls) == 2
        main_sql, main_args = captured_calls[0]
        assert "task_cohorts" in main_sql
        assert "BOOL_AND(used_fast)" in main_sql
        assert "WHERE tc.cohort IN ('routed', 'baseline')" in main_sql
        assert main_args[3] == "reviewer"
        assert captured_calls[1][1][3] == "reviewer"
        assert signals["mixed_task_runs"] == 2
        assert signals["routed"]["cost_status"] == "unknown"
        assert signals["baseline"]["cost_status"] == "unknown"

        # Also verify evaluate_and_maybe_trip forwards use_id to query_window_signals
        seen_use_ids: list[str | None] = []

        async def fake_query(project_id: str | None, *, fast_profile_id: str, use_id: str | None = None, **kw: Any):
            seen_use_ids.append(use_id)
            return {
                "routed": {"sample_size": 0, "retry_rate": 0.0, "first_pass_rate": 1.0, "mean_cost_usd": None, "cost_status": "unknown", "top_rework_task_ids": []},
                "baseline": {"sample_size": 0, "retry_rate": 0.0, "first_pass_rate": 1.0, "mean_cost_usd": None, "cost_status": "unknown", "top_rework_task_ids": []},
            }

        monkeypatch.setattr(
            smart_routing,
            "get_config",
            AsyncMock(return_value=smart_routing.SmartRoutingConfig(enabled=True, fast_profile_id="prof-fast")),
        )
        monkeypatch.setattr(db_circuit, "query_window_signals", fake_query)
        res = await smart_routing_circuit.evaluate_and_trip(
            project_id="proj-1", use_id="planner", dry_run=True
        )
        assert seen_use_ids == ["planner"]
        assert res["evaluation"]["should_trip"] is False

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 6. 0% rollout preview & availability check
# ---------------------------------------------------------------------------


def test_smart_routing_preview_respects_zero_rollout_and_checks_availability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        op = next(o for o in sr_domain.OPERATIONS if o.operation_id == "smart_routing.preview")
        fake_server = SimpleNamespace()

        # Case 1: enabled=True, rollout_percent=0 -> must report disabled, not routed
        cfg_zero = smart_routing.SmartRoutingConfig(
            enabled=True,
            rollout_percent=0,
            fast_profile_id="prof-fast",
            deep_profile_id="prof-deep",
        )
        monkeypatch.setattr(smart_routing, "get_config", AsyncMock(return_value=cfg_zero))
        res_zero = await sr_domain.run(
            fake_server,
            op,
            {"text": "show status", "fallback_profile_id": "prof-deep"},
            api_v1.OPERATOR,
            {},
        )
        api_v1.validate_arguments(op.result, res_zero)
        assert res_zero["resolution"]["routed"] is False
        assert res_zero["resolution"]["reason"] == "disabled"
        assert res_zero["resolution"]["profile_id"] == "prof-deep"
        assert res_zero["resolution"]["availability_checked"] is True

        # Case 2: enabled=True, rollout_percent=100, target profile missing in DB -> target_profile_missing
        cfg_full = smart_routing.SmartRoutingConfig(
            enabled=True,
            rollout_percent=100,
            fast_profile_id="prof-fast-missing",
            deep_profile_id="prof-deep",
        )
        monkeypatch.setattr(smart_routing, "get_config", AsyncMock(return_value=cfg_full))
        monkeypatch.setattr(db_circuit, "get_active_circuit", AsyncMock(return_value=None))
        monkeypatch.setattr(db_profiles, "get_profile", AsyncMock(return_value=None))

        res_missing = await sr_domain.run(
            fake_server,
            op,
            {"text": "show status", "fallback_profile_id": "prof-deep"},
            api_v1.OPERATOR,
            {},
        )
        api_v1.validate_arguments(op.result, res_missing)
        assert res_missing["resolution"]["routed"] is False
        assert res_missing["resolution"]["reason"] == "target_profile_missing"
        assert res_missing["resolution"]["profile_id"] == "prof-deep"
        assert res_missing["resolution"]["candidate_profile_id"] == "prof-fast-missing"
        assert res_missing["resolution"]["availability_checked"] is True

        # Case 3: DB dependency error -> availability_checked=False with explicit note
        monkeypatch.setattr(db_circuit, "get_active_circuit", AsyncMock(side_effect=RuntimeError("db down")))
        res_unavail = await sr_domain.run(
            fake_server,
            op,
            {"text": "show status", "fallback_profile_id": "prof-deep"},
            api_v1.OPERATOR,
            {},
        )
        api_v1.validate_arguments(op.result, res_unavail)
        assert res_unavail["resolution"]["availability_checked"] is False
        assert res_unavail["resolution"]["availability_note"] == "availability_check_unavailable"

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 7. Unpriced runs ratio uses full untruncated counts regardless of sample limit
# ---------------------------------------------------------------------------


def test_unpriced_runs_ratio_independent_of_sample_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
        sample_row = {
            "id": 1,
            "agent_id": "worker-1",
            "task_id": "t-1",
            "session_id": "s-1",
            "status": "completed",
            "model": "unknown-model-x",
            "input_tokens": 100,
            "output_tokens": 50,
            "cache_read_tokens": 0,
            "cache_creation_tokens": 0,
            "error": None,
            "metadata": {},
            "created_at": now.isoformat(),
            "finished_at": now.isoformat(),
            "run_kind": "worker",
            "failure_class": None,
            "failure_cause": None,
            "project_id": "proj-1",
        }

        async def fake_unpriced_rows(since: datetime, until: datetime, *, project_id=None, limit=500, pool=None):
            return [dict(sample_row, id=i) for i in range(min(limit, 1000))]

        monkeypatch.setattr(db_il, "unpriced_run_rows", fake_unpriced_rows)
        monkeypatch.setattr(db_il, "ended_llm_run_counts", AsyncMock(return_value=(1000, 1000)))
        monkeypatch.setattr(
            db_il,
            "pricing_catalog_snapshot",
            AsyncMock(return_value={"providers": [], "models": [], "profiles": [], "gateway_aliases": []}),
        )

        diag_500 = await il_metrics.diagnose_unpriced_runs(days=7, limit=500, now=now)
        diag_50 = await il_metrics.diagnose_unpriced_runs(days=7, limit=50, now=now)

        assert diag_500["total_ended_runs"] == 1000
        assert diag_500["unpriced_total"] == 1000
        assert diag_500["unpriced_rate"] == 1.0
        assert diag_500["sampled_unpriced_count"] == 500
        assert diag_500["sample_truncated"] is True
        assert diag_500["sample_coverage_rate"] == 0.5

        assert diag_50["unpriced_total"] == 1000
        assert diag_50["unpriced_rate"] == 1.0
        assert diag_50["sampled_unpriced_count"] == 50
        assert diag_50["sample_truncated"] is True
        assert diag_50["sample_coverage_rate"] == 0.05

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 8. Prompt snapshot: model change creates new revision, preserves first_user_prompt
# ---------------------------------------------------------------------------


def test_prompt_snapshot_model_change_creates_new_revision() -> None:
    async def _run() -> None:
        now = datetime.now(timezone.utc)
        _, sys_hash, _ = db_session_prompts.sanitize_and_hash_text("System instructions")
        _, fup_hash, _ = db_session_prompts.sanitize_and_hash_text("Initial user request")

        existing_row = {
            "snapshot_id": "sps-rev1",
            "session_key": "worker:disp-1",
            "session_kind": "worker",
            "task_id": "task-1",
            "bot_id": "worker",
            "agent_id": "live-worker-backend",
            "runtime_type": "claude-code",
            "model": "claude-sonnet-5-5",
            "delivery_mode": "append_system_prompt",
            "revision": 1,
            "system_prompt_blob_hash": sys_hash,
            "system_prompt_char_count": len("System instructions"),
            "system_prompt_est_tokens": 5,
            "system_prompt_sections_json": "[]",
            "first_user_prompt_blob_hash": fup_hash,
            "first_user_prompt_char_count": len("Initial user request"),
            "first_user_prompt_est_tokens": 5,
            "created_at": now,
        }
        inserted_payloads: list[tuple[Any, ...]] = []

        class FakeTx:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class FakeConn:
            def transaction(self):
                return FakeTx()

            async def execute(self, sql: str, *args: Any) -> None:
                return None

            async def executemany(self, sql: str, args: Any) -> None:
                return None

            async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any]:
                if "SELECT * FROM session_prompt_snapshots" in sql:
                    return existing_row
                if "INSERT INTO session_prompt_snapshots" in sql:
                    inserted_payloads.append(args)
                    return {
                        **existing_row,
                        "snapshot_id": args[0],
                        "runtime_type": args[6],
                        "model": args[7],
                        "delivery_mode": args[8],
                        "revision": args[9],
                        "first_user_prompt_blob_hash": args[14],
                    }
                raise AssertionError(f"unexpected SQL: {sql}")

        class FakeAcquire:
            async def __aenter__(self):
                return FakeConn()

            async def __aexit__(self, *args):
                return False

        class FakePool:
            def acquire(self):
                return FakeAcquire()

        updated = await db_session_prompts.record_snapshot(
            session_key="worker:disp-1",
            session_kind="worker",
            task_id="task-1",
            bot_id="worker",
            agent_id="live-worker-backend",
            runtime_type="claude-code",
            model="claude-opus-5-5",
            delivery_mode="append_system_prompt",
            system_prompt="System instructions",
            first_user_prompt=None,
            pool=FakePool(),  # type: ignore[arg-type]
        )
        assert updated is not None
        assert updated["revision"] == 2
        assert updated["model"] == "claude-opus-5-5"
        assert updated["first_user_prompt_blob_hash"] == fup_hash
        assert len(inserted_payloads) == 1

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 9. Worker snapshot llmrec_summary scopes to dispatch recording agent_id
# ---------------------------------------------------------------------------


def test_worker_snapshot_llmrec_summary_scopes_to_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        seen_queries: list[tuple[str, tuple[Any, ...]]] = []

        class FakeConn:
            async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any]:
                seen_queries.append((sql, args))
                return {"cnt": 3, "latest_id": 42}

        class FakeAcquire:
            async def __aenter__(self):
                return FakeConn()

            async def __aexit__(self, *args):
                return False

        class FakePool:
            def acquire(self):
                return FakeAcquire()

        # Task worker: must filter by BOTH task_id and agent_id
        res_task = await db_session_prompts.llmrec_summary(
            task_id="task-1",
            agent_id="live-disp-A",
            pool=FakePool(),  # type: ignore[arg-type]
        )
        assert res_task == {"request_count": 3, "task_id": "task-1", "latest_request_id": 42}
        assert "WHERE task_id = $1 AND agent_id = $2" in seen_queries[0][0]
        assert seen_queries[0][1] == ("task-1", "live-disp-A")

        # Direct-chat worker (task_id=None): must filter by live-{dispatch_id}
        res_direct = await db_session_prompts.llmrec_summary(
            task_id=None,
            agent_id="live-disp-D",
            pool=FakePool(),  # type: ignore[arg-type]
        )
        assert res_direct == {"request_count": 3, "task_id": None, "latest_request_id": 42}
        assert "WHERE agent_id = $1" in seen_queries[1][0]
        assert seen_queries[1][1] == ("live-disp-D",)

        # Verify inspect_session_prompt maps worker:{dispatch_id} to agent_id="live-{dispatch_id}"
        llmrec_calls: list[tuple[str | None, str | None]] = []

        async def fake_llmrec_summary(*, task_id=None, agent_id=None, pool=None):
            llmrec_calls.append((task_id, agent_id))
            return {"request_count": 1, "task_id": task_id, "latest_request_id": 99}

        snap = {
            "snapshot_id": "sps-1",
            "session_key": "worker:disp-seat-A",
            "session_kind": "worker",
            "task_id": "task-1",
            "bot_id": "worker",
            "agent_id": "live-worker-seat-a",
            "runtime_type": "claude-code",
            "model": "claude-sonnet-5-5",
            "delivery_mode": "append_system_prompt",
            "revision": 1,
            "system_prompt_blob_hash": "h1",
            "system_prompt_char_count": 5,
            "system_prompt_est_tokens": 2,
            "system_prompt_sections": [],
            "first_user_prompt_blob_hash": None,
            "first_user_prompt_char_count": 0,
            "first_user_prompt_est_tokens": 0,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        monkeypatch.setattr(db_session_prompts, "get_snapshot", AsyncMock(return_value=snap))
        monkeypatch.setattr(db_session_prompts, "list_revisions", AsyncMock(return_value=[snap]))
        monkeypatch.setattr(db_session_prompts, "list_sessions_for_scope", AsyncMock(return_value=[snap]))
        monkeypatch.setattr(db_session_prompts, "fetch_blob_texts", AsyncMock(return_value={"h1": "hello"}))
        monkeypatch.setattr(db_session_prompts, "llmrec_summary", fake_llmrec_summary)

        inspected = await session_prompts.inspect_session_prompt(session_key="worker:disp-seat-A")
        assert inspected["source"] == "snapshot"
        assert llmrec_calls == [("task-1", "live-disp-seat-A")]

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 10. ACP native system prompt delivery mode
# ---------------------------------------------------------------------------


def test_acp_native_system_prompt_delivery_mode_resolution() -> None:
    # Unknown before session init
    mode_unk, _ = session_prompts.resolve_prompt_delivery_mode(
        "agy", transport="acp", native_system_prompt_sent=None
    )
    assert mode_unk == "unknown"

    # Native append confirmed
    mode_native, _ = session_prompts.resolve_prompt_delivery_mode(
        "agy", transport="acp", native_system_prompt_sent=True
    )
    assert mode_native == "native_system_prompt"

    # Prepended confirmed
    mode_prepend, _ = session_prompts.resolve_prompt_delivery_mode(
        "agy", transport="acp", native_system_prompt_sent=False
    )
    assert mode_prepend == "first_user_prompt_prepend"

    # AcpLiveSession exposes inner AcpResidentSession delivery state
    acp = AcpResidentSession(
        label="test-acp",
        runtime_label="agy",
        parse_resident=lambda *a, **kw: None,
    )
    live = AcpLiveSession(
        acp,
        runtime_type="agy",
        command=["agy"],
        cwd="/tmp",
        env=None,
        signature=None,
    )
    assert live.transport_kind == "acp"
    assert live.native_system_prompt_sent is None  # not active yet

    acp._active = True
    acp._new_session = True
    acp._native_system_prompt_sent = True
    assert live.native_system_prompt_sent is True

    acp._native_system_prompt_sent = False
    assert live.native_system_prompt_sent is False

    # Resumed session without native confirmation -> unknown (None)
    acp._new_session = False
    assert live.native_system_prompt_sent is None


# ---------------------------------------------------------------------------
# 11. Duplicate prompt section keys do not shadow earlier modifications
# ---------------------------------------------------------------------------


def test_duplicate_section_keys_preserved_in_splitter_and_diff() -> None:
    prompt_v1 = "\n".join([
        "You are live seat `backend`.",
        "",
        "## Role Charter",
        "Build APIs.",
        "",
        "## Owned Paths (edit only within these paths)",
        "- src/a.py",
        "",
        "## Bot Memory",
        "Remember to check edge cases.",
        "",
        "## Project Knowledge",
        "Architecture overview.",
    ])
    sections = live_workers._split_worker_prompt_sections(prompt_v1)
    keys = [s["key"] for s in sections]
    assert "owned_paths" in keys
    assert "bot_memory" in keys
    assert "project_knowledge" in keys
    assert len(keys) == len(set(keys))

    # Even if historical snapshots have non-adjacent duplicate keys, _build_diff detects edits in the first one
    from_sections = [
        {"key": "workspace_context", "label": "Owned Paths", "char_count": 10, "blob_hash": "hash-owned-v1"},
        {"key": "bot_memory", "label": "Bot Memory", "char_count": 12, "blob_hash": "hash-mem"},
        {"key": "workspace_context", "label": "Knowledge", "char_count": 20, "blob_hash": "hash-know"},
    ]
    to_sections = [
        {"key": "workspace_context", "label": "Owned Paths", "char_count": 11, "blob_hash": "hash-owned-v2"},
        {"key": "bot_memory", "label": "Bot Memory", "char_count": 12, "blob_hash": "hash-mem"},
        {"key": "workspace_context", "label": "Knowledge", "char_count": 20, "blob_hash": "hash-know"},
    ]
    diff = session_prompts._build_diff(
        from_rev=1,
        to_rev=2,
        from_text="src/a.py\nmem\nknow",
        to_text="src/b.py\nmem\nknow",
        from_sections=from_sections,
        to_sections=to_sections,
    )
    ws_changes = [c for c in diff["section_changes"] if c["key"] == "workspace_context"]
    assert len(ws_changes) == 2
    assert ws_changes[0]["status"] == "modified"
    assert ws_changes[1]["status"] == "unchanged"
